"""Registered platform reads with scoped authorization and capability readiness."""

from dataclasses import dataclass, field
from enum import Enum
from time import monotonic
from typing import Awaitable, Callable, Protocol


class ReadCapability(str, Enum):
    PUBLIC = "public_read"
    ACCOUNT = "account_read"


class ProviderReadiness(str, Enum):
    ENABLED = "enabled"
    DRAINING = "draining"
    DISABLED = "disabled"


class ReadCondition(str, Enum):
    UNVERIFIED = "unverified"
    AVAILABLE = "available"
    AUTH_REQUIRED = "auth_required"
    DENIED = "denied"
    RATE_LIMITED = "rate_limited"
    DEGRADED = "degraded"
    UNSUPPORTED = "unsupported"


_ADMISSIBLE = frozenset({ReadCondition.UNVERIFIED, ReadCondition.AVAILABLE, ReadCondition.DEGRADED})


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


@dataclass(frozen=True)
class EffectiveReadCapability:
    capability: ReadCapability
    condition: ReadCondition
    accepts_new_reads: bool
    retry_after_seconds: float | None = None


@dataclass(frozen=True)
class ReadProviderStatus:
    platform: str
    readiness: ProviderReadiness
    in_flight: int
    capabilities: tuple[EffectiveReadCapability, ...]


class ReadProvider(Protocol):
    async def read_target(self, target: str) -> str: ...


@dataclass
class _RegisteredReadProvider:
    provider: ReadProvider
    declared: frozenset[ReadCapability]
    readiness: ProviderReadiness = ProviderReadiness.ENABLED
    in_flight: int = 0
    generation: int = 0
    health: dict[ReadCapability, tuple[ReadCondition, float]] = field(default_factory=dict)
    health_fence: dict[ReadCapability, int] = field(default_factory=dict)


