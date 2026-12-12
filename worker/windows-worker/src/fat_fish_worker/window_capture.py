"""Bounded registered-window capture. Pixels only travel over an owned pipe."""
import asyncio
import io
import json
from pathlib import Path
import sys

from . import device, scripts
from .policy import WorkError, share_region


def render(config, target, shared):
    if not device.desktop_ready():
        raise WorkError("desktop_locked")
    identity = device._window(config, target)
    with device._capture_window(config, target) as frame:
        if shared:
            spec = config["windows"][target]
            if spec.get("share_safe") is not True:
                raise WorkError("permission_denied")
            x, y, width, height = share_region(spec)
            if x + width > frame.width or y + height > frame.height:
                raise WorkError("target_changed")
            frame = frame.crop((x, y, x + width, y + height))
        frame.thumbnail((1440, 900))
        data = io.BytesIO()
        frame.save(data, format="JPEG", quality=74, optimize=True)
        if data.tell() > 1024 * 1024:
            raise WorkError("artifact_too_large")
        if device._window(config, target) != identity or not device.desktop_ready():
            raise WorkError("target_changed")
        return dict(identity=identity, width=frame.width, height=frame.height), data.getvalue()


async def capture(config, params, artifacts, shared, live, timeout=5):
    target = params["target"]
    spec = config.get("windows", {}).get(target)
    if not isinstance(spec, dict):
        raise WorkError("target_missing")
    if params.get("describe", False) is not False:
        raise WorkError("invalid_argument")
    if shared:
        if spec.get("share_safe") is not True:
            raise WorkError("permission_denied")
        share_region(spec)
    request = json.dumps([{"windows": {target: spec}}, target, shared]).encode()
    try:
        async with asyncio.timeout(timeout):
            result = await scripts.run_process(
                [sys.executable, "-m", "fat_fish_worker.window_capture"],
                cwd=Path(__file__).resolve().parents[1], process_input=request,
                output_bytes=1024 * 1024 + 1024)
    except TimeoutError as exc:
        raise WorkError("capture_timeout") from exc
    header, _, data = result["stdout"].partition(b"\n")
    if result["returncode"] or not header:
        raise WorkError("capture_unavailable")
    meta = json.loads(header)
    if "error" in meta:
        raise WorkError(meta["error"])
    if not live() or config.get("windows", {}).get(target) != json.loads(request)[0]["windows"][target]:
        raise WorkError("permission_denied")
    if not device.desktop_ready():
        raise WorkError("desktop_locked")
    if device._window(config, target) != tuple(meta.pop("identity")):
        raise WorkError("target_changed")
    return dict(meta, artifact=artifacts.publish_stream(io.BytesIO(data), "screen.jpg", len(data)))


if __name__ == "__main__":
    try:
        metadata, payload = render(*json.load(sys.stdin.buffer))
    except WorkError as exc:
        metadata, payload = {"error": exc.code}, b""
    sys.stdout.buffer.write(json.dumps(metadata).encode() + b"\n" + payload)
