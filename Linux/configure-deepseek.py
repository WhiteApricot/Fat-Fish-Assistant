"""Configure the managed DeepSeek provider while the Linux instance is stopped."""
import getpass
import json
import os
from pathlib import Path
import secrets
import stat
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fat_fish_management.lifecycle_lock import exclusive
from src.fat_fish.model_config import DEFAULT_CHAT_MODEL


def configure(instance):
    private = instance / "private"
    path = instance / "data/cmd_config.json"
    key = private / "deepseek-key.txt"
    if any(item.resolve() != item for item in (path, private, key, private / "config-history")):
        raise ValueError("实例路径不能包含符号链接。")
    if not (instance / "instance.json").is_file() or private.stat().st_uid != os.getuid():
        raise ValueError("请以实例所属用户运行。")
    with exclusive(instance):
        if any((private / item).exists() for item in ("RUNNING", "DIRTY", "MIGRATED-OUT.json", "upgrade-journal.json")):
            raise ValueError("请先正常停止实例并完成维护。")
        original = path.read_bytes()
        config = json.loads(original)
        source = dict(id="fat-fish-chat_source", provider="deepseek", type="openai_chat_completion",
                      provider_type="chat_completion", key=["$DEEPSEEK_API_KEY"],
                      api_base="https://api.deepseek.com/v1", timeout=120)
        model = dict(id="fat-fish-chat", enable=True, provider_source_id=source["id"],
                     model=DEFAULT_CHAT_MODEL, modalities=[], custom_extra_body={"thinking": {"type": "disabled"}})
        for field, row in (("provider_sources", source), ("provider", model)):
            rows = config.setdefault(field, [])
            matches = [p for p in rows if p["id"] == row["id"]]
            if matches and matches != [row]:
                raise ValueError("同名模型或来源已配置，请在原管理页核对。")
            if not matches:
                if any(p.get("provider_type") == "chat_completion" or p.get("provider_source_id") for p in rows):
                    raise ValueError("已有对话模型，请在原管理页选择默认模型。")
                rows.append(row)
        selected = config.setdefault("agent_runner", {}).setdefault("config", {}).setdefault("model", {})
        if selected.get("provider_id") not in (None, "", model["id"]):
            raise ValueError("已指定其他默认模型。")
        selected["provider_id"] = model["id"]
        if key.exists():
            info = key.stat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                    or info.st_mode & 0o077 or not key.read_text().strip()):
                raise ValueError("请核对私有密钥文件和权限（600）。")
        else:
            if not sys.stdin.isatty():
                raise ValueError("请在交互终端运行，或预置 private/deepseek-key.txt（权限 600）。")
            value = getpass.getpass("DeepSeek API Key（不回显）: ").strip()
            if not value or any(c.isspace() for c in value):
                raise ValueError("密钥格式无效。")
            with key.open("x", encoding="utf8") as stream:
                stream.write(value)
        if json.loads(original) != config:
            backup = private / "config-history" / ("deepseek-" + secrets.token_hex(8))
            backup.mkdir(mode=0o700, parents=True)
            (backup / "cmd_config.json").write_bytes(original)
            pending = path.with_name(".deepseek-" + secrets.token_hex(8))
            try:
                with pending.open("x", encoding="utf8") as stream:
                    json.dump(config, stream, ensure_ascii=False)
                pending.replace(path)
            finally:
                pending.unlink(missing_ok=True)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        configure(Path("/var/lib/fat-fish-assistant/instance"))
    except (ValueError, RuntimeError) as exc:
        raise SystemExit(str(exc))
    print("肥鱼助手的对话模型已配置。密钥保存在实例私有目录，启动后生效。")
