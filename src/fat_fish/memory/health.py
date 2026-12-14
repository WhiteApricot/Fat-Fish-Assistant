"""Read-only heartbeat for managed memory. Never submit an embedding request."""

import asyncio
from http.client import HTTPConnection
import json
from urllib.parse import urlsplit


def _read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _configuration(root):
    private = root / "private"
    settings = _read(private / "ffa-living-memory.json")
    if settings["enabled"] is False:
        return None
    if settings["enabled"] is not True:
        raise ValueError("Invalid memory switch")
    config = _read(root / "data/config/astrbot_plugin_livingmemory_config.json")
    ident = config["provider_settings"]["embedding_provider_id"]
    if not isinstance(ident, str) or not ident.strip():
        raise ValueError("Missing embedding provider")
    providers = _read(root / "data/cmd_config.json")["provider"]
    row, = [p for p in providers if p.get("id") == ident]
    if row.get("enable") is not True or row.get("provider_type") != "embedding":
        raise ValueError("Invalid embedding provider")
    if ident != "feiyu-local-embedding":
        return ident, None  # Never probe a third-party provider.
    endpoint = urlsplit(row["embedding_api_base"])
    key = (private / "local-embedding-key.txt").read_text(encoding="utf-8-sig").strip()
    if (row["type"] != "openai_embedding" or row["embedding_model"] != "feiyu-bge-small-zh"
            or row["embedding_dimensions"] != 512 or not key or row["embedding_api_key"] != key
            or endpoint.scheme != "http" or endpoint.hostname not in {"127.0.0.1", "localhost"}
            or endpoint.username is not None or not endpoint.port or endpoint.path.rstrip("/") != "/v1"
            or endpoint.query or endpoint.fragment):
        raise ValueError("Invalid local embedding configuration")
    return ident, endpoint.port


def _healthy(port):
    # Direct loopback only. No credentials, redirects, proxy or inference.
    connection = HTTPConnection("127.0.0.1", port, timeout=0.5)
    try:
        connection.request("GET", "/health")
        with connection.getresponse() as response:
            return response.status == 200 and json.loads(response.read(4097))["status"] == "ok"
    finally:
        connection.close()


async def memory_status(root, guard, context):
    try:
        config = await asyncio.to_thread(_configuration, root)
        if config is None:
            return "disabled"
        ident, port = config
        if not guard or not guard.activated or guard.star_cls is None:
            return "unavailable"
        owner = guard.star_cls
        bridge = getattr(owner, "memory_bridge", None)
        if bridge is None or not getattr(bridge.runtime, "ready", False):
            tasks = (getattr(owner, "memory_startup", None), getattr(bridge, "_startup", None))
            return "starting" if any(t is not None and not t.done() for t in tasks) else "unavailable"
        plugin = context.get_registered_star("astrbot_plugin_livingmemory")
        provider = context.get_provider_by_id(ident)
        if (not plugin.activated or provider is None
                or plugin.star_cls.config_manager.get("provider_settings.embedding_provider_id") != ident
                or plugin.star_cls.initializer.embedding_provider is not provider):
            return "unavailable"
        if port and not await asyncio.wait_for(asyncio.to_thread(_healthy, port), timeout=1):
            return "unavailable"
        return "ready" if getattr(bridge.runtime, "ready", False) else "unavailable"
    except Exception:
        # A malformed configuration or failed service must not suppress core health.
        return "unavailable"
