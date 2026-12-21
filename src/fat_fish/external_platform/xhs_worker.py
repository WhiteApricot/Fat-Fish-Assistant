"""Single request helper for the optional, isolated XHS environment."""
import base64
import io
import json
import logging
import os
from pathlib import Path
import sys
import tempfile


def execute(command, request, progress):
    from fat_fish.external_platform.xhs_auth import Session, identity, open_client, Unavailable
    from fat_fish.external_platform.xhs_notes import Target, anonymous, resolve, redirect

    session = Session(Path.cwd(), request["account"])
    if command == "begin":
        challenge, image = session.begin(progress=progress)
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        return challenge, base64.b64encode(buf.getvalue()).decode()
    if command == "poll":
        challenge = request["challenge"]
        state = session.poll(challenge, persist=False, progress=progress)
        return {"state": state, "challenge": challenge}
    if command == "resolve":
        return vars(resolve(request["text"], redirect))
    if command == "anonymous":
        return anonymous(Target(request["note"]))
    state = session.read()
    if state["account"] != request["account"] or (session.root / "disabled").exists():
        raise Unavailable("账号已变更或平台停用。")
    with open_client(state["cookies"]) as client:
        if identity(client) != state["account"]:
            raise Unavailable("请重新核验小红书登录状态。")
        if command == "verify":
            return True
        if command not in {
            "get_home_feed", "get_user_notes", "search_notes", "get_note_by_id", "get_comments",
            "get_notification_mentions", "like_note", "favorite_note", "post_comment",
            "get_upload_permit", "upload_file", "search_topics", "create_image_note",
            "get_creator_note_list",
        } and not (command == "_main_api_post" and request["args"][0] == "/api/sns/web/v1/comment/post"):
            raise ValueError("Unsupported action")
        return getattr(client, command)(*request["args"], **request["kwargs"])


def run(data):
    stages = []
    try:
        return {"result": execute(data["command"], data, stages.append)}
    except Exception as exc:
        failure = {"error": type(exc).__name__}
        if stages:
            failure["stage"] = stages[-1]
            failure["completion_unknown"] = "completion_unknown" in stages
        return failure


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    logging.disable(logging.CRITICAL)
    data = json.load(sys.stdin.buffer)
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
        os.environ["XHS_CONFIG_DIR"] = tmp
        output = run(data)
    sys.stdout.buffer.write(json.dumps(output, ensure_ascii=False).encode())
