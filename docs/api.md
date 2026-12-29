# Evok Python API Reference

Use `evok.execution.run_project_command(target, args=(), project=None, module=False)`
to execute a project tool through an existing lock and receive a
`subprocess.CompletedProcess`. The function uses the caller's working directory
and retains the verified environment for the lifetime of the subprocess.

`evok.lockfile.verify_active_environment(project=".")` checks the current
lock and returns the verified environment path. It raises `ValueError` when
the active environment is missing, stale, or damaged. Use `ev sync` to repair
an environment with a current lock.

`evok.declared_build.install_declared_editable(project, environment)` runs
the backend's PEP 660 hooks and installs the verified editable wheel in a
prepared virtual environment for the invoking interpreter. It checks the
editable runtime requirements against the installed dependency graph,
records the source in `direct_url.json`, and discards the intermediate wheel.
This API is for separately prepared environments. Managed workspace locks
use the native editable installer.

Evok exposes a first-class, importable Python library API for programmatic dependency resolution, cache management, and in-process ephemeral environment orchestration.

---

## 1. `Resolver` & `ResolutionGraph`

```python
from evok import InMemoryProvider, Requirement, Resolver

# Create a resolver with an in-memory or custom provider
provider = InMemoryProvider(
    {
        "httpx": {"0.27.0": ["httpcore>=1.0.0"]},
        "httpcore": {"1.0.5": []},
    }
)

resolver = Resolver(provider=provider)
graph = resolver.resolve(["httpx>=0.24.0"])

print(graph.get("httpx").version)  # 0.27.0
print(graph.to_lock_dict())
```

For real index resolution, pass `evok.index.PyPIProvider()` to `Resolver`.
The selected candidates expose the wheel filename, URL, and SHA256 through
their `wheel` attribute. See [supported wheel requirements](cli.md#ev-resolve-requirements).

---

## 2. `Environment.ephemeral()` (Zero-Venv Virtualization)

Load packages directly into `sys.meta_path` from cached directories without touching the disk:

```python
from evok import Environment

# Run within an ephemeral environment
with Environment.ephemeral(search_paths=["/path/to/custom_pkg"]) as env:
    mod = env.import_module("my_package")
    mod.do_work()

# On exit, sys.meta_path and newly imported modules are cleanly restored
```

---

## 3. `BitPackedVersion` & `SpecifierSet`

Microsecond-speed PEP 440 version arithmetic:

```python
from evok.pep440 import BitPackedVersion, SpecifierSet

v1 = BitPackedVersion("1.0.0a1")
v2 = BitPackedVersion("1.0.0")

print(v1 < v2)  # True
print(hex(v1.packed))  # 64-bit integer representation

spec = SpecifierSet(">=1.0.0,<2.0.0,!=1.5.0")
print(spec.contains("1.4.2"))  # True
print(spec.contains("1.5.0"))  # False
```

Import the packaging primitives directly when validating project metadata.
These modules load without initializing the resolver or project environment:

- `evok.pep440` parses versions and specifiers. Use
  `BitPackedVersion.normalized` for the normalized spelling and
  `SpecifierSet.contains` for version checks.
- `evok.requirements.Requirement.parse` validates PEP 508 names, extras,
  specifiers, direct references and marker syntax. The parsed name and
  extras use normalized distribution identifiers.
- `evok.markers.validate_marker` checks syntax without consulting the
  interpreter. `marker_applies` evaluates a marker against supplied runtime
  values or the current environment.

Run `python scripts/qualify_specifiers.py` with Packaging 26.4 to compare
normalization, accepted and rejected expressions, explicit version matching,
and representative marker evaluations. The application resolver still owns
candidate selection, source policy and environment-specific decisions.

---

## 4. `WheelCache` & `materialize_tree`

Zero-copy cache management and file reflink materialization:

```python
from evok.cache import WheelCache, reflink_file

cache = WheelCache()
# Unpack wheel into global cache
wheel_dir = cache.unpack_wheel("pkg-1.0.0-py3-none-any.whl")

# Materialize wheel to target directory via macOS clonefile or Linux FICLONE
stats = cache.install_to("pkg", "1.0.0", target_dir="./site-packages")
print(stats)  # {'clonefile': 12}
```

---

## 5. `ast_scanner.scan_project()`

Inspect codebases for import statements and audit dependencies:

```python
from evok.ast_scanner import scan_project

result = scan_project(".")
print("Inferred Packages:", result.inferred_packages)
print("Missing Dependencies:", result.missing_dependencies)
print("Unused Dependencies:", result.unused_dependencies)
```

---

## 6. Project inspection and build planning

```python
from evok import Project
from evok_build import Builder

project = Project.load(".")
print(project.name, project.metadata.dependencies)
builder = Builder(project)
plan = builder.plan("wheel")
for entry in plan.files:
    print(entry.archive_path, entry.reason)
artifact = builder.execute(plan)
print(artifact.path, artifact.sha256)
```

`Project.load()` reads the declared metadata and build-system settings for any
project with a `pyproject.toml`. A dynamic version is visible in
`project.metadata.dynamic` until the project's backend supplies its value.
Evok Build currently produces pure-Python wheel and sdist artifacts from
static metadata.

## 7. Project dependency installation

```python
from evok.install import execute_install, plan_install

plan = plan_install(".")
for wheel in plan.wheels:
    print(wheel.filename, wheel.sha256)
print(execute_install(plan))
```

The plan specifies the wheels chosen for the current interpreter.
`execute_install()` verifies the artifact bytes and activates the completed
environment once installation succeeds. It returns the `.evok/venv` symlink on
POSIX and the active generation's directory on Windows.

`evok.lockfile.plan_lock()` resolves an immutable `Lockfile`. Pass an explicit
`evok.targets.ResolutionTarget` to resolve for a different interpreter or platform.

```python
from evok.lockfile import plan_lock
from evok.targets import ResolutionTarget

target = ResolutionTarget("3.14", "cpython", "linux", "aarch64", platform_version="2.17")
lock = plan_lock(".", target=target)
```

`write_lock()` persists it after checking the current project declarations.
`plan_sync()` loads a fresh lock into an `InstallPlan` without index queries.
`locked_environment()` provisions and holds the selected environment for the
duration of a context manager. `ProjectEnvironments` provides environment
inspection, activation, rollback and cleanup.

`evok.wheel_install.plan_wheel_install(environment, filename, content)` verifies
wheel contents and returns file placements and generated launchers for a
virtual environment. `execute_wheel_install(plan, content)` applies the plan,
refusing collisions and recording the installed files.
