"""Policy adapter for a registered, window-scoped Computer Use provider."""

import asyncio
from dataclasses import dataclass
from pathlib import Path

from .engines import EngineError


@dataclass(frozen=True)
class WindowIdentity:
    handle: int
    process: int
    process_start: int
    executable: Path
    session: int


class ComputerUse:
    """Authorize a registered window for a provider's bound semantic actions.

    The resolver returns only eligible windows in the active, unlocked session.
    The provider verifies the supplied identity again at execution time.
    """

    _INPUT = frozenset({"click", "scroll", "type"})
    _OBSERVE = frozenset({"observe"})

    def __init__(self, provider, *, resolve, approved, timeout=5):
        if (getattr(provider, "atomic_window_binding", False) is not True or
                getattr(provider, "semantic_window_actions", False) is not True):
            raise EngineError("computer_use_unavailable")
        self.provider = provider
        self.resolve = resolve
        self.approved = approved
        self.timeout = timeout
        self._input = asyncio.Lock()

    async def execute(self, window, action, arguments, context):
        if not isinstance(window, WindowIdentity) or action not in self._INPUT | self._OBSERVE:
            raise EngineError("invalid_argument")
        async with self._input:
            if not context.live() or not self.approved(window, action, context):
                raise EngineError("permission_denied")
            if await self.resolve(window) != window:
                raise EngineError("target_changed")
            if not context.live():
                raise EngineError("permission_denied")
            try:
                async with asyncio.timeout(self.timeout):
                    result = await self.provider.execute_bound(window, action, arguments)
            except (TimeoutError, ConnectionError):
                raise EngineError("outcome_unknown" if action in self._INPUT else "execution_timeout") from None
            except asyncio.CancelledError:
                if action in self._INPUT and not await self.provider.confirm_stopped(window):
                    raise EngineError("outcome_unknown") from None
                raise
            if not context.live() and action in self._INPUT:
                raise EngineError("outcome_unknown")
            if await self.resolve(window) != window:
                raise EngineError("outcome_unknown" if action in self._INPUT else "target_changed")
            await context.progress({"engine": "dsh", "stage": "computer_use", "action": action})
            return result
