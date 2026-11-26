# Contributor checks

From the repository root on Linux, use Git, Python 3.10 or newer, Node 24 and uv. CI uses uv 0.12.10 and tests Python 3.10 and 3.14.

```bash
uv sync --locked --group dev
uv run --no-sync pytest -q
uv run --no-sync mypy
npm ci --prefix dashboard
(cd dashboard && npx tsc --noEmit)
node --test tests/*.test.mjs dashboard/src/lib/ot.test.ts
```

`uv sync --locked` checks that `pyproject.toml` and `uv.lock` agree. When you change dependencies, run `uv lock` and review the lockfile. Use `uv sync --locked --no-dev` to check a runtime-only installation. Declare a runtime dependency whenever application code imports its package directly.

## Python tests

Run pytest from the project root so it collects both `unittest.TestCase` and pytest-style tests. The suite uses pytest’s built-in support for subtests.

The session bootstrap in `tests/conftest.py` creates a disposable project, state directory, home and configuration directory before collection imports the server. Use synthetic records and temporary project paths for new tests. When testing an endpoint with a custom store or runner, inject it through `bindings.override(...)`. Any fixture that clears the environment and then calls user-setting discovery should retain the temporary home and configuration paths.

## Type checks

Mypy checks the shipped Python modules under `the_lab`, including bodies of functions with unannotated signatures. Stricter checks apply to application services, caching, browser security, local access, client data publication and projection, JSON persistence, and the public demo. The module list and flags live in `pyproject.toml`.

At JSON boundaries, validate incoming values before treating them as application records. Use a concrete type such as a `TypedDict` when a producer and its callers share a known schema.

TypeScript runs in strict mode for the dashboard. CI packages the built dashboard into the Python distribution and tests both CLI entry points from a clean wheel installation. The wheel ships a `py.typed` marker. A separate consumer imports the installed package and type-checks against its annotations.
