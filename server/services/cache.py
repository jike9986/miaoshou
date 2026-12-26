from __future__ import annotations
import copy
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
__all__ = [
    "CacheEntry",
    "FetchResult",
    "TTLCache",
    "clear_all",
    "get_cache",
    "get_cache_names",
    "ttl_from_env",
]
def ttl_from_env(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return float(default)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return float(default)
    return value if value > 0 else float(default)
@dataclass(frozen=True)
class CacheEntry:
    key: str
    value: Any
    stored_at: float
    stored_mono: float
    ttl: float
    @property
    def age_seconds(self) -> float:
        return max(0.0, time.time() - self.stored_at)
    def is_fresh(self, now_mono: float | None = None) -> bool:
        current = time.monotonic() if now_mono is None else now_mono
        return (current - self.stored_mono) < self.ttl
@dataclass(frozen=True)
class FetchResult:
    value: Any
    cached: bool = False
    degraded: bool = False
    stale_seconds: int = 0
class TTLCache:
    def __init__(self, name: str = "default", *, max_entries: int = 256,
                 default_ttl: float = 60.0) -> None:
        self.name = name
        self.max_entries = max(1, int(max_entries))
        self.default_ttl = float(default_ttl)
        self._lock = threading.Lock()
        self._data: dict[str, CacheEntry] = {}
        self.hits = 0
        self.misses = 0
        self.stale_hits = 0
    def _peek(self, key: str, *, count: bool) -> CacheEntry | None:
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                if count:
                    self.misses += 1
                return None
            if count:
                if entry.is_fresh():
                    self.hits += 1
                else:
                    self.stale_hits += 1
            return CacheEntry(key=entry.key, value=copy.deepcopy(entry.value),
                              stored_at=entry.stored_at, stored_mono=entry.stored_mono,
                              ttl=entry.ttl)
    def lookup(self, key: str) -> CacheEntry | None:
        return self._peek(key, count=True)
    def get(self, key: str, default: Any = None) -> Any:
        entry = self.lookup(key)
        if entry is None or not entry.is_fresh():
            return default
        return entry.value
    def has(self, key: str) -> bool:
        entry = self._peek(key, count=False)
        return entry is not None and entry.is_fresh()
    def age(self, key: str) -> float | None:
        entry = self._peek(key, count=False)
        return None if entry is None else entry.age_seconds
    def set(self, key: str, value: Any, ttl: float | None = None) -> None:
        resolved = float(self.default_ttl if ttl is None else ttl)
        if resolved <= 0:
            self.delete(key)
            return
        snapshot = copy.deepcopy(value)
        with self._lock:
            self._evict_locked()
            self._data[key] = CacheEntry(key=key, value=snapshot, stored_at=time.time(),
                                         stored_mono=time.monotonic(), ttl=resolved)
    def delete(self, key: str) -> bool:
        with self._lock:
            return self._data.pop(key, None) is not None
    def clear(self) -> int:
        with self._lock:
            count = len(self._data)
            self._data.clear()
            return count
    def invalidate(self, prefix: str = "") -> int:
        with self._lock:
            if not prefix:
                count = len(self._data)
                self._data.clear()
                return count
            victims = [key for key in self._data if key.startswith(prefix)]
            for key in victims:
                self._data.pop(key, None)
            return len(victims)
    def fetch(self, key: str, load: Callable[[], Any], *, ttl: float | None = None,
              force_refresh: bool = False,
              stale_on: tuple[type[BaseException], ...] | type[BaseException] = (Exception,),
              ) -> FetchResult:
        entry = self.lookup(key)
        if entry is not None and entry.is_fresh() and not force_refresh:
            return FetchResult(value=entry.value, cached=True)
        try:
            value = load()
        except stale_on:
            if entry is None:
                raise
            return FetchResult(value=entry.value, cached=True, degraded=True,
                               stale_seconds=int(entry.age_seconds))
        self.set(key, value, ttl)
        return FetchResult(value=copy.deepcopy(value))
    def _evict_locked(self) -> None:
        if len(self._data) < self.max_entries:
            return
        now = time.monotonic()
        expired = [key for key, entry in self._data.items() if not entry.is_fresh(now)]
        for key in expired:
            self._data.pop(key, None)
        while len(self._data) >= self.max_entries:
            oldest = min(self._data, key=lambda key: self._data[key].stored_mono)
            self._data.pop(oldest, None)
    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "name": self.name,
                "entries": len(self._data),
                "maxEntries": self.max_entries,
                "hits": self.hits,
                "misses": self.misses,
                "staleHits": self.stale_hits,
            }
    def __len__(self) -> int:
        with self._lock:
            return len(self._data)
_CACHES: dict[str, TTLCache] = {}
_REGISTRY_LOCK = threading.Lock()
def get_cache(name: str, *, max_entries: int = 256,
              default_ttl: float = 60.0) -> TTLCache:
    with _REGISTRY_LOCK:
        store = _CACHES.get(name)
        if store is None:
            store = TTLCache(name, max_entries=max_entries, default_ttl=default_ttl)
            _CACHES[name] = store
        return store
def get_cache_names() -> list[str]:
    with _REGISTRY_LOCK:
        return sorted(_CACHES)
def clear_all() -> int:
    with _REGISTRY_LOCK:
        stores = list(_CACHES.values())
    return sum(store.clear() for store in stores)
