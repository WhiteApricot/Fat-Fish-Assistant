"""AstrBot requirement planning with a wheel-only pip download destination."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def native_plan(lines):
    # Management-only invocations must not bootstrap AstrBot or access a live DB.
    if "astrbot.core.star.star_manager" not in sys.modules:
        return None
    from astrbot.core.utils.requirements_utils import plan_missing_requirements_install
    with tempfile.TemporaryDirectory() as temp:
        file = Path(temp) / "requirements.txt"
        file.write_text("\n".join(lines) + "\n", encoding="utf8")
        return plan_missing_requirements_install(str(file))


class Downloader:
    """Let pip choose a supported wheel. Never run setup code."""
    def __init__(self, wheelhouse):
        self.directory = wheelhouse
        self.deadline = time.monotonic() + 120
        self.remaining = 64 * 1024 * 1024
        self.count = 0

    def fetch(self, key, requirement, tags):
        from packaging.utils import parse_wheel_filename
        if requirement.url or self.count >= 24 or len(key) > 160 or getattr(sys, "frozen", False):
            raise ValueError("需要手动提供兼容 wheel")
        self.count += 1
        timeout = self.deadline - time.monotonic()
        if timeout <= 0:
            raise ValueError("依赖下载超时")
        self.directory.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.directory) as temp:
            # Only a parsed distribution name and constraints reach pip. Optional
            # extras and transitives are checked against the host separately.
            command = [
                sys.executable, "-I", "-m", "pip", "--isolated", "--disable-pip-version-check",
                "--no-input", "--timeout", "12", "--retries", "1", "download", "--no-deps",
                "--only-binary=:all:", "--platform", "any", "--abi", "none",
                "--index-url", "https://pypi.org/simple", "--dest", temp, key + str(requirement.specifier),
            ]
            try:
                proc = subprocess.run(
                    command, cwd=temp, timeout=min(timeout, 45), stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                    env={**os.environ, "PIP_CONFIG_FILE": os.devnull},
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise ValueError("pip 下载未完成，可预置本机 wheel") from exc
            if proc.returncode:
                if b"No matching distribution" in proc.stderr and b"Retrying" not in proc.stderr:
                    raise ValueError("PyPI 无匹配的纯 Python wheel")
                raise ValueError("pip 下载失败，请检查网络或预置本机 wheel")
            files = list(Path(temp).glob("*.whl"))
            if len(files) != 1 or not files[0].is_file() or files[0].is_symlink():
                raise ValueError("pip 返回文件异常")
            path = files[0]
            package, version, _, compatible = parse_wheel_filename(path.name)
            if package != key or version not in requirement.specifier or not tags.intersection(compatible):
                raise ValueError("pip 返回的 wheel 不符合依赖约束")
            self.remaining -= path.stat().st_size
            if self.remaining < 0:
                raise ValueError("依赖超过缓存大小限制")
            dest = self.directory / path.name
            os.replace(path, dest)
            return version, dest
