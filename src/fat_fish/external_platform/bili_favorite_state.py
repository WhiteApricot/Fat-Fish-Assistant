"""Independent platform receipts for membership in the admitted private Bot folder."""

import json
import os
from pathlib import Path
import subprocess

from fat_fish.external_platform.bili_comment_post import CommentIntent
from fat_fish.integrations.bilibili_read import _finish_blocking_read, _run_read_process, resolve, whale_tool_environment


def _membership(cli, profile, bot, folder, bvid, aid):
    bridge = Path(__file__).with_name("bili_favorite_state.mjs")
    result = _run_read_process(["node", str(bridge), str(cli.parent), bot, folder, bvid, aid],
                               cwd=cli.parent, env=whale_tool_environment(profile))
    if result.returncode or not 0 < len(result.stdout) <= 1024:
        raise OSError("Private favorite receipt unavailable")
    proof = json.loads(result.stdout)
    if (not isinstance(proof, dict) or any(proof.get(name) != value for name, value in
            (("bot", bot), ("folder", folder), ("bvid", bvid), ("aid", aid)))
            or type(proof.get("present")) is not bool):
        raise ValueError("Private favorite receipt scope mismatch")
    return proof["present"]


async def read_favorite_state(target, *, aid, folder):
    reference = resolve(target)
    cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
    profile = Path(os.getenv("FFA_BILI_WHALE_PROFILE_DIR") or "")
    bot = os.getenv("FFA_BILI_BOT_UID")
    if (reference is None or reference.kind != "video" or not reference.native_id.startswith("BV")
            or reference.url != target or not all(map(CommentIntent._id, (aid, bot, folder)))
            or not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file()
            or not profile.is_absolute() or os.getenv("FFA_BILI_FAVORITE_FOLDER_ID") != folder):
        return {"status": "unavailable", "reason": "缺少已核验的视频或独立 Bot 私有收藏夹配置"}
    try:
        present = await _finish_blocking_read(_membership, cli, profile, bot, folder, reference.native_id, aid)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {"status": "unavailable", "reason": "无法核验当前私有收藏夹内的远端状态"}
    if os.getenv("FFA_BILI_BOT_UID") != bot or os.getenv("FFA_BILI_FAVORITE_FOLDER_ID") != folder:
        raise PermissionError("Favorite receipt scope changed")
    return {"status": "present" if present else "absent", "target": target, "folder": folder}
