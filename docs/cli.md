# Evok CLI Reference (`ev` / `evok`)

Evok provides a unified command-line tool accessible via `ev` or `evok`.

---

## Commands

### Installed package inventory

Run `ev env packages` for the active completed environment or supply its
name to inspect another generation. Use `--project` to select the workspace.
The result is JSON sorted by normalized distribution name. Evok reads metadata
from the selected environment without running its package startup hooks,
provisioning dependencies, or changing which generation is active.

### Dependency groups

Select groups from `[dependency-groups]` with `ev lock --group dev` or
`ev install --group dev`. Repeat `--group` to combine groups. Evok expands
`{include-group = "name"}` entries and resolves the resulting requirements with
the base dependencies. `ev sync` and `ev run` replay the selection in
`evok.lock`.

### `ev workspace graph [directory]`

Declare workspace members in the root `pyproject.toml`. An existing
`[project]` at the root is also a workspace package unless the workspace
sets `package = false`. A virtual root can declare Python requirements,
runtime dependencies, and dependency groups without providing importable code.

```toml
[tool.evok.workspace]
members = ["packages/*"]

[tool.evok.sources]
local-library = { workspace = true }
```

Workspace membership makes a project available to workspace builds. The
package root is installed editably. Explicit source policy also installs
members selected with `{ workspace = true }`. Use `{ index = true }` to resolve
a matching distribution from the configured index. A requirement matching
an unclaimed workspace name needs one of these declarations or its own
hash-pinned direct wheel reference. Evok reports a missing or conflicting
claim without falling back to the index.

Members need distinct distribution names, static versions, and their own
`pyproject.toml` files. Local edges use ordinary package requirements such as
`"my-library>=1.0"`. Run the graph command from the root or a member to print
dependencies before their dependents. Use `--build` to include local build
requirements.

### Named package indexes

Set index names and Simple API URLs in the project or workspace root. Evok
prefers JSON listings and also accepts HTML listings with SHA-256 artifact
links. Yanked and incompatible files are skipped in either format.

For a private mirror that uses HTTP Basic authentication, pass
`EVOK_INDEX_CREDENTIALS` through your shell or secret manager. Its value is a
JSON object keyed by the full index URL with a trailing slash. Each key maps to
an object with string `username` and `password` fields. The selected index's
credentials apply to HTTPS requests under that URL's origin and path, including
same-scope redirects and artifact files served under that path. Artifact hosts
and paths outside the index receive anonymous requests. Loopback HTTP is
available for disposable local fixtures.

```toml
[tool.evok.indexes]
internal = "https://packages.example.org/simple/"
public = "https://pypi.org/simple/"

[tool.evok.sources]
example-pkg = { index = "internal" }
```

The first listed index is searched first. For an unpinned package, Evok
checks subsequent indexes only when the previous index returns 404.
Names pinned in `tool.evok.sources` are resolved exclusively from the
chosen index. Use `index = true` for an index dependency under the
ordinary search policy. With no named indexes, the existing single-index
selection and `--index-url` apply.

The lock records the selected index URL, artifact URL, and hashes.
`ev sync` replays the recorded artifacts after index ordering or URLs
change. Run `ev lock` to resolve from the new configuration.

### Local wheel sources

Local artifact paths in new locks use forward slashes on every platform.
On Windows, Evok also reads locks that use native path separators.

An ordinary dependency can select a local wheel by declaring its filename
and SHA256. A relative path is interpreted from the manifest that declares
it and stored relative to the lock root. An absolute path describes a
machine-local source. Evok checks both the archive digest and the resolved
wheel metadata, and records the actual file URI in the installed
distribution's `direct_url.json`.

```toml
[tool.evok.sources]
local-library = { path = "wheels/local_library-1.0-py3-none-any.whl", sha256 = "<wheel SHA256>" }
```

If a source moves independently of its workspace, create
`.evok/source-map.toml` in the lock root and give the normalized distribution
name an explicit absolute path. The mapping is local to the machine. The
replacement must satisfy the locked archive and metadata digests. A missing
or changed wheel fails before activation. For a path inside the lock root,
symlinks must resolve inside that root unless a source map explicitly
selects a different location.

