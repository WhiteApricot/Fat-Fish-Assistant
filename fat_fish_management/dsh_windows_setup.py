"""Register the locked official Windows DeepSeek Harness runtime for a local instance."""

import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path
import stat
import sys
from tempfile import NamedTemporaryFile


def _matches_file(path, expected):
    attributes = path.lstat()
    if (not stat.S_ISREG(attributes.st_mode)
            or getattr(attributes, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        return False
    with path.open("rb") as stream:
        value = hashlib.file_digest(stream, "sha256").hexdigest()
    return hmac.compare_digest(value, expected)


def register_windows_runtime(instance, application):
    if sys.platform != "win32":
        raise ValueError("此命令用于 Windows。")
    project = Path(__file__).resolve().parents[1]
    pin = json.loads((project / "manifests/dsh-windows-runtime.json").read_text(encoding="utf-8"))
    home = application.resolve(strict=True)
    launcher = home / "DeepSeek Harness.exe"
    archive = home / "resources" / "app.asar"
    if not (_matches_file(launcher, pin["launcher_sha256"]) and _matches_file(archive, pin["asar_sha256"])):
        raise ValueError(f"已安装的 DeepSeek Harness 与当前支持的版本 {pin['version']} 不匹配。")
    private = instance.resolve(strict=True) / "private"
    if not (private / "instance-identity.json").is_file():
        raise ValueError("找不到肥鱼助手的有效实例目录。")
    profile = private / "ffa-dsh-runtime.json"
    previous = profile.read_bytes() if profile.exists() else None
    preferences = json.loads(previous.decode("utf-8-sig")) if previous else {}
    if not isinstance(preferences, dict):
        raise ValueError("现有任务环境配置无法读取。")
    updated = {
        "version": 1,
        "enabled": preferences.get("enabled", True),
        "runtime": "windows",
        "launcher": str(launcher),
        "sha256": pin["launcher_sha256"],
        "asar_sha256": pin["asar_sha256"],
        "model": preferences.get("model", "deepseek-v4-flash"),
        "slice_seconds": preferences.get("slice_seconds", 40),
        "use_instance_deepseek_key": preferences.get("use_instance_deepseek_key", True),
    }
    if updated == preferences:
        return
    if previous is not None:
        with NamedTemporaryFile(dir=private, prefix="ffa-dsh-runtime.previous-", suffix=".json", delete=False) as backup:
            backup.write(previous)
    with NamedTemporaryFile(dir=private, prefix="ffa-dsh-runtime-", suffix=".tmp", delete=False) as stage:
        pending = Path(stage.name)
        stage.write((json.dumps(updated, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    try:
        os.replace(pending, profile)
    finally:
        pending.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance", type=Path, required=True)
    parser.add_argument("--app-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        register_windows_runtime(args.instance, args.app_dir)
    except (OSError, ValueError) as error:
        parser.exit(1, f"无法登记 DeepSeek Harness。{error}\n")
    print("已登记 Windows 原生 DeepSeek Harness。肥鱼助手下次启动时会检查任务环境。")


if __name__ == "__main__":
    main()
