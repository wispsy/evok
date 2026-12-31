<table>
  <tr>
    <td><img src="https://raw.githubusercontent.com/wispsy/evok/main/docs/assets/evok-build-avatar.png" width="75" alt="" /></td>
    <td>
      <h1>evok-build</h1>
      <a href="https://github.com/wispsy/evok/commits/main/"><img src="https://img.shields.io/github/checks-status/wispsy/evok/main?label=CI%20%F0%9F%8D%91" alt="CI 🍑" /></a>
      <a href="https://pypi.org/project/evok-build/"><img src="https://img.shields.io/pypi/v/evok-build?label=pypi" alt="pypi" /></a>
      <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.11%2B-blue" alt="python 3.11+" /></a>
    </td>
  </tr>
</table>

Evok Build is a Python build backend with an importable build plan. It creates
pure-Python wheels and source distributions through standard PEP 517 frontends.
PEP 660 editable installs keep imports attached to the source tree.
Evok Build's own wheel and source distribution build using the backend in
`src/` with an empty PEP 517 build requirement list.
The backend requires Python 3.11+ and has zero runtime dependencies. The project
being built declares its own Python requirement independently. The wheel,
sdist, and editable build hooks support Linux, macOS, and Windows x64.
Release qualification installs both backend artifacts and exercises their
build hooks in environments without `packaging`, PyInstaller, or Nuitka.

## Installation

```sh
python -m pip install evok-build
```

[Evok](https://github.com/wispsy/evok) includes this backend and can run it
using `ev build`. Other PEP 517 frontends can use the same backend.

### Homebrew

```sh
brew tap wispsy/tap
brew install evok-build
"$(brew --prefix evok-build)/libexec/bin/python" -c 'import evok_build'
```

### Shell installer

On macOS and Linux, install with Python 3.11 or newer. Set `PYTHON` to
select another interpreter. The installer prints the isolated Python path.

```sh
curl -fsSL https://raw.githubusercontent.com/wispsy/evok/evok-build-v0.2.2/packages/evok-build/install.sh | sh
```

## Quickstart

Declare the backend in your project's `pyproject.toml`.

```toml
[build-system]
requires = ["evok-build>=0.2.2,<0.3"]
build-backend = "evok_build.backend"
```

```python
from evok_build import Builder, Project

builder = Builder(Project.load("."))
plan = builder.plan("wheel")
for entry in plan.files:
    print(entry.archive_path, entry.reason)
artifact = builder.execute(plan)
print(artifact.path, artifact.sha256)
```

The backend supports static project metadata, package discovery, package
data, console and GUI scripts, and reproducible archive metadata. Use
`[tool.evok-build]` to configure module roots and names, namespace packages,
type stubs, source and wheel file selection, and wheel data directories.
Existing `[tool.uv.build-backend]` settings for these options also work.

The installed-artifact qualification compares Evok Build with a pinned
`uv_build` release through PEP 517. Fixtures cover `src`, explicitly flat
and nested module roots, case-sensitive and recursive file selection, and
rejection of a missing module root. For each layout it compares distribution
payloads, including a wheel rebuilt from the sdist. For the namespace fixture,
it compares dependency markers, extras, entry points, and license metadata
in built wheels and through the PEP 517 preparation hook. The comparison
allows formatting and header order to vary. A prepared `RECORD` can be
regenerated when the final wheel is assembled. The fixture also runs the
console entry point after both regular and editable installs. On both
backends it checks that editable installs see source data changes,
while version and console entry point metadata update on reinstall.

Set `module-root = ""` explicitly for a portable flat configuration. Evok
Build also falls back to the project root when `module-root` is omitted and
there is no `src` directory. Editable installs expose the configured module
root, so changes to package metadata still require reinstalling.

The opt-in `evok_build.macos` API plans and builds an arm64 macOS application
using Nuitka supplied by the application's build environment. For applications
that can run with an existing Python interpreter, Evok also offers
[`ev build --zipapp`](https://github.com/wispsy/evok/blob/main/docs/cli.md#ev-build-directory) using the standard
library. Native extension modules must be available outside the zip archive.

## Documentation

- [Evok Build guide](https://github.com/wispsy/evok/blob/main/docs/evok-build.md)

- [Backend configuration and macOS targets](https://github.com/wispsy/evok/blob/main/docs/cli.md#compile-a-macos-app)
- [Python API reference](https://github.com/wispsy/evok/blob/main/docs/api.md)
- [Release qualification](https://github.com/wispsy/evok/blob/main/docs/releasing.md)
