"""Instance-local XHS QR authorization. No browser or implicit credential discovery."""
import hashlib
import json
import os
import platform
from pathlib import Path
import tempfile
import time

from .xhs_interaction_evidence import native_id


class Unavailable(Exception):
    """Safe to display. Never put remote strings, URLs or cookies here."""


def save_private(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def identify_application(request):
    """The upstream defaults incorrectly advertise macOS on every host."""
    request.headers["User-Agent"] = f"Fat-Fish-Assistant/1.0 ({platform.system()})"
    for name in tuple(request.headers):
        if name.lower().startswith("sec-ch-ua"):
            del request.headers[name]


def open_client(cookies):
    from xhs_cli.client import XhsClient

    client = XhsClient(cookies, max_retries=1, timeout=15)
    client._http.follow_redirects = False
    client._http.event_hooks["request"].append(identify_application)
    return client


def identity(client):
    from xhs_cli.qr_login import _resolved_user_id

    info = client.get_self_info()
    if info.get("guest") or info.get("basic_info", {}).get("guest"):
        raise Unavailable("小红书会话未登录。")
    return native_id(_resolved_user_id(info))


class Session:
    def __init__(self, root, expected=""):
        self.root = Path(root)
        self.path = self.root / "account.json"
        self.expected = expected or os.getenv("FFA_XHS_BOT_ID", "")

    def read(self):
        if not self.path.exists():
            raise Unavailable("尚未绑定小红书，请使用 /xhs account login。")
        state = json.loads(self.path.read_bytes())
        if self.expected and native_id(state["account"]) != self.expected:
            raise Unavailable("小红书账号与配置不一致，已停止。")
        return state

    def begin(self, *, progress=lambda stage: None):
        from xhs_cli.qr_login import _generate_a1, _generate_webid, _apply_session_cookies
        import qrcode

        with open_client({"a1": _generate_a1(), "webId": _generate_webid()}) as client:
            progress("activate")
            _apply_session_cookies(client, client.login_activate())
            progress("qr")
            qr = client.create_qr_login()
            challenge = dict(cookies=client.cookies, qr_id=qr["qr_id"], code=qr["code"],
                             expires=time.monotonic() + 180)
            return challenge, qrcode.make(qr["url"])

    def poll(self, challenge, expected_digest="", *, progress=lambda stage: None, persist=True):
        from xhs_cli.qr_login import _apply_session_cookies

        if time.monotonic() >= challenge["expires"]:
            raise Unavailable("登录码过期。")
        with open_client(challenge["cookies"]) as client:
            args = challenge["qr_id"], challenge["code"]
            progress("poll")
            result = client.check_qr_status(*args)
            status = result.get("codeStatus")
            if status in (0, 1):
                return False
            if status != 2:
                raise Unavailable("未能确认扫码状态。")
            progress("confirmed")
            confirmed = native_id(result["userId"])
            expected = self.read()["account"] if self.path.exists() else self.expected
            if (expected and confirmed != expected or
                    expected_digest and hashlib.sha256(confirmed.encode()).hexdigest() != expected_digest):
                raise Unavailable("扫码账号不匹配，未保存。")
            progress("complete")
            _apply_session_cookies(client, result)
            try:
                completion = client.complete_qr_login(*args)
            except Exception as exc:
                if getattr(exc, "code", None) != -1:
                    raise
                # Only recheck identity. An ambiguous response must not trigger another login.
                progress("completion_unknown")
            else:
                _apply_session_cookies(client, completion)
            progress("verify")
            if not client.cookies.get("web_session"):
                progress("missing_session")
                raise Unavailable("手机已确认，但未取得登录会话。")
            if identity(client) != confirmed:
                progress("mismatch")
                raise Unavailable("扫码后未通过账号复核，未保存。")
            progress("save")
            state = dict(account=confirmed, cookies=client.cookies)
            if not persist:
                return state
            save_private(self.path, json.dumps(state).encode())
            return True

    def logout(self):
        self.path.unlink(missing_ok=True)
