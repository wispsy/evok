"""Command-line interface for evok (ev / evok).

Designed for low startup latency (~15ms) using lazy imports and stdlib argparse.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def cmd_init(args: argparse.Namespace) -> int:
    """Initialize a new clean Python project."""
    target_dir = Path(args.path or ".").resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    name = args.name or target_dir.name

    pyproject = target_dir / "pyproject.toml"
    if pyproject.exists() and not args.force:
        print(f"Error: {pyproject} already exists. Use --force to overwrite.", file=sys.stderr)
        return 1

    pyproject.write_text(
        f"""[project]
name = "{name}"
version = "0.1.0"
description = "A new Python project created with evok"
readme = "README.md"
requires-python = ">=3.11"
dependencies = []

[build-system]
requires = ["evok-build>=0.2.0,<0.3.0"]
build-backend = "evok_build.backend"
""",
        encoding="utf-8",
    )

    readme = target_dir / "README.md"
    if not readme.exists():
        readme.write_text(f"# {name}\n\nCreated with evok.\n", encoding="utf-8")

    pkg_dir = target_dir / "src" / name.replace("-", "_")
    pkg_dir.mkdir(parents=True, exist_ok=True)
    init_file = pkg_dir / "__init__.py"
    if not init_file.exists():
        init_file.write_text(
            f'"""{name} package."""\n\n__version__ = "0.1.0"\n',
            encoding="utf-8",
        )

    tests_dir = target_dir / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)
    test_file = tests_dir / "test_basic.py"
    if not test_file.exists():
        test_file.write_text(
            f"import {name.replace('-', '_')}\n\ndef test_version():\n    assert {name.replace('-', '_')}.__version__ == '0.1.0'\n",
            encoding="utf-8",
        )

    print(f"Initialized clean evok project '{name}' at {target_dir}")
    return 0


def cmd_build(args: argparse.Namespace) -> int:
    """Build wheel, sdist, and optional zipapp."""
    project_dir = Path(args.path or ".").resolve()
    dist_dir = Path(args.dist or (project_dir / "dist")).resolve()
    if args.backend == "declared":
        return cmd_build_declared(args, project_dir, dist_dir)
    from evok_build import Builder

    from evok.builder import build_zipapp

    if args.cache:
        return cmd_build_cached(args, project_dir, dist_dir)
    if args.config_setting or args.receipt:
        print("Error: --config-setting requires --backend declared and --receipt requires a receipt-producing build", file=sys.stderr)
        return 1
    if args.workspace or args.package:
        return cmd_build_workspace(args, project_dir)
    if args.target == "macos-app":
        import subprocess

        from evok_build.macos import build_macos_app, plan_macos_app

        try:
            if args.zipapp:
                raise ValueError("--zipapp applies to the default distribution build")
            plan = plan_macos_app(project_dir)
            if args.dry_run:
                print(f"Would compile {plan.entry_point} into {dist_dir / plan.filename}")
            else:
                print(f"Built macOS app: {build_macos_app(plan, dist_dir)}")
        except (OSError, TypeError, ValueError, subprocess.SubprocessError) as error:
            print(f"Error: {error}", file=sys.stderr)
            return 1
        return 0

    builder = Builder(project_dir)

    for target in ("wheel", "sdist"):
        plan = builder.plan(target)
        if args.dry_run:
            print(f"Would build {target}: {dist_dir / plan.filename}")
            for entry in plan.files:
                print(f"  {entry.archive_path} <- {entry.path.as_posix()} ({entry.reason})")
            for name in plan.generated:
                print(f"  {name} (generated)")
        else:
            artifact = builder.execute(plan, dist_dir)
            print(f"Built {target}: {artifact.path.name} -> {artifact.path}")

    if args.zipapp:
        src_dir = project_dir / "src" if (project_dir / "src").is_dir() else project_dir
        zipapp_path = dist_dir / f"{project_dir.name}.pyz"
        if args.dry_run:
            print(f"Would build zipapp: {zipapp_path} from {src_dir}")
        else:
            build_zipapp(src_dir, zipapp_path)
            print(f"Built standalone zipapp: {zipapp_path.name} -> {zipapp_path}")

    return 0


def cmd_publish(args: argparse.Namespace) -> int:
    import json

    from evok.project import Project
    from evok.publish import plan_publish, upload_publish

    try:
        project = Project.load(args.path)
        directory = args.dist or project.root / "dist"
        publish = upload_publish if args.upload else plan_publish
        print(json.dumps(publish(project, directory, args.publish_url), indent=2))
    except (OSError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


def cmd_build_declared(args: argparse.Namespace, directory: Path, dist: Path) -> int:
    import subprocess
    import zipfile

    from evok.build_cache import build_declared_cached
    from evok.declared_build import build_declared, preview_declared
    from evok.project_files import replace_project_file
    from evok.resolver import ResolutionError

    try:
        if args.workspace or args.package or args.target or args.zipapp:
            raise ValueError("Declared builds produce a single project's wheel and sdist")
        settings = {}
        for setting in args.config_setting:
            key, separator, value = setting.partition("=")
            if not key or not separator:
                raise ValueError("Expected --config-setting KEY=VALUE")
            previous = settings.get(key)
            if isinstance(previous, list):
                previous.append(value)
            else:
                settings[key] = value if previous is None else [previous, value]
        if args.receipt and args.receipt.suffix != ".json":
            raise ValueError("Build receipt filename must end with .json")
        if args.dry_run:
            if args.receipt:
                raise ValueError("--receipt requires executing the declared build")
            print(preview_declared(directory, dist, config_keys=tuple(sorted(settings))))
            if args.cache:
                print("Cache reuse requires a qualified backend and build inputs.")
            return 0
        build = build_declared_cached if args.cache else build_declared
        receipt = build(
            directory, dist, index_url=args.index_url, config_settings=settings or None
        )
        if args.receipt:
            replace_project_file(args.receipt, receipt.to_json().encode())
        for artifact in receipt.artifacts:
            print(f"Built {artifact.target}: {artifact.path}")
    except (OSError, ValueError, TypeError, ResolutionError, subprocess.SubprocessError,
            zipfile.BadZipFile) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


def cmd_build_cached(args: argparse.Namespace, directory: Path, dist: Path) -> int:
    import tarfile
    import zipfile

    from evok.build_cache import build_native_cached
    from evok.project_files import replace_project_file

    try:
        if args.workspace or args.package or args.dry_run or args.target or args.zipapp or args.config_setting:
            raise ValueError("Native cache supports single-project wheel and sdist builds")
        if args.receipt and args.receipt.suffix != ".json":
            raise ValueError("Build receipt filename must end with .json")
        receipt = build_native_cached(directory, dist)
        if args.receipt:
            replace_project_file(args.receipt, receipt.to_json().encode())
        for artifact in receipt.artifacts:
            print(f"Built {artifact.target}: {artifact.path} (cache {artifact.cache})")
    except (OSError, TypeError, ValueError, KeyError, tarfile.TarError, zipfile.BadZipFile) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


def cmd_build_workspace(args: argparse.Namespace, directory: Path) -> int:
    from evok.builder import execute_workspace_build, plan_workspace_build
    from evok.workspace import Workspace

    try:
        if args.target or args.zipapp:
            raise ValueError("Workspace builds produce wheels and source distributions")
        workspace = Workspace.discover(directory)
        if workspace is None:
            raise ValueError(f"No Evok workspace found at {directory}")
        dist = Path(args.dist or (workspace.root / "dist")).resolve()
        plans = plan_workspace_build(workspace, tuple(args.package))
        if args.dry_run:
            for _, plan in plans:
                root = plan.project_root.relative_to(workspace.root)
                print(f"Would build {plan.target}: {dist / plan.filename} from {root}")
        else:
            for artifact in execute_workspace_build(plans, dist):
                print(f"Built {artifact.target}: {artifact.path}")
    except (OSError, TypeError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


def cmd_scan(args: argparse.Namespace) -> int:
    """Run AST dependency audit."""
    from evok.ast_scanner import scan_project

    project_dir = Path(args.path or ".").resolve()
    res = scan_project(project_dir)

    print(f"AST Scan Results for: {project_dir}")
    print(f"  Total Imported Modules: {len(res.all_imports)}")
    print(f"  Inferred PyPI Packages: {sorted(res.inferred_packages) or 'None'}")
    print(f"  Declared Dependencies:  {sorted(res.declared_dependencies) or 'None'}")

    if res.missing_dependencies:
        print("\n  [!] Missing Dependencies (imported but not declared):")
        for pkg in sorted(res.missing_dependencies):
            print(f"      + {pkg}")

    if res.unused_dependencies:
        print("\n  [-] Declared dependencies with no observed static import:")
        for pkg in sorted(res.unused_dependencies):
            print(f"      - {pkg}")

    if not res.missing_dependencies and not res.unused_dependencies:
        print("\n  Dependencies are in sync with codebase imports.")

    return 0


def cmd_workspace_graph(args: argparse.Namespace) -> int:
    from evok.workspace import Workspace

    try:
        workspace = Workspace.discover(args.path)
        if workspace is None:
            raise ValueError(f"No Evok workspace found at {args.path}")
        graph = workspace.graph(include_build=args.build)
        for name in graph.order():
            path = workspace.projects[name].root.relative_to(workspace.root)
            dependencies = ", ".join(graph.dependencies[name])
            print(f"{name} ({path})" + (f" -> {dependencies}" if dependencies else ""))
    except (OSError, TypeError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


def cmd_prune(args: argparse.Namespace) -> int:
    """Report declarations with no observed static import."""
    from evok.ast_scanner import scan_project

    project_dir = Path(args.path or ".").resolve()
    res = scan_project(project_dir)

    if not res.unused_dependencies:
        print("Every declared dependency has an observed static import.")
        return 0

    print("Declared dependencies with no observed static import:")
    for dependency in sorted(res.unused_dependencies):
        print(f"  {dependency}")
    print("Review runtime uses and use ev remove --dry-run to preview a specific removal.")
    return 0


def cmd_edit_dependencies(args: argparse.Namespace) -> int:
    from evok.inline_script import plan_script_dependency_edit
    from evok.project_edit import plan_dependency_edit

    try:
        changes = {args.command: tuple(args.dependencies)}
        if args.script is None:
            edit = plan_dependency_edit(args.project or ".", **changes)
        else:
            edit = plan_script_dependency_edit(args.script, **changes)
        if args.dry_run:
            preview = edit.preview()
            print(preview.rstrip("\n") if preview else "No dependency changes.")
        else:
            subject = "script" if args.script is not None else "project"
            print(f"Updated {subject} dependencies." if edit.execute() else "No dependency changes.")
    except (OSError, SyntaxError, TypeError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


def cmd_resolve(args: argparse.Namespace) -> int:
    """Resolve dependency constraints against a package index."""
    import zipfile

    from evok.index import PyPIProvider
    from evok.resolver import ResolutionError, Resolver

    try:
        graph = Resolver(PyPIProvider(args.index_url)).resolve(args.requirements)
    except (OSError, ResolutionError, TypeError, ValueError, zipfile.BadZipFile) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1

    print("Resolved Graph:")
    for name, cand in sorted(graph.packages.items()):
        print(f"  {name} == {cand.version}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    """Execute a script with its project or inline dependencies."""
    import os
    import runpy
    import subprocess
    import zipfile

    from evok.environment import Environment
    from evok.inline_script import read_script_metadata, script_environment, script_lock_path
    from evok.lockfile import locked_environment
    from evok.project import find_project
    from evok.resolver import ResolutionError
    from evok.venv_paths import python_path, scripts_path
    from evok.workspace import Workspace

    script_path = Path(args.script).resolve()
    if not script_path.is_file():
        print(f"Error: Script not found: {script_path}", file=sys.stderr)
        return 1

    try:
        metadata = read_script_metadata(script_path)
        if metadata is not None:
            if args.lock_target is not None:
                raise ValueError("--lock-target requires a project lock")
            environment_context = script_environment(script_path, metadata, index_url=args.index_url)
        else:
            adjacent = script_lock_path(script_path)
            if adjacent.exists() or adjacent.is_symlink():
                raise ValueError(f"Script lock requires inline metadata at {script_path}")
            if args.index_url is not None:
                raise ValueError("--index-url requires inline script metadata")
            workspace = Workspace.discover(script_path.parent)
            project = (
                workspace.root_project if workspace is not None else find_project(script_path.parent)
            )
            if project is not None:
                environment_context = locked_environment(project.root, lock_target=args.lock_target)
            elif args.lock_target is not None:
                raise ValueError("--lock-target requires a project lock")
            else:
                environment_context = None
        if environment_context is not None:
            with environment_context as (_, environment):
                scripts = scripts_path(environment)
                variables = os.environ | {
                    "VIRTUAL_ENV": str(environment),
                    "PATH": str(scripts) + os.pathsep + os.environ.get("PATH", os.defpath),
                }
                completed = subprocess.run(
                    [str(python_path(environment)), "-E", str(script_path), *args.args],
                    env=variables,
                    check=False,
                )
            return completed.returncode if completed.returncode >= 0 else 128 - completed.returncode
    except (
        OSError,
        ResolutionError,
        TypeError,
        ValueError,
        subprocess.SubprocessError,
        zipfile.BadZipFile,
    ) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1

    original_argv = sys.argv
    try:
        with Environment.ephemeral():
            sys.argv = [str(script_path), *args.args]
            runpy.run_path(str(script_path), run_name="__main__")
    finally:
        sys.argv = original_argv
    return 0


def cmd_exec(args: argparse.Namespace) -> int:
    """Run an installed executable or a Python module in a locked environment."""
    import subprocess
    import zipfile

    from evok.execution import run_project_command
    from evok.resolver import ResolutionError

    try:
        if args.command == "tool":
            from evok.tools import run_tool

            result = run_tool(args.distribution, args.target, args.args, index_url=args.index_url)
        else:
            result = run_project_command(
                args.target, args.args, project=args.project, module=args.module,
                lock_target=args.lock_target,
            )
    except (
        OSError,
        ResolutionError,
        TypeError,
        ValueError,
        subprocess.SubprocessError,
        zipfile.BadZipFile,
    ) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return result.returncode if result.returncode >= 0 else 128 - result.returncode


def cmd_tool(args: argparse.Namespace) -> int:
    """Manage user-wide isolated tool installations."""
    import subprocess
    import zipfile

    from evok.managed_tools import ManagedTools
    from evok.resolver import ResolutionError

    if args.action == "run":
        return cmd_exec(args)

    store = ManagedTools()
    try:
        if args.action == "list":
            bin_dir, tools = store.list()
            if not tools:
                print("No tools installed.")
                return 0
            for name, tool in sorted(tools.items()):
                print(f"{name} {tool.current.version}")
                for command in tool.current.commands:
                    print(f"  {bin_dir / command}")
            return 0
        if args.action == "install":
            version = store.install(args.distribution, index_url=args.index_url)
            verb = "Installed"
        elif args.action == "upgrade":
            version = store.upgrade(args.distribution, index_url=args.index_url)
            verb = "Upgraded"
        elif args.action == "rollback":
            version = store.rollback(args.distribution)
            verb = "Restored"
        else:
            version = store.remove(args.distribution)
            verb = "Removed"
        print(f"{verb} {args.distribution} ({version.version})")
    except (OSError, ResolutionError, TypeError, ValueError, subprocess.SubprocessError, zipfile.BadZipFile) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


def cmd_install(args: argparse.Namespace) -> int:
    """Install the current project's declared dependencies into an Evok environment."""
    import os
    import subprocess
    import zipfile

    from evok.lockfile import locked_environment, plan_lock, plan_sync, select_lock
    from evok.resolver import ResolutionError

    try:
        if args.command == "install" and args.lock_target is not None and args.locked_wheels is None:
            raise ValueError("--lock-target on ev install requires --locked-wheels")
        update = (
            plan_lock(
                args.path,
                index_url=args.index_url,
                groups=tuple(args.group),
                snapshot=select_lock(args.locked_wheels.read_text(encoding="utf-8"), args.lock_target)
                if args.locked_wheels
                else None,
            )
            if args.command == "install"
            else None
        )
        if args.dry_run:
            plan = (
                plan_sync(args.path, lock_target=args.lock_target)
                if update is None else update.install_plan(args.path)
            )
            print(f"Would install {len(plan.wheels)} wheel(s) into {plan.environment}")
            for wheel in plan.wheels:
                print(f"  {wheel.filename} sha256:{wheel.sha256}")
            for editable in plan.editables:
                print(f"  {editable.name} (editable from {editable.path})")
        else:
            lock_target = args.lock_target if update is None else None
            with locked_environment(args.path, update=update, lock_target=lock_target) as (plan, environment):
                location = environment if os.name == "nt" else plan.environment
                message = (
                    f"Environment ready at {location} with {len(plan.wheels)} wheel(s)"
                )
                if plan.editables:
                    message += f" and {len(plan.editables)} editable project(s)"
                print(message)
    except (
        OSError,
        ResolutionError,
        TypeError,
        ValueError,
        subprocess.SubprocessError,
        zipfile.BadZipFile,
    ) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


