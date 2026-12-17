#!/usr/bin/python3
"""Linux DSH launcher with isolated, DeepSeek-only model access."""

from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import socket
from socketserver import StreamRequestHandler
import subprocess
import sys
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


BWRAP = "/usr/bin/bwrap"
RUNTIME = "/opt/deepseek-harness"
DSH = RUNTIME + "/bin/dsh"
MODEL_API = "https://api.deepseek.com/anthropic/v1/messages"
EVIDENCE_TOOL = "mcp__ffa_evidence__read"
MAX_REQUEST = 128 * 1024
MAX_RESPONSE = 512 * 1024
MAX_CALLS = 4
PORT = 18719


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def model_request(data):
    payload = json.loads(data)
    if (not isinstance(payload, dict)
            or payload.get("model") not in {"deepseek-flash", "deepseek-v4-flash"}
            or payload.get("stream") is not True or not isinstance(payload.get("messages"), list)
            or not payload["messages"]):
        raise ValueError("Unsupported model request")
    tools = payload.get("tools", [])
    if (not isinstance(tools, list) or len(tools) > 1
            or any(not isinstance(tool, dict) or tool.get("name") != EVIDENCE_TOOL
                   or tool.get("type", "custom") != "custom" or not isinstance(tool.get("input_schema"), dict)
                   for tool in tools)):
        raise ValueError("Unsupported model tool")
    result = {name: payload[name] for name in ("system", "messages", "tools") if name in payload}
    result.update(model="deepseek-flash", stream=True, max_tokens=4096, thinking={"type": "disabled"})
    if tools:
        selection = payload.get("tool_choice")
        if isinstance(selection, dict):
            mode = selection.get("type")
            if mode in {"none", "auto", "any"}:
                result["tool_choice"] = {"type": mode}
            elif mode == "tool" and selection.get("name") == EVIDENCE_TOOL:
                result["tool_choice"] = {"type": "tool", "name": EVIDENCE_TOOL}
            else:
                raise ValueError("Unsupported model tool selection")
    return json.dumps(result, ensure_ascii=False, allow_nan=False).encode()


def request_model(body, key):
    request = Request(MODEL_API, data=body, headers={
        "Content-Type": "application/json", "x-api-key": key, "anthropic-version": "2023-06-01",
    })
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=18) as response:
            content = response.read(MAX_RESPONSE + 1)
            if response.status != 200 or len(content) > MAX_RESPONSE:
                return 502, b"{}"
            return 200, content
    except HTTPError as error:
        status = error.code
        error.close()
        return status if 400 <= status <= 599 else 502, b"{}"


def start_broker(path, key):
    from socketserver import UnixStreamServer

    calls = 0

    class Relay(StreamRequestHandler):
        def handle(self):
            nonlocal calls
            self.connection.settimeout(25)
            try:
                data = self.rfile.read(MAX_REQUEST + 1)
                if not 0 < len(data) <= MAX_REQUEST or calls >= MAX_CALLS:
                    raise ValueError("Model request exceeds budget")
                payload = model_request(data)
            except (ValueError, OSError):
                code, body = 400, b"{}"
            else:
                calls += 1
                try:
                    code, body = request_model(payload, key)
                except (ValueError, OSError):
                    code, body = 502, b"{}"
            self.wfile.write(f"{code}\n".encode() + body)

    service = UnixStreamServer(str(path), Relay)
    path.chmod(0o600)
    Thread(target=service.serve_forever, daemon=True).start()
    return service


