"""MCP stdio relay for one private, read-only FFA evidence socket."""

import json
import socket
import sys


def reply(identifier, **fields):
    print(json.dumps({"jsonrpc": "2.0", "id": identifier, **fields}), flush=True)


def read_evidence(endpoint):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
        stream.settimeout(3)
        stream.connect(endpoint)
        stream.sendall(b"read\n")
        with stream.makefile("rb") as response:
            body = response.readline(48_002)
    if not body.endswith(b"\n") or not 1 < len(body) <= 48_001:
        raise OSError("Scoped evidence unavailable")
    return body[:-1].decode("utf-8")


def serve(endpoint):
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        identifier = request["id"]
        method = request.get("method")
        params = request.get("params", {})
        if method == "initialize":
            reply(identifier, result={"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                                      "serverInfo": {"name": "ffa-scoped-evidence", "version": "1"}})
        elif method == "ping":
            reply(identifier, result={})
        elif method == "tools/list":
            reply(identifier, result={"tools": [{
                "name": "read", "description": "Read the public evidence admitted for this FFA task.",
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
                "annotations": {"readOnlyHint": True},
            }]})
        elif method == "tools/call" and params.get("name") == "read" and params.get("arguments", {}) == {}:
            try:
                text = read_evidence(endpoint)
                reply(identifier, result={"content": [{"type": "text", "text": text}]})
            except (OSError, ValueError):
                reply(identifier, result={"isError": True, "content": [
                    {"type": "text", "text": "Scoped evidence unavailable"},
                ]})
        else:
            reply(identifier, error={"code": -32601, "message": "Method unavailable"})


if __name__ == "__main__":
    serve(sys.argv[1])
