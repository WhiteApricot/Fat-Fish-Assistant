"""Manage a local, versioned AstrBot instance. Never manages unrelated processes."""
# Direct workers are also launched by filename, including with Python -I.
if __package__ in (None, ''):
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse
import json
import math
import os
import socket
import shutil
import secrets
import subprocess
import sys
import time
from pathlib import Path

import psutil
from fat_fish_management.instance import verify_release,verify_plugins,copy_plugin_resources
from fat_fish_management.lifecycle_lock import exclusive
from fat_fish_management.memory_cutover import (
    RETIREMENT,
    complete_memory_cutover,
    configure_plugin,
    discard_retired_memory,
    release_uses_living_memory,
)
from fat_fish_management.onebot_config import listener

def recover_stale(instance, *, verified_release=None):
    """Caller holds the lifecycle lock; never clear an unverified dirty state."""
    if (instance/'private/upgrade-journal.json').exists():
        raise ValueError('Interrupted upgrade; use recover-upgrade before lifecycle recovery')
    marker=instance/'private/RUNNING'
    if marker.exists():
        # Even a reused PID is ambiguous: leave evidence and never control it.
        if psutil.pid_exists(int(marker.read_text())):
            process(instance)  # Verify identity even when the lock is unexpectedly free.
            raise ValueError('Recorded PID still exists; identity requires investigation')
    dirty=instance/'private/DIRTY'
    if not marker.exists() and not dirty.exists():return
    from fat_fish_management.data_integrity import validate
    pointer=instance/'instance.json'
    if not pointer.exists():raise ValueError('Instance metadata missing; lifecycle markers retained')
    release=verified_release if verified_release is not None else Path(json.loads(pointer.read_text())['release'])
    if verified_release is None:
        verify_release(release)
    validate(instance,release)
    history=instance/'private/lifecycle-history'/secrets.token_hex(12)
    history.mkdir(parents=True)
    modified={name:(instance/'private'/name).stat().st_mtime for name in ['RUNNING','DIRTY'] if (instance/'private'/name).exists()}
    (history/'reason.json').write_text(json.dumps({'recovered_at':time.time(),'marker_modified_at':modified,'fault_time':'unknown; marker modification times retained','reason':'dead PID; exclusive OS lock; SQLite checks passed; native data consistency verified'}))
    for name in ['RUNNING','DIRTY']:
        path=instance/'private'/name
        if path.exists():path.rename(history/name)

def process(instance):
    marker=instance/'private/RUNNING'
    if not marker.exists():return None
    try:
        proc=psutil.Process(int(marker.read_text()))
        command=proc.cmdline()
        if not any(Path(x).name=='run_chat.py' for x in command) or str(instance) not in command:
            raise ValueError('PID identity mismatch; refusing process control')
        return proc
    except psutil.NoSuchProcess:return None

def start(instance,python):
    with exclusive(instance,'.start-lock'):
        with exclusive(instance):
            _, cfg = prepare_start(instance)
        return _start_locked(instance,python,cfg)


def startable_release(instance):
    from fat_fish_management.instance import require_verified_instance

    require_verified_instance(instance)
    if (instance/'private/MIGRATED-OUT.json').exists():
        raise ValueError('Source is suspended after migration export; do not run the same QQ identity on both hosts')
    if (instance/'private/upgrade-journal.json').exists():
        raise ValueError('Interrupted upgrade; recover-upgrade before launch')
    state = json.loads((instance/'instance.json').read_text())
    release = Path(state['release'])
    if state.get('memory_engine') == 'living_memory' and not release_uses_living_memory(release):
        raise ValueError('Cannot start a retired memory backend')
    return release


def prepare_start(instance):
    """Validate and recover a cold instance while the caller owns its lifecycle lock."""
    from fat_fish_management.instance import require_platform_gateway_release

    release = startable_release(instance)
    verify_release(release)
    require_platform_gateway_release(release)
    verify_plugins(instance,release)
    cfg=json.loads((instance/'data/cmd_config.json').read_text(encoding='utf-8-sig'))
    listener(cfg)
    if cfg.get('dashboard',{}).get('host')!='127.0.0.1':raise ValueError('Dashboard must bind loopback')
    for platform in cfg.get('platform',[]):
        for key in ['ws_reverse_host','callback_server_host']:
            if key in platform and platform[key] not in ['127.0.0.1','localhost']:raise ValueError('Platform bind must be loopback')
    recover_stale(instance, verified_release=release)
    return release, cfg


