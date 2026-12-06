"""Bounded cleanup for scratch directories used by subprocess tools."""

from contextlib import contextmanager
import tempfile
from time import monotonic, sleep


@contextmanager
def tool_scratch(prefix, *, parent=None):
    directory = tempfile.TemporaryDirectory(prefix=prefix, dir=parent)
    try:
        yield directory.name
    finally:
        deadline = monotonic() + 2
        while True:
            try:
                directory.cleanup()
                break
            except PermissionError as error:
                # Windows can release the last directory handle shortly after exit.
                if getattr(error, "winerror", None) not in {5, 32, 33} or monotonic() >= deadline:
                    raise
                sleep(0.05)
