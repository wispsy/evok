<table>
  <tr>
    <td><img src="https://raw.githubusercontent.com/wispsy/evok/main/docs/assets/evok-avatar.png" width="75" alt="" /></td>
    <td>
      <h1>evok</h1>
      <a href="https://github.com/wispsy/evok/commits/main/"><img src="https://img.shields.io/github/checks-status/wispsy/evok/main?label=CI%20%F0%9F%8D%91" alt="CI 🍑" /></a>
      <a href="https://pypi.org/project/evok/"><img src="https://img.shields.io/pypi/v/evok?label=pypi" alt="pypi" /></a>
      <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.11%2B-blue" alt="python 3.11+" /></a>
    </td>
  </tr>
</table>

> **Programmable Python package management and builds.**

Evok resolves dependencies from PyPI and declared local projects, installs
verified wheels in an isolated project environment, and builds Python
distributions through an importable API. The
[source guide](docs/cli.md#local-project-directories) covers local directories,
source distributions, and locked editable installs.

---

## Key Highlights

- **Package Index Resolution**: Selects compatible wheels from the Simple API (JSON or HTML), including transitive dependencies.
- **Project Installation**: Inspect exact wheel hashes with `ev install --dry-run`, then install into an isolated project environment.
- **User-wide Tools**: Install and upgrade isolated command-line tools with [`ev tool`](docs/cli.md#user-wide-tools).
- **Managed Python**: Install, select, and remove verified CPython runtimes with [`ev python`](docs/cli.md#managed-python-installations).
- **Virtual environments**: Create an environment with a selected CPython using [`ev venv`](docs/cli.md#ev-venv-directory).
- **Workspaces**: Use a shared lock and environment for editable local projects, select dependency groups, and build in dependency order.
- **In-Process Import Hooks**: Load modules from selected directories with scoped `sys.meta_path` hooks.
- **AST Dependency Scanner**: Compare static imports with declared dependencies.
- **Programmable Builds**: Inspect a typed project, preview its distribution files with `ev build --dry-run`, or build pure-Python wheels and sdists with [Evok Build](packages/evok-build/README.md).

---

## Quickstart

### Installation and compatibility

Evok and Evok Build run on CPython 3.11+. Release qualification covers
Linux x64, macOS arm64, and Windows x64 on Python 3.11 through 3.14.
The backend works with pip, uv, and other PEP 517 frontends. Evok depends on
the first-party backend. Neither distribution requires third-party Python
packages at runtime. A project declares its own interpreter requirement.

The [GitHub releases](https://github.com/wispsy/evok/releases) and
[GitLab releases](https://gitlab.com/wispsy/evok/-/releases) provide wheels
and source archives for these versions. To install from downloaded release
wheels, pass both files to pip from the directory where you saved them.

```sh
python -m pip install evok_build-0.2.2-py3-none-any.whl evok-0.19.0-py3-none-any.whl
ev --version
```

#### Homebrew

Install Evok via the official [Wispsy Homebrew tap](https://github.com/wispsy/homebrew-tap):

```bash
# Add the tap
brew tap wispsy/tap

# Install the CLI formula (isolated Python environment)
brew install evok
```

#### Shell installer

On macOS and Linux, install the published CLI into an isolated environment
with Python 3.11 or newer. The installer pins the published Evok
version and links `ev` and `evok` under
`~/.local/bin`. Set `PYTHON` to select another interpreter.

```sh
curl -fsSL https://raw.githubusercontent.com/wispsy/evok/main/install.sh | sh
ev --version
```

#### PyPI

These commands install the latest version available on PyPI. See the
[release guide](docs/releasing.md) for distribution and qualification details.

```bash
# Using uv (recommended)
uv tool install evok
# or
uv pip install evok

# Or via pip
python -m pip install evok
```

#### Source checkout

From the repository root, use Python 3.11–3.14 to bootstrap both packages as
editable workspace projects and install the development tools.

```sh
export PYTHONPATH=src:packages/evok-build/src
python3 -m evok install --group dev
python3 -m evok sync
python3 -m evok exec ruff check .
python3 -m evok exec -m pytest --cov=evok
python3 -m evok build --workspace
```

```powershell
$env:PYTHONPATH = 'src;packages/evok-build/src'
python -m evok install --group dev
python -m evok sync
python -m evok exec ruff check .
python -m evok exec -m pytest tests/test_install.py tests/test_run.py tests/test_wheel_install.py
python -m evok build --workspace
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

Install the quality group with `ev install --group quality` on Python 3.12
or newer. Run the same Core v2 lint check used for Evok:

```sh
ev exec peaches lint --isolated --profile wispsy-core-v2 --target-version 3.11 \
  src packages/evok-build/src tests pyproject.toml packages/evok-build/pyproject.toml
```

Run `ev exec python scripts/qualify_peaches.py dist/quality` to collect the
syntax, lint, architecture, and advice reports. The broad Ruff audit and
pytest comparisons are independent qualification tools. The
[release guide](docs/releasing.md) describes their coverage.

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

- [Evok Build](docs/evok-build.md)
- [System Architecture](docs/architecture.md)
- [Release qualification](docs/releasing.md)
- [CLI Reference](docs/cli.md)
- [Python API Reference](docs/api.md)
- [Native installer benchmarks](docs/benchmarks.md)
- [Implementation Plan](IMPLEMENTATION_PLAN.md)

---

## License

MIT License.
