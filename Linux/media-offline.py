#!/usr/bin/python3 -I
"""Unprivileged x86-64 Linux offline FFmpeg launcher for a static pinned executable."""

import ctypes as c
import errno
import os
from pathlib import Path
import platform
import resource
import stat
import sys


def checked(value):
    if value < 0:
        raise PermissionError("Media isolation unavailable")
    return value


def restrict_files(binary, scratch):
    libc = c.CDLL(None)
    # Linux x86-64 landlock_create_ruleset, add_rule, restrict_self.
    abi = checked(libc.syscall(444, None, 0, 1))
    if abi < 3:
        raise PermissionError("Landlock ABI 3 or newer required")
    # All filesystem rights through ABI 3 (including REFER and TRUNCATE).
    handled = (1 << 15) - 1
    if abi >= 5:
        handled |= 1 << 15  # IOCTL_DEV
    mask = c.c_uint64(handled)
    rules = checked(libc.syscall(444, c.byref(mask), c.sizeof(mask), 0))

    class PathRule(c.Structure):
        _pack_ = 1
        _fields_ = [("rights", c.c_uint64), ("parent", c.c_int32)]

    # Execute/read the pinned program. Read/write/create regular scratch files only.
    for path, rights in ((binary, 0b101), (scratch, 0b1110 | (1 << 8) | (1 << 14))):
        fd = os.open(path, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
        checked(libc.syscall(445, rules, 1, c.byref(PathRule(rights, fd)), 0))
        os.close(fd)
    checked(libc.prctl(38, 1, 0, 0, 0))  # PR_SET_NO_NEW_PRIVS
    checked(libc.syscall(446, rules, 0))
    os.close(rules)


def restrict_calls(lib):
    lib.seccomp_init.restype = c.c_void_p
    deny = 0x00050000  # SCMP_ACT_ERRNO
    allow = 0x7fff0000  # SCMP_ACT_ALLOW
    ctx = c.c_void_p(lib.seccomp_init(deny | errno.EPERM))
    if not ctx.value:
        raise PermissionError("seccomp initialization failed")

    def number(name):
        return checked(lib.seccomp_syscall_resolve_name(name.encode("ascii")))

    for name in """
        read write readv writev pread64 pwrite64 lseek openat close fcntl fstat
        newfstatat statx readlink readlinkat access faccessat getcwd ftruncate
        brk mmap mprotect munmap mremap madvise arch_prctl set_tid_address
        set_robust_list rseq getrandom prlimit64 sched_getaffinity sched_yield
        getpid gettid getuid geteuid getgid getegid uname sysinfo getrusage
        clock_gettime clock_nanosleep nanosleep gettimeofday futex rt_sigaction
        rt_sigprocmask rt_sigreturn sigaltstack poll ppoll dup dup2 dup3
        execve exit exit_group
    """.split():
        checked(lib.seccomp_rule_add(ctx, allow, number(name), 0))

    class Compare(c.Structure):
        _fields_ = [("index", c.c_uint), ("op", c.c_int), ("mask", c.c_uint64), ("value", c.c_uint64)]

    # glibc uses clone after ENOSYS on clone3. Only same-thread-group clones.
    checked(lib.seccomp_rule_add(ctx, deny | errno.ENOSYS, number("clone3"), 0))
    thread = Compare(0, 7, 0x10000, 0x10000)  # SCMP_CMP_MASKED_EQ, CLONE_THREAD
    checked(lib.seccomp_rule_add_array(ctx, allow, number("clone"), 1, c.byref(thread)))
    checked(lib.seccomp_load(ctx))


def main():
    if platform.machine() != "x86_64" or not os.geteuid():
        raise PermissionError("Requires a non-root Linux x86-64 service user")
    binary = Path(os.environ["FFA_BILI_MEDIA_FFMPEG"])
    scratch = Path(os.environ["FFA_BILI_MEDIA_SCRATCH"])
    meta = scratch.lstat()
    if (binary.resolve(strict=True) != binary or not binary.is_file() or
            scratch.resolve(strict=True) != scratch or not scratch.name.startswith("ffa-bili-media-") or
            scratch.is_relative_to("/tmp") or scratch.is_relative_to("/var/tmp") or
            not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.geteuid() or meta.st_mode & 0o077):
        raise PermissionError("Unsafe media workspace")
    os.chdir(scratch)
    with open("/dev/null", "rb") as empty:
        os.dup2(empty.fileno(), 0)
    os.closerange(3, os.sysconf("SC_OPEN_MAX"))
    os.umask(0o077)
    for key, cap in ((resource.RLIMIT_CORE, 0), (resource.RLIMIT_FSIZE, 16 << 20),
                     (resource.RLIMIT_CPU, 6), (resource.RLIMIT_AS, 512 << 20)):
        limit = resource.getrlimit(key)[1]
        value = cap if limit == resource.RLIM_INFINITY else min(limit, cap)
        resource.setrlimit(key, (value, value))
    # Load the filter library before revoking access to the system filesystem.
    library = c.CDLL("libseccomp.so.2")
    restrict_files(binary, scratch)
    restrict_calls(library)
    os.execve(binary, [str(binary), "-nostdin", "-protocol_whitelist", "file,pipe",
                       "-threads", "1", "-filter_threads", "1", *sys.argv[1:]], {})


if __name__ == "__main__":
    main()
