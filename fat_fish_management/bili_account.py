"""Owner-only, manually triggered Bilibili checks and bound-account QR renewal.

Invoked through desktop_controls. State between QR requests lives in the
authenticated management process, never the browser or an on-disk mailbox.
"""
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request

from fat_fish_management.desktop_platforms import runtime_environment
from fat_fish_management.lifecycle_lock import exclusive

API = "https://api.bilibili.com"
PASSPORT = "https://passport.bilibili.com"
AUTH = PASSPORT + "/x/passport-login/web/qrcode/"
RISK = {-412, -352, -799, -509, -10403, -105, 12015}


class CheckFailed(Exception):
    def __init__(self, kind="error", label=""):
        self.kind = kind
        self.label = label


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _credentials(record):
    if not isinstance(record, dict):
        raise CheckFailed()
    secrets = {k: record.get(k, "") for k in ("sessdata", "bili_jct", "buvid3")}
    if (not all(isinstance(v, str) and len(v) <= 8192 and v.isascii() and v.isprintable()
                and ";" not in v and " " not in v
                for v in secrets.values()) or len(secrets["sessdata"]) < 20
            or not re.fullmatch(r"[a-fA-F0-9]{32}", secrets["bili_jct"])):
        raise CheckFailed()
    return secrets


def _request(url, credentials=None, device=""):
    headers = {"User-Agent": "Mozilla/5.0", "Referer": PASSPORT + "/login" if device else "https://www.bilibili.com/"}
    if url.startswith(API + "/x/web-interface/wbi/search/"):
        headers["Referer"] = "https://search.bilibili.com/"
    elif url.startswith((API + "/x/space/", API + "/x/polymer/")):
        headers["Referer"] = "https://space.bilibili.com/"
    if credentials:
        c = _credentials(credentials)
        headers["Cookie"] = f"SESSDATA={c['sessdata']}; bili_jct={c['bili_jct']}"
        device = c["buvid3"]
    if device:
        headers["Cookie"] = (headers.get("Cookie", "") + "; buvid3=" + device).lstrip("; ")
    cookies = {}
    try:
        with build_opener(NoRedirect()).open(Request(url, headers=headers), timeout=6) as res:
            raw = res.read(512001)
            if len(raw) > 512000:
                raise CheckFailed()
            obj = json.loads(raw)
            for item in res.headers.get_all("Set-Cookie", []):
                name, _, value = item.partition(";")[0].partition("=")
                if name in {"SESSDATA", "bili_jct", "buvid3"}:
                    cookies[name] = value
    except HTTPError as err:
        raise CheckFailed("limited" if err.code in (412, 429) else "error", f"HTTP {err.code}") from None
    except (OSError, ValueError):
        raise CheckFailed() from None
    if not isinstance(obj, dict):
        raise CheckFailed()
    code = obj.get("code")
    if code in RISK:
        raise CheckFailed("limited", f"平台返回 {code}")
    if code == -101 and credentials is None and url == API + "/x/web-interface/nav":
        code = 0
    if code == -101:
        raise CheckFailed("expired")
    expected = list if url.startswith(API + "/x/web-interface/archive/related?") else dict
    if code != 0 or not isinstance(obj.get("data"), expected):
        raise CheckFailed()
    return obj["data"], cookies


def _nav(credentials, uid):
    data, _ = _request(API + "/x/web-interface/nav", credentials)
    if data.get("isLogin") is not True:
        raise CheckFailed("expired")
    if str(data.get("mid")) != uid:
        raise CheckFailed("mismatch")
    return data


def _file_identity(file, limit=65536):
    try:
        st = file.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > limit:
        raise CheckFailed()
    return st.st_ino, st.st_mtime_ns, st.st_size


