# Evok Documentation

Evok (`ev`) provides programmable Python dependency resolution, project
installation, and distribution builds.

## Core Features

- Resolve and install compatible universal and platform wheels from PyPI or a JSON Simple index.
- Rebuild isolated environments from a shared verified wheel cache.
- Record a lock, reuse completed environments, and run scripts with exact project dependencies.
- Inspect project dependency and build plans before execution.
- Build wheels, source distributions, and zipapps. Apple Silicon application builds are opt-in.
- Inspect static imports and load packages from selected directories with scoped import hooks.

See the [CLI reference](cli.md), [Python API](api.md), and [architecture](architecture.md).
