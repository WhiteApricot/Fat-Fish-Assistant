"""Registered platform reads with a capability check and authorization around its use."""

from dataclasses import dataclass
from enum import Enum
from typing import Awaitable, Callable, Protocol


class ReadCapability(str, Enum):
    PUBLIC = "public_read"
    ACCOUNT = "account_read"


@dataclass(frozen=True)
class ReadReference:
    kind: str
    native_id: str
    url: str


@dataclass(frozen=True)
class ReadRequest:
    platform: str
    scope: str
    target: str
    capability: ReadCapability = ReadCapability.PUBLIC


@dataclass(frozen=True)
class LinkRoute:
    platform: str
    reference: ReadReference | None
    capability: ReadCapability
    available: bool


class ReadProvider(Protocol):
    async def read_target(self, target: str) -> str: ...


class ReadGateway:
    def __init__(self, authorize: Callable[[ReadRequest], Awaitable[bool]]):
        self._authorize = authorize
        self._providers: dict[str, ReadProvider] = {}
        self._capabilities: dict[str, frozenset[ReadCapability]] = {}
        self._disabled: set[str] = set()

    def register(self, platform: str, provider: ReadProvider, *,
                 capabilities=frozenset({ReadCapability.PUBLIC})):
        if not platform or platform in self._providers:
            raise ValueError("Provider identifier is missing or already registered")
        declared = frozenset(capabilities)
        if not declared or any(not isinstance(item, ReadCapability) for item in declared):
            raise ValueError("Invalid external read capabilities")
        self._providers[platform] = provider
        self._capabilities[platform] = declared

    def set_enabled(self, platform, enabled):
        if platform not in self._providers:
            raise LookupError("External provider unknown")
        if enabled:
            self._disabled.discard(platform)
        else:
            self._disabled.add(platform)

    def route(self, target):
        matches = [(platform, provider) for platform, provider in self._providers.items()
                   if callable(getattr(provider, "claims", None)) and provider.claims(target)]
        if not matches:
            return None
        if len(matches) != 1:
            raise ValueError("Platform link has competing providers")
        platform, provider = matches[0]
        reference = provider.resolve(target)
        capability = provider.read_capability(reference) if reference is not None else ReadCapability.PUBLIC
        return LinkRoute(platform, reference, capability, self._available(platform, capability))

    def _available(self, platform, capability):
        return platform not in self._disabled and capability in self._capabilities.get(platform, ())

    async def read(self, request: ReadRequest) -> str:
        if not await self._authorize(request):
            raise PermissionError("External read not granted")
        if not self._available(request.platform, request.capability):
            raise LookupError("External provider or capability unavailable")
        provider = self._providers[request.platform]
        if callable(getattr(provider, "claims", None)):
            route = self.route(request.target)
            if (route is None or route.platform != request.platform or route.reference is None
                    or route.reference.url != request.target or route.capability != request.capability):
                raise LookupError("External target does not match the requested capability")
        evidence = await provider.read_target(request.target)
        if not self._available(request.platform, request.capability) or not await self._authorize(request):
            raise PermissionError("External read grant expired")
        return evidence
