"""Inbound-only Bilibili communication endpoint for the shared runtime."""

from fat_fish.communication.model import Capability, NotSubmitted


class BiliInboxProvider:
    capabilities = frozenset({Capability.DIRECT_MESSAGE})
    requires_native_access = True

    def __init__(self, address, bot):
        if address.platform != "bilibili":
            raise ValueError("Invalid Bilibili communication instance")
        self.address = address
        self.bot = bot
        self._started = False

    async def start(self):
        self._started = True

    async def stop(self):
        self._started = False

    async def healthy(self):
        return self._started

    async def send_checked(self, target, message, allowed):
        raise NotSubmitted("Bilibili outbound DM is unavailable")


def create_provider(address, bot, context, config):
    return BiliInboxProvider(address, bot)
