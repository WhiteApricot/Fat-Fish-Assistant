#!/usr/bin/python3 -I
"""Host keeps the API credential. Hand over a bounded number of one-shot model sockets."""
from contextlib import ExitStack
import importlib.util
import json
import os
from pathlib import Path
import selectors
import socket
import sys
import tempfile

BASE = Path(__file__).resolve().parent
ADDRESS = "/run/fatfish-dsh.sock"


def model_bridge():
    spec = importlib.util.spec_from_file_location("model", BASE / "model.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def worker():
    model = model_bridge()
    stream = socket.fromfd(0, socket.AF_UNIX, socket.SOCK_STREAM)
    stream.settimeout(10)
    marker, descriptors, flags, _ = socket.recv_fds(stream, 1, model.MAX_CALLS)
    if marker != b"R" or flags & socket.MSG_CTRUNC or len(descriptors) not in (0, model.MAX_CALLS):
        raise ValueError("Invalid SDK transport")
    stream.settimeout(None)
    with tempfile.TemporaryDirectory() as home:
        os.chdir(home)
        os.environ.clear()
        os.environ.update(HOME=home, DSH_HOME=home, PATH="/usr/bin:/bin", LANG="C.UTF-8")
        return model.sandbox_proxy(descriptors, str(BASE / "readonly.yml"))


def relay(peer):
    with selectors.DefaultSelector() as poll:
        poll.register(0, selectors.EVENT_READ)
        poll.register(peer, selectors.EVENT_READ)
        while True:
            for entry, _ in poll.select():
                if entry.fd == 0:
                    data = os.read(0, 65536)
                    if not data:
                        return
                    peer.sendall(data)
                else:
                    data = peer.recv(65536)
                    if not data:
                        return
                    sys.stdout.buffer.write(data)
                    sys.stdout.buffer.flush()


def client(scratch, patch):
    if not scratch.is_absolute() or scratch.is_symlink() or not scratch.name.startswith("ffa-dsh-"):
        raise ValueError("Expected an isolated SDK workspace")
    if patch.read_bytes() != (BASE / "readonly.yml").read_bytes():
        raise ValueError("Only the installed read-only SDK profile is permitted")
    model = model_bridge()
    key = os.environ.pop("DEEPSEEK_API_KEY", "")
    with ExitStack() as stack:
        peer = stack.enter_context(socket.socket(socket.AF_UNIX))
        peer.connect(ADDRESS)
        descriptors = []
        if key:
            path = scratch / "model.sock"
            broker = model.start_broker(path, key)
            stack.callback(broker.server_close)
            stack.callback(broker.shutdown)
            for _ in range(model.MAX_CALLS):
                conn = stack.enter_context(socket.socket(socket.AF_UNIX))
                conn.connect(str(path))
                descriptors.append(conn.fileno())
        socket.send_fds(peer, [b"R"], descriptors)
        # Do not expose the host workspace to the ephemeral SDK process.
        first = sys.stdin.buffer.raw
        line = bytearray()
        while len(line) < 65536:
            char = first.read(1)
            if not char:
                return
            line.extend(char)
            if char == b"\n":
                break
        frame = json.loads(line)
        if frame.get("method") != "initialize":
            raise ValueError("Expected SDK initialization")
        frame["params"]["cwd"] = "/tmp"
        peer.sendall(json.dumps(frame).encode() + b"\n")
        try:
            relay(peer)
        finally:
            peer.close()


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        raise SystemExit(worker())
    if len(sys.argv) != 4:
        raise SystemExit(2)
    client(Path(sys.argv[1]), Path(sys.argv[2]))