class ReadGateway:
    def __init__(self, authorize: Callable[[ReadRequest], Awaitable[bool]] | None = None, *, clock=monotonic):
        self._authorize = authorize
        self._clock = clock
        self._providers: dict[str, _RegisteredReadProvider] = {}

    def register(self, platform: str, provider: ReadProvider, *,
                 capabilities=frozenset({ReadCapability.PUBLIC})):
        if not isinstance(platform, str) or not platform.strip() or platform in self._providers:
            raise ValueError("Provider identifier is missing or already registered")
        declared = frozenset(capabilities)
        if not declared or any(not isinstance(item, ReadCapability) for item in declared):
            raise ValueError("Invalid external read capabilities")
        self._providers[platform] = _RegisteredReadProvider(provider, declared)

    def _registration(self, platform):
        registered = self._providers.get(platform)
        if registered is None:
            raise LookupError("External provider unknown")
        return registered

    def set_enabled(self, platform, enabled):
        registered = self._registration(platform)
        if enabled:
            registered.readiness = ProviderReadiness.ENABLED
        elif registered.readiness is not ProviderReadiness.DISABLED:
            registered.generation += 1
            registered.readiness = ProviderReadiness.DISABLED

    def drain(self, platform):
        """Stop new reads and retire the provider once existing reads settle."""
        registered = self._registration(platform)
        if registered.readiness is ProviderReadiness.ENABLED:
            registered.readiness = ProviderReadiness.DRAINING if registered.in_flight else ProviderReadiness.DISABLED

    def report_health(self, platform, capability, condition, *, ttl=60, retry_after=None):
        """Record a bounded observation from trusted host code without making a request."""
        registered = self._registration(platform)
        if not isinstance(capability, ReadCapability) or capability not in registered.declared:
            raise ValueError("Cannot report health for an undeclared read capability")
        if not isinstance(condition, ReadCondition) or type(ttl) not in {int, float} or not 0 < ttl <= 3600:
            raise ValueError("Invalid read health observation")
        if retry_after is not None:
            if (condition is not ReadCondition.RATE_LIMITED or type(retry_after) not in {int, float}
                    or not 0 < retry_after <= ttl):
                raise ValueError("Invalid read retry delay")
        lifetime = ttl if retry_after is None else retry_after
        registered.health[capability] = (condition, self._clock() + lifetime)
        if condition not in _ADMISSIBLE:
            registered.health_fence[capability] = registered.health_fence.get(capability, 0) + 1

    @staticmethod
    def _condition(registered, capability, now):
        if capability not in registered.declared:
            return ReadCondition.UNSUPPORTED, None
        observed = registered.health.get(capability)
        if observed is None or observed[1] <= now:
            return ReadCondition.UNVERIFIED, None
        condition, expiry = observed
        return condition, expiry - now if condition is ReadCondition.RATE_LIMITED else None

    def effective_capabilities(self, platform):
        registered = self._registration(platform)
        now = self._clock()
        views = []
        for capability in ReadCapability:
            condition, retry_after = self._condition(registered, capability, now)
            views.append(EffectiveReadCapability(
                capability, condition,
                registered.readiness is ProviderReadiness.ENABLED and condition in _ADMISSIBLE,
                retry_after,
            ))
        return tuple(views)

    def inventory(self):
        return tuple(
            ReadProviderStatus(platform, entry.readiness, entry.in_flight, self.effective_capabilities(platform))
            for platform, entry in sorted(self._providers.items())
        )

    def route(self, target, *, public_only=False):
        matches = [(platform, entry.provider) for platform, entry in self._providers.items()
                   if callable(getattr(entry.provider, "claims", None)) and entry.provider.claims(target)]
        if not matches:
            return None
        if len(matches) != 1:
            raise ValueError("Platform link has competing providers")
        platform, provider = matches[0]
        reference = provider.resolve(target)
        capability = (ReadCapability.PUBLIC if public_only or reference is None
                      else provider.read_capability(reference))
        return LinkRoute(platform, reference, capability, self._available(platform, capability))

    def _available(self, platform, capability):
        registered = self._providers.get(platform)
        return (registered is not None and registered.readiness is ProviderReadiness.ENABLED
                and self._condition(registered, capability, self._clock())[0] in _ADMISSIBLE)

    async def read(self, request: ReadRequest, *, authorize=None, reader=None, public_only=False) -> str:
        """Apply this call's authority and optional focused reader without retaining either."""
        async def granted():
            if self._authorize is None and authorize is None:
                return False
            return ((self._authorize is None or await self._authorize(request))
                    and (authorize is None or await authorize(request)))

        if not await granted():
            raise PermissionError("External read not granted")
        if ((public_only and request.capability is not ReadCapability.PUBLIC)
                or not self._available(request.platform, request.capability)):
            raise LookupError("External provider or capability unavailable")
        registered = self._providers[request.platform]
        provider = registered.provider
        if callable(getattr(provider, "claims", None)):
            route = self.route(request.target, public_only=public_only)
            if (route is None or route.platform != request.platform or route.reference is None
                    or route.reference.url != request.target or route.capability != request.capability):
                raise LookupError("External target does not match the requested capability")
        if reader is None:
            reader = getattr(provider, "read_public_target", None) if public_only else provider.read_target
        if not callable(reader):
            raise LookupError("Requested read implementation unavailable")
        generation = registered.generation
        health_fence = registered.health_fence.get(request.capability, 0)

        def current():
            return (registered.readiness is not ProviderReadiness.DISABLED
                    and registered.generation == generation
                    and registered.health_fence.get(request.capability, 0) == health_fence)

        registered.in_flight += 1
        try:
            evidence = await reader(request.target)
            if not current() or not await granted() or not current():
                raise PermissionError("External read grant expired")
            return evidence
        finally:
            registered.in_flight -= 1
            if not registered.in_flight and registered.readiness is ProviderReadiness.DRAINING:
                registered.readiness = ProviderReadiness.DISABLED
