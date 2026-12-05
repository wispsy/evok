"""Opt-in Apple Silicon application builds using a separately installed compiler."""

from __future__ import annotations

import keyword
import os
import platform
import plistlib
import re
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from evok_build.project import Project


@dataclass(frozen=True)
class MacOSAppPlan:
    project_root: Path
    module_root: Path
    entry_point: str
    bundle_name: str
    bundle_id: str
    bundle_version: str
    executable_name: str
    icon: Path | None
    tkinter: bool
    reentry: bool

    @property
    def filename(self) -> str:
        return f"{self.bundle_name}.app"


def _local_path(root: Path, value: str) -> Path:
    path = Path(value)
    resolved = (root / path).resolve()
    if path.is_absolute() or not resolved.is_relative_to(root):
        raise ValueError(f"Application inputs must be inside the project: {value!r}")
    return resolved


def plan_macos_app(project: Project | Path | str) -> MacOSAppPlan:
    """Read the application target's explicit inputs without running a compiler."""
    if not isinstance(project, Project):
        project = Project.load(project)
    tools = project.config.get("tool", {})
    settings = tools.get("evok-build", {}).get("macos-app", {})
    if not isinstance(settings, Mapping) or not settings:
        raise ValueError("Configure [tool.evok-build.macos-app] before building an app")
    entry = settings.get("entry-point", "")
    module, separator, function = entry.partition(":")
    if not separator or not all(
        part.isidentifier() and not keyword.iskeyword(part)
        for part in (*module.split("."), *function.split("."))
    ):
        raise ValueError("Application entry-point must be a module:callable reference")
    bundle_name = settings.get("bundle-name", project.name)
    executable = settings.get("executable-name", f"{bundle_name}Launcher")
    for value in (bundle_name, executable):
        if not value or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _-]*", value):
            raise ValueError(f"Invalid application or executable name: {value!r}")
    if executable.casefold() == module.split(".", 1)[0].casefold():
        raise ValueError("Use an executable name distinct from the Python package directory")
    bundle_id = settings.get("bundle-id", "")
    if not re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", bundle_id):
        raise ValueError("An explicit reverse-DNS bundle-id is required")
    version = settings.get("bundle-version", project.version)
    if not version or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){0,2}", version):
        raise ValueError("An application version of one to three numeric components is required")
    root = project.root
    module_root = _local_path(
        root, settings.get("module-root", "src" if (root / "src").is_dir() else "")
    )
    if not module_root.is_dir():
        raise ValueError(f"Application module root does not exist: {module_root}")
    icon_name = settings.get("icon")
    icon = _local_path(root, icon_name) if icon_name else None
    if icon is not None and (icon.suffix != ".icns" or not icon.is_file()):
        raise ValueError("The macOS icon must be an existing .icns file")
    tkinter = settings.get("tkinter", False)
    reentry = settings.get("reentry", False)
    if not isinstance(tkinter, bool) or not isinstance(reentry, bool):
        raise TypeError("tkinter and reentry must be booleans")
    return MacOSAppPlan(
        root,
        module_root,
        entry,
        bundle_name,
        bundle_id,
        version,
        executable,
        icon,
        tkinter,
        reentry,
    )


def _run(command, **kwargs):
    return subprocess.run(command, check=True, stdin=subprocess.DEVNULL, timeout=600, **kwargs)


def build_macos_app(plan: MacOSAppPlan, output_dir: Path | str | None = None) -> Path:
    """Compile and verify a relocatable, ad-hoc-signed arm64 macOS bundle."""
    if sys.platform != "darwin" or platform.machine() != "arm64":
        raise ValueError("The macOS application target requires a native Apple Silicon host")
    from importlib.util import find_spec

    if find_spec("nuitka") is None:
        raise ValueError("Install Nuitka into the application's build environment")
    destination = Path(output_dir).resolve() if output_dir else plan.project_root / "dist"
    destination.mkdir(parents=True, exist_ok=True)
    result = destination / plan.filename
    if result.exists() or result.is_symlink():
        raise FileExistsError(result)
    with tempfile.TemporaryDirectory(prefix=".evok-app-", dir=destination) as temporary:
        stage = Path(temporary).resolve()
        launcher = stage / "launch.py"
        module, entry = plan.entry_point.split(":", 1)
        package = module.split(".", 1)[0]
        function, _, rest = entry.partition(".")
        invocation = f"_entry.{rest}()" if rest else "_entry()"
        reentry = ""
        if plan.reentry:
            reentry = (
                "if '__compiled__' in globals():\n"
                f"    sys.executable = str(Path(__file__).with_name({plan.executable_name!r}))\n"
                "    sys.frozen = True\n"
            )
        launcher.write_text(
            "import sys\nfrom pathlib import Path\n"
            f"from {module} import {function} as _entry\n"
            f"{reentry}raise SystemExit({invocation})\n",
            encoding="utf-8",
        )
        options = [
            sys.executable,
            "-m",
            "nuitka",
            "--update-check=never",
            "--mode=app",
            f"--include-package={package}",
            f"--include-package-data={package}",
            f"--macos-app-name={plan.bundle_name}",
            f"--macos-app-version={plan.bundle_version}",
            f"--output-filename={plan.executable_name}",
            f"--output-dir={stage}",
        ]
        if plan.tkinter:
            options.append("--enable-plugin=tk-inter")
        if plan.reentry:
            options.append("--no-deployment-flag=self-execution")
        if plan.icon is not None:
            options.append(f"--macos-app-icon={plan.icon}")
        _run(
            [*options, str(launcher)],
            cwd=plan.project_root,
            env={**os.environ, "PYTHONPATH": str(plan.module_root)},
        )
        bundle = stage / "launch.app"
        plist = bundle / "Contents" / "Info.plist"
        with plist.open("rb") as stream:
            metadata = plistlib.load(stream)
        metadata.update(
            CFBundleIdentifier=plan.bundle_id,
            CFBundleName=plan.bundle_name,
            CFBundleDisplayName=plan.bundle_name,
            CFBundleExecutable=plan.executable_name,
        )
        with plist.open("wb") as stream:
            plistlib.dump(metadata, stream)
        executable = bundle / "Contents" / "MacOS" / plan.executable_name
        architecture = _run(["lipo", "-archs", str(executable)], capture_output=True, text=True)
        if architecture.stdout.strip() != "arm64":
            raise ValueError("The compiled executable must be an arm64 Mach-O binary")
        _run(["codesign", "--force", "--sign", "-", str(bundle)])
        _run(["codesign", "--verify", "--deep", "--strict", str(bundle)])
        bundle.rename(result)
    return result
