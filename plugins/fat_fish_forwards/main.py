from astrbot.api.event import filter
from astrbot.api.star import Star

from fat_fish.integrations.forwards import ForwardReader, install_collector_bridge, remove_collector_bridge


class FatFishForwards(Star):
    collector_name = "astrbot_plugin_continuous_message"

    async def initialize(self):
        from astrbot.core.fat_fish_gateway import gateway

        self.gateway = gateway
        self.reader = ForwardReader(self.context)
        self.collector = None
        self._attach(self.context.get_registered_star(self.collector_name))

    @filter.on_plugin_loaded()
    async def collector_loaded(self, metadata):
        if metadata.name == self.collector_name:
            self._attach(metadata)

    @filter.on_plugin_unloaded()
    async def collector_unloaded(self, metadata):
        if metadata.name == self.collector_name and metadata.star_cls is self.collector:
            self._detach()

    def _attach(self, metadata):
        if metadata is None or not metadata.activated or metadata.star_cls is None:
            return
        if metadata.star_cls is self.collector:
            return
        self._detach()
        install_collector_bridge(metadata.star_cls, metadata.version)
        self.collector = metadata.star_cls
        self.gateway.forward_reader = self.reader

    def _detach(self):
        if self.collector is not None:
            remove_collector_bridge(self.collector)
            self.collector = None
        if getattr(self.gateway, "forward_reader", None) is self.reader:
            self.gateway.forward_reader = None

    async def terminate(self):
        self._detach()
