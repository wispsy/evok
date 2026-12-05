# Evok CLI Reference (`ev` / `evok`)

Evok provides a unified command-line tool accessible via `ev` or `evok`.

---

## Commands

### `ev init [directory]`
Initialize a clean Python project scaffold with `pyproject.toml`, `README.md`, `src/`, and `tests/`.

```bash
# Initialize in current directory
ev init

# Initialize in a specific directory with custom name
ev init my-project --name my-project
```

Projects created by Evok 0.1.x may contain `build-backend = "evok.builder"`.
To build those projects with a standard frontend, use this build-system table.

```toml
[build-system]
requires = ["uv_build>=0.13.6,<0.14.0"]
build-backend = "uv_build"
```

### `ev build [directory]`

Build standard PEP 427 pure-Python wheels (`.whl`), PEP 625 source distributions (`.tar.gz`), and standalone `.pyz` executables.

```bash
# Build wheel and sdist into dist/
ev build

# Preview distribution files and their inclusion reasons without writing artifacts
ev build --dry-run

# Also generate single-file standalone zipapp (.pyz)
ev build --zipapp
```

#### Compile a macOS app

On Apple Silicon, install the application dependencies and Nuitka in the build
environment. Configure the target in the application's `pyproject.toml`.

```toml
[tool.evok-build.macos-app]
entry-point = "clownfish:main"
bundle-name = "Clownfish"
bundle-id = "tech.wispsy.clownfish"
executable-name = "ClownfishLauncher"
icon = "assets/Clownfish.icns"
tkinter = true
reentry = true
```

```sh
ev build ../clownfish --target macos-app --dry-run
ev build ../clownfish --target macos-app
python scripts/qualify_clownfish.py ../clownfish/dist/Clownfish.app
```

Nuitka compiles the application. Evok sets the bundle identity, ad-hoc signs the
bundle and checks the arm64 executable and signature before moving it to the
output directory. The Clownfish qualifier relocates the bundle and checks
Launch Services, Tcl/Tk resources, and an actual PTY command. A distribution
release still needs its own clean-host signing and notarization checks.

### `ev scan [directory]`
Audit your project's codebase using AST analysis to check for missing and dead dependencies.

```bash
ev scan
```

Output:
```
AST Scan Results for: /path/to/project
  Total Imported Modules: 14
  Inferred PyPI Packages: ['pyyaml', 'requests']
  Declared Dependencies:  ['pyyaml', 'rich']

  [!] Missing Dependencies (imported but not declared):
      + requests

  [-] Unused / Dead Dependencies (declared but not imported):
      - rich
```

### `ev prune [directory]`
Automatically prune declared dependencies that are not imported anywhere in your source code.

```bash
ev prune
```

### `ev resolve <requirements...>`
Resolve dependency constraints in-memory and print the resolved dependency graph.

```bash
ev resolve "requests>=2.28" "rich>=13.0"
```

### `ev run <script.py>`
Execute a Python script inside an in-process ephemeral zero-venv environment.

```bash
ev run main.py
```

### `ev info`
Display system details, Python runtime version, global cache path, and active reflink filesystem capability (`clonefile`, `ficlone`, or `hardlink`).

```bash
ev info
```
