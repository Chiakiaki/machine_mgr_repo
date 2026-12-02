"""Single-scheduler lock (flock, non-blocking)."""

from __future__ import annotations

import fcntl
import os
import time
from contextlib import contextmanager
from pathlib import Path


class QueueLocked(RuntimeError):
    """Another scheduler already holds the queue."""


@contextmanager
def scheduler_lock(path: Path, *, label: bool = True):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.seek(0)
            holder = handle.read().strip() or "another process"
            raise QueueLocked(
                f"a queue scheduler is already running ({holder}). "
                f"Stop it first; the lock lives at {path}"
            ) from None
        if label:
            handle.seek(0)
            handle.truncate()
            handle.write(f"pid {os.getpid()}\n")
            handle.flush()
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


@contextmanager
def mutation_lock(path: Path, timeout: float = 10.0):
    """Serialize queue writers among themselves.

    The scheduler lock cannot do this job on its own: a mutation must *fail*
    immediately when a scheduler drains, but must *wait* for a sibling writer
    that will release in milliseconds. Waiting is bounded; the scheduler never
    releases, so it is handled separately by the scheduler lock.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+")
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise QueueLocked(
                        f"another queue command is still writing ({path})") from None
                time.sleep(0.05)
        handle.seek(0)
        handle.truncate()
        handle.write(f"mut {os.getpid()}\n")
        handle.flush()
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()
