"""Managed AstrBot lifecycle with a local stop-file control and native cleanup."""
# Direct workers are also launched by filename, including with Python -I.
if __package__ in (None, ''):
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse
import asyncio
import json
import logging
import os
import sys
sys.dont_write_bytecode=True
from pathlib import Path
from fat_fish_management.lifecycle_lock import exclusive
from fat_fish_management.instance import provision_cognitive_memory, require_platform_gateway_release, require_verified_instance

p=argparse.ArgumentParser()
p.add_argument('--instance',type=Path,required=True)
a=p.parse_args()
instance=a.instance.resolve()
release=Path(json.loads((instance/'instance.json').read_text())['release'])
os.environ.update(ASTRBOT_ROOT=str(instance),FEIYU_RUNTIME_ROOT=str(instance),FEIYU_SOURCE_ROOT=str(release/'src'),FEIYU_PERSONA_ROOT=str(instance/'persona'))
os.environ.update(FFA_RUNTIME_ROOT=str(instance),FFA_SOURCE_ROOT=str(release/'src'),FFA_PERSONA_ROOT=str(instance/'persona'))
os.environ['PATH']=str(instance/'bin')+os.pathsep+os.environ.get('PATH','')
# The native OpenAI client honors the system proxy, including on Windows.
# Managed local models must be reached directly through loopback.
exclusions = os.environ.get('no_proxy', os.environ.get('NO_PROXY', '')).split(',')
exclusions = [host.strip() for host in exclusions if host.strip()]
for host in ('127.0.0.1', 'localhost'):
    if host not in exclusions:
        exclusions.append(host)
os.environ.update(no_proxy=','.join(exclusions), NO_PROXY=','.join(exclusions))
os.chdir(instance)
sys.path[:0]=[str(release/'astrbot'),str(release/'src'),str(Path(__file__).resolve().parents[1]/'src')]
key=instance/'private/deepseek-key.txt'
if key.exists():os.environ['DEEPSEEK_API_KEY']=key.read_text().strip()
from fat_fish.adapters.astrbot_communication import filter_native_lark_chat_log
from fat_fish.core.local_credentials import install_capture,load_password
install_capture(instance)
logging.getLogger('astrbot').addFilter(filter_native_lark_chat_log)
if (instance/'private/dashboard-password.txt').exists():load_password(instance)

async def run():
    await asyncio.to_thread(provision_cognitive_memory, instance)
    # The pinned Lark SDK captures an asyncio loop when AstrBot imports it.
    # Import the host on the same running loop that owns the adapter.
    # Load the large SDK before native listener tasks acquire startup deadlines.
    # Its module-level loop must be the loop that will own the Lark connection.
    config = json.loads((instance/'data/cmd_config.json').read_text(encoding='utf-8-sig'))
    if any(row.get('enable') and row.get('type') == 'lark' for row in config.get('platform', [])):
        try:
            import lark_oapi
        except ImportError:
            logging.getLogger(__name__).warning('Lark SDK unavailable during host warmup')
    import main

    running=instance/'private/RUNNING'
    stop=instance/'private/STOP'
    if stop.exists():stop.unlink()
    (instance/'private/STOPPED').unlink(missing_ok=True)
    with running.open('x') as f:f.write(str(os.getpid()))
    clean=False
    try:
        main.check_env()
        main.log_broker=main.LogBroker()
        main.LogManager.set_queue_handler(main.logger,main.log_broker)
        # Managed releases include the pinned UI: never fall back to an implicit
        # network download (or its upstream insecure-TLS retry) at startup.
        dashboard=release/'astrbot/astrbot/dashboard/dist'
        resolved=main.resolve_dashboard_dist(str(dashboard)) if dashboard.is_dir() else None
        if resolved is None or Path(resolved).resolve()!=dashboard.resolve():
            raise ValueError('Verified release dashboard is unavailable or incompatible; reinstall a pinned release')
        task=asyncio.create_task(main.main_async(str(dashboard)))
        while not stop.exists() and not task.done():await asyncio.sleep(.25)
        if not task.done():task.cancel()
        await task
        clean=True
    finally:
        if clean:
            running.unlink(missing_ok=True)
            (instance/'private/STOPPED').write_text('native lifecycle completed')
        else:(instance/'private/DIRTY').write_text('Native shutdown incomplete; recover before migration')

with exclusive(instance):
    require_verified_instance(instance)
    require_platform_gateway_release(release)
    # All subsequent application imports live in the independent local release
    # and environment. Reuse their caches without writing into formal scripts/.
    sys.pycache_prefix=None
    os.environ.pop('PYTHONPYCACHEPREFIX',None)
    sys.dont_write_bytecode=False
    os.environ.pop('PYTHONDONTWRITEBYTECODE',None)
    asyncio.run(run())
