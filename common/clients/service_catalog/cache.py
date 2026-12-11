"""Last-known-good catalog values. The owning client holds the lock."""

from copy import deepcopy
from dataclasses import dataclass


class CatalogUnavailable(RuntimeError):
    """No valid catalog value remains; dependent operations must return HTTP 503."""


@dataclass
class CacheEntry:
    value: object
    saved_at: float


class CatalogCache:
    def __init__(self, clock):
        self.clock = clock
        self.ttl_s = 30
        self.max_stale_s = 300
        self.entries: dict[str, CacheEntry] = {}
        self.failed_keys: set[str] = set()

    def fresh(self, key):
        entry = self.entries.get(key)
        if entry is not None and self.clock() - entry.saved_at < self.ttl_s:
            return deepcopy(entry.value)
        return None

    def remember(self, key, value):
        self.entries[key] = CacheEntry(deepcopy(value), self.clock())
        self.failed_keys.discard(key)

    def fallback(self, key):
        self.failed_keys.add(key)
        entry = self.entries.get(key)
        if entry is None or self.clock() - entry.saved_at >= self.max_stale_s:
            raise CatalogUnavailable("No usable cached catalog value remains") from None
        return deepcopy(entry.value)

    def status_for(self, key):
        entry = self.entries.get(key)
        if entry is None or self.clock() - entry.saved_at >= self.max_stale_s:
            return "unavailable"
        return "degraded" if key in self.failed_keys else "healthy"

    @property
    def status(self):
        for key in self.failed_keys:
            if key not in self.entries:
                return "unavailable"
        for entry in self.entries.values():
            if self.clock() - entry.saved_at >= self.max_stale_s:
                return "unavailable"
        return "degraded" if self.failed_keys else "healthy"
