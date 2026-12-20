"""Prepare a Linux Core environment, sealed release and verified instance."""

import argparse
from pathlib import Path
import subprocess
import sys

from fat_fish_management.dependencies import (
    PROJECT, build_release, external, install_environment, verify_linux_core_host,
)
from fat_fish_management.instance import verify_release


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("instance", "release", "venv", "cache"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--reuse-release", type=Path)
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--build-only", action="store_true", help="Prepare release and environment without writing instance data")
    args = parser.parse_args()

    verify_linux_core_host()
    instance, release, venv, cache = (external(getattr(args, name)) for name in ("instance", "release", "venv", "cache"))
    paths = (instance, release, venv, cache)
    if any(first.is_relative_to(second) for i, first in enumerate(paths) for j, second in enumerate(paths) if i != j):
        parser.error("Instance, release, venv and cache must be separate paths")
    if instance.exists() and not args.build_only:
        parser.error("Instance destination already exists")

    def progress(stage, name):
        print(f"{stage}: {name}", flush=True)

    reuse = external(args.reuse_release) if args.reuse_release else None
    if not release.exists():
        build_release(release, cache, offline=args.offline, progress=progress, reuse=reuse)
    verify_release(release)
    python = install_environment(sys.executable, venv, cache, profile="linux-core",
                                 offline=args.offline, progress=progress)
    if args.build_only:
        print(f"Verified release prepared: {release}", flush=True)
        return
    subprocess.run([
        python, "-I", "-c",
        "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
        "from fat_fish_management.instance import initialize; initialize(Path(sys.argv[2]), Path(sys.argv[3]))",
        str(PROJECT), str(instance), str(release),
    ], check=True)
    print(f"Verified instance prepared: {instance}", flush=True)


if __name__ == "__main__":
    main()
