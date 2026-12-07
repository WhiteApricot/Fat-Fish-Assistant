"""Explicitly authorized speech transcription from anonymous Bilibili media."""

import asyncio
from dataclasses import asdict
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import wave

from fat_fish.external_platform.bili_media import _pinned_path, extract_audio_pcm, media_tools_configured
from fat_fish.external_platform.tool_scratch import tool_scratch
from fat_fish.integrations.bilibili_read import (
    _finish_blocking_read, _run_read_process, resolve, whale_public_tool_environment,
)
from fat_fish.integrations.deepseek_chatbot import DeepSeekChatBot, DeepSeekError
from fat_fish.memory.experience import sensitive_information


def audio_transcription_configured():
    return (media_tools_configured() and os.getenv("FFA_BILI_ENABLE_EXTERNAL_ASR") == "1"
            and bool(os.getenv("FFA_BILI_ASR_KEY", "").strip()))


def _capture_audio(reference, cid, duration, workspace):
    cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
    if not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file():
        raise ValueError("Fixed BiliWhale tool unavailable")
    launcher, ffmpeg = (_pinned_path(key) for key in ("FFA_BILI_MEDIA_LAUNCHER", "FFA_BILI_MEDIA_FFMPEG"))
    workspace.mkdir(mode=0o700, exist_ok=True)
    if (workspace.is_symlink() or workspace.stat().st_uid != os.geteuid()
            or workspace.stat().st_mode & 0o077
            or workspace.is_relative_to("/tmp") or workspace.is_relative_to("/var/tmp")):
        raise PermissionError("Private media workspace required")
    bridge = Path(__file__).with_name("bili_public_audio.mjs")
    with tool_scratch("ffa-bili-media-", parent=workspace) as scratch:
        env = whale_public_tool_environment(scratch)
        result = _run_read_process(
            ["node", str(bridge), str(cli.parent), reference.native_id, cid, str(duration), scratch],
            cwd=scratch, env=env, timeout=23,
        )
        if result.returncode or not 0 < len(result.stdout) <= 1024:
            raise OSError("Public audio source unavailable")
        proof = json.loads(result.stdout)
        source = Path(scratch) / "public.mp4"
        if (not isinstance(proof, dict) or proof.get("bvid") != reference.native_id or proof.get("cid") != cid
                or type(proof.get("duration")) is not int or proof["duration"] != duration
                or type(proof.get("bytes")) is not int or not 8 <= proof["bytes"] <= 12 * 1024 * 1024
                or source.is_symlink() or source.stat().st_size != proof["bytes"]):
            raise ValueError("Public audio source changed")
        env.update(FFA_BILI_MEDIA_SCRATCH=scratch, FFA_BILI_MEDIA_FFMPEG=str(ffmpeg))
        return extract_audio_pcm(launcher, source, scratch, env)


def _wav(pcm):
    buffer = BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(16_000)
        writer.writeframes(pcm)
    return buffer.getvalue()


async def transcribe_public_video(target, *, cid, duration, workspace, authorize, claim):
    reference = resolve(target)
    if (not audio_transcription_configured() or reference is None or reference.kind != "video"
            or not reference.native_id.startswith("BV") or not isinstance(cid, str)
            or not re.fullmatch(r"[1-9][0-9]{0,23}", cid) or type(duration) is not int or not 1 <= duration <= 90):
        return {"status": "unavailable", "reason": "当前视频、分 P 或外部语音策略不可用"}
    if not await asyncio.to_thread(authorize):
        raise PermissionError("Audio transcription authorization changed")
    try:
        pcm = await _finish_blocking_read(_capture_audio, reference, cid, duration, workspace)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {"status": "unavailable", "reason": "未取得匿名可播放的音频样本"}
    if not await asyncio.to_thread(authorize):
        raise PermissionError("Audio transcription authorization changed")
    key = os.getenv("FFA_BILI_ASR_KEY", "").strip()
    if not key or not await asyncio.to_thread(claim):
        return {"status": "unavailable", "reason": "外部语音提交不可用或已有尝试记录"}

    def allowed():
        return authorize() and os.getenv("FFA_BILI_ASR_KEY", "").strip() == key and audio_transcription_configured()

    try:
        text = await DeepSeekChatBot(key).transcribe_audio(_wav(pcm), allowed=allowed, timeout=12, retry_429=False)
    except DeepSeekError:
        return {"status": "unavailable", "reason": "外部语音转写未返回可用结果"}
    if not await asyncio.to_thread(allowed):
        raise PermissionError("Audio transcription authorization changed")
    if not text or len(text) > 1200 or sensitive_information(text):
        return {"status": "unavailable", "reason": "外部语音转写内容不可用"}
    return {"status": "partial", "source": asdict(reference), "cid": cid,
            "audio": {"status": "transcribed", "begin_seconds": 0, "covered_seconds": len(pcm) / 32_000,
                      "text": text, "engine": "deepseek_asr"},
            "coverage": "匿名可播放视频的开头语音样本。转写未复核，不含画面、逐句时间戳或完整阅读结论。"}
