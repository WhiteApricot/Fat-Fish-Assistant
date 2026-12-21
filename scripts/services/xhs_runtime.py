"""Install and maintain the optional, account-independent XHS runtime."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
from tempfile import TemporaryDirectory
import urllib.request
import venv

PROJECT = Path(__file__).resolve().parents[2]
LOCK = json.loads((PROJECT / "manifests/xhs-runtime.json").read_bytes())
MARKER = ".ffa-xhs-runtime"
WORKER = PROJECT / "src/fat_fish/external_platform/xhs_worker.py"


def interpreter(folder):
    return folder / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def packages(folder):
    return folder / ("Lib/site-packages" if os.name == "nt" else "lib/python3.12/site-packages")


def selected_wheels():
    for name, digest in LOCK["wheels"].items():
        if name.endswith("-any.whl") or (os.name == "nt") == name.endswith("-win_amd64.whl"):
            yield name, digest


def verify(data, digest, name):
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"Digest mismatch: {name}")
    return data


def sdk_files(target, source):
    base = LOCK["repository"].replace("github.com", "raw.githubusercontent.com") + "/" + LOCK["commit"]
    for name, digest in LOCK["files"].items():
        if source is None:
            with urllib.request.urlopen(f"{base}/{name}", timeout=30) as response:
                data = response.read(2**20)
        else:
            data = (source / name).read_bytes()
        output = target / name if name.startswith("xhs_cli/") else target / "xhs_cli" / name
        output.parent.mkdir(exist_ok=True)
        output.write_bytes(verify(data.replace(b"\r\n", b"\n"), digest, name))


def install_wheels(folder, cache, scratch):
    requirements = scratch / "requirements.txt"
    requirements.write_text("".join(f"{name.split('-')[0]}=={name.split('-')[1]} --hash=sha256:{digest}\n"
                                    for name, digest in selected_wheels()), encoding="ascii")
    options = ["--no-index", "--find-links", str(cache)] if cache else []
    subprocess.run([str(interpreter(folder)), "-I", "-B", "-m", "pip", "--isolated",
                    "--disable-pip-version-check", "install",
                    "--no-compile", "--no-deps", "--only-binary=:all:", "--require-hashes", *options,
                    "-r", str(requirements)], check=True)


def managed(folder):
    if folder.is_symlink() or getattr(folder, "is_junction", lambda: False)():
        raise ValueError("Refusing redirected environment")
    stamp = folder / MARKER
    if not stamp.is_file() or stamp.is_symlink() or not (folder / "pyvenv.cfg").is_file():
        raise ValueError("Environment is absent or not owned by this installer")
    manifest = json.loads(stamp.read_bytes())
    if manifest.get("repository") != LOCK["repository"]:
        raise ValueError("Unexpected runtime owner")
    return manifest


def probe(folder):
    manifest = managed(folder)
    if manifest["commit"] == LOCK["commit"] and manifest["files"] != LOCK["files"]:
        raise ValueError("Unexpected SDK manifest")
    for name, digest in manifest["files"].items():
        filename = packages(folder) / "xhs_cli" / Path(name).name
        verify(filename.read_bytes(), digest, name)
    python = str(interpreter(folder.absolute()))
    subprocess.run([python, "-I", "-B", "-c",
                    "import httpx, qrcode, xhshow, Crypto, PIL.Image; "
                    "from xhs_cli import client, qr_login, html_parser, creator_signing"],
                   check=True, timeout=30)
    # Parsing an ID uses no account state or network.
    note = "a" * 24
    request = json.dumps(dict(command="resolve", text=note, account="")).encode()
    result = subprocess.run([python, "-I", "-B", str(WORKER)], input=request, cwd=folder,
                            stdout=subprocess.PIPE, timeout=30, check=True)
    if json.loads(result.stdout).get("result", {}).get("note") != note:
        raise ValueError("Worker probe failed")
    return manifest["commit"]


def switch(current, previous, incoming, scratch):
    for path in (current, previous):
        if os.path.lexists(path):
            managed(path)
    retired = scratch / "retired"
    old = scratch / "old"
    if previous.exists() and previous != incoming:
        previous.rename(retired)
    try:
        if current.exists():
            current.rename(old)
        try:
            if incoming:
                incoming.rename(current)
                probe(current)
                if old.exists():
                    old.rename(previous)
        except BaseException:
            if current.exists():
                current.rename(incoming)
            if old.exists():
                old.rename(current)
            raise
    except BaseException:
        if retired.exists():
            retired.rename(previous)
        raise


def run(action, root, source=None, wheels=None):
    if sys.version_info[:2] != (3, 12) or platform.machine().lower() not in ("amd64", "x86_64"):
        raise ValueError("Use CPython 3.12 x64")
    root = root.absolute()
    current, previous = root / "venv", root / "venv.previous"
    if action == "status":
        return probe(current)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    mutex = root / ".runtime-installing"
    mutex.mkdir()
    try:
        with TemporaryDirectory(dir=root, prefix=".xhs-stage-") as temp:
            scratch = Path(temp)
            if action == "remove":
                switch(current, previous, None, scratch)
                return "removed"
            if action == "rollback":
                probe(previous)
                switch(current, previous, previous, scratch)
                return "rolled back"
            if os.path.lexists(current):
                managed(current)
                if action == "install":
                    return probe(current)
            staged = scratch / "runtime"
            venv.EnvBuilder(with_pip=True).create(staged)
            install_wheels(staged, wheels, scratch)
            sdk_files(packages(staged), source)
            (staged / MARKER).write_text(json.dumps(LOCK), encoding="ascii")
            probe(staged)
            switch(current, previous, staged, scratch)
            return LOCK["commit"]
    finally:
        mutex.rmdir()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["install", "repair", "upgrade", "status", "rollback", "remove"])
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--wheels", type=Path)
    options = parser.parse_args()
    print(run(options.action, options.root.absolute(), options.source, options.wheels))
