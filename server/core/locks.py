from __future__ import annotations
import contextlib
import threading
from collections.abc import Iterable, Iterator
from core import errors
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()
_HELD_ATTR = "core.locks.held"
_HOOKED_ATTR = "core.locks.hooked"
def lock_of(key: str) -> threading.Lock:
    text = str(key)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(text)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[text] = lock
        return lock
def _release_session_locks(db) -> None:  # noqa: ANN001
    held = db.info.pop(_HELD_ATTR, None) or {}
    for lock in reversed(list(held.values())):
        lock.release()
def _install_hook(db) -> None:  # noqa: ANN001
    if db.info.get(_HOOKED_ATTR):
        return
    from sqlalchemy import event
    def _on_end(session, transaction) -> None:  # noqa: ANN001
        if transaction.parent is None and not session.in_transaction():
            _release_session_locks(session)
    event.listen(db, "after_transaction_end", _on_end)
    db.info[_HOOKED_ATTR] = True
def _hold_for_session(db, keys: Iterable[str], *, blocking: bool,  # noqa: ANN001
                      busy_message: str,
                      busy_details: dict | None) -> None:
    held: dict[str, threading.Lock] = db.info.setdefault(_HELD_ATTR, {})
    mine: list[threading.Lock] = []
    for key in sorted({str(key) for key in keys if str(key)}):
        if key in held:
            continue
        lock = lock_of(key)
        if not lock.acquire(blocking=blocking):
            for got in reversed(mine):
                got.release()
            details = dict(busy_details or {})
            details.setdefault("busyKey", key)
            raise errors.busy(busy_message, **details)
        held[key] = lock
        mine.append(lock)
    _install_hook(db)
    if not db.in_transaction():
        db.begin()
@contextlib.contextmanager
def session_lock(db, keys: Iterable[str], *, blocking: bool = True,  # noqa: ANN001
                 busy_message: str = "这件事正在被处理，请稍后重试",
                 busy_details: dict | None = None) -> Iterator[None]:
    _hold_for_session(db, keys, blocking=blocking, busy_message=busy_message,
                      busy_details=busy_details)
    yield
def hold_for_session(db, keys: Iterable[str], *, blocking: bool = True,  # noqa: ANN001
                     busy_message: str = "这件事正在被处理，请稍后重试",
                     busy_details: dict | None = None) -> None:
    _hold_for_session(db, keys, blocking=blocking, busy_message=busy_message,
                      busy_details=busy_details)
