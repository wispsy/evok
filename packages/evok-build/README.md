# Evok Build

Evok Build is a Python build backend with an importable build plan. It creates
pure-Python wheels and source distributions through standard PEP 517 frontends.
PEP 660 editable installs keep imports attached to the source tree.
Evok Build's own wheel and source distribution build using the backend in
`src/` with an empty PEP 517 build requirement list.
The backend requires Python 3.11+ and has zero runtime dependencies. The project
being built declares its own Python requirement independently. The wheel,
sdist, and editable build hooks support Linux, macOS, and Windows x64.

```toml
[build-system]
requires = ["evok-build>=0.2.0,<0.3.0"]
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

The first backend supports static project metadata, package discovery, package
data, console and GUI scripts, and reproducible archive metadata. Use
`[tool.evok-build]` to configure module roots and names, namespace packages,
type stubs, source and wheel file selection, and wheel data directories.
Existing `[tool.uv.build-backend]` settings for these options also work.

The installed-artifact qualification builds the same fixture with Evok Build
and `uv_build`. It compares wheel payloads and selected metadata, checks the
source-distribution manifest, and runs the installed console entry point after
both regular and editable installs. Editable installs expose the configured
module root, so changes to package metadata still require reinstalling.

The opt-in `evok_build.macos` API plans and builds an arm64 macOS application
using Nuitka supplied by the application's build environment. See the
[Evok CLI guide](../../docs/cli.md#compile-a-macos-app) for target settings and
the Clownfish qualification command.