def sandbox_proxy(descriptors=None, patch="/ffa-dsh-readonly.yml"):
    class LocalModel(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            endpoint = urlsplit(self.path)
            if endpoint.path != "/v1/messages" or endpoint.query not in {"", "beta=true"}:
                self.send_error(404)
                return
            length = self.headers.get("Content-Length", "")
            if not re.fullmatch(r"[1-9][0-9]{0,5}", length) or int(length) > MAX_REQUEST:
                self.send_error(413)
                return
            try:
                self.connection.settimeout(25)
                data = self.rfile.read(int(length))
                if descriptors is not None and not descriptors:
                    self.send_error(429)
                    return
                endpoint_socket = (socket.socket(socket.AF_UNIX) if descriptors is None
                                   else socket.socket(fileno=descriptors.pop(0)))
                with closing(endpoint_socket) as relay:
                    relay.settimeout(25)
                    if descriptors is None:
                        relay.connect("/ffa-model.sock")
                    relay.sendall(data)
                    relay.shutdown(socket.SHUT_WR)
                    with relay.makefile("rb") as response:
                        code = int(response.readline(8))
                        body = response.read(MAX_RESPONSE + 1)
                if not 200 <= code <= 599 or len(body) > MAX_RESPONSE:
                    raise ValueError("Invalid model response")
            except (OSError, ValueError):
                code, body = 502, b"{}"
            self.send_response(code)
            self.send_header("Content-Type", "text/event-stream" if code == 200 else "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = HTTPServer(("127.0.0.1", PORT), LocalModel)
    Thread(target=server.serve_forever, daemon=True).start()
    argv = [DSH, "--profile", "sdk-minimal", "--patch", patch]
    # The namespace contains only a task-local socket. The real API key is never mounted or inherited.
    os.environ.update(DEEPSEEK_API_KEY="isolated-proxy-placeholder", DEEPSEEK_BASE_URL=f"http://127.0.0.1:{PORT}")
    return subprocess.run(argv, check=False).returncode


def launch(scratch, patch):
    if (not scratch.is_absolute() or scratch.resolve(strict=True) != scratch
            or scratch.is_relative_to("/tmp") or scratch.is_relative_to("/var/tmp")
            or not scratch.name.startswith("ffa-dsh-") or not patch.is_absolute()
            or not (scratch / "work").is_dir() or not (scratch / "home").is_dir() or not patch.is_file()):
        raise ValueError("Expected a private DeepSeek Harness workspace")
    command = [
        BWRAP, "--unshare-all", "--die-with-parent", "--new-session",
        "--ro-bind", "/usr", "/usr", "--ro-bind-try", "/bin", "/bin",
        "--ro-bind-try", "/lib", "/lib", "--ro-bind-try", "/lib64", "/lib64",
        "--ro-bind", RUNTIME, RUNTIME, "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
        "--bind", str(scratch), str(scratch), "--ro-bind", str(patch), "/ffa-dsh-readonly.yml",
        "--chdir", str(scratch / "work"),
    ]
    key = os.environ.pop("DEEPSEEK_API_KEY", "")
    environment = {name: os.environ[name] for name in ("PATH", "HOME", "DSH_HOME", "LANG") if name in os.environ}
    if not key:
        command += [DSH, "--profile", "sdk-minimal", "--patch", "/ffa-dsh-readonly.yml"]
        return subprocess.run(command, env=environment, check=False).returncode
    if len(key) > 256 or any(char.isspace() for char in key):
        raise ValueError("Invalid DeepSeek credential")
    socket_path = scratch / "model.egress"
    service = start_broker(socket_path, key)
    try:
        command += ["--ro-bind", str(Path(__file__).resolve()), "/ffa-model-bridge.py",
                    "--ro-bind", str(socket_path), "/ffa-model.sock",
                    "/usr/bin/python3", "-IS", "/ffa-model-bridge.py", "--sandbox"]
        return subprocess.run(command, env=environment, check=False).returncode
    finally:
        service.shutdown()
        service.server_close()
        socket_path.unlink(missing_ok=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["--sandbox"]:
        raise SystemExit(sandbox_proxy())
    if len(sys.argv) != 4:
        raise SystemExit(2)
    try:
        raise SystemExit(launch(Path(sys.argv[1]), Path(sys.argv[2])))
    except (OSError, ValueError) as error:
        print(f"DeepSeek Harness isolated model launcher stopped ({type(error).__name__})", file=sys.stderr)
        raise SystemExit(3)
