"""A single window for each account.

Two windows would share the same database of the analysis, the same Docker containers to stop and the
same destination. The lock is held by the kernel (flock): it disappears with the program, even when it
is killed, and a restart of the application (exec) releases it too. Nothing to clean up after a crash.
"""
import errno
import fcntl
import os
from pathlib import Path


def acquire(path):
    """Descriptor to keep open while the program runs, or None when another window holds the lock.

    Raises OSError when this place cannot carry a lock (read-only folder, some network homes).
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Not inherited: neither a command started by the program nor its restart keeps the lock.
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(descriptor)
        if exc.errno in (errno.EWOULDBLOCK, errno.EACCES):
            return None
        raise
    return descriptor
