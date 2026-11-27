"""Bounded response cache, scoped to the active Store and its version.

Concurrent misses share one Future. Followers own that Future until completion,
so clearing or reinitializing the cache cannot strand them or let an old leader
publish into a new generation. Completed flights need no cleanup threads.
"""
from __future__ import annotations

import hashlib
import threading
from collections.abc import Callable, Hashable
from concurrent.futures import Future
from functools import wraps
from typing import ParamSpec, TypeVar, cast

from .app_services import CacheNamespace

_P = ParamSpec("_P")
_R = TypeVar("_R")
_CacheKey = tuple[int, object, Hashable, int]

_cache: dict[_CacheKey, object] = {}
_inflight: dict[_CacheKey, Future[object]] = {}
_lock = threading.Lock()
_MAX = 64
_generation = 0
_active_store: object | None = None
_active_identity: str | None = None


def _clear_locked() -> None:
    global _generation
    _generation += 1
    _cache.clear()
    _inflight.clear()


def clear() -> None:
    """Retire cached values and flights; existing callers still finish normally."""
    with _lock:
        _clear_locked()


def size() -> int:
    with _lock:
        return len(_cache)


def _namespace() -> CacheNamespace:
    # Local import keeps route imports independent of private app startup.
    from . import deps

    return deps.cache_namespace()


def store_generation_token() -> str:
    """Shared opaque generation for compatible projections of one Store.

    The binding identity changes across process/service lifetimes, while the
    version covers every renderable idea and experiment change.
    """
    from .app_services import bindings
    value = f"{bindings.identity}:{bindings.store.version}"
    return hashlib.blake2b(value.encode(), digest_size=12).hexdigest()


def cached_response(
    key_fn: Callable[_P, Hashable],
) -> Callable[[Callable[_P, _R]], Callable[_P, _R]]:
    """Coalesce synchronous calls while preserving their full typed signature.

    The result is shared with callers and must not be mutated. Distinct
    decorated functions never collide, even when they have the same name.
    """
    def decorate(fn: Callable[_P, _R]) -> Callable[_P, _R]:
        endpoint = object()

        @wraps(fn)
        def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            global _active_store, _active_identity
            arguments = key_fn(*args, **kwargs)
            with _lock:
                namespace = _namespace()
                if namespace.store is not _active_store or namespace.identity != _active_identity:
                    _clear_locked()
                    _active_store = namespace.store
                    _active_identity = namespace.identity
                generation = _generation
                key = (generation, endpoint, arguments, namespace.version)
                if key in _cache:
                    # A unique endpoint token ties each heterogeneous entry to
                    # this wrapper's return type; only this fn can populate it.
                    return cast(_R, _cache[key])
                future = _inflight.get(key)
                leader = future is None
                if future is None:
                    future = Future()
                    _inflight[key] = future

            if not leader:
                return cast(_R, future.result())

            try:
                result = fn(*args, **kwargs)
            except BaseException as exc:
                with _lock:
                    if _inflight.get(key) is future:
                        del _inflight[key]
                future.set_exception(exc)
                raise

            with _lock:
                if generation == _generation:
                    if len(_cache) >= _MAX:
                        del _cache[next(iter(_cache))]
                    _cache[key] = result
                    if _inflight.get(key) is future:
                        del _inflight[key]
            # Future callbacks, if any, run outside the cache lock.
            future.set_result(result)
            return result

        return wrapper
    return decorate
