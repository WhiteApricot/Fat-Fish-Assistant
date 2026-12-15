"""Bounded, identity-checked window capture. Pixels only travel over an owned pipe."""
import asyncio
import io
import json
from pathlib import Path, PureWindowsPath
import sys
import tempfile

from . import device, scripts
from .policy import WorkError, share_region


def render(config, target, shared, describe=False):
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
        observation = {}
        if describe:
            if shared:
                raise WorkError("permission_denied")
            spec = config["windows"][target]
            if not device.desktop_ready() or device._window(config, target) != identity:
                raise WorkError("target_changed")
            binding = spec.get("_binding")
            lines = device.visible_editor_text(identity, binding[2] if binding else None)
            if lines:
                observation = {"foreground_title": " ".join(spec["title"].split())[:200], "visible_text": lines}
            else:
                with tempfile.TemporaryDirectory() as temp:
                    observation = device.inspect_frame(frame, spec["title"], temp)
        frame.thumbnail((1440, 900))
        data = io.BytesIO()
        frame.save(data, format="JPEG", quality=74, optimize=True)
        if data.tell() > 1024 * 1024:
            raise WorkError("artifact_too_large")
        if device._window(config, target) != identity or not device.desktop_ready():
            raise WorkError("target_changed")
        return dict(identity=identity, width=frame.width, height=frame.height, **observation), data.getvalue()


async def capture(config, params, artifacts, shared, live, timeout=5, *, request_input=None):
    target = params["target"]
    describe = params.get("describe", False)
    if type(describe) is not bool:
        raise WorkError("invalid_argument")
    spec = config.get("windows", {}).get(target)
    if shared:
        if not isinstance(spec, dict) or spec.get("share_safe") is not True or describe:
            raise WorkError("permission_denied")
        share_region(spec)
    elif spec is None:
        if not live():
            raise WorkError("permission_denied")
        if target == "shared":
            raise WorkError("target_missing")
        query = target.removeprefix("window:").strip()
        aliases = params.get("app_aliases", ())
        choices = await asyncio.to_thread(device.window_candidates, query, aliases)
        if not choices:
            raise WorkError("target_missing")
        index = 0
        app = PureWindowsPath(choices[0]["executable"])
        if len(choices) > 1 or not {query.casefold(), *(a.casefold() for a in aliases)}.intersection({
                app.name.casefold(), app.stem.casefold(), choices[0]["title"].casefold()}):
            if request_input is None or len(choices) > 8:
                raise WorkError("target_ambiguous")
            labels = [f"{i}. {PureWindowsPath(item['executable']).name[:26]} · {' '.join(item['title'].split())[:92]}"
                      for i, item in enumerate(choices, 1)]
            answer = await request_input("waiting_input", {"prompt": "请选择要截图的窗口，回复序号：\n" + "\n".join(labels)})
            if not isinstance(answer, str) or answer.strip() not in {str(i) for i in range(1, len(choices) + 1)}:
                raise WorkError("invalid_argument")
            index = int(answer.strip()) - 1
        spec = choices[index]
        config = {"windows": {target: spec}}
    if not isinstance(spec, dict) or not live():
        raise WorkError("permission_denied")
    request = json.dumps([{"windows": {target: spec}}, target, shared, describe]).encode()
    if describe:
        timeout += 8
    try:
        async with asyncio.timeout(timeout):
            result = await scripts.run_process(
                [sys.executable, "-m", "fat_fish_worker.window_capture"],
                cwd=Path(__file__).resolve().parents[1], process_input=request,
                output_bytes=1024 * 1024 + 32768)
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
    if not live() or not device.desktop_ready():
        raise WorkError("permission_denied")
    if describe:
        meta["window_target"] = True
    return dict(meta, artifact=artifacts.publish_stream(io.BytesIO(data), "screen.jpg", len(data)))


if __name__ == "__main__":
    try:
        metadata, payload = render(*json.load(sys.stdin.buffer))
    except WorkError as exc:
        metadata, payload = {"error": exc.code}, b""
    sys.stdout.buffer.write(json.dumps(metadata).encode() + b"\n" + payload)
