"""Opt-in registration of the isolated SDK for an existing private instance."""
from pathlib import Path
import hashlib
import os
import sys
from fat_fish_management.desktop_platforms import publish_json
from fat_fish_management.lifecycle_lock import exclusive


def register(instance):
    private = instance / "private"
    launcher = Path("/usr/local/libexec/fatfish-dsh/isolated-dsh.py")
    if not launcher.is_file() or not Path("/run/fatfish-dsh.sock").is_socket():
        raise RuntimeError("Install the isolated SDK first")
    with exclusive(instance):
        if any((private / name).exists() for name in ("RUNNING", "DIRTY", "upgrade-journal.json")):
            raise ValueError("Stop the instance cleanly first")
        key = private / "deepseek-key.txt"
        if key.is_symlink() or not key.is_file() or key.stat().st_mode & 0o077:
            raise ValueError("Provide a private DeepSeek credential first")
        dest = private / "ffa-dsh-runtime.json"
        if dest.is_symlink() or dest.exists():
            raise FileExistsError("An SDK profile already exists")
        publish_json(dest, dict(version=1, enabled=True, runtime="linux",
                                launcher=str(launcher), sha256=hashlib.sha256(launcher.read_bytes()).hexdigest(),
                                slice_seconds=40, model="deepseek-flash", scoped_evidence=False,
                                use_instance_deepseek_key=True))


if __name__ == "__main__":
    os.umask(0o077)
    register(Path(sys.argv[1]).resolve(strict=True))