```toml
local-library = "/opt/wispsy/wheels/local_library-1.0-py3-none-any.whl"
```

Local wheel locks use schema 4. Existing locks remain readable. An
installation can replay local wheels and previously cached index wheels
without contacting an index.

### Local project directories

Select a project with a declared build backend using a directory path.
The path can point to a project outside the workspace. Use an absolute
path or a path relative to the declaring manifest. The source map can
resolve a moved directory with the same locked identity.

```toml
[tool.evok.sources]
library = { path = "../library" }
live-library = { path = "../live-library", editable = true }
```

Evok builds a non-editable directory in isolation and resolves runtime
dependencies from its generated metadata. It checks the distribution
name and records the source-tree, generated wheel, metadata and build
wheel digests. The staged source excludes Git metadata, environment and
build directories, bytecode, and generated egg-info. Source tree links
are rejected. Offline sync checks the current tree and replays the
verified cached wheel. Re-lock after changing the tree or losing the
generated wheel cache.

An explicitly declared editable directory uses the PEP 660 workflow
below. Evok checks the metadata inputs, including the explicitly
declared inputs for dynamic metadata, and records the resolved version.
Ordinary source edits remain visible. A remapped directory receives a
fresh editable installation so the installed path refers to the new
location. Both directory forms use lock schema 7 and record directory
provenance in the installed distribution.

### Source distribution dependencies

Evok resolves hash-identified PEP 625 `.tar.gz` sources and legacy `.zip`
source archives from a JSON or HTML Simple index. Both formats require one top-level
directory matching the archive basename. To select a particular archive, use a direct requirement
with its SHA256 fragment. The archive must contain `pyproject.toml`
with a declared PEP 517 backend and matching `PKG-INFO`. Evok checks
archive paths, rejects links and special files, and resolves runtime
metadata from the wheel built in an isolated environment. Recursive
build requirements use the same resolver and report source build cycles.

Source dependency locks use schema 6. The lock records the selected source,
build requirement wheel hashes, generated wheel hash, and resolution
metadata hash. Sync replays the verified generated wheel without running
its backend. The generated wheel must be in the artifact cache. If it is
missing, refresh the lock to rebuild it. Arbitrary backend outputs are
not guaranteed to be byte-identical across builds. Sources are built on
the target interpreter.

### Git dependencies

Use a direct requirement with a full 40-character lowercase commit ID,
for example `example @ git+https://example.org/team/example.git@<commit>`.
Evok also accepts an absolute `git+file:///` URL for a local repository.
Locking requires Git and a repository with `pyproject.toml` at its root.
Evok stages the commit with `git archive`, checks the source archive, and
builds the wheel through the declared PEP 517 backend. This supports
credential-free HTTPS and local repositories. Branches, tags, repository
subdirectories, symlinks, and submodules are outside this contract.

Git dependencies use lock schema 9. The lock records the repository URL,
commit ID, source archive hash, build dependency hashes, and exact wheel
and metadata hashes. Sync uses the verified cached wheel even when the
repository is unavailable. Run `ev lock` with the commit available to
rebuild a missing cache entry. Installation records the commit in
`direct_url.json`.

### Locked declared editables

Workspaces install selected projects editably. A selected project with a
declared PEP 660 backend can use the ordinary `ev install` and `ev sync`
commands on its target interpreter. The lock stores the backend-produced
metadata digest, runtime dependencies, and exact wheel identities for
bootstrap and hook-provided build requirements. This workflow currently
supports index wheels for editable build dependencies. It replays
offline when the required wheels are in Evok's artifact cache.

Ordinary source edits take effect through the editable installation.
Evok checks the manifest, setuptools configuration files, declared
readme and license files, and in-tree backend inputs. Add any other
metadata inputs to `[tool.evok.editable].metadata-inputs` as
project-relative file paths. Projects with dynamic metadata must declare
their metadata inputs. Refresh the lock when these files change.
Editable wheels are rebuilt as needed in a temporary directory.
An unsuccessful replacement preserves the prior environment and lock.

### Install and run within a workspace

