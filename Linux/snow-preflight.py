"""Stage the authorized x64 archive without starting the QQ client or runtime."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

DIGEST = "2ed2cbcf826657fcbaf9c58c48718a44bb0e432bac7387e3b53be96803b1f6a3"


def stage(source: Path, target: Path):
    if os.geteuid() == 0 or target.exists() or target.is_symlink():
        raise ValueError("Use a new destination under an unprivileged account")
    os.umask(0o077)
    with source.open("rb") as data, tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        path = Path(tmp) / "runtime"
        path.mkdir()
        with (Path(tmp) / "source.tgz").open("w+b") as local:
            shutil.copyfileobj(data, local)
            local.seek(0)
            if hashlib.file_digest(local, "sha256").hexdigest() != DIGEST:
                raise ValueError("Unexpected archive digest")
            local.seek(0)
            with tarfile.open(fileobj=local) as bundle:
                bundle.extractall(path, filter="data")
        manifest = json.loads((path / "release.json").read_bytes())
        if (manifest["target"], manifest["version"]) != ("linux-x64", "2.4.2"):
            raise ValueError("Unexpected runtime")
        for name in manifest["entries"]:
            if not (path / name).exists():
                raise FileNotFoundError(name)
        for lib in (path / "native").rglob("*"):
            if lib.suffix in (".node", ".so"):
                with lib.open("rb") as stream:
                    header = stream.read(20)
                if header[:6] != b"\x7fELF\x02\x01" or header[18:20] != b"\x3e\x00":
                    raise ValueError("Expected x86-64 Linux ELF")
        subprocess.run(["bash", "-n", "launcher.sh"], cwd=path, check=True)
        subprocess.run(["./node", "check-node-version.cjs"], cwd=path, check=True,
                       env={"PATH": "/usr/bin:/bin"}, timeout=10)
        path.rename(target)
        print("Linux x64 2.4.2 staged. Login and runtime startup deferred.")


if __name__ == "__main__":
    stage(Path(sys.argv[1]), Path(sys.argv[2]))
