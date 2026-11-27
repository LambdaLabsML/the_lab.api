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

### Branch coverage

Coverage is an opt-in development tool. After `uv sync --locked --group dev`, run the complete suite from the repository root:

```bash
uv run --no-sync coverage erase
uv run --no-sync coverage run -m pytest -q
uv run --no-sync coverage combine
uv run --no-sync coverage report
uv run --no-sync coverage json
uv run --no-sync coverage html
```

Reports and raw data stay under `.pytest_cache/coverage/`. Open `html/index.html` there for missing statements and branch destinations, or inspect `coverage.json` for separate statement and branch totals. The terminal's `Cover` percentage combines statements and branch destinations. Compare the same Python version and full-suite command across revisions.

Coverage measures shipped Python modules under `the_lab`, including unimported modules, and omits only the generated artifact tree excluded from packaging. Python subprocesses using the same interpreter environment contribute parallel data files that `coverage combine` merges. Children that replace their environment or interpreter, or are forcibly killed before saving data, can be absent. Ordinary `pytest` runs do not enable coverage.

After a successful Python 3.10 suite, CI uploads HTML and JSON in the `python-coverage-3.10` artifact. The other Python environment runs the ordinary suite. Reports expose gaps without a project-wide threshold. Coverage.py is locked in the development group and absent from runtime-only installs.

## Type checks

Mypy checks the shipped Python modules under `the_lab`, including bodies of functions with unannotated signatures. The experiment filter language, queue allocator, and scheduling requirements have strict checks, as do application services, caching, browser security, local access, client data publication and projection, JSON persistence, and the public demo. The module list and flags live in `pyproject.toml`.

At JSON boundaries, validate incoming values before treating them as application records. Use a concrete type such as a `TypedDict` when a producer and its callers share a known schema.

TypeScript runs in strict mode for the dashboard. CI packages the built dashboard into the Python distribution and tests both CLI entry points from a clean wheel installation. The wheel ships a `py.typed` marker. A separate consumer imports the installed package and type-checks against its annotations.