`ev lock`, `ev install`, `ev sync`, and `ev env` share the workspace root's
`evok.lock` and active environment. Source claims apply across the shared
environment, including transitive dependencies. A workspace claim resolves
only the selected editable and cannot also use a direct wheel. An index
claim resolves only from the configured index. Locks record normalized names,
relative editable paths and fingerprints, and the URL and digest of each wheel.
Selected dependency groups come from the workspace root, including when run
from a member.

For a workspace previously relying on automatic local selection, declare
each local distribution explicitly and regenerate the lock. Use
`source-policy = "implicit"` under `[tool.evok.workspace]` to preserve automatic
selection during migration. Explicit index claims override that compatibility
mode. Distribution names and import names can differ. Source claims select a
distribution. Installed module paths follow the wheel or editable artifact.

```sh
ev lock --group dev
ev sync packages/my-library
ev run packages/my-library/example.py
```

Evok uses its built-in backend for static pure-Python editable projects and
supports compatible uv_build layouts. Python source edits take effect in the
existing environment. After changing project metadata or packaged wheel data,
refresh the lock and sync.

### `ev init [directory]`
Initialize a clean Python project scaffold with `pyproject.toml`, `README.md`, `src/`, and `tests/`.

```bash
# Initialize in current directory
ev init

# Initialize in a specific directory with custom name
ev init my-project --name my-project
```

New projects use Evok Build. If a project created by an earlier Evok version
declares `evok.builder`, use this build-system table for standard frontends.

```toml
[build-system]
requires = ["evok-build>=0.2.0,<0.3.0"]
build-backend = "evok_build.backend"
```

### `ev build [directory]`

Use `ev build --backend declared` to run the declared PEP 517 backend for a
single project. Evok resolves `build-system.requires` and hook-provided
requirements in separate disposable environments for the wheel and sdist.
Use `--index-url` for the build dependency index and repeat
`--config-setting KEY=VALUE` to provide backend settings.

```sh
ev build --backend declared --receipt build-receipt.json
ev build --backend declared --dry-run
```

The dry run reads the project manifest and reports the backend, backend paths,
number of declared build requirements, requested configuration keys, and
output directory for the wheel and sdist. It performs no dependency
resolution or backend execution and writes no artifacts or receipt. Artifact
filenames, included files, and hook-provided requirements are determined when
the backend runs.

The receipt records the backend, in-tree backend paths, interpreter and
platform, project manifest digest, artifact digests, and verification.
Each artifact records digests for the bootstrap wheels and the final build
environment. The sdist also records a sorted inventory of archived file
paths and their SHA-256 digests. Config keys are recorded without their
values.

Use `--backend declared --cache` to reuse verified wheel and sdist artifacts
with the qualified Evok Build 0.2.2 implementation. The project can use a
source-only `backend-path` copy that matches the installed backend and has no
build requirements. A standalone project or workspace member can also use `evok_build.backend`
with `requires = ["evok-build==0.2.2"]` and no `backend-path`. For a pinned
backend, Evok resolves the requirement on the selected index and verifies
the published wheel digest before using the cache, including on a warm build.
Either backend form accepts the qualified `packaging==26.4` bootstrap wheel.
Evok follows the same index routing as an isolated build, including named
indexes configured for the project or inherited from a workspace. A source
with a local wheel path and `sha256` can also supply a qualified bootstrap
wheel. A workspace member can supply `evok-build==0.2.2` when it uses the
qualified in-tree backend, has no build dependencies of its own, and produces
the published wheel's files and executable modes. Evok records the locally
built wheel digest, relative member path, and manifest digest and rechecks
its build inputs before publishing. Other workspace builds
use the isolated hooks. Evok verifies the complete set
of bootstrap wheel digests and includes it in each artifact's cache identity
and receipt. Other dependency sets run the isolated hooks on every build.

Both forms use the equivalent native build path for eligible projects.
The qualified hooks ignore config settings. The cache keys
still distinguish setting values and the order of repeated values. They also
cover the selected project files, backend files, pinned wheel identity when
applicable, interpreter, platform, compression library, and target. Other
projects run their declared hooks
with the cache disabled. A receipt reports each artifact's hit, miss, or
disabled state.

