"""Expand public Bilibili short links without loading the destination."""
import asyncio
from ipaddress import ip_address
import re
import socket
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver
from aiohttp.resolver import DefaultResolver

from fat_fish.integrations.bilibili_read import SHORT_HOSTS, resolve


_CANONICAL_HOSTS = {"bilibili.com", "www.bilibili.com", "t.bilibili.com"}
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_SHORT_PATH = re.compile(r"/[A-Za-z0-9]{1,64}/?")


def _https_link(value):
    if (not isinstance(value, str) or not 0 < len(value) <= 2048
            or any(ord(char) <= 32 or ord(char) == 127 or char == "\\" for char in value)):
        return None
    try:
        link = urlsplit(value)
        if (link.scheme == "https" and link.hostname and link.username is None
                and link.password is None and link.port in {None, 443}):
            return link
    except ValueError:
        pass
    return None


def _short_request(link):
    if link is None or link.hostname not in SHORT_HOSTS or not _SHORT_PATH.fullmatch(link.path):
        return None
    return f"https://{link.hostname}{link.path}"


def canonical_shortlink(value):
    """Validate a short URL and remove tracking parameters before use."""
    url = _short_request(_https_link(value))
    return url.rstrip("/") if url else None


class _PublicShortResolver(AbstractResolver):
    def __init__(self):
        self.resolver = DefaultResolver()

    async def resolve(self, host, port=0, family=socket.AF_UNSPEC):
        if host not in SHORT_HOSTS:
            raise OSError("Unexpected short-link host")
        rows = await self.resolver.resolve(host, port, family)
        if not rows:
            raise OSError("Short-link host had no public address")
        for row in rows:
            address = ip_address(row["host"])
            address = getattr(address, "ipv4_mapped", None) or address
            if not address.is_global or address.is_multicast:
                raise OSError("Short-link host resolved outside the public network")
        return rows

    async def close(self):
        await self.resolver.close()


async def expand_bilibili_shortlink(url, allowed):
    """Return a canonical read reference for the current authorized short link."""
    current = canonical_shortlink(url)
    if current is None:
        return None
    if not allowed():
        raise PermissionError("Short-link access revoked")
    resolver = _PublicShortResolver()
    try:
        connector = aiohttp.TCPConnector(resolver=resolver)
        async with asyncio.timeout(7), aiohttp.ClientSession(
            connector=connector, trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
            timeout=aiohttp.ClientTimeout(total=5),
        ) as client:
            seen = set()
            for _ in range(2):
                if not allowed():
                    raise PermissionError("Short-link access revoked")
                if current in seen:
                    return None
                seen.add(current)
                async with client.get(current, allow_redirects=False) as response:
                    if not allowed():
                        raise PermissionError("Short-link access revoked")
                    locations = response.headers.getall("Location", [])
                    if response.status not in _REDIRECT_STATUSES or len(locations) != 1:
                        return None
                    location = locations[0]
                    if not location or any(ord(char) <= 32 or ord(char) == 127 or char == "\\" for char in location):
                        return None
                    destination = urljoin(current, location)
                    link = _https_link(destination)
                    if link is None:
                        return None
                    if link.hostname in _CANONICAL_HOSTS:
                        return resolve(destination)
                    current = _short_request(link)
                    if current is None:
                        return None
    except PermissionError:
        raise
    except (aiohttp.ClientError, OSError, ValueError):
        return None
    finally:
        await resolver.close()
    return None
