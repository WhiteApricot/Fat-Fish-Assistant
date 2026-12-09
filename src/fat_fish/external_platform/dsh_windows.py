"""Run the pinned desktop SDK in a native Windows AppContainer."""

import asyncio
from contextlib import ExitStack, asynccontextmanager
import hashlib
import hmac
import os
from pathlib import Path
import re
import shutil
from threading import Lock

from fat_fish.external_platform.dsh_model_broker import ModelBroker
from fat_fish.external_platform.dsh_sessions import DshReadSessions, SessionScope
from fat_fish.external_platform.dsh_stdio import DshProtocolError, DshStdio
from fat_fish.external_platform.process_priority import ProcessCleanupUnconfirmed
from fat_fish.external_platform.windows_appcontainer import AppContainer


_CLI = ("dsh", "node_modules", "@deepseek-ai", "dsh", "lib", "bin.js")
_SIDE_CARS = ("chrome_100_percent.pak", "chrome_200_percent.pak", "ffmpeg.dll", "icudtl.dat",
              "resources.pak", "snapshot_blob.bin", "v8_context_snapshot.bin")
_PROFILE_FILES = ("dsh_readonly.patch.yml", "dsh_windows_bridge.cjs")


class _PinnedInstallation:
    def __init__(self):
        self.files = {}
        self.lock = Lock()

    @staticmethod
    def _identity(stat):
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    def admit(self, path, digest):
        path = path.resolve(strict=True)
        with self.lock, path.open("rb") as stream:
            identity = self._identity(os.fstat(stream.fileno()))
            current = self._identity(path.stat())
            if identity[:4] != current[:4]:
                raise ValueError("Windows DeepSeek Harness installation changed")
            if self.files.get(path) != (identity, digest):
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
                if (not hmac.compare_digest(actual, digest) or self._identity(path.stat()) != current
                        or self._identity(os.fstat(stream.fileno())) != identity):
                    self.files.pop(path, None)
                    raise ValueError("Windows DeepSeek Harness integrity mismatch")
                self.files[path] = (identity, digest)
        return path


class _PipeInput:
    def __init__(self, stream):
        self.stream = stream
        self.pending = bytearray()

    def write(self, data):
        self.pending.extend(data)

    @staticmethod
    def _write_all(stream, data):
        view = memoryview(data)
        while view:
            count = stream.write(view)
            if not count:
                raise OSError("Windows SDK input closed early")
            view = view[count:]

    async def drain(self):
        if self.pending:
            data = bytes(self.pending)
            self.pending.clear()
            await asyncio.to_thread(self._write_all, self.stream, data)


class _PipeOutput:
    def __init__(self, stream):
        self.stream = stream

    async def readline(self):
        line = await asyncio.to_thread(self.stream.readline, 1024 * 1024 + 1)
        if len(line) > 1024 * 1024:
            raise DshProtocolError("Windows SDK protocol line exceeds budget")
        return line

    async def read(self, size):
        return await asyncio.to_thread(self.stream.read1, size)


class _NativeProcess:
    def __init__(self, stack, process, stdin, stdout):
        self.stack = stack
        self.process = process
        self.stdin = _PipeInput(stdin)
        self.stdout = _PipeOutput(stdout)

    @property
    def returncode(self):
        return self.process.poll()

    async def wait(self):
        return await asyncio.to_thread(self.process.wait, 5)

    def close(self):
        try:
            self.process.close()
        finally:
            self.stack.close()


