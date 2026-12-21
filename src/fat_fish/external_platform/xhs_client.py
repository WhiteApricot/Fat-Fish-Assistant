"""Optional XHS client: SDK and its caches live outside the Chat Core process."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import time

from .xhs_auth import Session, Unavailable, save_private
from .xhs_interaction_evidence import native_id
from .xhs_interaction_transport import InteractionTransport
from .xhs_notes import Target, candidates, public_match, verified_card
from .xhs_publication_transport import PublicationTransport


def interpreter(root):
    folder = Path(os.environ.get("FFA_XHS_VENV") or Path(root) / "venv")
    return (folder / ("Scripts/python.exe" if os.name == "nt" else "bin/python")).absolute()


def pause_reason(root):
    try:
        code = (root / "verification-required").read_bytes()
    except FileNotFoundError:
        return ""
    return {
        b"activation": "平台在生成二维码前要求验证，未创建登录码。请先在官方端处理，勿重复扫码。",
        b"expired": "小红书会话已失效，请由主人重新登录。",
        b"restricted": "当前网络访问受限，后台已暂停。请先核实平台状态。",
    }.get(code, "平台要求核验，已暂停后台动作。")


async def run_request(root, payload):
    # Cancellation of to_thread does not stop the worker. Drain before unlocking.
    task = asyncio.create_task(asyncio.to_thread(_request, root, payload))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


def _request(root, payload):
    pause = root / "verification-required"
    if pause.exists() and payload["command"] not in ("begin", "poll", "verify"):
        raise Unavailable("平台要求核验，已暂停。请使用 /xhs account verify。")
    exe = interpreter(root)
    if not exe.is_file():
        raise Unavailable("小红书组件尚未安装，请检查 /xhs runtime status。")
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG", "SSL_CERT_FILE", "PATH",
    }}
    try:
        run = subprocess.run(
            [str(exe), "-I", "-B", str(Path(__file__).with_name("xhs_worker.py").resolve())],
            input=json.dumps(payload).encode(), cwd=root, env=env, timeout=65,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True,
        )
        result = json.loads(run.stdout)
    except (ValueError, OSError, subprocess.SubprocessError):
        raise Unavailable("小红书请求未确认。写操作请先对账。") from None
    if "result" not in result:
        error = result.get("error")
        if error in ("NeedVerifyError", "IpBlockedError", "SessionExpiredError"):
            code = {"IpBlockedError": b"restricted", "SessionExpiredError": b"expired"}.get(error)
            save_private(pause, code or (b"activation" if result.get("stage") == "activate" else b"1"))
            raise Unavailable(pause_reason(root) or "小红书需要核验。")
        if error in ("ModuleNotFoundError", "ImportError"):
            raise Unavailable("小红书依赖不完整。")
        if payload["command"] in ("begin", "poll"):
            stage = result.get("stage")
            if stage == "verify" and result.get("completion_unknown"):
                raise Unavailable("手机已确认，但建立会话返回 -1，账号复核未通过。未保存新登录态，请勿反复扫码。")
            reason = {
                "activate": "初始化登录失败", "qr": "二维码生成失败", "poll": "无法核实扫码状态",
                "confirmed": "扫码账号与预期不符或身份不完整", "complete": "手机确认后未能建立会话",
                "missing_session": "手机已确认，但未取得会话", "verify": "手机确认后账号复核未通过",
                "mismatch": "复核账号与扫码账号不一致",
            }.get(stage, "登录请求未完成或已过期")
            raise Unavailable(reason + "，未保存新登录态。")
        raise Unavailable("小红书接口未返回可核验结果，写操作请先对账。")
    if payload["command"] == "verify" and result["result"] is True:
        pause.unlink(missing_ok=True)
    return result["result"]


class XhsClient(InteractionTransport, PublicationTransport):
    def __init__(self, base, authorize, lock=None):
        self.base = Path(base).absolute()
        self.authorize = authorize
        self.lock = lock or asyncio.Lock()
        self.account = native_id(Session(base).read()["account"])
        self.root = self.base / self.account
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)

    async def request(self, command, **data):
        async with self.lock:
            if (self.base / "disabled").exists() or not await self.authorize():
                raise PermissionError("XHS disabled or permission revoked")
            result = await run_request(self.base, dict(command=command, account=self.account, **data))
            if not await self.authorize() or Session(self.base).read()["account"] != self.account:
                raise PermissionError("Account changed")
            return result

    async def call(self, method, *args, **kwargs):
        return await self.request(method, args=args, kwargs=kwargs)

    def remember(self, target):
        if target.token:
            path = self.root / "links" / native_id(target.note)
            save_private(path, json.dumps(vars(target)).encode())

    async def target(self, text):
        if len(text) == 24 and text.isalnum():
            path = self.root / "links" / native_id(text)
            if path.is_file() and time.time() - path.stat().st_mtime > 86400:
                path.unlink(missing_ok=True)
            target = Target(**json.loads(path.read_bytes())) if path.is_file() else Target(text)
            if target.note != text:
                raise ValueError("Mismatched cached target")
        else:
            target = Target(**await self.request("resolve", text=text))
            self.remember(target)
        return target

    async def listing(self, method, *args):
        response = await self.call(method, *args)
        rows = candidates(response)
        for target, _ in rows:
            self.remember(target)
        return rows

    async def search(self, keyword, page=1):
        if not keyword.strip() or len(keyword) > 100 or not 1 <= page <= 100:
            raise ValueError("Invalid query")
        return await self.listing("search_notes", keyword, page)

    async def feed(self):
        return await self.listing("get_home_feed")

    async def read(self, text):
        target = await self.target(text)
        card = verified_card(await self.call("get_note_by_id", target.note, target.token, target.source), target)
        card["xsec_token"] = target.token
        try:
            snapshot = await self.request("anonymous", note=target.note)
            card["public_verified"] = public_match(card, snapshot)
            if card["public_verified"]:
                images = snapshot.get("imageList", snapshot.get("image_list"))
                if isinstance(images, list) and len(images) == len(card.get("image_list", [])):
                    card["public_images"] = images
        except Unavailable:
            pass
        return card
