# Evok Build

Evok Build provides the `evok_build.backend` build backend and an importable
`Builder` API. It creates pure-Python wheels and source distributions through
PEP 517 and supports editable installs through PEP 660. The backend itself
requires CPython 3.11 or later. Your distribution declares its own Python
requirement through `project.requires-python`.

Declare the backend in `pyproject.toml`:

```toml
[build-system]
requires = ["evok-build>=0.2.2,<0.3"]
build-backend = "evok_build.backend"
```

Then build from the project root with `uv build` or
`ev build --backend declared`. A frontend installs the declared build
requirement into an isolated environment. To use the Python API directly,
install `evok-build` in your environment and load the project:

```python
from evok_build import Builder, Project

builder = Builder(Project.load("."))
plan = builder.plan("wheel")
for file in plan.files:
    print(file.archive_path, file.reason)
artifact = builder.execute(plan)
print(artifact.path, artifact.sha256)
```

Use `[tool.evok-build]` for module roots, namespace packages, stubs, and
wheel or source archive file selection. Set `module-root = ""` to specify a
flat layout explicitly. Editable installs see source changes immediately.
Reinstall after changing metadata or entry points.

Evok Build publishes independently of Evok. See the
[release qualification guide](releasing.md) for distribution checks and the
[CLI reference](cli.md) for Evok's declared build and cache workflows.
