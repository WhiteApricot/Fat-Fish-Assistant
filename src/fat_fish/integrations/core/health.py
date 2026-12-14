import asyncio
import json
import os
from pathlib import Path
import time
from astrbot.api import logger
from fat_fish.adapters.connection_health import probe
from fat_fish.memory.health import memory_status

class FatFishHealth:
    def __init__(self,context):
        self.context=context;self.task=None
        value=os.environ.get('FFA_RUNTIME_ROOT') or os.environ.get('FEIYU_RUNTIME_ROOT')
        self.root=Path(value) if value else None
        self.path=self.root/'private/runtime-health.json' if self.root else None

    async def initialize(self):
        if self.root and await asyncio.to_thread((self.root / 'instance.json').is_file):
            self.task = asyncio.create_task(self.monitor())

    def read_identity(self):
        identity = self.root / 'private/bot-identity.json'
        bot_id = json.loads(identity.read_text())['bot_id'] if identity.is_file() else None
        deployment = json.loads((self.root / 'instance.json').read_text()).get('deployment_id')
        return bot_id, deployment

    def write_status(self, record):
        pending = self.path.with_suffix('.pending')
        pending.write_text(json.dumps(record))
        pending.replace(self.path)

    async def monitor(self):
        failed=False
        while True:
            try:
                bot_id, deployment = await asyncio.to_thread(self.read_identity)
                status=await probe(self.context,bot_id)
                guard=self.context.get_registered_star('fat_fish_core')
                status['core_loaded']=bool(guard and guard.activated and getattr(guard.star_cls, 'guard_ready', False))
                status['memory_status'] = await memory_status(self.root, guard, self.context)
                status['core_ready'] = status['core_loaded'] and status['memory_status'] in ('ready','disabled')
                if getattr(self,'last_memory_status',None) != status['memory_status']:
                    self.last_memory_status = status['memory_status']
                    logger.info('FFA Core memory status: ' + status['memory_status'])
                self.snapshot = {key: status.get(key) for key in (
                    "core_loaded", "core_ready", "memory_status", "connected", "onebot_ready", "identity_matches")}
                self.last_check = time.monotonic()
                record={'schema':2,'pid':os.getpid(),'time':time.time(),'deployment_id':deployment,**status}
                writer = asyncio.create_task(asyncio.to_thread(self.write_status, record))
                try:
                    await asyncio.shield(writer)
                except asyncio.CancelledError:
                    await asyncio.gather(writer, return_exceptions=True)
                    raise
                failed=False
            except asyncio.CancelledError:raise
            except Exception as exc:
                if not failed:logger.warning('Managed protocol health unavailable: '+type(exc).__name__)
                failed=True
            await asyncio.sleep(5)

    async def terminate(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task,return_exceptions=True)
        if self.path:
            await asyncio.to_thread(self.path.unlink, missing_ok=True)