Evok also qualifies isolated `flit-core==3.12.0` and `uv-build==0.13.9` builds
for standalone projects with static metadata, a `src` layout, and a fixed
`SOURCE_DATE_EPOCH`.
The `uv-build` pin covers glibc Linux x64, macOS arm64, and Windows x64 wheels.
Evok runs the hooks against a verified source snapshot and rechecks the source
before publishing cached artifacts. This profile requires regular, unlinked
source files and directories. Unsupported source layouts, build requirements,
and custom backend settings use the ordinary isolated build. These builds
still produce a receipt with the artifact digests and the build requirements
the hooks used.

The isolated Hatchling profile uses `hatchling==1.27.0`, `packaging==26.4`,
`pathspec==0.12.1`, `pluggy==1.7.0`, and `trove-classifiers==2025.5.9.12`.
It qualifies source trees without VCS or ignore-file settings and requires
an output directory outside the project, for example `--dist ../dist`.
`setuptools.build_meta` builds use the ordinary isolated path. The independent
setuptools 80.9.0 fixture produced different source archive bytes on repeat
builds with a fixed `SOURCE_DATE_EPOCH`.

When a build requirement
has a workspace source, Evok builds its wheel before installing it into the
isolated environment. Bootstrap, hook-provided, and transitive requirements
use the same workspace and index source policy. For example, to build a
consumer using a backend supplied by its workspace, declare the backend in
the consumer's `build-system.requires`, select it with
`{ workspace = true }` in `[tool.evok.sources]`, and run
`ev build path/to/consumer --backend declared`. Each local build dependency
needs a declared build backend. Build dependency cycles report the chain.

Receipts include the workspace-relative path, manifest digest, and wheel
digest of each selected workspace build dependency, including its own build
requirements. A verified requirement wheel can be shared within a single
build invocation. Cross-invocation reuse is limited to the qualified
profiles above. Workspace projects are installed as wheels in the build
environment. Trusted backend code can read or write its working directory
and run subprocesses.

Use `ev build --cache --receipt build-receipt.json` to reuse verified native
wheel and sdist output. The cache keys account for the build target, Python
and compression implementation, Evok Build code, project metadata, and the
contents and executable modes of the selected files. Evok checks the saved
artifact digest before reuse and rebuilds on a mismatch. In-tree build
requirements included by the native plan participate through their file
contents. Declared backends and editable wheels have separate lifecycles.

Build standard PEP 427 pure-Python wheels (`.whl`), PEP 625 source distributions (`.tar.gz`), and standalone `.pyz` executables.

```bash
# Build wheel and sdist into dist/
ev build

# Preview distribution files and their inclusion reasons without writing artifacts
ev build --dry-run

# Also generate single-file standalone zipapp (.pyz)
ev build --zipapp
```

Use `ev build --workspace` to build all workspace wheels and source
distributions into the root's `dist/` directory, or `ev build --package app`
to build selected projects with their local runtime and build prerequisites.
Repeat `--package` to select multiple projects. Use `--dist` to choose the
output directory and `--dry-run` to preview artifact paths and build order.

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

### `ev publish [directory] --dry-run`

Inspect the built wheel and `.tar.gz` source distribution in the project's
`dist` directory, or select another directory with `--dist`. The command
requires one of each artifact, verifies that their names and versions match
the project, and prints a JSON plan with each file's size and SHA-256 digest.
It rejects ambiguous identity headers, an invalid Python requirement, and
direct URL dependencies in either artifact's core metadata.
The wheel must be compatible with the current interpreter so Evok can
verify its installation records. The command makes no network requests.
Set `--publish-url` to select an HTTPS or loopback HTTP endpoint. The
default is PyPI's upload endpoint.

Use `ev publish [directory] --upload` with `EVOK_PUBLISH_TOKEN` set to the
selected index's API token. Evok validates both local files before it sends
either one. The command uses the legacy multipart upload API and returns the
same JSON report with an `uploaded` list after both files succeed. The
endpoint must accept uploads directly. Evok stops on a redirect or other
failure and lists any files already confirmed by the server. Check the
index before retrying an interrupted or partial upload.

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
Report declared dependencies with no observed static import. Review plugin entry
points, subprocess use and dynamic imports before removing a declaration.

```bash
ev prune
```

### Installed Python selection