def _start(installation, executable_path, digest, asar_digest):
    executable = installation.admit(executable_path, digest)
    archive = installation.admit(executable.parent / "resources" / "app.asar", asar_digest)
    if archive.parent != executable.parent / "resources":
        raise ValueError("Windows DeepSeek Harness resources must be in its installation")
    with ExitStack() as stack, ExitStack() as inherited:
        box = stack.enter_context(AppContainer())
        temp = box.profile / "Temp"
        home = box.profile / "LocalState"
        cwd = home / "work"
        cwd.mkdir(parents=True, exist_ok=True)
        temp.mkdir(parents=True, exist_ok=True)
        # Traverse the installation without recursively exposing sibling files.
        box.grant(executable.parent, access="execute")
        box.grant(archive.parent, access="execute")
        box.grant(executable, access="execute")
        box.grant(archive, access="read")
        for name in _SIDE_CARS:
            path = executable.parent / name
            if path.is_file() and path.resolve(strict=True) == path:
                box.grant(path, access="execute")
        unpacked = archive.parent / "app.asar.unpacked"
        if unpacked.is_dir() and unpacked.resolve(strict=True) == unpacked:
            box.grant(unpacked, access="execute", inherit=True)
        for name in _PROFILE_FILES:
            path = home / name
            shutil.copyfile(Path(__file__).with_name(name), path)
        child_stdin, parent_stdin = _pipe_for_child(inherited, stack)
        parent_stdout, child_stdout = _pipe_for_child(stack, inherited, read_buffer=64 * 1024)
        child_stderr = inherited.enter_context(open(os.devnull, "wb"))
        argv = (executable, "--expose-internals", "--preserve-symlinks", "--preserve-symlinks-main",
                "--require", home / _PROFILE_FILES[1], archive.joinpath(*_CLI),
                "--profile", "sdk-minimal", "--patch", home / _PROFILE_FILES[0])
        env = {"ELECTRON_RUN_AS_NODE": "1", "HOME": str(home), "DSH_HOME": str(home),
               "TEMP": str(temp), "TMP": str(temp), "DEEPSEEK_API_KEY": "isolated-model-placeholder",
               "DEEPSEEK_BASE_URL": "https://ffa-model.invalid/anthropic"}
        process = box.start(argv, cwd=cwd, env=env, stdin=child_stdin, stdout=child_stdout, stderr=child_stderr,
                            memory_bytes=1024 ** 3, max_processes=1, lpac=False)
        # Close the parent's copies on the child side so SDK exit is observable.
        inherited.close()
        return _NativeProcess(stack.pop_all(), process, parent_stdin, parent_stdout), cwd


def _pipe_for_child(read_owner, write_owner, *, read_buffer=0):
    read, write = os.pipe()
    return (read_owner.enter_context(os.fdopen(read, "rb", buffering=read_buffer)),
            write_owner.enter_context(os.fdopen(write, "wb", buffering=0)))


class _NativeStdio(DshStdio):
    def __init__(self, process, broker, *, cwd, timeout):
        super().__init__(("windows_appcontainer",), cwd=cwd, env={}, timeout=timeout, reverse=self._relay)
        self._process = process
        self._broker = broker
        self._model_active = False

    async def _exchange(self, method, params, *, notify=None):
        self._model_active = method in {"session/prompt", "session/wait"}
        try:
            return await super()._exchange(method, params, notify=notify)
        finally:
            self._model_active = False

    async def _relay(self, frame):
        if not self._model_active:
            raise DshProtocolError("Model request is outside a Windows SDK turn")
        return await self._broker(frame)

    async def _drain_exit(self):
        self._process.stdin.stream.close()
        await super()._drain_exit()

    async def _terminate(self, process):
        try:
            await asyncio.to_thread(process.close)
        except OSError as error:
            raise ProcessCleanupUnconfirmed("Windows DeepSeek Harness teardown was not confirmed") from error
        self._process = None


class DshWindowsLauncher:
    def __init__(self, executable, digest, asar_digest, *, model_key, rpc_timeout):
        self.executable = Path(executable)
        self.digest = digest
        self.asar_digest = asar_digest
        self.model_key = model_key
        self.rpc_timeout = rpc_timeout
        self.installation = _PinnedInstallation()
        if (not self.executable.is_absolute() or self.executable.name.lower() != "deepseek harness.exe"
                or any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
                       for value in (digest, asar_digest))):
            raise ValueError("Windows DeepSeek Harness requires its pinned executable and package")

    @asynccontextmanager
    async def open(self, scope, *, authorize=None, readiness_timeout=None):
        start = asyncio.create_task(asyncio.to_thread(_start, self.installation, self.executable, self.digest, self.asar_digest))
        cancelled = False
        while not start.done():
            try:
                await asyncio.shield(start)
            except asyncio.CancelledError:
                cancelled = True
        process, cwd = start.result()
        transport = _NativeStdio(process, ModelBroker(self.model_key if readiness_timeout is None else None,
                                                      authorize if not cancelled else None),
                                 cwd=cwd, timeout=self.rpc_timeout if readiness_timeout is None else readiness_timeout)
        try:
            if cancelled:
                raise asyncio.CancelledError
            yield transport, cwd
        finally:
            await transport.close()

    async def prepare(self, budget, *, model):
        async def deny(_):
            return False

        scope = SessionScope("ffa", "system", "runtime", "startup")
        async with self.open(scope, readiness_timeout=budget) as (transport, cwd):
            sessions = DshReadSessions(transport, authorize=deny)
            await sessions.initialize(cwd=str(cwd), model=model)
            await transport.shutdown()
        return True
