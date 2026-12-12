"""Stage optional upstream Windows release archives and PyPI wheel offline."""

from hashlib import sha256
from pathlib import Path
import sys
from zipfile import ZipFile

PINS = {
    "fd-v10.2.0-x86_64-pc-windows-msvc.zip": "92ac9e6b0a0c6ecdab638ffe210dc786403fff4c66373604cf70df27be45e4fe",
    "ripgrep-14.1.1-x86_64-pc-windows-msvc.zip": "d0f534024c42afd6cb4d38907c25cd2b249b79bbe6cc1dbee8e3e37c2b6e25a1",
    "pypdf-6.4.2-py3-none-any.whl": "014dcff867fd99fc0b6fc90ed1f7e1347ef2317ae038a489c2caa64106d268f4",
}


def stage(wheels, source, target):
    dest = source / "src/fat_fish_worker/search_bin"
    dest.mkdir()
    for name, digest in PINS.items():
        path = wheels / name
        if not path.exists():
            print(f"Optional search dependency absent: {name}")
            continue
        data = path.read_bytes()
        if sha256(data).hexdigest() != digest:
            raise ValueError(f"Invalid SHA256: {name}")
        if path.suffix == ".whl":
            (target / name).write_bytes(data)
            continue
        tool = "fd" if name.startswith("fd-") else "rg"
        with ZipFile(path) as archive:
            for member in archive.namelist():
                base = Path(member).name
                if base == tool + ".exe":
                    (dest / base).write_bytes(archive.read(member))
                elif base.startswith(("LICENSE", "COPYING", "UNLICENSE")):
                    (dest / (tool + "-" + base)).write_bytes(archive.read(member))
        if not (dest / (tool + ".exe")).is_file():
            raise ValueError(f"Missing executable: {name}")


if __name__ == "__main__":
    stage(*map(Path, sys.argv[1:]))