Place `--with-python 3.14` or `--with-python /path/to/python` before
`lock`, `install`, `sync`, `run`, or `exec` to select installed CPython.
With no explicit selection, Evok reads a single version from
`.python-version` in the project or workspace root, or beside an inline
script. Then it prefers its own interpreter when compatible. Otherwise it
selects the newest compatible version discovered under absolute `PATH`
entries. If neither the running interpreter nor PATH provides a match,
Evok checks its managed CPython installations. Versions may include a patch
number. Interpreter selection uses existing installations.

Evok checks `requires-python`, the interpreter implementation and
architecture, and the executable path before starting the operation.
An existing lock still has to match the chosen runtime. The
`ev lock --python ... --platform ... --arch ...` flags describe a target
for resolution, independent of installed interpreter selection.

### Managed Python installations

```bash
ev python list --available
ev python refresh
ev python install 3.11
ev python install 3.14.11
ev python list
ev --with-python 3.11.18 lock
ev python remove 3.11.18
```

The bundled inventory provides CPython 3.11.18, 3.12.16, 3.13.18, and
3.14.11 on glibc Linux x64, macOS arm64, and Windows x64.
`ev python list --available` shows the inventory for your platform.
`ev python list` shows installed versions and their executable paths.
An exact version selects that patch. A major/minor version such as
`3.11` selects the newest patch in the inventory for that series.
Installation verifies the archive and checks the new interpreter before
activating it. With `--offline`, a major/minor version selects the newest
installed patch in the series.

`ev python refresh` adds stable releases from the latest Python Build
Standalone bundle. Use `ev python refresh --tag YYYYMMDD` for a specific
upstream bundle. Evok records supported archives with a size and upstream
SHA-256 and retains previously recorded archives for each exact version.
The inventory is stored in the managed Python directory. Listing available
versions and reusing installed versions require no network access.
An online install of a version missing from the local inventory searches
up to 25 recent upstream bundles for a verified archive on your platform.
For earlier patches, refresh the bundle that contains the version first.

Managed Python lives under `$XDG_DATA_HOME/evok/python` on Unix
(`~/.local/share/evok/python` by default) or under
`%LOCALAPPDATA%/evok/python` on Windows. Set `EVOK_PYTHON_DIR` to use
a different directory. Removal requires the exact installed version.
Projects and virtual environments using a removed interpreter need to
select an available runtime and recreate their environment.

### `ev venv [directory]`

Create an empty virtual environment in `.venv` in the current directory.
Give a different destination as the positional argument. The parent must
exist, and the destination must be new. Evok uses the project pin or a
compatible installed interpreter by default.

```bash
ev venv --python3.11.8
ev venv --python 3.11.8 path/to/environment
```

An exact version requires that patch on the system or in the managed store.
Use `ev python install` to install a missing version before creating the
environment.

### `ev add <requirements...>` and `ev remove <packages...>`

Edit the static `[project].dependencies` array. Use `--project` to select a
directory and `--dry-run` to see the TOML diff. Adding a different requirement
for an already declared package requires an explicit removal first. Removal
matches normalized package names, including their conditional declarations.

```bash
ev add 'rich>=13' --dry-run
ev add 'rich>=13'
ev remove rich --dry-run
```

Pass `--script path.py` to edit dependencies in an existing PEP 723 script
block. Preview the change with `--dry-run`. Edits preserve the source
encoding, line endings, comments, and other metadata. If the script has an
adjacent lock, run `ev lock --script path.py` after editing dependencies.

These commands edit declarations. Environment changes use the install or sync workflow.

### `ev resolve <requirements...>`
Resolve requirements and their transitive dependencies against PyPI and print the selected versions.

```bash
ev resolve "requests>=2.28" "rich>=13.0"
ev resolve --index-url https://mirror.example.org/simple/ "rich>=13.0"
```

Evok supports universal Python 3 wheels and compatible CPython platform wheels
with a SHA256 advertised by a JSON or HTML Simple index. Platform selection covers
macOS arm64, x86-64 and universal2, and glibc Linux x86-64 and AArch64. It checks
Python requirements, ABI and platform tags, and base dependency markers for the
current interpreter. It skips yanked releases. Evok resolves extras requested
by project declarations or wheel metadata. Direct references can select a
compatible wheel over HTTPS (or loopback HTTP) with a `#sha256=` fragment.
The lock records the wheel's URL and digests, and installation records its
origin in `direct_url.json`. Requirements that need source builds, local paths,
or VCS checkouts are outside this release's resolution scope.
When constraints conflict, Evok reports the root requirements and dependency
chains that introduced them.

