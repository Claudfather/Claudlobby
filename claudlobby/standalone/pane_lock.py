"""Recipient lock shared by Python pane operations and remaining shell senders."""

import fcntl
import os
import sys
import time


def acquire(fd, wait, pid, info):
    """Lock the open file description so the caller retains it across a helper exit."""
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)

    if info:
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        record = f"pid={pid} since={since} {info}\n"
        try:
            os.ftruncate(fd, 0)
            os.pwrite(fd, record.encode("utf-8", "replace"), 0)
        except OSError:
            pass  # Failure to describe a holder does not release the lock.
    return True


if __name__ == "__main__":
    fd, wait, info = sys.argv[1:]
    sys.exit(0 if acquire(int(fd), float(wait), os.getppid(), info) else 75)
