"""Advisory lock shared by MusicVault CLI writers and the migration entry point.

Single lock-ownership contract:
- ``database_lock(path)`` always opens a fresh file descriptor on ``canonical_lock_path(path)``
  and takes a real non-blocking OS exclusive ``flock(LOCK_EX | LOCK_NB)``. Because each call
  creates an independent open file description, competing calls (including another process,
  another thread, a forked child, or an unowned nested call) fail immediately with
  ``RuntimeError("Another MusicVault process holds the database lock.")``.
- ``database_lock(path, register_owner=True)`` (used by the outer CLI entrypoint in
  ``musicvault.__main__`` and by ``ensure_database_lock`` when acquiring on behalf of a direct
  caller) additionally records ownership for ``(os.getpid(), threading.get_ident(), lock_path)``
  while the OS lock file descriptor remains open, clearing it before closing the descriptor.
- ``ensure_database_lock(path)`` reuses an active owned lock held by the *same* process and
  thread for the *same* canonical lock path without opening a competing file descriptor or
  releasing the outer lock early; otherwise it acquires a real OS lock via
  ``database_lock(path, register_owner=True)``.
- ``is_database_lock_owned(path)`` reports whether the current process and thread already owns
  the lock for ``path`` (used by CLI wrappers delegating to core executors with
  ``use_database_lock``).
- Lock files are never unlinked, preserving ``flock`` inode identity across processes.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import threading
from typing import Dict, Iterator, Optional, Tuple, Union

PathLike = Union[Path, str]

_OWNER_GUARD = threading.Lock()
_OWNED_LOCKS: Dict[Tuple[int, int, str], int] = {}


def _reset_after_fork() -> None:
    """Drop parent ownership records and close inherited lock fds in a forked child.

    Closing the child's duplicated fd (without ``LOCK_UN``) keeps the parent's OS ``flock``
    intact while preventing the child from leaking the parent's lock after the parent exits, and
    ensuring any lock acquisition attempt in the child contends against the parent's lock.
    """
    global _OWNER_GUARD
    inherited_fds = list(_OWNED_LOCKS.values())
    _OWNER_GUARD = threading.Lock()
    _OWNED_LOCKS.clear()
    for fd in inherited_fds:
        try:
            os.close(fd)
        except OSError:
            pass


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)


def canonical_lock_path(path: PathLike) -> Path:
    """Return the canonical ``.lock`` path for a database path (resolving symlinks/aliases)."""
    return Path(path).resolve().with_suffix(".lock").resolve()


def _owner_key(lock_path: Path) -> Tuple[int, int, str]:
    return (os.getpid(), threading.get_ident(), str(lock_path))


def is_database_lock_owned(path: PathLike) -> bool:
    """Return True iff the current process and thread owns the active OS lock for ``path``."""
    key = _owner_key(canonical_lock_path(path))
    with _OWNER_GUARD:
        return key in _OWNED_LOCKS


@contextmanager
def database_lock(path: PathLike, *, register_owner: bool = False) -> Iterator[None]:
    """Acquire an exclusive non-blocking OS ``flock`` on ``canonical_lock_path(path)``."""
    lock_path = canonical_lock_path(path)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(lock_path, flags, 0o600)
    registered_key: Optional[Tuple[int, int, str]] = None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another MusicVault process holds the database lock.") from exc
        if register_owner:
            key = _owner_key(lock_path)
            with _OWNER_GUARD:
                _OWNED_LOCKS[key] = fd
                registered_key = key
        yield
    finally:
        try:
            if registered_key is not None:
                with _OWNER_GUARD:
                    if _OWNED_LOCKS.get(registered_key) == fd:
                        del _OWNED_LOCKS[registered_key]
        finally:
            os.close(fd)


@contextmanager
def ensure_database_lock(path: PathLike) -> Iterator[None]:
    """Hold the exclusive OS database lock, reusing an outer owned lock in the same process+thread."""
    if is_database_lock_owned(path):
        yield
        return
    with database_lock(path, register_owner=True):
        yield
