"""Refresh Evok's external development wheel selections for the CI matrix."""

from dataclasses import replace
from pathlib import Path

from evok.lockfile import plan_lock
from evok.targets import ResolutionTarget

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    directory = ROOT / ".github" / "locks"
    directory.mkdir(exist_ok=True)
    for version in ("3.12", "3.13", "3.14"):
        target = ResolutionTarget(version, "cpython", "linux", "x86_64", platform_version="2.28")
        lock = plan_lock(ROOT, groups=("dev",), target=target)
        # CI resolves the current editable checkout against these exact external wheels.
        snapshot = replace(lock, editables=())
        (directory / f"python-{version}.lock").write_text(snapshot.to_json(), encoding="utf-8")


if __name__ == "__main__":
    main()