def wait_core_health(instance, owner, timeout=120):
    from fat_fish_management.connection_health import read_connection
    from fat_fish_management.components import communication_health
    deadline=time.monotonic()+timeout
    while True:
        if not owner.is_running():
            raise RuntimeError('Chat exited during memory initialization')
        health=communication_health(read_connection(instance))
        if health['core_ready'] or time.monotonic() >= deadline:
            label='就绪' if health['core_ready'] else '未就绪，进程保留运行'
            print(f"[Fat-Fish-Assistant] Core {label}，长期记忆 {health['memory_status']}",file=sys.stderr,flush=True)
            return health
        time.sleep(1)


def _start_locked(instance,python,cfg):
    port=cfg.get('dashboard',{}).get('port',6185)
    # A failed connection does not prove Windows will allow this address to bind.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            probe.bind(("127.0.0.1", port))
    except OSError as error:
        raise ValueError(f"AstrBot 管理端口 {port} 不可绑定。请在本机实例设置中选择可用端口。") from error
    flags=getattr(subprocess,'CREATE_NO_WINDOW',0)
    from fat_fish_management.bilibili_media import windows_media_environment
    environment=dict(os.environ)
    windows_media_environment(instance, environment)
    environment.pop('PYTHONPATH',None);environment.pop('PYTHONHOME',None)
    environment['PYTHONNOUSERSITE']='1'
    environment['PYTHONDONTWRITEBYTECODE']='1'
    with (instance/'logs/chat.stdout.log').open('ab') as stdout,(instance/'logs/chat.stderr.log').open('ab') as stderr:
        proc=subprocess.Popen([str(python),'-X','utf8','-u',str(Path(__file__).with_name('run_chat.py')),'--instance',str(instance)],cwd=instance,stdout=stdout,stderr=stderr,creationflags=flags,env=environment)
    # Locked native dependencies can take over a minute on a cold Windows cache.
    for attempt in range(1200):
        if attempt and attempt%60==0:print('[Fat-Fish-Assistant] 正在等待 Chat 冷启动及生命周期锁交接；请保留窗口，详细日志在 instance/logs。',file=sys.stderr,flush=True)
        if proc.poll() is not None:raise RuntimeError('Chat failed startup; inspect private logs')
        try:
            with socket.create_connection(('127.0.0.1',port),timeout=.2):
                owner=process(instance)
                if owner is not None and (owner.pid==proc.pid or any(parent.pid==proc.pid for parent in owner.parents())):
                    break
        except OSError:pass
        time.sleep(.5)
    else:
        raise RuntimeError('Chat readiness timed out; use stop and inspect private logs')
    return wait_core_health(instance,owner)

def stop(instance,force=False):
    proc=process(instance)
    if not proc:return
    (instance/'private/STOP').write_text('local maintenance request')
    try:proc.wait(timeout=45)
    except psutil.TimeoutExpired:
        if not force:raise RuntimeError('Native stop timed out; retry with --force for test instance')
        proc.terminate();proc.wait(timeout=10)
        (instance/'private/DIRTY').write_text('Forced stop; native migration consistency not established')

def activate(instance,release,fail=False,crash=False):
    with exclusive(instance):
        return _activate_locked(instance,release,fail,crash)