### `ev install [directory]`

Install the project's static `[project].dependencies` and their transitive
dependencies into an isolated environment on Linux, macOS, or Windows. The same wheel restrictions
and `--index-url` option apply. `--dry-run` prints the wheel filenames and
SHA256 hashes without creating an environment.

```bash
ev install --dry-run
ev install
ev env verify
```

Evok verifies each wheel and installs it with its native wheel installer. It
places wheel data, generates console and GUI launchers, and records the exact
installed files. The selected environment becomes active only after
installation succeeds. An identical plan reuses a completed environment after
checking its installed records and files. Evok provisions a replacement if it
finds missing or changed files.

On Linux and macOS, `.evok/venv` is a directory symlink to the active generation.
On Windows, `.evok/venv` is a small manifest. `ev env inspect` prints the actual
environment path. Use `ev run script.py` or `ev exec -m module` on any platform.
On Windows, console and GUI entry points are native executables in `Scripts`.
Use `ev exec command` to run a console entry point from the active lock.
Changed interpreter or wheel inputs create a separate environment under `.evok`.
The command resolves project dependencies from the index and provisions the
environment before writing `evok.lock` and activating the environment. If
provisioning fails, any existing lock and active environment stay in place. Use
`ev install` to retry resolution and provisioning, or `ev sync` to replay an
existing lock without resolving again.
If installation stops between writing the lock and activating the environment,
`ev sync` finishes the switch when the prepared environment still verifies.
Otherwise it restores the previous lock and environment selection.

Use `ev install --locked-wheels path/to/snapshot.lock` to resolve the current
project and local workspace members using the snapshot's exact external
wheels. Evok checks those wheels for the active target and reads their
metadata from the verified archives. A dependency missing from the snapshot
fails resolution.

### `ev export [directory]`

Export the wheel selection from a fresh `evok.lock` to standard output.
Requirements use the selected artifact URL and SHA-256 for each package.
Install in a clean environment matching the lock target with dependencies
and index lookup disabled so pip uses the wheel set as exported.

```sh
ev export > requirements.txt
python -m pip install --no-index --no-deps --require-hashes -r requirements.txt

ev export --format pylock > pylock.toml
uv pip sync pylock.toml
```

The pylock form records the selected CPython version, platform and machine,
and the package index for indexed artifacts. Both formats export remote
wheels. Evok reports editable installs, local or built source artifacts,
and URL query strings as unsupported.

### `ev lock [directory]` and `ev sync [directory]`

`ev lock` resolves and writes `evok.lock` with the selected wheel URLs, wheel
hashes, and metadata hashes. `--dry-run` prints the lock without writing it.
`ev sync` uses the exact artifacts in the lock and does not query package index
listings. `ev sync --dry-run` works offline. A sync that needs to download
locked files still uses their recorded artifact URLs.

```bash
ev lock
ev sync --dry-run
ev sync
```

By default the lock records one resolution target using the active
interpreter and platform. To prepare a lock for another machine, name its
Python version, OS, architecture, and wheel compatibility floor.

```bash
ev lock --python 3.14 --platform linux --arch aarch64 --platform-version 2.17
```

`--platform-version` is the minimum macOS version or glibc version used for
wheel selection. Omit it to select universal wheels. A major and minor Python
version such as `3.14` resolves as `3.14.0`. Use an exact version for a target
where a Python patch release affects dependency selection. Supply
`--platform-release` or `--platform-build` when a target needs those marker
values. `ev sync` also checks the selected wheels against the actual host.
Newer OS versions and Python patch releases can use the lock when the wheel
tags, ABI, and recorded marker and Python compatibility checks still agree.

Use `ev lock --targets targets.toml` to record several independent selections
in one project lock. Each target name identifies a specific interpreter and
platform. The manifest uses the fields below. It also accepts `implementation`,
`free_threaded`, `debug`, `platform_release`, and `platform_build`. The
implementation defaults to CPython.

