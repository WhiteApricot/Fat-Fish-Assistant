"""Linux process priority for background tools launched by the foreground host."""

import sys


class ProcessCleanupUnconfirmed(RuntimeError):
    """The tool supervisor could not prove all child processes stopped."""


# Run in a fresh child to avoid preexec_fn in the threaded FFA host. exec
# preserves the process ID, stdio and the process group owned by the caller.
_LINUX_LOW_PRIORITY = (
    "import os, resource, sys; "
    "current = os.nice(0); "
    "os.nice(max(0, 10 - current)); "
    "resource.setrlimit(resource.RLIMIT_CORE, (0, 0)); "
    "os.execvpe(sys.argv[1], sys.argv[1:], os.environ)"
)


def background_argv(argv):
    if sys.platform.startswith("linux"):
        return (sys.executable, "-I", "-c", _LINUX_LOW_PRIORITY, *argv)
    return tuple(argv)