def _activate_locked(instance,release,fail=False,crash=False, *, convert_memory=False):
    verify_release(release)
    if process(instance) or any((instance/'private'/x).exists() for x in ['RUNNING','DIRTY']):raise ValueError('Stop cleanly before upgrade')
    metadata=json.loads((release/'release.json').read_text())
    if metadata['schema']!=1:raise ValueError('Unsupported release schema')
    pointer=instance/'instance.json';before=pointer.read_bytes()
    previous = json.loads(before)
    uses_living_memory = release_uses_living_memory(release)
    if previous.get('memory_engine') == 'living_memory' and not uses_living_memory:
        raise ValueError('Cannot activate a retired memory backend')
    cutover = uses_living_memory and previous.get('memory_engine') != 'living_memory'
    if cutover and not convert_memory:
        raise ValueError('Convert the stopped instance memory settings before activating this release')
    journal=instance/'private/upgrade-journal.json'
    if journal.exists():raise ValueError('Interrupted upgrade requires recovery')
    if Path(previous["release"]).resolve() != release.resolve():
        from fat_fish_management.plugin_review import required_reviews
        missing = required_reviews(instance, release)
        if missing:
            raise ValueError("以下市场插件的批准仅适用于原版本。请先停机备份并隔离这些插件，升级后从市场重新安装。"
                             + "、".join(missing))
    suffix=secrets.token_hex(6)
    stage=instance/('.plugin-stage-'+suffix)
    previous_plugins=instance/('.plugin-rollback-'+suffix)
    current_plugins=instance/'data/plugins'
    shutil.copytree(release/'plugins',stage)
    copy_plugin_resources(current_plugins,stage,Path(json.loads(before)['release']),instance)
    record = {'previous': previous, 'requested': str(release), 'transaction': suffix}
    journal.write_text(json.dumps(record))
    current_plugins.rename(previous_plugins)
    try:stage.rename(current_plugins)
    except Exception:
        previous_plugins.rename(current_plugins)
        raise
    candidate = {**previous, 'release': str(release)}
    if uses_living_memory:
        candidate['memory_engine'] = 'living_memory'
    temp=pointer.with_suffix('.pending')
    try:
        temp.write_text(json.dumps(candidate));temp.replace(pointer)
        if crash:os._exit(88)
        if fail:raise RuntimeError('Injected upgrade failure')
        from fat_fish_management.instance import require_platform_gateway_release
        require_platform_gateway_release(release)
        if not (release / 'src/fat_fish/core/identity.py').is_file():
            raise ValueError('Incomplete release')
    except Exception:
        temp.write_bytes(before);temp.replace(pointer)
        current_plugins.rename(instance/('.plugin-failed-'+suffix))
        previous_plugins.rename(current_plugins)
        journal.rename(instance/'private'/('upgrade-reverted-'+suffix+'.json'))
        raise
    if cutover:
        # Past this durable marker recovery goes forward only.
        record['memory_cutover_at'] = math.ceil(time.time())
        staged_journal = journal.with_suffix('.pending')
        staged_journal.write_text(json.dumps(record))
        staged_journal.replace(journal)
        _finish_memory_upgrade(instance, record)
        (instance/'private/previous-release.json').unlink(missing_ok=True)
    else:
        if uses_living_memory:
            configure_plugin(instance)
        (instance/'private/previous-release.json').write_bytes(before)
    journal.rename(instance/'private'/('upgrade-completed-'+suffix+'.json'))


def convert_legacy_memory(instance, release):
    """One-time offline conversion of account settings; old memories stay retired."""
    with exclusive(instance):
        current = json.loads((instance / 'instance.json').read_text(encoding='utf-8'))
        if current.get('memory_engine') == 'living_memory' or not release_uses_living_memory(release):
            raise ValueError('Conversion requires a stopped old instance and a LivingMemory release')
        _activate_locked(instance, release, convert_memory=True)

def recover_upgrade(instance):
    with exclusive(instance):
        if process(instance) or (instance/'private/RUNNING').exists():raise ValueError('Writer must be stopped before recovery')
        journal=instance/'private/upgrade-journal.json'
        record=json.loads(journal.read_text())
        if 'memory_cutover_at' in record:
            requested = Path(record['requested'])
            verify_release(requested)
            if not release_uses_living_memory(requested):
                raise ValueError('A memory cutover requires a LivingMemory release')
            verify_plugins(instance, requested)
            _finish_memory_upgrade(instance, record)
            (instance/'private/previous-release.json').unlink(missing_ok=True)
            journal.rename(instance/'private'/('upgrade-completed-'+record['transaction']+'.json'))
            return
        previous=Path(record['previous']['release']);verify_release(previous)
        suffix=secrets.token_hex(6);plugins=instance/'data/plugins'
        staged=instance/('.plugin-recovery-'+suffix)
        shutil.copytree(previous/'plugins',staged)
        rollback=instance/('.plugin-rollback-'+record['transaction'])
        resource_source=rollback if rollback.exists() else plugins
        copy_plugin_resources(resource_source,staged,previous,instance)
        if plugins.exists():plugins.rename(instance/('.plugin-quarantine-'+suffix))
        staged.rename(plugins)
        pointer=instance/'instance.json';pending=pointer.with_suffix('.pending')
        pending.write_text(json.dumps(record['previous']));pending.replace(pointer)
        verify_plugins(instance,previous)
        journal.rename(instance/'private'/('upgrade-recovered-'+suffix+'.json'))


def _finish_memory_upgrade(instance, record):
    complete_memory_cutover(instance, record['memory_cutover_at'])
    plugin_backup = instance / ('.plugin-rollback-' + record['transaction'])
    if plugin_backup.exists():
        plugin_backup.rename(instance / RETIREMENT / 'previous-plugins')


def retire_memory(instance):
    with exclusive(instance):
        if process(instance) or any((instance / 'private' / name).exists()
                                    for name in ('RUNNING', 'DIRTY', 'upgrade-journal.json')):
            raise ValueError('Stop cleanly before discarding retired memory')
        release = startable_release(instance)
        verify_release(release)
        if not release_uses_living_memory(release):
            raise ValueError('Complete the LivingMemory cutover before discarding retired memory')
        discard_retired_memory(instance)