```toml
[targets.linux]
python = "3.14"
platform = "linux"
architecture = "x86_64"
platform_version = "2.17"

[targets.windows]
python = "3.14"
platform = "windows"
architecture = "AMD64"
```

```bash
ev lock --targets targets.toml
ev sync --lock-target linux
ev env verify --lock-target linux
ev run --lock-target linux main.py
ev export --lock-target windows --format pylock
```

Sync, run, exec, environment verification, and export require a target name
when the lock contains multiple selections. Sync and execution verify the
selected target against the running interpreter. Export can select a foreign
target. `ev install --locked-wheels PATH --lock-target NAME` uses the named
wheel selection as input to a fresh single-target project install.

Use `--lock-target @host` to select the unique entry whose ABI, platform
floor, recorded marker and Requires-Python outcomes, and wheel tags match
the running interpreter. A host outside the recorded selections fails.
If multiple entries match, pass a target name explicitly. This selection
reads the existing lock and does not resolve or download wheels.

For marker partitions, use the same `--targets` option with a manifest that
lists Python versions, platform settings, and disjoint environment markers.
For example, the following records four selections with names such as
`legacy-linux-py3_12` and `modern-windows-py3_13`.

```toml
[matrix]
python = ["3.12", "3.13"]

[platforms.linux]
platform = "linux"
architecture = "x86_64"
platform_version = "2.17"

[platforms.windows]
platform = "windows"
architecture = "AMD64"

[partitions]
legacy = "python_version < '3.13'"
modern = "python_version >= '3.13'"
```

Every platform and Python combination must match exactly one partition.
Partition predicates use `python_version`, `sys_platform`, `platform_system`,
or `os_name`. The resolver applies the project's dependency markers and extras
independently in each selection. A conflict within any selection stops the
lock operation. Target Python installations are unnecessary for wheel
resolution. The matrix accepts one stable representative per Python minor,
with an optional patch version. For multiple representatives in the same
minor, use explicitly named targets and select the appropriate snapshot.
Replay checks the actual interpreter, recorded marker outcomes, and locked
artifacts as with explicitly named targets.

### `ev env`

`list` shows completed environments, and `inspect [name]` shows an environment's
identity and path. `activate <name>` selects a completed environment, and
`rollback` selects the previous one.

```bash
ev env list
ev env inspect
ev env verify
ev env rollback
ev env gc --dry-run
ev env gc --apply
```

Garbage collection previews removals by default. It keeps the active and previous
environments, environments held by an Evok process lease, and environments
newer than seven days. Use `--older-than-days` to adjust the cutoff. Close
shells or processes using an inactive environment directly before removing it.

`ev env verify` checks that the active environment matches the current lock
and verifies its recorded package contents, executable files, symlinks,
permissions, and directory entries. Ordinary interpreter-generated bytecode
for installed sources is allowed. Fix a stale lock with `ev install`. With a
current lock, `ev sync` constructs a verified replacement when the active
environment has drifted or predates layout receipts. The previous directory
stays on disk for inspection until separate garbage collection.

### `ev cache`

Evok shares verified wheel archives across projects by SHA256. An environment
can be rebuilt from cached wheels even when their download hosts are unavailable.
Cache reads revalidate the wheel’s hash and refresh its last-used time. The
default directory is `~/.cache/evok/artifacts/sha256`, under `EVOK_CACHE_DIR`
when set.

Remote wheel downloads stream through a temporary file and enter the cache
after SHA256 verification. The default limit is 64 MiB per remote wheel.
Set `EVOK_MAX_WHEEL_BYTES` to a positive integer to change that limit.

```bash
ev cache info
ev cache prune --dry-run
ev cache prune --apply --older-than-days 30
```

Pruning previews removals by default. Applying it removes cached archive bytes
last used before the cutoff. Installed environments retain their own files.

### `ev run <script.py> [args...]`

Run a script using the closest project above its location. Evok requires a fresh
`evok.lock`, provisions the selected environment if needed, and launches the
script with that interpreter. `ev lock` prepares a lock, and `ev install`
resolves, locks and provisions in one command. The script receives its arguments
and its exit status is forwarded. Standalone scripts without inline metadata
keep in-process execution.

```bash
ev lock
ev run main.py --flag value
```

