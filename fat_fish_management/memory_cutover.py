"""Retire the pre-LivingMemory storage under the stopped instance lock."""

from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys


LIVING_MEMORY = "astrbot_plugin_livingmemory"
IDENTITY_DATABASE = "ffa-identities-v2.sqlite3"
MEMORY_SETTINGS = "ffa-living-memory.json"
RETIREMENT = ".memory-retirement"
PLUGIN_CONFIG = f"data/config/{LIVING_MEMORY}_config.json"
LEGACY_IDENTITY = "ffa-mem0-identities.sqlite3"
LEGACY_SETTINGS = "ffa-mem0.json"
LEGACY_ROOT = "ffa-mem0"


def legacy_private_name(name):
    name = name.casefold()
    return name == LEGACY_ROOT or name.startswith((
        LEGACY_SETTINGS, LEGACY_IDENTITY, "ffa-identities.sqlite3", "ffa-memory.sqlite3", "ffa-memory.json",
    ))


def release_uses_living_memory(release):
    metadata = json.loads((release / "release.json").read_text(encoding="utf-8"))
    return ((release / "src/fat_fish/memory/living_memory_adapter.py").is_file()
            and any(item["name"] == LIVING_MEMORY for item in metadata.get("vendor", ())))


def _read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _write(path, value):
    pending = path.with_name(path.name + ".memory-cutover-pending")
    pending.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    pending.replace(path)


def _check_plain(path):
    if path.is_symlink() or path.is_junction():
        raise ValueError("Linked data cannot participate in memory cutover")


def _retain_settings(private, epoch):
    destination = private / MEMORY_SETTINGS
    if destination.exists():
        if _read(destination).get("cutover_at") != epoch:
            raise ValueError("Existing LivingMemory configuration belongs to a different cutover")
        return
    old = private / LEGACY_SETTINGS
    before = _read(old) if old.is_file() else {}
    allowed = ("enabled", "content_cards", "model", "bot_namespace", "top_k",
               "scope_limit", "token_budget", "recall_parallel")
    after = {key: before[key] for key in allowed if key in before}
    policies = []
    grants = []
    old_db = private / LEGACY_ROOT / "governance.sqlite3"
    if old_db.is_file():
        with closing(sqlite3.connect(old_db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            present = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "policy" in present:
                policies = db.execute("SELECT scope,enabled FROM policy").fetchall()
            if "scope_grant" in present:
                grants = db.execute("SELECT scope,recipient,purpose,actor,tenant,bot FROM scope_grant").fetchall()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    try:
        from fat_fish.memory.runtime import initialize_governance
        initialize_governance(private / "ffa-living-memory/governance.sqlite3",
                              scope_policies=policies, scope_grants=grants)
    finally:
        sys.path.pop(0)
    after["cutover_at"] = epoch
    _write(destination, after)


def _rename_identity(private):
    source = private / LEGACY_IDENTITY
    destination = private / IDENTITY_DATABASE
    if destination.exists():
        return
    if not source.is_file():
        raise ValueError("Verified identity database is missing")
    pending = destination.with_suffix(".cutover.sqlite3")
    _check_plain(pending)
    pending.unlink(missing_ok=True)
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as old:
        with closing(sqlite3.connect(pending)) as new:
            old.backup(new)
            if new.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("Identity database copy failed integrity verification")
    pending.replace(destination)


def _clean_ledger(path, table, statement):
    if not path.is_file():
        return
    with closing(sqlite3.connect(path)) as db, db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            db.execute(statement)


def complete_memory_cutover(instance, epoch):
    """Complete forward; the upgrade journal blocks startup until this succeeds."""
    private = instance / "private"
    quarantine = instance / RETIREMENT
    _check_plain(quarantine)
    _check_plain(private)
    paths = [
        *(path for path in private.iterdir() if legacy_private_name(path.name)),
        instance / ("data/plugin_data/" + LIVING_MEMORY),
        instance / PLUGIN_CONFIG,
    ]
    for path in paths + [private / IDENTITY_DATABASE, private / MEMORY_SETTINGS]:
        _check_plain(path)
    quarantine.mkdir(mode=0o700, exist_ok=True)
    _retain_settings(private, epoch)
    _rename_identity(private)
    _clean_ledger(private / "ffa-external-operations.db", "publication_experience",
                  "DELETE FROM publication_experience")
    _clean_ledger(private / "ffa-external-reads.db", "external_share_offer", """
        UPDATE external_share_offer SET evidence=json_set(
            json_remove(evidence,'$.memory_id','$.event_id','$.revision','$.card_id','$.card_version'),
            '$.retired_card',json('true')
        ) WHERE json_type(evidence,'$.memory_id') IS NOT NULL
    """)
    platform_settings = private / "ffa-bilibili-runtime.json"
    _check_plain(platform_settings)
    if platform_settings.is_file():
        options = _read(platform_settings)
        old_keys = options.keys() & {"FASTEMBED_CACHE_PATH", "HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE"}
        if old_keys:
            _write(platform_settings, {key: value for key, value in options.items() if key not in old_keys})
    for path in paths:
        if not path.exists():
            continue
        archived = quarantine / path.name
        if archived.exists():
            if path == instance / PLUGIN_CONFIG:
                continue
            raise ValueError("Conflicting memory retirement path")
        os.replace(path, archived)
    configure_plugin(instance)


def configure_plugin(instance):
    """Install pinned defaults while preserving explicitly selected providers."""
    config = instance / PLUGIN_CONFIG
    if config.exists():
        return
    example = Path(__file__).resolve().parents[1] / "examples/config/plugins" / config.name
    config.parent.mkdir(parents=True, exist_ok=True)
    _write(config, _read(example))


def discard_retired_memory(instance):
    """Discard only the stopped instance's known retirement directory."""
    target = instance.resolve(strict=True) / RETIREMENT
    _check_plain(target)
    if not target.exists():
        return
    if target.resolve(strict=True).parent != instance.resolve(strict=True) or not target.is_dir():
        raise ValueError("Invalid retirement directory")
    for entry in target.rglob("*"):
        _check_plain(entry)
    shutil.rmtree(target)