def convert_queue(instance):
    from fat_fish_management.queue_upgrade import convert_task_database

    with exclusive(instance):
        if process(instance) or any((instance / 'private' / name).exists()
                                    for name in ('RUNNING', 'DIRTY', 'upgrade-journal.json')):
            raise ValueError('Stop cleanly before converting the Bilibili task database')
        startable_release(instance)
        convert_task_database(instance / 'private/ffa-external-reads.db')

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('command',choices=['recover-plugin','plugin-inspect','plugin-draft','plugin-approve','plugin-revoke','plugin-rollback','plugin-list','plugin-quarantine','start','stop','status','upgrade','rollback','recover-upgrade','recover-lifecycle','convert-memory','convert-queue','retire-memory'])
    p.add_argument('--instance',required=True,type=Path)
    p.add_argument('--python',type=Path,default=Path(sys.executable))
    p.add_argument('--release',type=Path)
    p.add_argument('--force',action='store_true')
    p.add_argument('--simulate-failure',action='store_true')
    p.add_argument('--simulate-crash',action='store_true')
    p.add_argument('--package',type=Path)
    p.add_argument('--plugin')
    p.add_argument('--sha256')
    p.add_argument('--evidence',type=Path)
    p.add_argument('--source-file', action='append', help='Request desktop approval for this package-relative Python file')
    p.add_argument('--problem', help='Describe the uncovered managed-only incompatibility')
    a=p.parse_args();root=a.instance.resolve()
    if a.command in {'recover-plugin','plugin-inspect','plugin-draft','plugin-approve','plugin-revoke','plugin-rollback','plugin-list','plugin-quarantine'}:
        from fat_fish_management import plugin_transaction as market
        if a.command == 'plugin-list':
            print(json.dumps(market.inventory(root)))
        elif a.command == 'plugin-draft':
            import asyncio
            from fat_fish_management.plugin_adapter_draft import write_draft
            from fat_fish_management.plugin_normalize import normalized_package
            from fat_fish_management.plugin_diagnosis import safe
            if not (a.package and a.sha256 and a.source_file and a.problem):
                p.error('--package, --sha256, --source-file and --problem are required')
            sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
            with normalized_package(a.package, root / "private") as staged:
                draft = asyncio.run(write_draft(root, staged, a.sha256, a.source_file, safe(a.problem)))
            print(json.dumps({'draft_created': bool(draft), 'activated': False}))
        elif a.command == 'plugin-inspect':
            if not a.package:
                p.error('--package is required')
            row = market.inspect_offline(root, a.package)
            print(json.dumps({"proposal": market.plugin_overlay.draft(root, row),
                              "dependencies": row["dependencies"], "trial": row["trial"]}, ensure_ascii=False))
        else:
            with exclusive(root,'.start-lock'), exclusive(root), exclusive(root,'.plugin-lock'):
                if process(root) or (root/'private/RUNNING').exists():
                    raise ValueError('Stop before plugin maintenance')
                if a.command == 'recover-plugin':
                    market.recover(root)
                elif a.command == 'plugin-approve':
                    if not a.package or not a.sha256:
                        p.error('--package and --sha256 are required')
                    evidence = json.loads(a.evidence.read_bytes()) if a.evidence else None
                    print(json.dumps(market.plugin_overlay.approve(
                        root, market.inspect_offline(root, a.package), a.sha256, evidence)))
                elif a.command == 'plugin-rollback':
                    market.rollback(root, a.plugin)
                elif a.command == 'plugin-revoke':
                    market.revoke(root, a.plugin)
                else:
                    market.quarantine(root,a.plugin)
    elif a.command=='start':
        health=start(root,a.python.resolve())
        print(json.dumps(health))
    elif a.command=='recover-lifecycle':
        with exclusive(root,'.start-lock'),exclusive(root):recover_stale(root)
    elif a.command=='stop':stop(root,a.force)
    elif a.command=='convert-memory':
        if a.release is None:p.error('--release is required for convert-memory')
        convert_legacy_memory(root,a.release.resolve())
    elif a.command=='convert-queue':convert_queue(root)
    elif a.command=='status':print(json.dumps({'running':process(root) is not None,'dirty':(root/'private/DIRTY').exists(),'clean_stop':(root/'private/STOPPED').exists()}))
    elif a.command=='upgrade':activate(root,a.release.resolve(),a.simulate_failure,a.simulate_crash)
    elif a.command=='recover-upgrade':recover_upgrade(root)
    elif a.command=='retire-memory':retire_memory(root)
    else:activate(root,Path(json.loads((root/'private/previous-release.json').read_text())['release']))
