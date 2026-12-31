# Changelog

## 0.19.0

- Complete bounded PLAN-02 declared build cache qualification. Reuse artifacts
  for verified source, pinned index, local-wheel, and workspace Evok Build
  inputs. Receipts record bootstrap wheel identity and workspace provenance.
- Qualify pinned standalone Flit, uv-build, and Hatchling profiles against
  independent cold and warm builds. Ordinary isolated hooks handle projects
  outside those profiles. Reject linked inputs in isolated cache snapshots.
- Reconcile installation, contributor, and release guides. Build one Sphinx
  documentation site for Evok and Evok Build.

## 0.18.1

- Expose reusable PEP 440 and PEP 508 primitives. Validate marker syntax
  without interpreter state and support arbitrary version equality.
- Qualify source lint with Wispsy Core v2 and retain the separate Ruff audit.
- Install, list, and remove verified, managed CPython with `ev python`.
  Use managed interpreters with the existing version selection options.
- List and refresh the verified CPython inventory. Bundled releases cover
  the 3.11 through 3.14 series on supported platforms.
- Create a virtual environment from an installed CPython with `ev venv --python`.
- Reuse qualified declared builds with the verified `packaging==26.4`
  bootstrap wheel alongside either supported Evok Build backend form.
- Resolve declared Python and platform marker partitions into exact lock
  selections with `ev lock --targets`.
- Install, list, upgrade, roll back, and remove user-wide tools with `ev tool`.
  Executable wrappers dispatch to isolated installations on Linux, macOS,
  and Windows.
- Include hook configuration in cache identities for qualified Evok Build
  declared builds. Receipts record the configuration keys.
- Upload a verified wheel and source distribution with the explicit
  `ev publish --upload` mode and an index API token.

## 0.17.0

- Reuse verified declared builds when a standalone project pins the qualified
  Evok Build 0.2.2 wheel. Record its filename and digest in both the cache
  inputs and the declared build receipt.

## 0.16.0

- Reuse verified wheel and source archive output when a declared source-only
  Evok Build backend matches the installed implementation and caching is requested.

## 0.15.1

- Reject ambiguous core metadata and invalid Python requirements in local
  wheel and source distribution publication plans.

## 0.15.0

- Select a unique compatible named lock entry with `--lock-target @host`.
  Hosts outside the recorded selections and hosts matching multiple entries
  receive explicit errors.
- Verify a built wheel and source distribution locally with `ev publish --dry-run`
  and report their selected endpoint, sizes, and SHA-256 digests.
- Record declared-build bootstrap wheels, in-tree backend paths, and source
  archive file digests. Reject changes to the project manifest during the build.

## 0.14.0

- Resolve named Python and platform targets into one lockfile. Select an exact
  target for sync, execution, environment verification, or export. Existing
  single-target locks remain readable.

## 0.13.0

- Lock Git dependencies from credential-free HTTPS or local repositories at
  full commit IDs. Build with the declared backend, record the commit and
  artifact hashes in lock schema 9, and replay the verified wheel offline.
  Installed distribution metadata records the Git origin and commit.

## 0.12.0

- Resolve wheels and source archives from HTML Simple indexes alongside JSON
  listings. Verify advertised SHA-256 hashes and honor Python requirements,
  yanked files, and wheel metadata links.
- Authenticate private indexes with HTTP Basic credentials scoped to the
  selected index URL.
- Export locked remote wheels as hash-pinned requirements or a single-target
  `pylock.toml` for installation with pip or uv.

## 0.11.0

- Run package tools with `ev tool run`. Select the distribution, command,
  interpreter, and index. Evok verifies command ownership and replays a
  cached lock independently of the current project.
- Lock hash-verified ZIP source distributions from the index or by direct
  reference. Build them with the declared backend and replay their cached
  wheels offline.
- Stream remote wheel downloads with a size limit and incremental SHA-256
  verification. Cache completed downloads atomically.
- Compare cold and warm Evok and uv package installation and build workloads
  with fixed inputs and artifact checks.

## Evok Build 0.2.2

- Reject reserved console and GUI groups under `[project.entry-points]` and
  direct users to `[project.scripts]` or `[project.gui-scripts]`. Previously
  the backend silently discarded the launcher declarations in these groups.
- Verify that installed backend artifacts build without `packaging`,
  PyInstaller, and Nuitka.

## 0.10.0

- Run standalone PEP 723 scripts with isolated dependencies. Create and replay
  adjacent locks, and preview dependency additions and removals.
- Select compatible installed CPython with `--with-python` or `.python-version`.
- Resolve packages from ordered JSON Simple indexes and pin individual packages
  to a named index. Locks with named index origins use schema 8 and require
  Evok 0.10.0 or later. Evok continues to read earlier lock schemas.
- Replay workspace and local wheel paths on Windows, including locks that
  use native path separators.

## 0.9.1

- Add isolated shell installation alongside pip and Homebrew.
- Publish the repository README and package discovery metadata for Evok and Evok Build.

## 0.9.0

- List the names and versions installed in an Evok-managed environment with
  `ev env packages`.
- Preview declared builds with `ev build --backend declared --dry-run`.
  Evok reports the backend, declared requirement count, in-tree paths, and
  output directory without executing backend hooks.

## 0.8.0

- Run Evok and the standalone Evok Build 0.2 backend on Python 3.11+.
- Resolve and install Windows x64 wheels and generate native console and GUI
  entry points. Windows ARM64 wheel tags and launchers are available for
  qualification on native ARM64 hardware.
- Support Windows project environments with an atomic active-generation
  manifest, shared leases, integrity checks, rollback, and isolated build jobs.
- Qualify the standalone backend with pip through wheel, sdist, and editable
  installs. Project packages continue to declare their own Python requirements.

## 0.7.0

- Lock local project directories as verified wheels or live PEP 660
  editables. Remap paths under the same source identity.
- Resolve hash-verified PEP 625 source distributions from a JSON Simple
  index or explicit HTTPS requirement. Resolve runtime metadata through
  an isolated PEP 517 build and record the source, build, and generated
  wheel identities. Offline replay uses the verified cached wheel.
- Build and replay declared workspace editables with locked index build
  wheels. Verify metadata inputs and preserve the active environment
  after an unsuccessful replacement.
- Require Evok Build 0.1.1 or later for reproducible native builds.
- See the [CLI guide](docs/cli.md) for supported source formats, cache
  requirements, editable metadata inputs, and interpreter constraints.
