# Evok (`ev`)

[![CI](https://github.com/wispsy/evok/actions/workflows/ci.yml/badge.svg)](https://github.com/wispsy/evok/actions/workflows/ci.yml)
[![Python Version](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://python.org)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

> **Programmable Python package management and builds.**

Evok resolves dependencies from PyPI, installs verified wheels in an isolated
project environment, and previews and builds Python distributions through an
importable API. The initial installer supports [universal Python wheels](docs/cli.md#ev-resolve-requirements).

---

## Key Highlights

- **Package Index Resolution**: Selects compatible wheels from the JSON Simple API, including transitive dependencies.
- **Project Installation**: Inspect exact wheel hashes with `ev install --dry-run`, then install into `.evok/venv`.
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

Evok runs on Python 3.12+ on Linux and macOS. Building Evok uses the published
`evok-build==0.1.0`. Project installation uses the interpreter's bundled pip to
install the wheels Evok selects. See [release qualification](docs/releasing.md)
for the artifact checks.

```bash
# Using uv (recommended)
uv tool install evok
# or
uv pip install evok

# Or via pip
pip install evok
```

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
- [Performance & Bottleneck Analysis](docs/benchmarks.md)
- [Implementation Plan](IMPLEMENTATION_PLAN.md)

---

## License

MIT License.
