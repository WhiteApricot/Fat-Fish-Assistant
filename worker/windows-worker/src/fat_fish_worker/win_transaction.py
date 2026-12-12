"""Compare and overwrite a local Windows file through one native transaction."""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes as w
import os

from .policy import WorkError

INVALID_HANDLE = ctypes.c_void_p(-1).value
FILE_SHARE_READ = 1
GENERIC_READ_WRITE = 0xC0000000
OPEN_EXISTING = 3
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000


def _file_error(error):
    if error in (2, 3):
        return WorkError("target_changed")
    if error in (5, 19):
        return WorkError("permission_denied")
    if error in (32, 33, 6800):
        return WorkError("target_busy")
    return WorkError("overwrite_unavailable")


@contextmanager
def overwrite_transaction(path):
    if os.name != "nt":
        raise WorkError("overwrite_unavailable")
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    ktm = ctypes.WinDLL("ktmw32", use_last_error=True)
    close = kernel.CloseHandle
    close.argtypes, close.restype = (w.HANDLE,), w.BOOL
    create = ktm.CreateTransaction
    create.argtypes = (ctypes.c_void_p, ctypes.c_void_p, w.DWORD, w.DWORD, w.DWORD, w.DWORD, w.LPWSTR)
    create.restype = w.HANDLE
    open_file = kernel.CreateFileTransactedW
    open_file.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p, w.DWORD, w.DWORD,
                          w.HANDLE, w.HANDLE, ctypes.c_void_p, ctypes.c_void_p)
    open_file.restype = w.HANDLE
    commit, rollback = ktm.CommitTransaction, ktm.RollbackTransaction
    commit.argtypes, commit.restype = (w.HANDLE,), w.BOOL
    rollback.argtypes, rollback.restype = (w.HANDLE,), w.BOOL

    transaction = create(None, None, 0, 0, 0, 0, None)
    if transaction in (None, INVALID_HANDLE):
        raise WorkError("overwrite_unavailable")
    committed = False
    try:
        handle = open_file(str(path), GENERIC_READ_WRITE, FILE_SHARE_READ, None,
                           OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT, None, transaction, None, None)
        if handle in (None, INVALID_HANDLE):
            raise _file_error(ctypes.get_last_error())
        try:
            descriptor = msvcrt.open_osfhandle(handle, os.O_BINARY | os.O_RDWR)
        except BaseException:
            close(handle)
            raise

        with os.fdopen(descriptor, "r+b") as stream:
            def finish(authorized):
                nonlocal committed
                stream.close()
                if not authorized():
                    raise WorkError("permission_denied")
                if not commit(transaction):
                    raise _file_error(ctypes.get_last_error())
                committed = True

            yield stream, finish
    finally:
        if not committed:
            rollback(transaction)
        close(transaction)