For a standalone script with dependencies, add an
[inline script metadata block](https://packaging.python.org/en/latest/specifications/inline-script-metadata/).

```python
# /// script
# requires-python = ">=3.11"
# dependencies = ["rich"]
# ///
from rich import print

print("[green]Ready[/green]")
```

`ev run main.py` resolves the declared dependencies in a cached environment
independent of any enclosing project. Runs with the same declarations, index
and interpreter reuse the cached lock. The Python running Evok must satisfy
`requires-python`. Use `ev run --index-url URL main.py` to select another index.

To share the exact dependency selection alongside the script, run
`ev lock --script main.py` and commit the resulting `main.py.lock`. Add
`--dry-run` to print the proposed lock, or `--index-url URL` to lock from a
different index. Each lock records one interpreter and platform target.

When the adjacent file exists, `ev run main.py` replays its verified artifacts
without resolving again. It can run offline when those artifacts are in the
cache. Run `ev lock --script main.py` again after changing the script's
dependency declarations or moving to an incompatible target.

### `ev exec [--project directory] [-m] <target> [args...]`

Run an executable from the locked environment's `bin` directory or use `-m`
to run a Python module. Run `ev install --group <group>` first to include any
declared development tools, or replay an existing lock with `ev sync`.

```sh
ev exec peaches test tests --backend native
ev exec -m peaches lint src --json
```

Evok discovers the project from the caller's directory unless `--project`
supplies a directory to search. It verifies the locked environment and holds
its lease until the command exits. The command inherits the caller's working
directory, input and output streams, and the arguments following its name.
Evok removes inherited `PYTHONHOME` and `PYTHONPATH` and forwards the command's
exit status. The requested executable must exist inside the locked environment.

### `ev tool run [--index-url URL] <distribution> <command> [args...]`

Run a command installed by the named distribution in a separate cached
environment. Both console entry points and executables supplied by the
wheel are supported. Use a plain package name, version requirement, or extras.

```sh
ev tool run 'ruff==0.17.6' ruff check src
ev --with-python 3.12 tool run peaches peaches check src
```

The command runs in the caller's working directory with its arguments and
exit status preserved. Evok uses the selected interpreter and index to
resolve the tool on first use, then replays the exact cached lock on later
runs of the same requirement. It does not consult the current project's
lock or Python pin. A different requirement, interpreter, or index gets
its own environment.

### User-wide tools

```sh
ev tool install ruff
ev tool list
ruff check src
ev tool upgrade ruff
ev tool rollback ruff
ev tool remove ruff
```

`ev tool install [--index-url URL] <distribution>` accepts a named requirement
with optional extras and version constraints. Each tool has its own
environment. Evok exposes the executable commands supplied by the distribution
and puts their wrapper paths in `ev tool list`. Add the wrapper directory to
your user `PATH`. The default is `~/.local/bin` on Linux and macOS and
`%LOCALAPPDATA%\evok\tools\bin` on Windows.

Set `EVOK_TOOL_DIR` to choose another store, and `EVOK_TOOL_BIN_DIR` before the
first installation to choose its wrapper directory. By default the store is
`$XDG_DATA_HOME/evok/tools` on Linux and macOS, with
`~/.local/share/evok/tools` as the fallback. On Windows it is
`%LOCALAPPDATA%\evok\tools`. The wrapper directory must support hard links.

`ev tool upgrade [--index-url URL] <name>` resolves the saved requirement
against its saved index unless you pass a different index. Use
`ev --with-python <version-or-path> tool install ...` or the same global
option with `tool upgrade` to select an interpreter. Both otherwise use the
CLI's Python, independently of any project pin. Wrappers use the Python and
Evok installation that created them to find and launch the active tool.

Evok checks for collisions in the wrapper directory and activates an upgrade
only after preparing its new environment and exposing the required wrappers.
The next management command reconciles an interrupted change, and
`ev tool rollback <name>` restores the previous verified installation.
`ev tool remove <name>` removes that tool's installations and its owned
wrappers, preserving files that have been replaced in the wrapper directory.

### `ev info`
Display system details, Python runtime version, global cache path, and active reflink filesystem capability (`clonefile`, `ficlone`, or `hardlink`).

```bash
ev info
```
