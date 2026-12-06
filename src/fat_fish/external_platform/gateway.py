"""Read dispatch across external providers, after per-call authorization."""

from dataclasses import dataclass
from typing import Awaitable, Callable, Protocol


@dataclass(frozen=True)
class ReadRequest:
    platform: str
    scope: str
    target: str


class ReadProvider(Protocol):
    async def read_target(self, target: str) -> str: ...


class ReadGateway:
    def __init__(self, authorize: Callable[[ReadRequest], Awaitable[bool]]):
        self._authorize = authorize
        self._providers: dict[str, ReadProvider] = {}

    def register(self, platform: str, provider: ReadProvider):
        if not platform or platform in self._providers:
            raise ValueError("Provider identifier is missing or already registered")
        self._providers[platform] = provider

    async def read(self, request: ReadRequest) -> str:
        if not await self._authorize(request):
            raise PermissionError("External read not granted")
        provider = self._providers.get(request.platform)
        if provider is None:
            raise LookupError("External provider unavailable")
        evidence = await provider.read_target(request.target)
        if not await self._authorize(request):
            raise PermissionError("External read grant expired")
        return evidence