def cmd_lock(args: argparse.Namespace) -> int:
    import zipfile

    from evok.inline_script import plan_script_lock, script_lock_path
    from evok.lockfile import load_lock_targets, plan_lock, plan_lock_matrix, write_lock
    from evok.project_files import replace_project_file
    from evok.resolver import ResolutionError
    from evok.targets import ResolutionTarget

    try:
        target = None
        if (
            any(
                value is not None
                for value in (
                    args.python,
                    args.platform,
                    args.arch,
                    args.platform_version,
                    args.implementation,
                    args.platform_release,
                    args.platform_build,
                )
            )
            or args.free_threaded
            or args.debug
        ):
            if not all((args.python, args.platform, args.arch)):
                raise ValueError("An explicit target requires --python, --platform, and --arch")
            target = ResolutionTarget(
                python=args.python,
                implementation=args.implementation or "cpython",
                platform=args.platform,
                architecture=args.arch,
                platform_version=args.platform_version,
                free_threaded=args.free_threaded,
                debug=args.debug,
                platform_release=args.platform_release,
                platform_build=args.platform_build,
            )
        if args.targets is not None and (target is not None or args.script is not None):
            raise ValueError("--targets cannot be combined with --script or single-target flags")
        if args.script is not None:
            if args.path != "." or args.group or target is not None:
                raise ValueError("--script cannot be combined with a project path, group, or target")
            script = Path(args.script).resolve()
            lock = plan_script_lock(script, index_url=args.index_url)
            if args.dry_run:
                print(lock.to_json(), end="")
            else:
                path = script_lock_path(script)
                replace_project_file(path, lock.to_json().encode())
                print(f"Wrote {path}")
        else:
            if args.targets is None:
                lock = plan_lock(
                    args.path, index_url=args.index_url, groups=tuple(args.group), target=target
                )
            else:
                lock = plan_lock_matrix(
                    args.path, load_lock_targets(args.targets),
                    index_url=args.index_url, groups=tuple(args.group),
                )
            if args.dry_run:
                print(lock.to_json(), end="")
            else:
                print(f"Wrote {write_lock(args.path, lock)}")
    except (OSError, ResolutionError, TypeError, ValueError, zipfile.BadZipFile) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    from evok.lock_export import export_lock

    try:
        contents = export_lock(args.path, args.format, lock_target=args.lock_target)
    except (OSError, TypeError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    print(contents, end="")
    return 0


def cmd_environment(args: argparse.Namespace) -> int:
    import json
    import subprocess

    from evok.lockfile import environment_root, verify_active_environment
    from evok.project_env import ProjectEnvironments, environment_lease
    from evok.project_files import project_mutex
    from evok.venv_paths import python_path

    try:
        if args.action == "verify":
            print(f"Verified {verify_active_environment(args.project, lock_target=args.lock_target)}")
            return 0
        store = ProjectEnvironments(environment_root(args.project))
        if args.action == "packages":
            from contextlib import ExitStack

            with ExitStack() as stack:
                with project_mutex(store.root):
                    active = store.active() if args.name is None else None
                    selected = next(
                        (env for env in store.installed()
                         if env.name == args.name or env.path == active),
                        None,
                    )
                    if selected is None:
                        raise ValueError("No matching completed environment")
                    stack.enter_context(environment_lease(selected.path))
                program = (
                    "import importlib.metadata, json, re, sys, sysconfig\n"
                    "base = dict(base=sys.argv[1], platbase=sys.argv[1])\n"
                    "paths = sorted({sysconfig.get_path(key, 'venv', vars=base.copy()) "
                    "for key in ('purelib', 'platlib')})\n"
                    "rows = [{'name': dist.metadata['Name'], 'version': dist.version} "
                    "for dist in importlib.metadata.distributions(path=paths) "
                    "if dist.metadata['Name'] and dist.version]\n"
                    "rows.sort(key=lambda row: (re.sub(r'[-_.]+', '-', row['name'].lower()), "
                    "row['version'], row['name']))\n"
                    "print(json.dumps(rows, indent=2))\n"
                )
                result = subprocess.run(
                    [str(python_path(selected.path)), "-I", "-S", "-c", program, str(selected.path)],
                    capture_output=True, text=True, check=True, timeout=15,
                )
                print(result.stdout, end="")
            return 0
        if args.action == "gc":
            paths = store.collect(older_than_days=args.older_than_days, apply=args.apply)
            message = "Removed" if args.apply else "Would remove"
            print(
                "\n".join(f"{message} {path}" for path in paths)
                or "No environments eligible for removal."
            )
        elif args.action == "activate":
            print(f"Activated {store.activate(args.name)}")
        elif args.action == "rollback":
            print(f"Activated {store.rollback()}")
        else:
            with project_mutex(store.root):
                active = store.active()
                rows = [
                    {
                        "name": env.name,
                        "path": str(env.path),
                        "identity": env.identity,
                        "created_at": env.created_at,
                        "active": env.path == active,
                    }
                    for env in store.installed()
                ]
            if args.action == "list":
                for row in rows:
                    print(
                        f"{'*' if row['active'] else ' '} {row['name']}  {row['identity'] or 'legacy'}"
                    )
                if not rows:
                    print("No completed environments.")
            else:
                for row in rows:
                    if row["name"] == args.name or (args.name is None and row["active"]):
                        print(json.dumps(row, indent=2))
                        break
                else:
                    raise ValueError("No matching completed environment")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


def cmd_cache(args: argparse.Namespace) -> int:
    from evok.artifact_cache import ArtifactCache

    cache = ArtifactCache()
    try:
        if args.action == "info":
            entries = cache.entries()
            print(
                f"{len(entries)} cached wheel artifact(s), {sum(entry.size for entry in entries)} bytes"
            )
            print(cache.directory)
        else:
            entries = cache.collect(older_than_days=args.older_than_days, apply=args.apply)
            verb = "Removed" if args.apply else "Would remove"
            for entry in entries:
                print(f"{verb} {entry.sha256} ({entry.size} bytes)")
            if not entries:
                print("No wheel artifacts eligible for removal.")
    except (OSError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


def cmd_python(args: argparse.Namespace) -> int:
    from evok.managed_python import ManagedPythons

    store = ManagedPythons()
    try:
        if args.action == "list":
            if args.available:
                for release in store.available():
                    print(release.version)
            else:
                for runtime in store.installed():
                    print(f"{runtime.release.version}\t{runtime.executable}")
        elif args.action == "install":
            runtime = store.install(args.version, offline=args.offline)
            print(f"Installed Python {runtime.release.version} at {runtime.executable}")
        elif args.action == "refresh":
            count = store.refresh(args.tag)
            print(f"Added {count} archive records to the managed Python inventory")
        else:
            store.remove(args.version)
            print(f"Removed Python {args.version}")
    except (OSError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


def cmd_venv(args: argparse.Namespace) -> int:
    import os
    import shutil
    import venv

    destination = Path(args.path).expanduser().absolute()
    try:
        destination.mkdir()
        try:
            venv.EnvBuilder(symlinks=os.name != "nt").create(destination)
        except BaseException:
            shutil.rmtree(destination, ignore_errors=True)
            raise
    except FileExistsError:
        print(f"Error: Virtual environment destination already exists: {destination}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    print(f"Created virtual environment at {destination}")
    return 0


def cmd_info(args: argparse.Namespace) -> int:
    """Display runtime environment and filesystem capabilities."""
    import platform

    from evok import __version__
    from evok.cache import default_cache_dir, reflink_file

    print(f"evok version:     {__version__}")
    print(f"Python runtime:   {platform.python_implementation()} {sys.version.split()[0]}")
    print(f"Platform:         {sys.platform} ({platform.machine()})")
    cache_dir = default_cache_dir()
    print(f"Cache Directory:  {cache_dir}")

    # Test reflink support
    test_src = cache_dir / ".reflink_test_src"
    test_dst = cache_dir / ".reflink_test_dst"
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        test_src.write_text("test", encoding="utf-8")
        st = reflink_file(test_src, test_dst)
        print(f"Reflink Strategy: {st}")
    except (OSError, RuntimeError) as e:
        print(f"Reflink Strategy: copy ({e})")
    finally:
        if test_src.exists():
            test_src.unlink()
        if test_dst.exists():
            test_dst.unlink()

    return 0


def _operation_interpreter(args: argparse.Namespace):
    from evok.inline_script import read_script_metadata
    from evok.interpreters import select_interpreter
    from evok.lockfile import environment_root
    from evok.project import Project, find_project
    from evok.workspace import Workspace

    request = args.with_python
    if args.command == "tool":
        return select_interpreter(request, None, None)

    script = getattr(args, "script", None)
    if script is not None:
        path = Path(script).resolve()
        if not path.is_file():
            return None
        metadata = read_script_metadata(path)
        if metadata is not None or args.command == "lock":
            requires = metadata.requires_python if metadata is not None else None
            return select_interpreter(request, path.parent, requires)
        directory = path.parent
    elif args.command == "exec":
        directory = Path(args.project or ".").expanduser().resolve()
    elif args.command == "venv":
        directory = Path.cwd()
        if args.python is not None:
            request = args.python
    else:
        root = environment_root(args.path)
        project = Project.load(root)
        return select_interpreter(request, root, project.metadata.requires_python)

    workspace = Workspace.discover(directory)
    project = workspace.root_project if workspace is not None else find_project(directory)
    if project is not None:
        return select_interpreter(request, project.root, project.metadata.requires_python)
    return select_interpreter(request, directory, None)


def main(argv: list[str] | None = None, *, _selected: bool = False) -> int:
    """Entry point for ev and evok CLI."""
    from evok import __version__

    if argv is None:
        argv = sys.argv[1:]

    if argv and argv[0] in ("-v", "--version"):
        print(f"evok {__version__}")
        return 0

    if argv and argv[0] == "venv":
        from evok.interpreters import _VERSION

        argv = list(argv)
        for index, argument in enumerate(argv[1:], start=1):
            if argument == "--":
                break
            version = argument.removeprefix("--python")
            if version != argument and _VERSION.fullmatch(version):
                argv[index] = f"--python={version}"

    parser = argparse.ArgumentParser(
        prog="ev",
        description="evok: Pure-Python high-performance package manager and virtualization runtime",
    )
    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=f"evok {__version__}",
    )
    subparsers = parser.add_subparsers(dest="command", help="Subcommand to execute")

    # init
    p_init = subparsers.add_parser("init", help="Initialize a new project")
    p_init.add_argument("path", nargs="?", default=".", help="Project directory")
    p_init.add_argument("--name", help="Project name")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing project files")

    # build
    p_build = subparsers.add_parser("build", help="Build wheel and sdist")
    p_build.add_argument("path", nargs="?", default=".", help="Project directory")
    p_build.add_argument("--dist", help="Output directory")
    p_build.add_argument("--backend", choices=("native", "declared"), default="native")
    p_build.add_argument("--cache", action="store_true", help="Reuse verified build artifacts")
    p_build.add_argument("--config-setting", action="append", default=[], metavar="KEY=VALUE")
    p_build.add_argument("--index-url", default="https://pypi.org/simple/")
    p_build.add_argument("--receipt", type=Path, help="Write a verified declared build receipt")
    p_build.add_argument("--target", choices=("macos-app",), help="Build an application target")
    p_build.add_argument("--dry-run", action="store_true", help="Show the planned build files")
    p_build.add_argument("--workspace", action="store_true", help="Build all workspace projects")
    p_build.add_argument(
        "--package",
        action="append",
        default=[],
        help="Build a workspace project and its dependencies",
    )
    p_build.add_argument(
        "--zipapp", action="store_true", help="Also generate executable .pyz zipapp"
    )

    p_publish = subparsers.add_parser("publish", help="Verify and publish local artifacts")
    p_publish.add_argument("path", nargs="?", default=".", help="Project directory")
    p_publish.add_argument("--dist", type=Path, help="Directory containing built artifacts")
    p_publish.add_argument("--publish-url", default="https://upload.pypi.org/legacy/")
    publish_mode = p_publish.add_mutually_exclusive_group(required=True)
    publish_mode.add_argument("--dry-run", action="store_true", help="Print the local plan")
    publish_mode.add_argument("--upload", action="store_true", help="Upload using EVOK_PUBLISH_TOKEN")

    # scan
    p_scan = subparsers.add_parser("scan", help="Audit AST imports vs declared dependencies")
    p_scan.add_argument("path", nargs="?", default=".", help="Project directory")

    p_workspace = subparsers.add_parser("workspace", help="Inspect a workspace")
    workspace_actions = p_workspace.add_subparsers(dest="action", required=True)
    p_graph = workspace_actions.add_parser("graph", help="List local projects and dependencies")
    p_graph.add_argument("path", nargs="?", default=".", help="Workspace or member directory")
    p_graph.add_argument("--build", action="store_true", help="Include local build requirements")

    # prune
    p_prune = subparsers.add_parser(
        "prune", help="Report declarations without observed static imports"
    )
    p_prune.add_argument("path", nargs="?", default=".", help="Project directory")

    for name, help_text, metavar in (
        ("add", "Add declared project requirements", "requirement"),
        ("remove", "Remove declared project requirements by package name", "package"),
    ):
        edit_parser = subparsers.add_parser(name, help=help_text)
        edit_parser.add_argument("dependencies", nargs="+", metavar=metavar)
        edit_target = edit_parser.add_mutually_exclusive_group()
        edit_target.add_argument("--project", help="Project directory")
        edit_target.add_argument("--script", type=Path, help="Standalone PEP 723 script")
        edit_parser.add_argument(
            "--dry-run", action="store_true", help="Show the proposed TOML edit"
        )

    # resolve
    p_resolve = subparsers.add_parser("resolve", help="Resolve dependencies from a package index")
    p_resolve.add_argument("requirements", nargs="+", help="Package requirements")
    p_resolve.add_argument(
        "--index-url", default="https://pypi.org/simple/", help="JSON Simple API URL"
    )

    p_install = subparsers.add_parser(
        "install", help="Install project dependencies into an isolated Evok environment"
    )
    p_install.add_argument("path", nargs="?", default=".", help="Project directory")
    p_install.add_argument(
        "--index-url", default="https://pypi.org/simple/", help="JSON Simple API URL"
    )
    p_install.add_argument("--dry-run", action="store_true", help="Show selected wheels and hashes")
    p_install.add_argument(
        "--locked-wheels",
        type=Path,
        help="Resolve external dependencies from an existing lock's wheels",
    )
    p_install.add_argument("--lock-target", help="Named selection from --locked-wheels")
    p_install.add_argument(
        "--group", action="append", default=[], help="Include a dependency group"
    )

    p_lock = subparsers.add_parser("lock", help="Resolve and record an exact dependency selection")
    p_lock.add_argument("path", nargs="?", default=".", help="Project directory")
    p_lock.add_argument("--script", help="Write a shareable lock next to a PEP 723 script")
    p_lock.add_argument(
        "--index-url", default="https://pypi.org/simple/", help="JSON Simple API URL"
    )
    p_lock.add_argument("--dry-run", action="store_true", help="Print the proposed lockfile")
    p_lock.add_argument("--group", action="append", default=[], help="Include a dependency group")
    p_lock.add_argument("--targets", type=Path, help="TOML manifest of named targets or marker partitions")

    p_lock.add_argument("--python", help="Target Python version, e.g. 3.14 or 3.14.2")
    p_lock.add_argument("--platform", choices=("macos", "linux", "windows"), help="Target OS")
    p_lock.add_argument("--arch", help="Target architecture, e.g. aarch64")
    p_lock.add_argument("--platform-version", help="macOS deployment or Linux glibc floor")
    p_lock.add_argument("--implementation", help="Target Python implementation (default cpython)")
    p_lock.add_argument("--free-threaded", action="store_true", help="Select the free-threaded ABI")
    p_lock.add_argument("--debug", action="store_true", help="Select the debug ABI")
    p_lock.add_argument("--platform-release", help="Value for the platform_release marker")
    p_lock.add_argument("--platform-build", help="Value for the platform_version marker")

    p_export = subparsers.add_parser("export", help="Export exact wheels from evok.lock")
    p_export.add_argument("path", nargs="?", default=".", help="Project directory")
    p_export.add_argument("--format", choices=("requirements", "pylock"), default="requirements")
    p_export.add_argument("--lock-target", help="Named selection from a lock matrix")

    p_sync = subparsers.add_parser("sync", help="Install exact wheels from evok.lock")
    p_sync.add_argument("path", nargs="?", default=".", help="Project directory")
    p_sync.add_argument("--dry-run", action="store_true", help="Show locked wheels and hashes")
    p_sync.add_argument("--lock-target", help="Named selection from a lock matrix")

    p_env = subparsers.add_parser("env", help="Inspect and manage project environments")
    env_actions = p_env.add_subparsers(dest="action", required=True)
    for name, help_text in (
        ("list", "List completed environments"),
        ("inspect", "Show one completed environment"),
        ("packages", "List installed distributions in a completed environment"),
        ("verify", "Verify the active environment against evok.lock"),
        ("activate", "Switch the active environment"),
        ("rollback", "Switch to the previously active environment"),
        ("gc", "Preview or remove old inactive environments"),
    ):
        action = env_actions.add_parser(name, help=help_text)
        action.add_argument("--project", default=".", help="Project directory")
        if name == "verify":
            action.add_argument("--lock-target", help="Named selection from a lock matrix")
        if name in {"inspect", "packages"}:
            action.add_argument("name", nargs="?", help="Environment name (default is active)")
        if name == "activate":
            action.add_argument("name", help="Environment name")
        if name == "gc":
            mode = action.add_mutually_exclusive_group()
            mode.add_argument("--dry-run", action="store_true", help="Preview removal (default)")
            mode.add_argument(
                "--apply", action="store_true", help="Remove the eligible environments"
            )
            action.add_argument(
                "--older-than-days", type=int, default=7, help="Minimum age in days"
            )

    p_cache = subparsers.add_parser("cache", help="Inspect and manage cached wheel archives")
    cache_actions = p_cache.add_subparsers(dest="action", required=True)
    cache_actions.add_parser("info", help="Show cached wheel count and size")
    p_prune_cache = cache_actions.add_parser(
        "prune", help="Preview or remove old cached wheel archives"
    )
    mode = p_prune_cache.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Preview removal (default)")
    mode.add_argument("--apply", action="store_true", help="Remove eligible cached archives")
    p_prune_cache.add_argument(
        "--older-than-days", type=int, default=30, help="Minimum age in days"
    )

    # run
    p_run = subparsers.add_parser("run", help="Run a script with its project or inline dependencies")
    p_run.add_argument("--index-url", help="Simple API index for inline script dependencies")
    p_run.add_argument("--lock-target", help="Named selection from a lock matrix")
    p_run.add_argument("script", help="Python script to run")
    p_run.add_argument("args", nargs=argparse.REMAINDER, help="Arguments passed to script")

    p_exec = subparsers.add_parser("exec", help="Run a tool in the project's locked environment")
    p_exec.add_argument("--project", help="Directory from which to discover the project")
    p_exec.add_argument("--lock-target", help="Named selection from a lock matrix")
    p_exec.add_argument("-m", "--module", action="store_true", help="Run a Python module")
    p_exec.add_argument("target", help="Installed executable or Python module name")
    p_exec.add_argument("args", nargs=argparse.REMAINDER, help="Arguments passed to the tool")

    p_tool = subparsers.add_parser("tool", help="Run or manage isolated package tools")
    tool_actions = p_tool.add_subparsers(dest="action", required=True)
    p_tool_run = tool_actions.add_parser("run", help="Run an installed command from a named distribution")
    p_tool_run.add_argument("--index-url", default="https://pypi.org/simple/")
    p_tool_run.add_argument("distribution", help="Distribution name and optional version specifier")
    p_tool_run.add_argument("target", help="Command provided by the distribution")
    p_tool_run.add_argument("args", nargs=argparse.REMAINDER, help="Arguments passed to the tool")
    tool_actions.add_parser("list", help="List user-wide installations and their wrappers")
    for action, help_text in (
        ("install", "Install a named distribution and expose its commands"),
        ("upgrade", "Resolve a new installation using the saved requirement"),
        ("rollback", "Restore the previous installation"),
        ("remove", "Remove a tool and its executable wrappers"),
    ):
        managed = tool_actions.add_parser(action, help=help_text)
        if action in {"install", "upgrade"}:
            managed.add_argument("--index-url", help="Simple API index for the tool")
        operand = "Distribution name and optional version specifier" if action == "install" else (
            "Installed distribution name"
        )
        managed.add_argument("distribution", help=operand)

    p_python = subparsers.add_parser("python", help="Install and manage verified CPython distributions")
    python_actions = p_python.add_subparsers(dest="action", required=True)
    p_python_list = python_actions.add_parser("list", help="List verified managed installations")
    p_python_list.add_argument("--available", action="store_true", help="List inventory versions")
    p_python_refresh = python_actions.add_parser("refresh", help="Refresh available CPython releases")
    p_python_refresh.add_argument("--tag", metavar="YYYYMMDD", help="Refresh a specific upstream release")
    p_python_install = python_actions.add_parser("install", help="Install a release from the inventory")
    p_python_install.add_argument("version", help="Inventory version, such as 3.11 or 3.11.18")
    p_python_install.add_argument("--offline", action="store_true", help="Use an existing installation")
    p_python_remove = python_actions.add_parser("remove", help="Remove a managed installation")
    p_python_remove.add_argument("version", help="Exact installed version, such as 3.11.18")

    p_venv = subparsers.add_parser(
        "venv", help="Create a virtual environment", allow_abbrev=False,
    )
    p_venv.add_argument("path", nargs="?", default=".venv", help="New environment directory")
    p_venv.add_argument("--python", metavar="VERSION", help="Installed CPython version or executable")

    # info
    subparsers.add_parser("info", help="Display runtime environment and filesystem capabilities")

    parser.add_argument(
        "--with-python",
        help="Installed CPython version or executable for lock, install, sync, run, exec or tool",
    )
    parsed = parser.parse_args(argv)
    if not parsed.command:
        parser.print_help()
        return 0

    manages_python = parsed.command in {"lock", "install", "sync", "run", "exec", "venv"} or (
        parsed.command == "tool" and parsed.action in {"run", "install", "upgrade"}
    )
    foreign = parsed.command == "lock" and (
        any(getattr(parsed, option) is not None for option in (
            "python", "platform", "arch", "implementation", "platform_version",
            "platform_release", "platform_build",
        ))
        or parsed.free_threaded or parsed.debug or parsed.targets is not None
    )
    if parsed.with_python is not None and (not manages_python or foreign):
        parser.error("--with-python requires a local lock, install, sync, run, exec, venv or tool operation")
    if parsed.command == "venv" and parsed.with_python is not None and parsed.python is not None:
        parser.error("Use either --with-python or venv --python")
    if manages_python and not foreign and not _selected:
        import subprocess

        from evok.interpreters import run_with_interpreter

        try:
            interpreter = _operation_interpreter(parsed)
            if interpreter is not None:
                return run_with_interpreter(interpreter, sys.argv[1:] if argv is None else argv)
        except (OSError, TypeError, ValueError, subprocess.SubprocessError) as error:
            print(f"Error: {error}", file=sys.stderr)
            return 1

    commands = {
        "init": cmd_init,
        "build": cmd_build,
        "publish": cmd_publish,
        "scan": cmd_scan,
        "workspace": cmd_workspace_graph,
        "prune": cmd_prune,
        "add": cmd_edit_dependencies,
        "remove": cmd_edit_dependencies,
        "resolve": cmd_resolve,
        "install": cmd_install,
        "lock": cmd_lock,
        "export": cmd_export,
        "sync": cmd_install,
        "env": cmd_environment,
        "cache": cmd_cache,
        "run": cmd_run,
        "exec": cmd_exec,
        "tool": cmd_tool,
        "python": cmd_python,
        "venv": cmd_venv,
        "info": cmd_info,
    }

    cmd_fn = commands.get(parsed.command)
    if cmd_fn:
        return cmd_fn(parsed)
    return 1


if __name__ == "__main__":
    sys.exit(main())
