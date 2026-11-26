"""Typed private services with scoped, concurrency-safe dependency injection.

Importing this module never constructs a Store or starts the private app.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Iterator
from uuid import uuid4

from starlette.types import ASGIApp, Receive, Scope, Send

if TYPE_CHECKING:
    from fastapi import FastAPI
    from .runner import ExperimentRunner
    from .stats import ApiStats
    from .store import Store


def _identity() -> str:
    return uuid4().hex


@dataclass(frozen=True)
class ApplicationServices:
    """One private application's concrete services and cache identity."""

    store: Store
    runner: ExperimentRunner
    stats: ApiStats
    repo_dir: Path
    identity: str = field(default_factory=_identity)


@dataclass(frozen=True)
class CacheNamespace:
    store: object | None
    version: int
    identity: str | None = None


@dataclass(frozen=True)
class _BindingState:
    store: Store | None = None
    runner: ExperimentRunner | None = None
    stats: ApiStats | None = None
    repo_dir: Path | None = None
    identity: str = field(default_factory=_identity)

    @classmethod
    def from_services(cls, services: ApplicationServices) -> _BindingState:
        return cls(services.store, services.runner, services.stats, services.repo_dir, services.identity)


class ServiceBindings:
    """Stable route lookup; partial overrides are isolated to the current context.

    AnyIO propagates the context into synchronous FastAPI workers. An ASGI
    scope captures a complete application binding, so reconfiguration cannot
    change dependencies halfway through an in-flight request.
    """
    def __init__(self) -> None:
        self._defaults = _BindingState()
        self._override: ContextVar[_BindingState | None] = ContextVar("lab_service_override", default=None)
        self._scope_context: ContextVar[_BindingState | None] = ContextVar("lab_service_scope", default=None)

    def _current(self) -> _BindingState:
        return self._override.get() or self._scope_context.get() or self._defaults

    def configure(self, services: ApplicationServices) -> None:
        self._defaults = _BindingState.from_services(services)

    @property
    def store(self) -> Store:
        value = self._current().store
        if value is None:
            raise RuntimeError("Store dependency is not initialized")
        return value

    @property
    def runner(self) -> ExperimentRunner:
        value = self._current().runner
        if value is None:
            raise RuntimeError("Runner dependency is not initialized")
        return value

    @property
    def stats(self) -> ApiStats:
        value = self._current().stats
        if value is None:
            raise RuntimeError("Stats dependency is not initialized")
        return value

    @property
    def repo_dir(self) -> Path:
        value = self._current().repo_dir
        if value is None:
            raise RuntimeError("Repository dependency is not initialized")
        return value

    @property
    def identity(self) -> str:
        return self._current().identity

    @property
    def optional_store(self) -> Store | None:
        """Only startup-safe enrichment/cache helpers should need this probe."""
        return self._current().store

    def services(self) -> ApplicationServices:
        return ApplicationServices(self.store, self.runner, self.stats, self.repo_dir, self.identity)

    def cache_namespace(self) -> CacheNamespace:
        store = self.optional_store
        return CacheNamespace(store, store.version if store is not None else 0, self.identity)

    @contextmanager
    def override(
        self, *, store: Store | None = None, runner: ExperimentRunner | None = None,
        stats: ApiStats | None = None, repo_dir: Path | None = None,
    ) -> Iterator[None]:
        """Inject partial test/integration services through the production lookup."""
        previous = self._current()
        state = _BindingState(
            previous.store if store is None else store,
            previous.runner if runner is None else runner,
            previous.stats if stats is None else stats,
            previous.repo_dir if repo_dir is None else repo_dir,
        )
        token = self._override.set(state)
        try:
            yield
        finally:
            self._override.reset(token)

    @contextmanager
    def scope(self, services: ApplicationServices) -> Iterator[None]:
        # Scope and explicit override contexts are distinct: nested ASGI apps
        # acquire their own services, while deliberate caller overrides win.
        token = self._scope_context.set(_BindingState.from_services(services))
        try:
            yield
        finally:
            self._scope_context.reset(token)


bindings = ServiceBindings()


class ServiceScopeMiddleware:
    def __init__(self, app: ASGIApp, services: ApplicationServices) -> None:
        self.app = app
        self.services = services

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        with bindings.scope(self.services):
            await self.app(scope, receive, send)


def bind_services(app: FastAPI, services: ApplicationServices) -> None:
    """Give each app/lifespan/request an explicit immutable dependency scope."""
    app.add_middleware(ServiceScopeMiddleware, services=services)
