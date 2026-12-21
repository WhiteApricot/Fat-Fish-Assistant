"""Verify a stopped instance without opening its writer."""
from contextlib import closing
import sqlite3

from fat_fish_management.external_restore import portable_paths


def sqlite_checks(root):
    checked=[]
    for base in ['private','data','persona']:
        for path in portable_paths(root/base):
            if len(path.relative_to(root).parts)>1 and path.relative_to(root).parts[:2] in {('private','config-history'),('private','index-repair-history'),('private','lifecycle-history')}:continue
            if path.is_symlink() or path.is_junction():raise ValueError('Linked user data is not supported: '+str(path.relative_to(root)))
            if path.suffix.lower() not in {'.db','.sqlite','.sqlite3'}:continue
            if not path.is_file():continue
            path.resolve().relative_to(root.resolve())
            with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
                if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:
                    raise ValueError('SQLite integrity check failed: '+str(path.relative_to(root)))
            checked.append(path.relative_to(root).as_posix())
    return checked

def validate(root, release):
    from fat_fish_management.instance import legacy_data

    for directory in (root / "private", root / "data"):
        if any(legacy_data(path.relative_to(root).as_posix()) for path in portable_paths(directory)):
            raise ValueError("Legacy memory or identity data must be retired before launch or backup")
    return {"sqlite": sqlite_checks(root)}
