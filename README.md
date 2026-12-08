# Evok (`ev`)

[![CI](https://github.com/wispsy/evok/actions/workflows/ci.yml/badge.svg)](https://github.com/wispsy/evok/actions/workflows/ci.yml)
[![Python Version](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://python.org)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

> **Programmable Python package management and builds.**

Evok resolves dependencies from PyPI and declared local projects, installs
verified wheels in an isolated project environment, and builds Python
distributions through an importable API. The
[source guide](docs/cli.md#local-project-directories) covers local directories,
source distributions, and locked editable installs.

---

## Key Highlights

- **Package Index Resolution**: Selects compatible wheels from the JSON Simple API, including transitive dependencies.
- **Project Installation**: Inspect exact wheel hashes with `ev install --dry-run`, then install into `.evok/venv`.
- **Workspaces**: Use a shared lock and environment for editable local projects, select dependency groups, and build in dependency order.
- **In-Process Import Hooks**: Load modules from selected directories with scoped `sys.meta_path` hooks.
- **AST Dependency Scanner**: Compare static imports with declared dependencies.
- **Programmable Builds**: Inspect a typed project, preview its distribution files with `ev build --dry-run`, or build pure-Python wheels and sdists with [Evok Build](packages/evok-build/README.md).

---

## Quickstart

### Installation

Evok offers multiple installation channels: Homebrew tap, PyPI (`uv`/`pip`), or source.

#### Option 1: Homebrew Tap (`wispsy/homebrew-tap`)

Install Evok via the official [Wispsy Homebrew tap](https://github.com/wispsy/homebrew-tap):

```bash
# Add the tap
brew tap wispsy/tap

# Install the CLI formula (isolated Python environment)
brew install evok
```

#### Option 2: PyPI (`uv` / `pip`)

Evok runs on Python 3.12+ on Linux and macOS. Both distributions build with
the checked-in Evok Build backend. Evok installs project wheels with its native installer.
See [release qualification](docs/releasing.md)
for the artifact checks.

```bash
# Using uv (recommended)
uv tool install evok
# or
uv pip install evok

# Or via pip
pip install evok
```

#### Option 3: Source checkout

From the repository root, use Python 3.12–3.14 to bootstrap both packages as
editable workspace projects and install the development tools.

```sh
PYTHONPATH=src:packages/evok-build/src python3 -m evok install --group dev
.evok/venv/bin/ev sync
.evok/venv/bin/ruff check .
.evok/venv/bin/python -m pytest --cov=evok
.evok/venv/bin/ev workspace graph --build
.evok/venv/bin/ev build --workspace
```

Linux x86-64 CI uses the pinned external wheels under `.github/locks/`.
Refresh these selections with `PYTHONPATH=src:packages/evok-build/src python3
scripts/refresh_ci_locks.py` when updating development dependencies. uv and
pip also install the built distributions in independent qualification jobs.

Use [the workspace CLI guide](docs/cli.md#ev-workspace-graph-directory) to
declare members in another repository.

### Command-Line Usage (`ev` / `evok`)

```bash
# Display version
ev --version

# Initialize a new project
ev init my-app

# Resolve packages or install dependencies declared by a project
ev resolve 'rich>=13'
ev install my-app
ev sync my-app

# Inspect AST imports and compare with pyproject.toml
ev scan

# Review declarations without observed static imports
ev prune

# Build standard wheel, sdist, and standalone zipapp
ev build --zipapp

# Run a script with its project's locked dependencies
ev run script.py

# Check platform reflink support and runtime info
ev info
```

---

## Contributor quality checks

For contributor quality checks, run `ev install --group quality` and
`ev exec -m peaches check src tests packages/evok-build/src`. To produce the
same syntax, lint, architecture, and advice reports as CI, run
`ev exec python scripts/qualify_peaches.py dist/quality`.
CI requires Peaches syntax verification on Python 3.12, 3.13, and 3.14. Each
job checks malformed source, compile-only errors, and grammar that varies by
interpreter version. The Python 3.12 job also collects advisory lint,
architecture, and advice reports. Ruff and pytest with coverage provide
the independent gates.

## Programmatic Python API

Evok is built as a first-class Python library:

```python
from evok import Environment, InMemoryProvider, Resolver

# 1. Dependency Resolution
provider = InMemoryProvider(
    {
        "httpx": {"0.27.0": ["httpcore>=1.0.0"]},
        "httpcore": {"1.0.5": []},
    }
)
resolver = Resolver(provider=provider)
graph = resolver.resolve(["httpx>=0.24.0"])
print(graph.get("httpx").version)  # 0.27.0

# 2. Ephemeral Zero-Venv Execution
with Environment.ephemeral(graph) as env:
    mod = env.import_module("httpx")
```

---

## Documentation

- [System Architecture](docs/architecture.md)
- [CLI Reference](docs/cli.md)
- [Python API Reference](docs/api.md)
- [Native installer benchmarks](docs/benchmarks.md)
- [Implementation Plan](IMPLEMENTATION_PLAN.md)

---

## License

MIT License.
