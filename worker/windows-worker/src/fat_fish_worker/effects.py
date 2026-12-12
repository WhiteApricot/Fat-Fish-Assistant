"""Worker-owned Windows overlay with bounded lifetime and no input focus."""

import asyncio
import ctypes
import json
import os
from pathlib import Path
import re
import unicodedata

from .device import desktop_ready, monitors
from .policy import WorkError
from .scripts import run_process


STYLE = {"font", "size", "color", "border"}
TEXT_BOUNDS = {"popup": (1, 240), "danmaku": (40, 100), "floating": (5, 100)}
FIELDS = {
    "fireworks": set(), "hearts": set(), "popup": {"texts", "title", "buttons", "width", "height", "position"},
    "danmaku": {"texts", "speed"} | STYLE, "floating": {"texts", "position"} | STYLE,
}


def _plain(value, size, *, multiline=False):
    return (isinstance(value, str) and bool(value.strip()) and len(value) <= size
            and not any(unicodedata.category(char) in {"Cc", "Cs", "Cf", "Zl", "Zp"}
                        and not (multiline and char == "\n") for char in value))


def parameters(params):
    effect, target = params.get("effect"), params.get("target", "primary")
    if (not isinstance(effect, str) or effect not in FIELDS
            or not isinstance(target, str) or not re.fullmatch(r"primary|all|display:[1-9][0-9]{0,3}", target)
            or set(params) - ({"effect", "seconds", "target"} | FIELDS[effect])):
        raise WorkError("invalid_argument")
    values = dict(params, target=target)
    if effect in TEXT_BOUNDS:
        texts = params.get("texts")
        count, length = TEXT_BOUNDS[effect]
        if not isinstance(texts, list) or not 1 <= len(texts) <= count:
            raise WorkError("invalid_argument")
        multiline = effect == "floating"
        if multiline:
            texts = [t.replace("\r\n", "\n") if isinstance(t, str) else t for t in texts]
        if not all(_plain(t, length, multiline=multiline) for t in texts):
            raise WorkError("invalid_argument")
        values["texts"] = texts if multiline else [t.strip() for t in texts]
    interactive = effect == "popup" and "buttons" in values
    if interactive and (target == "all" or not isinstance(values["buttons"], list)
                        or not 1 <= len(values["buttons"]) <= 4 or not all(_plain(label, 60) for label in values["buttons"])):
        raise WorkError("invalid_argument")
    values.setdefault("seconds", 45 if interactive else 8 if effect == "popup" or len(values.get("texts", [])) > 1 else
                      6 if effect in {"fireworks", "danmaku"} else 3)
    longest = 60 if effect == "danmaku" else 8
    duration = (5, 120) if interactive else (1, longest)
    for key, low, high in (("seconds", *duration), ("speed", 60, 720), ("size", 16, 96),
                           ("width", 220, 960), ("height", 140, 720)):
        if key in values and (type(values[key]) is not int or not low <= values[key] <= high):
            raise WorkError("invalid_argument")
    for key, length in (("title", 80), ("font", 64)):
        if key in values and not _plain(values[key], length):
            raise WorkError("invalid_argument")
    for key in ("color", "border"):
        if key in values and (not isinstance(values[key], str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", values[key])):
            raise WorkError("invalid_argument")
    if "position" in values and (not isinstance(values["position"], str) or not re.fullmatch(
            r"center|(?:top|middle|bottom)-(?:left|center|right)", values["position"])):
        raise WorkError("invalid_argument")
    if effect == "popup":
        values.setdefault("title", "收到一条消息")
    return values


def notification_block():
    query = ctypes.WinDLL("shell32").SHQueryUserNotificationState
    query.argtypes = (ctypes.POINTER(ctypes.c_int),)
    query.restype = ctypes.c_long
    state = ctypes.c_int()
    if query(ctypes.byref(state)) != 0:
        return None
    return {1: "desktop_unavailable", 2: "fullscreen", 3: "fullscreen",
            4: "presentation", 6: "quiet_time"}.get(state.value)


class Overlay:
    def __init__(self, desktop):
        self.desktop = desktop
        self.job = None

    async def close(self):
        if self.job is not None and not self.job.done():
            self.job.cancel()
            await asyncio.gather(self.job, return_exceptions=True)

    async def play(self, config, params, *, started=None):
        values = parameters(params)
        effect, target = values["effect"], values["target"]
        settings = config.get("effects", {})
        if settings.get("enabled") is not True or settings.get("quiet") is True:
            return {"disposition": "suppressed", "reason": "local_preference"}
        if not desktop_ready():
            return {"disposition": "suppressed", "reason": "desktop_unavailable"}
        if reason := notification_block():
            return {"disposition": "suppressed", "reason": reason}
        if self.desktop.locked() or self.job is not None and not self.job.done():
            return {"disposition": "suppressed", "reason": "desktop_busy"}
        if target.startswith("display:") and target not in monitors():
            raise WorkError("target_missing")
        windir = Path(os.environ["SystemRoot"])
        powershell = windir / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        script = Path(__file__).with_name("native_popup.ps1" if effect == "popup" else "overlay.ps1")
        targets = [dict(values, target=screen) for screen in monitors()] if effect == "popup" and target == "all" else [values]
        if not targets:
            raise WorkError("target_missing")
        painted = asyncio.get_running_loop().create_future()
        frames = 0

        def saw_frame(line):
            nonlocal frames
            if line.strip() == b"FFA_EFFECT_READY" and not painted.done():
                frames += 1
                if frames == len(targets):
                    painted.set_result(None)

        async def render_one(request):
            return await run_process([str(powershell), "-NoProfile", "-NonInteractive", "-STA", "-File", str(script)],
                                     cwd=script.parent, output_bytes=4096, process_input=json.dumps(request).encode(),
                                     on_stdout=saw_frame)

        async def render():
            async with self.desktop:
                async with asyncio.timeout((60 if effect == "danmaku" else values["seconds"]) + 9):
                    if len(targets) == 1:
                        return await render_one(targets[0])
                    async with asyncio.TaskGroup() as group:
                        windows = [group.create_task(render_one(request)) for request in targets]
                    return next((task.result() for task in windows if task.result()["returncode"]), windows[0].result())

        self.job = asyncio.create_task(render())
        job = self.job
        job.add_done_callback(lambda task: task.exception() if not task.cancelled() else None)
        try:
            await asyncio.wait((painted, job), return_when=asyncio.FIRST_COMPLETED)
            if painted.done():
                receipt = {"disposition": "started", "effect": effect, "target": target}
                if not values.get("buttons"):
                    return receipt
                if started is not None:
                    await started(receipt)
                result = await job
                if result["returncode"] == 0:
                    for line in result["stdout"].splitlines():
                        if line in (b"FFA_POPUP_RESULT dismissed", b"FFA_POPUP_RESULT timed_out"):
                            return {**receipt, "disposition": line.split()[-1].decode("ascii")}
                        match = re.fullmatch(rb"FFA_POPUP_RESULT selected:([1-4])", line)
                        if match and (index := int(match[1])) <= len(values["buttons"]):
                            return {**receipt, "disposition": "selected", "button_index": index}
                raise WorkError("render_failed")
            result = job.result()
        except asyncio.CancelledError:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
            raise
        except (OSError, TimeoutError, ExceptionGroup) as error:
            raise WorkError("render_failed") from error
        finally:
            if not painted.done():
                painted.cancel()
        if result["returncode"] == 3:
            return {"disposition": "suppressed", "reason": "reduced_motion"}
        if result["returncode"] == 5:
            raise WorkError("target_missing")
        raise WorkError("render_failed")
