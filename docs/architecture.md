# Evok Architecture & Systems Design

Evok (`ev`) is a pure-Python package manager, dependency resolver, builder, and runtime virtualization system. Its first-party build backend and project model also ship as the standalone, standard-library-only `evok-build` distribution.

---

## 1. Index resolution and project installation

`PyPIProvider` lists files through the Simple API (JSON or HTML) and gives the resolver
universal or supported platform wheels compatible with the active interpreter. When the resolver
considers a candidate, it reads and verifies the advertised core metadata
sidecar. If the index supplies no sidecar SHA256, Evok verifies the entire
wheel and reads its metadata. Resolution evaluates markers and Python
compatibility against the selected target. Lock replay checks the actual
interpreter, wheel tags, and recorded compatibility decisions.

`ev install` resolves the project's declared dependencies and writes the
selected wheel URLs and hashes to `evok.lock` after provisioning succeeds.
`ev sync` builds an `InstallPlan`
from that selection without querying index listings. Execution verifies
the downloaded wheels and their metadata against the plan. The native
installer verifies wheel RECORD entries, plans scheme placement and launchers,
and writes an installed RECORD after placing the files. `.evok/venv` selects
the active completed environment through a symlink on POSIX and an atomic
manifest on Windows. A shared SHA256 cache
supplies verified archives across projects. Matching inputs reuse an existing
environment after Evok checks its installed records and files. A provisioning
failure preserves any previous lock and active environment. A transaction
record protects the switch if a process stops between writing the lock and
activating the completed environment.

The lower-level metadata API also exposes ZIP range reads. The unpacked wheel
cache supports macOS `clonefile`, Linux `FICLONE`, hardlinks, and copies for
callers that materialize their own package trees. Version comparisons use a
packed integer for simple versions and an ordered tuple for extended versions.

---

## 2. Scoped in-process imports

`Environment.ephemeral()` registers `EvokMetaPathFinder` in the current
interpreter. It searches directories supplied by the caller or already present
in the unpacked cache. The finder and modules loaded by it during the scope
are removed on exit. `sys.meta_path` and `sys.modules` are shared by code in the
same interpreter.

`ev run` uses this import mechanism for standalone scripts. Project scripts
run in a child interpreter provisioned from `evok.lock`. A process lease keeps
that exact environment available while the script runs, including when another
operation activates a different generation. POSIX locks the generation
directory. Windows locks a companion file with shared and exclusive byte-range
locks. Each platform resolves the venv's interpreter and scripts from its
installation scheme.

```python
from evok import Environment

with Environment.ephemeral(search_paths=["/path/to/packages"]) as env:
    env.import_module("my_package")
```

---

## 3. AST-Driven Automatic Dependency Inference

Evok's `evok.ast_scanner` walks Python abstract syntax trees using the stdlib `ast` module:
- Extracts all `import` and `from ... import` statements.
- Filters out standard library modules via `sys.stdlib_module_names`.
- Maps top-level import names to PyPI distribution names (e.g. `yaml` -> `pyyaml`, `cv2` -> `opencv-python`).
- Reports undeclared static imports and declarations with no observed static import. Plugins, subprocesses, and dynamic imports can depend on declarations the scanner does not observe.