def _binding(instance):
    env = {}
    runtime_environment(instance, env)
    uid = env.get("FFA_BILI_BOT_UID", "")
    home = Path(env.get("FFA_BILI_WHALE_PROFILE_DIR", ""))
    cli = Path(env.get("FFA_BILI_WHALE_CLI", ""))
    if env.get("FFA_BILI_WHALE_PROFILE_DIR") and not home.is_absolute():
        raise CheckFailed()
    if not home.is_absolute() or not re.fullmatch("[1-9][0-9]{0,23}", uid):
        if home.is_absolute() and (home / ".bili-ai" / "credentials.json").exists():
            raise CheckFailed()
        return env, None, None
    file = home / ".bili-ai" / "credentials.json"
    if (not home.is_dir() or file.resolve() != file or not cli.is_absolute()
            or cli.name != "bili.mjs" or not cli.is_file()):
        raise CheckFailed()
    generation = [uid, str(file), _file_identity(file)]
    tag = hashlib.sha256(json.dumps(generation).encode()).hexdigest()
    return env, file, tag


def _write_credentials(file, credentials):
    file.parent.mkdir(exist_ok=True, mode=0o700)
    handle = tempfile.NamedTemporaryFile(mode="w", encoding="utf8", dir=file.parent, delete=False)
    tmp = Path(handle.name)
    try:
        with handle:
            if os.name == "nt":
                system = Path(os.environ["SystemRoot"]) / "System32"
                options = dict(check=True, timeout=5, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
                who = subprocess.run([str(system / "whoami.exe"), "/user", "/fo", "csv", "/nh"], **options)
                sid = re.search(rb"S-1-\d+(?:-\d+)+", who.stdout).group().decode("ascii")
                subprocess.run([str(system / "icacls.exe"), str(tmp), "/inheritance:r",
                                "/grant:r", f"*{sid}:(F)"], **options)
            json.dump(_credentials(credentials), handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, file)
    finally:
        tmp.unlink(missing_ok=True)


def _start(tag):
    import qrcode

    device = _request(API + "/x/frontend/finger/spi")[0]["b_3"]
    if not isinstance(device, str) or not re.fullmatch(r"[\w-]{10,120}", device, re.ASCII):
        raise CheckFailed()
    data, _ = _request(AUTH + "generate", device=device)
    target = urlsplit(data["url"])
    key = data["qrcode_key"]
    if (target.scheme != "https" or target.netloc not in ("passport.bilibili.com", "account.bilibili.com")
            or len(data["url"]) > 1200 or not re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", key)):
        raise CheckFailed()
    png = io.BytesIO()
    qrcode.make(data["url"]).save(png, format="PNG")
    end = int(time.time() * 1000) + 180000
    return {"qr": {"state": "waiting", "note": "请使用绑定的机器人账号扫码。", "expiresAt": end,
                   "image": "data:image/png;base64," + base64.b64encode(png.getvalue()).decode()},
            "_challenge": {"key": key, "device": device, "tag": tag, "expiresAt": end}}


def _poll(instance, file, uid, tag, pending):
    if pending["expiresAt"] <= time.time() * 1000 or pending["tag"] != tag:
        raise CheckFailed("expired")
    data, cookies = _request(AUTH + "poll?" + urlencode({"qrcode_key": pending["key"]}), device=pending["device"])
    code = data["code"]
    if code == 86101:
        return {"state": "waiting", "note": "等待扫码。"}
    if code == 86090:
        return {"state": "scanned", "note": "已扫码，请在手机上确认。"}
    if code != 0:
        raise CheckFailed("expired" if code == 86038 else "error")
    fresh = _credentials({"sessdata": cookies.get("SESSDATA"), "bili_jct": cookies.get("bili_jct"),
                          "buvid3": cookies.get("buvid3", pending["device"])})
    _nav(fresh, uid)
    # A pending draft from another or unverified account must never be transferred.
    drafts = file.with_name("pending-replies.json")
    stamp = _file_identity(drafts, 8 * 1024 * 1024)
    if stamp:
        try:
            items = json.loads(drafts.read_bytes())["items"]
            if not isinstance(items, list):
                raise ValueError()
            if items:
                _nav(_credentials(json.loads(file.read_bytes())), uid)
        except (ValueError, KeyError, TypeError, OSError, CheckFailed):
            raise CheckFailed("pending") from None
    with exclusive(instance, ".bili-renew-lock"):
        if (_binding(instance)[2] != tag or pending["expiresAt"] <= time.time() * 1000
                or stamp != _file_identity(drafts, 8 * 1024 * 1024)
                or (instance / "private/MIGRATED-OUT.json").exists()):
            raise CheckFailed("expired")
        _write_credentials(file, fresh)
    return {"state": "verified", "note": "已核对绑定账号并保存登录信息。"}


PROBES = {
    "read": "热门视频", "video": "视频详情", "pages": "分 P 目录", "comments": "视频评论区",
    "related": "相关推荐", "subtitles": "字幕目录", "feed": "机器人公开动态",
    "unread": "私信未读计数", "search": "视频搜索", "uploads": "机器人投稿列表",
}


def _query(cli, keys, params):
    """Use the same configured BiliWhale query builder as video discovery."""
    helper = Path(cli).parent / "lib/bili-api.mjs"
    if not keys or not helper.is_absolute() or not helper.is_file():
        return None
    script = """
        import fs from 'node:fs';
        const {helper, keys, params} = JSON.parse(fs.readFileSync(0,'utf8'));
        const {signWbi} = await import(helper);
        process.stdout.write(signWbi(params, keys));
    """
    try:
        child = subprocess.run(["node", "--input-type=module", "-e", script], timeout=3, check=True,
                               input=json.dumps({"helper": helper.as_uri(), "keys": keys, "params": params}),
                               text=True, capture_output=True,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if re.fullmatch(r"[a-zA-Z0-9%_&=.+~-]{1,1024}", child.stdout):
            return child.stdout
    except (OSError, subprocess.SubprocessError, UnicodeError):
        pass
    return None


def _check(file, uid, cli):
    credentials = None
    probes = {}
    result = {"checkedAt": int(time.time() * 1000), "login": "signed_out", "probes": probes}
    deadline = time.monotonic() + 40
    try:
        if file and _file_identity(file):
            credentials = _credentials(json.loads(file.read_bytes()))
            nav = _nav(credentials, uid)
            result["login"] = "verified"
        else:
            nav, _ = _request(API + "/x/web-interface/nav", None)
            if nav.get("isLogin") is not False:
                raise CheckFailed()
    except (CheckFailed, OSError, ValueError) as exc:
        result["login"] = getattr(exc, "kind", "error")
        result["blocked"] = getattr(exc, "label", "") or "账号核验未通过"
        return result

    how = "实名" if credentials else "匿名"
    keys = nav.get("wbi_img")
    aid = bvid = cid = None
    pages = None
    stopped = ""

    def record(state, detail):
        probes[key] = {"status": state, "detail": detail}

    def success(detail):
        record("available", f"{how}检查通过。{detail}")

    def require(valid):
        if not valid:
            raise CheckFailed()

    def get(route, params=None):
        if params:
            query = _query(cli, keys, params)
            if not query:
                raise CheckFailed("missing")
            route += "?" + query
        time.sleep(0.7)
        url = API + route if route.startswith("/") else route
        return _request(url, credentials)[0]

    for key in PROBES:
        if stopped or time.monotonic() >= deadline:
            record("unknown", stopped or "本轮检查时间已用完，未继续请求。")
            continue
        if key in ("feed", "uploads") and not uid:
            record("unknown", "未配置机器人账号，无法指定空间。")
            continue
        if key == "unread" and not credentials:
            record("unknown", "仅登录后可检查未读计数。")
            continue
        if key in ("video", "comments") and not aid or key in ("related", "subtitles") and not bvid:
            record("unknown", "上一步未取得可用的样本视频。")
            continue
        try:
            if key == "read":
                rows = get("/x/web-interface/popular?pn=1&ps=1").get("list")
                require(isinstance(rows, list))
                success("已读取热门列表。" if rows else "当前列表为空。")
                sample = str(rows[0].get("aid")) if rows and isinstance(rows[0], dict) else ""
                if re.fullmatch(r"[1-9][0-9]{0,19}", sample):
                    aid = sample
            elif key == "video":
                data = get("/x/web-interface/view?aid=" + aid)
                require(str(data.get("aid")) == aid and data.get("title"))
                pages = data.get("pages")
                success("可读取样本视频的标题和基本信息。")
                if re.fullmatch(r"BV[0-9A-Za-z]{10}", str(data.get("bvid"))):
                    bvid = data["bvid"]
            elif key == "pages":
                if probes["video"]["status"] != "available":
                    record("unknown", "视频详情未通过，无法核对分 P。")
                    continue
                require(isinstance(pages, list) and pages and isinstance(pages[0], dict))
                require(re.fullmatch(r"[1-9][0-9]{0,19}", str(pages[0].get("cid"))))
                cid = str(pages[0]["cid"])
                success(f"视频详情包含 {len(pages)} 个分 P，已核对首个分 P 的编号。")
            elif key == "comments":
                data = get(f"/x/v2/reply?type=1&oid={aid}&pn=1&ps=1")
                require("replies" in data and (data["replies"] is None or isinstance(data["replies"], list)))
                success("已读取样本视频的评论列表。" if data["replies"] else "样本视频暂无可见评论。")
            elif key == "related":
                rows = get("/x/web-interface/archive/related?bvid=" + bvid)
                require(isinstance(rows, list))
                success("可获取相关视频候选，不触发推送。" if rows else "样本视频暂无相关视频。")
            elif key == "subtitles":
                if not cid:
                    record("unknown", "未取得分 P 编号，无法查询字幕。")
                    continue
                info = get("/x/player/wbi/v2", {"bvid": bvid, "cid": cid}).get("subtitle")
                require(isinstance(info, dict) and isinstance(info.get("subtitles"), list))
                success("已找到字幕轨道，未下载正文。" if info["subtitles"] else "样本暂无字幕，未验证正文读取。")
            elif key == "feed":
                items = get("/x/polymer/web-dynamic/v1/feed/space?host_mid=" + uid).get("items")
                require(isinstance(items, list))
                success("已读取空间动态列表。" if items else "当前空间暂无可见动态。")
            elif key == "unread":
                counts = get("https://api.vc.bilibili.com/session_svr/v1/session_svr/single_unread")
                require(any(type(counts.get(k)) is int for k in ("follow_unread", "unfollow_unread")))
                success("可查询未读计数，未打开私信或标记已读。")
            elif key == "search":
                data = get("/x/web-interface/wbi/search/type", {"search_type": "video", "keyword": "科普", "page": 1})
                require(isinstance(data.get("result"), list))
                success("已用固定关键词「科普」测试视频搜索。")
            elif key == "uploads":
                data = get("/x/space/wbi/arc/search", {"mid": uid, "pn": 1, "ps": 1, "order": "pubdate"})
                listing = data.get("list")
                require(isinstance(listing, dict) and isinstance(listing.get("vlist"), list))
                success("可读取公开投稿列表。" if listing["vlist"] else "当前没有可见投稿。")
        except CheckFailed as exc:
            if exc.kind == "limited":
                record("limited", f"{how}访问受限。{exc.label} 请稍后再试。")
            elif exc.kind == "expired":
                record("error", "此功能要求有效登录，未改用其他身份。")
                if credentials:
                    result["login"] = "expired"
                    stopped = "登录已失效，已停止后续检查。"
            elif exc.kind == "missing":
                record("unknown", "未能准备查询参数，请检查本机 B 站工具。")
            else:
                record("error", f"{how}读取未通过，请检查网络或稍后再试。")
    return result


def _view(env, file, status):
    enabled = env.get("FFA_BILI_RUNTIME_DISABLED") != "1"
    session = status.get("login", "unchecked" if file and _file_identity(file) else "signed_out")
    signed = session == "verified"
    cap = []
    if not enabled:
        note = "此实例已停用 B 站。可检查账号，启用后再使用。"
    elif not file:
        note = "请先在实例中配置机器人账号和 B 站工具目录。"
    else:
        note = {
            "unchecked": "已保存登录信息，等待核验。",
            "signed_out": "尚未登录。仅核验公开内容。",
            "verified": "已核实为绑定的机器人账号。",
            "mismatch": "登录账号与绑定账号不一致，请使用机器人账号扫码。",
            "expired": "登录已失效，请重新扫码。",
            "limited": "平台限制了请求，请稍后手动检查。",
            "error": "暂时无法核验账号，请检查网络和登录信息。",
        }[session]
    if status.get("blocked"):
        note += " " + status["blocked"] + "，后续未检查。"
    for key, label in PROBES.items():
        probe = status.get("probes", {}).get(key)
        if probe:
            read, detail = probe["status"], probe["detail"]
        else:
            read = "unknown"
            detail = "账号核验未通过，本轮未检查。" if status.get("blocked") else "暂未完成只读核验。"
        if not enabled or not env.get("FFA_BILI_WHALE_CLI"):
            if read in ("available", "unknown"):
                read = "disabled"
            detail += " 当前未启用读取工具。"
        elif session == "signed_out" and env.get("FFA_BILI_REQUIRE_AUTHENTICATED") == "1":
            if read == "available":
                read = "disabled"
            detail += " 此实例的日常读取需要先登录。"
        cap.append({"kind": "probe", "name": label, "status": read, "detail": detail})
    for name, flag in (("私信", "PRIVATE_CHAT"), ("评论", "COMMENT_PUBLICATION"),
                       ("文字动态", "TEXT_PUBLICATION"), ("图片动态", "IMAGE_PUBLICATION"),
                       ("修改动态", "DYNAMIC_EDIT"), ("删除动态", "DYNAMIC_DELETE"),
                       ("点赞", "LIKE_PUBLICATION"), ("收藏", "FAVORITE_PUBLICATION")):
        allowed = enabled and bool(file) and env.get("FFA_BILI_ENABLE_" + flag) == "1"
        if not allowed:
            cap.append({"kind": "setting", "name": name, "status": "disabled", "detail": "实例未开启。"})
        elif signed:
            cap.append({"kind": "setting", "name": name, "status": "configured", "detail": "已核实登录，未执行实际操作。使用时仍需通过权限与平台检查。"})
        else:
            cap.append({"kind": "setting", "name": name, "status": "unknown", "detail": "已开启，尚未确认登录有效。"})
    return {"ok": True, "configured": bool(file), "enabled": enabled, "login": session,
            "checkedAt": status.get("checkedAt"), "note": note, "canScan": bool(file), "capabilities": cap}


HOUR_MS = 3_600_000
WINDOW_MS = 300_000
CHECKS_PER_WINDOW = 5


def _cached(instance):
    path = instance / "private/bili-health.json"
    if not _file_identity(path, 1024 * 1024):
        return {}
    record = json.loads(path.read_bytes())
    if not isinstance(record, dict) or not isinstance(record.get("limits", {}), dict):
        raise CheckFailed()
    return record


def _publish(instance, data):
    # Replace one complete snapshot. Readers continue to see the previous
    # result while a probe is running. Never persist account material or QR data.
    path = instance / "private/bili-health.json"
    handle = tempfile.NamedTemporaryFile(mode="w", encoding="utf8", dir=path.parent, delete=False)
    pending = Path(handle.name)
    try:
        with handle:
            json.dump(data, handle, ensure_ascii=False)
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def _cached_status(cache, tag):
    return cache.get("result", {}) if cache.get("binding") == tag else {}


def _refresh(instance, request, env, file, tag):
    automatic = request["action"] == "refresh"
    if automatic and (not file or env.get("FFA_BILI_RUNTIME_DISABLED") == "1"):
        return {}
    # Both the desktop plugin and standalone panel may serve the same instance.
    # Reserve the check under a process lock before the first network request.
    with exclusive(instance, ".bili-check-lock"):
        cache = _cached(instance)
        now = int(time.time() * 1000)
        previous = _cached_status(cache, tag)
        if automatic:
            elapsed = now - previous.get("checkedAt", 0)
            if 0 <= elapsed < HOUR_MS:
                return previous
        else:
            identity = request.get("_principal", "owner")
            if not isinstance(identity, str) or not 1 <= len(identity) <= 256:
                raise CheckFailed()
            subject = hashlib.sha256(identity.encode()).hexdigest()
            limits = {key: [t for t in values if now - WINDOW_MS < t <= now]
                      for key, values in cache.get("limits", {}).items()}
            limits = {key: values for key, values in limits.items() if values}
            recent = limits.setdefault(subject, [])
            if len(recent) >= CHECKS_PER_WINDOW or len(limits) > 1024:
                raise CheckFailed("quota")
            recent.append(now)
            cache["limits"] = limits
            _publish(instance, cache)
        if _binding(instance)[2] != tag:
            raise CheckFailed()
        uid = env.get("FFA_BILI_BOT_UID")
        if not re.fullmatch("[1-9][0-9]{0,23}", uid or ""):
            uid = None
        checked = _check(file, uid, env.get("FFA_BILI_WHALE_CLI", ""))
        if _binding(instance)[2] != tag or (instance / "private/MIGRATED-OUT.json").exists():
            raise CheckFailed()
        _publish(instance, {**cache, "binding": tag, "result": checked})
        return checked


def run(instance, request):
    if (instance / "private/MIGRATED-OUT.json").exists():
        raise CheckFailed()
    env, file, tag = _binding(instance)
    uid = env.get("FFA_BILI_BOT_UID")
    action = request["action"]
    status = _cached_status(_cached(instance), tag)
    extra = {}
    if action in ("check", "refresh"):
        try:
            status = _refresh(instance, request, env, file, tag)
        except RuntimeError:
            return {"ok": False, "reason": "busy"}
        except CheckFailed as exc:
            if exc.kind == "quota":
                return {"ok": False, "reason": "quota"}
            raise
    elif action in ("qr", "poll"):
        if not file:
            raise CheckFailed()
        try:
            if action == "qr":
                extra = _start(tag)
            else:
                extra["qr"] = _poll(instance, file, uid, tag, request["_challenge"])
                if extra["qr"]["state"] == "verified":
                    tag = _binding(instance)[2]
                    status = {"login": "verified", "checkedAt": int(time.time() * 1000)}
        except CheckFailed as exc:
            reason = {"expired": "二维码已过期或登录信息已更新，请重新扫码。",
                      "mismatch": "账号不匹配，请使用绑定的机器人账号。旧登录未替换。",
                      "pending": "请先用原账号核对 B 站待审草稿，处理后再登录。旧登录未替换。",
                      "limited": "平台限制了登录请求，请稍后再试。"}
            extra["qr"] = {"state": exc.kind if exc.kind in ("expired", "mismatch") else "error",
                           "note": reason.get(exc.kind, "扫码登录未完成，请稍后再试。")}
    elif action != "status":
        raise CheckFailed()
    return {**_view(env, file, status), **extra}


def handle(instance):
    try:
        result = run(instance, json.loads(sys.stdin.buffer.read(4097)))
    except Exception:
        # Neither network exceptions nor CLI errors may reveal local paths or login material.
        result = {"ok": False, "error": "暂时无法管理 B 站账号，请检查实例配置和网络。"}
    print(json.dumps(result))
