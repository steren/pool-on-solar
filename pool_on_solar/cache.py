"""Regional ephemeral cache backed by Vercel Runtime Cache with fail-open memory fallback."""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Dict, Optional, Protocol, Sequence, Tuple, Union

DASHBOARD_SNAPSHOT_CACHE_KEY = 'dashboard:snapshot'
DASHBOARD_STATUS_TAG = 'dashboard-status'
AUTOMATION_LAST_RUN_CACHE_KEY = 'automation:last-run'
TESLA_SITE_TAG = 'tesla-site'


class AppCache(Protocol):
    @property
    def backend_name(self) -> str: ...
    def get(self, key: str) -> Any: ...
    def set(
        self,
        key: str,
        value: Any,
        ttl: int,
        tags: Optional[Sequence[str]] = None,
        name: Optional[str] = None,
    ) -> None: ...
    def delete(self, key: str) -> None: ...
    def expire_tag(self, tags: Union[str, Sequence[str]]) -> None: ...


class MemoryCache:
    """Thread-safe in-memory TTL + tag cache for local dev, tests, and fail-open fallback."""

    backend_name = 'memory'

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: Dict[str, Tuple[float, Any, frozenset[str]]] = {}

    def get(self, key: str) -> Any:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires_at, value, _ = entry
            if time.time() >= expires_at:
                self._entries.pop(key, None)
                return None
            return value

    def set(
        self,
        key: str,
        value: Any,
        ttl: int,
        tags: Optional[Sequence[str]] = None,
        name: Optional[str] = None,
    ) -> None:
        del name
        if ttl <= 0:
            self.delete(key)
            return
        with self._lock:
            self._entries[key] = (time.time() + ttl, value, frozenset(tags or ()))

    def delete(self, key: str) -> None:
        with self._lock:
            self._entries.pop(key, None)

    def expire_tag(self, tags: Union[str, Sequence[str]]) -> None:
        tag_set = {tags} if isinstance(tags, str) else set(tags)
        with self._lock:
            for key in [k for k, (_, _, t) in self._entries.items() if t & tag_set]:
                self._entries.pop(key, None)


class VercelRuntimeCache:
    """Wrapper around official `vercel.cache.RuntimeCache` with fail-open memory fallback."""

    backend_name = 'vercel-runtime-cache'

    def __init__(
        self,
        namespace: str = 'pool-on-solar',
        runtime_cache: Optional[Any] = None,
    ) -> None:
        self._namespace = namespace
        self._runtime_cache = runtime_cache
        self._fallback = MemoryCache()

    def _client(self) -> Any:
        if self._runtime_cache is None:
            from vercel.cache import RuntimeCache

            self._runtime_cache = RuntimeCache(namespace=self._namespace)
        return self._runtime_cache

    def get(self, key: str) -> Any:
        try:
            return self._client().get(key)
        except Exception as err:
            print(f'Vercel Runtime Cache get({key}) fell back to memory: {err}')
            return self._fallback.get(key)

    def set(
        self,
        key: str,
        value: Any,
        ttl: int,
        tags: Optional[Sequence[str]] = None,
        name: Optional[str] = None,
    ) -> None:
        if ttl <= 0:
            self.delete(key)
            return
        options: Dict[str, Any] = {'ttl': int(ttl)}
        if tags:
            options['tags'] = list(tags)
        if name:
            options['name'] = name
        try:
            self._client().set(key, value, options)
        except Exception as err:
            print(f'Vercel Runtime Cache set({key}) fell back to memory: {err}')
            self._fallback.set(key, value, ttl=ttl, tags=tags, name=name)

    def delete(self, key: str) -> None:
        try:
            self._client().delete(key)
        except Exception as err:
            print(f'Vercel Runtime Cache delete({key}) failed: {err}')
        self._fallback.delete(key)

    def expire_tag(self, tags: Union[str, Sequence[str]]) -> None:
        normalized = tags if isinstance(tags, str) else list(tags)
        try:
            self._client().expire_tag(normalized)
        except Exception as err:
            print(f'Vercel Runtime Cache expire_tag({normalized}) failed: {err}')
        self._fallback.expire_tag(normalized)


def create_app_cache(namespace: str = 'pool-on-solar') -> AppCache:
    if os.getenv('VERCEL') or os.getenv('VERCEL_ENV'):
        return VercelRuntimeCache(namespace=namespace)
    return MemoryCache()
