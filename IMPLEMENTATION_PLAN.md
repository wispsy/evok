# Evok Implementation Plan

Evok is a programmable Python package manager and build tool. Its Python APIs
expose projects, workspace graphs, lockfiles, install plans, and build plans
for inspection before execution. Evok's core uses the standard library and its
first-party `evok-build` backend. The [Evok Project](https://github.com/orgs/wispsy/projects/24)
tracks issues, acceptance criteria, and delivery status.

## Architecture and performance

The normal project lifecycle resolves metadata from a JSON Simple index, locks
exact wheel selections, verifies and caches the wheel archives by SHA256, and
installs them into isolated project environments. The active environment can
be reused or rolled back. `ev run` launches project scripts with the locked
interpreter environment. The lower-level unpacked cache and scoped import
finder support in-process use. Static import scanning reports dependency
evidence for review.

Evok and Evok Build use the checked-in backend to build themselves. Workspaces
coordinate editable installs and distribution builds. The current workspace
builder supports the project layouts documented in the CLI guide. General
backend execution and reusable build receipts are planned below.

Use the [architecture guide](docs/architecture.md) for current implementation
behavior and the [installer measurements](docs/benchmarks.md) for timing
results with their workloads and limitations.

## Foundation

The original [CI](https://github.com/wispsy/evok/issues/1),
[version and cache primitives](https://github.com/wispsy/evok/issues/2),
[metadata and scanning](https://github.com/wispsy/evok/issues/3),
[resolution and import hooks](https://github.com/wispsy/evok/issues/4),
[builds and CLI](https://github.com/wispsy/evok/issues/5), and
[documentation](https://github.com/wispsy/evok/issues/6) established the initial
Evok implementation.

## REL-14: Installed CLI patch qualification

Publish 0.1.1 for the version flags already implemented on main. Keep metadata
and runtime versions consistent; qualify both exact installed artifacts and CLI
entry points on Python 3.12-3.14. Add immutable tag/metadata/license/hash gates
before Trusted Publishing. Preserve the historical Homebrew formula; a new
version must use its own verified archive digest, never the 0.1.0 fallback.
Update the tap through a protected PR after actual PyPI verification.

## Programmable build and application targets

The standalone `evok-build` backend now covers PEP 660 editable installs,
namespace and stub layouts, data directories, and static metadata. Its installed
qualification compares a representative package through both `evok-build` and
`uv_build`. Qualify self-hosting and each Wispsy migration separately, including
the frontend and environment workflows.

Clownfish is the first native application target. Its arm64 macOS build compiled
with Python 3.14, Nuitka 4.4, and Clang. The relocated bundle passed Clownfish's
Tk initialization and headless PTY smoke checks, with the Tcl/Tk data and
application icon present. The trial used an executable basename distinct from
the Python resource directory on a case-insensitive filesystem. Its entry
point resolved the bundled executable for Clownfish's PTY trampoline, and
Nuitka's self-execution guard was disabled for that invocation. The opt-in
`macos-app` target retains the existing bundle identifier. [Issue #22](https://github.com/wispsy/evok/issues/22)
tracks clean-host signing and production qualification.

The [Evok Project](https://github.com/orgs/wispsy/projects/24) records the
[backend foundation](https://github.com/wispsy/evok/pull/20) and
[package compatibility](https://github.com/wispsy/evok/pull/23) as completed work.

For import intelligence, use Astree's standard-library Python adapter and
Echidnae's Python-to-JavaScript compiler module graph as references. A
first-party JavaScript parser for Astree is a separate concern from Python
project inspection. Parsethon's tokenizer and source maps are useful
references for transformed sources and diagnostics.

## Evok 0.2 package management

The [Evok Project](https://github.com/orgs/wispsy/projects/24) tracks
[index resolution](https://github.com/wispsy/evok/issues/26),
[project dependency installation](https://github.com/wispsy/evok/issues/28),
[self-hosting](https://github.com/wispsy/evok/issues/25), and
[release qualification](https://github.com/wispsy/evok/issues/27).

The resolver consumes JSON Simple indexes and selects hash-identified,
interpreter-compatible universal wheels. `ev install` plans static base
dependencies for the current interpreter and switches a project-local
environment into place after the checked artifacts install successfully.
Evok builds with the published `evok-build` backend, which keeps its independent
bootstrap.

## Evok 0.3 reproducible project lifecycle

- [EDIT-01](https://github.com/wispsy/evok/issues/32) makes `ev add` and `ev remove`
  explicit TOML edits with previews. `ev prune` reports static evidence.
- [LOCK-01](https://github.com/wispsy/evok/issues/31) locks exact wheels to the
  current marker context and supplies a sync plan without another resolution.
- [ENV-01](https://github.com/wispsy/evok/issues/33) qualifies environment reuse,
  activation, rollback, and garbage collection with process leases.
- [RUN-01](https://github.com/wispsy/evok/issues/34) runs project scripts in a
  child interpreter provisioned from the lock.
- [REL-16](https://github.com/wispsy/evok/issues/30) tracks local and installed
  artifact qualification and final integration.

## Evok 0.4 independent wheel installation

- [TAG-01](https://github.com/wispsy/evok/issues/38) selects compatible CPython
  wheels for macOS and glibc Linux.
- [WHEEL-01](https://github.com/wispsy/evok/issues/37) plans and installs wheel
  files, data, scripts and metadata without an external installer.
- [CACHE-01](https://github.com/wispsy/evok/issues/39) shares verified archives
  and provides explicit cache inspection and pruning.
- [REL-17](https://github.com/wispsy/evok/issues/36) qualifies real compiled
  wheel installation on Linux and macOS and verifies the PyPI release.

## Evok 0.5 self-hosting and workspaces

[The 0.5.0 integration](https://github.com/wispsy/evok/pull/46) landed PEP 735
dependency groups, workspace discovery and graphs, shared locks and editable
installs, and coordinated distribution builds. Evok and Evok Build now build
from their checked-in backend through PEP 517 `backend-path`.

### 0.5.1 correctness and release qualification

- [GROUP-02](https://github.com/wispsy/evok/issues/53) records each project's
  base requirements once and keeps locks produced by 0.4 and 0.5.0 replayable.
- [DOC-01](https://github.com/wispsy/evok/issues/55) documents the lock and
  environment preserved on provisioning failure and records reproducible
  measurements of native provisioning and environment reuse.
- [REL-18](https://github.com/wispsy/evok/issues/54) qualifies the exact 0.5.1
  wheel and sdist, installed entry points, native wheel installation, and
  workspace bootstrap on the supported CI matrix.

## Evok 0.6 packaging compatibility and correctness

- [COMPAT-01](https://github.com/wispsy/evok/issues/61) supports PEP 508 extras
  across the dependency graph and direct wheel references with
  explicit locked provenance and artifact verification.
- [TARGET-01](https://github.com/wispsy/evok/issues/58) introduces a
  `ResolutionTarget` covering Python, implementation,
  platform, and architecture. Separate compatibility from the resolution
  host, preserve marker-dependent selections, and verify wheel tags at replay.
  Start with portable single-target locks and plan multi-target locks separately.
- [RESOLVE-01](https://github.com/wispsy/evok/issues/60) reports actionable
  resolution conflicts, including the dependency chains
  that introduced incompatible constraints.
- [ENV-02](https://github.com/wispsy/evok/issues/59) verifies reused environments
  against installed records and repairs missing or changed files while
  preserving activation and rollback. Recover interrupted lock and environment
  switches on the next operation.
- [SOURCE-01](https://github.com/wispsy/evok/issues/62) migrates the checkout to
  Evok workspace configuration and explicit local package sources.
- [SELF-02](https://github.com/wispsy/evok/issues/65) bootstraps development
  dependencies through Evok, replays committed dependency snapshots on the
  Python 3.12–3.14 CI matrix, and coordinates both workspace builds. Retain uv
  for interpreter provisioning and uv and pip for independent artifact checks.
- [REL-19](https://github.com/wispsy/evok/issues/69) qualifies the 0.6.0 wheel,
  sdist, native installation, and Evok-managed development matrix.

## Evok 0.7 programmable build infrastructure

- [TOOL-01](https://github.com/wispsy/evok/issues/75) executes installed tools
  and Python modules through the verified workspace environment.
- [ADOPT-01](https://github.com/wispsy/evok/issues/77) runs advisory Peaches
  checks in a separate development group. Test migration requires matching
  individual case outcomes on the supported Python matrix. Lint and coverage
  migration require independent differential qualification.
- [ENV-03](https://github.com/wispsy/evok/issues/79) verifies active environments
  against a current lock and detects unrecorded files, permissions, and symlinks.
- [COMPAT-02](https://github.com/wispsy/evok/issues/81) compares ordering and
  explicit specifier decisions with the `packaging` version in the CI lock.
  Candidate selection and prerelease fallback require separate qualification.
- [SOURCE-02](https://github.com/wispsy/evok/issues/82) defines explicit
  workspace and index claims and portable lock replay. Source directories
  outside workspace membership and source distribution dependencies remain
  outside the current workspace installer.
- Define a backend execution protocol for declared PEP 517 and PEP 660
  backends, including build requirements and isolation. Retain the checked-in
  bootstrap for Evok's own build.
- Introduce a build graph with declared target inputs, dependencies, and
  execution order. Record artifact identity, provenance, and verification in
  build receipts.
- Reuse verified build outputs from unchanged inputs and rebuild affected
  dependents. Qualify wheel, sdist, and editable targets before expanding to
  application bundles, runtime executables, and deployment artifacts.

### Product release gates

| Gate | State | Evidence or remaining work |
| --- | --- | --- |
| Source identity | Regression-tested for workspace sources, local wheels, local directories and verified source distributions | `tests/test_workspace.py` and `tests/test_lockfile.py` cover source conflicts, relocation, remapping, digest mismatches and offline replay. `tests/test_declared_build.py` covers declared editable and non-editable directories, isolated sdist metadata, and pinned source and artifact provenance. |
| Verified project execution | Adopted | `tests/test_run.py` and `tests/test_install.py`. Peaches' development workflow uses the locked command and repair path. |
| Managed CPython | Bounded release inventory | [PY-02](https://github.com/wispsy/evok/issues/130) pins CPython 3.11.18 for glibc Linux x64, macOS arm64, and Windows x64. `scripts/qualify_managed_python.py` exercises install, offline reuse, runtime selection, environment replay, and removal. |
| Managed CPython discovery | Refreshable multi-version inventory | [PY-03](https://github.com/wispsy/evok/issues/192) adds CPython 3.11–3.14 bundles, upstream refresh by release tag, and online discovery of missing versions. |
| Isolated declared backends | Qualified for wheel and sdist building, workspace build dependencies, and locked editables with index build wheels | `tests/test_declared_build.py` verifies editable bootstrap and hook requirements, offline repair, live source changes, and failed replacement. At Pretty Notebook `5dc06a3`, ordinary install and sync locked both setuptools projects, detected changed build configuration, and preserved the working environment. Local and workspace build wheels for locked editables remain beyond this acceptance path. |
| Build receipts and cache | Qualified for native and bounded declared reuse | [PLAN-01](https://github.com/wispsy/evok/issues/89) qualifies native digest verification and invalidation. [PLAN-02](https://github.com/wispsy/evok/issues/138) qualifies the [documented declared profiles](docs/cli.md): Evok Build 0.2.2 with a verified source or wheel, plus static standalone builds with pinned Flit, uv-build, and Hatchling. Independent uv builds match cold and warm wheel and source archive bytes. Regression checks cover input changes, concurrent callers, interrupted writes, corruption, and ordinary isolated builds for ineligible inputs. Receipts identify the selected wheels and any workspace provenance. |
| Reproducible backend | Required | Evok requires Evok Build 0.1.1 or newer. The artifact CI uses the independently built workspace backend, and the release workflow uses the published dependency. |

### Consumer adoption and broader compatibility

Independent bootstrap installs Evok and Evok Build as wheels. The native
development workflow uses Evok-managed environments, Peaches syntax and
Wispsy Core v1, and the independently qualified Peaches test runner.
The required CI retains the full Ruff policy and pytest with pytest-cov.
The paired candidates matched 119 test identities and outcomes, five
runner controls, and exact line sets in 32 files at Evok `f90aa5a`.
Broader Ruff parity and qualification of additional declared-backend profiles
remain compatibility work.

## Evok 0.8 runtime and interpreter management

- Discover, install, and select interpreters and support executable tools.
- Add member-specific dependency groups and reusable environment profiles.
- Qualify scoped import virtualization and document its isolation limits.

## Evok 0.9 performance and ecosystem qualification

- Stream wheel downloads with a configurable size limit while preserving
  digest verification and atomic cache writes. Qualify bounded concurrency
  for metadata retrieval, downloads, and independent builds.
- Measure cold and warm installs, resolution, environment reuse, and workspace
  builds across representative packages. Compare equivalent workloads against
  pip and uv with tool versions, cache state, and platform recorded. Include
  large and native wheels, substantial dependency graphs, CLI startup,
  in-process execution, memory, and disk use.
- Pilot adoption in pure-Python Wispsy libraries with static metadata, then
  qualify multi-distribution projects such as Pretty Notebook. Keep uv as a
  compatibility reference during the pilots. Evaluate optional integrations
  for transport, concurrency, analysis, workflows, and provenance while
  preserving Evok's independent bootstrap.

## Evok 1.0 production qualification

Stabilize the public Python and CLI contracts, document platform and packaging
compatibility guarantees, and qualify the release across representative
interpreter, deployment, and workspace workflows.
