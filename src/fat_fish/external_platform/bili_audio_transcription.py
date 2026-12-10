"""Explicitly authorized speech transcription from anonymous Bilibili media."""

import asyncio
from dataclasses import asdict
from io import BytesIO
import os
import subprocess
import wave

from fat_fish.external_platform.bili_media import extract_audio_pcm, media_tools_configured
from fat_fish.external_platform.bili_public_media import capture_public_media, public_media_reference
from fat_fish.integrations.bilibili_read import _finish_blocking_read
from fat_fish.integrations.deepseek_chatbot import DeepSeekChatBot, DeepSeekError
from fat_fish.memory.experience import sensitive_information


def audio_transcription_configured():
    return (media_tools_configured() and os.getenv("FFA_BILI_ENABLE_EXTERNAL_ASR") == "1"
            and bool(os.getenv("FFA_BILI_ASR_KEY", "").strip()))


def _capture_audio(reference, cid, duration, workspace):
    return capture_public_media(reference, cid, duration, workspace, extract_audio_pcm)


def _wav(pcm):
    buffer = BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(16_000)
        writer.writeframes(pcm)
    return buffer.getvalue()


async def transcribe_public_video(target, *, cid, duration, workspace, authorize, claim):
    reference = public_media_reference(target, cid, duration)
    if not audio_transcription_configured() or reference is None:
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
