"""Require Peaches syntax verification and collect advisory reports."""

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

_ROOTS = ("src", "packages/evok-build/src")
_PATHS = (*_ROOTS, "tests")


def _run_check(ev, label, command, report_path):
    report_path.unlink(missing_ok=True)
    result = subprocess.run(
        [str(ev), "exec", "peaches", *command, "--json"],
        stdout=subprocess.PIPE,
        check=False,
        timeout=120,
    )
    if result.returncode not in (0, 1):
        raise SystemExit(f"Peaches {label} could not run (status {result.returncode})")
    payload = json.loads(result.stdout)
    if not isinstance(payload, dict):
        raise SystemExit(f"Peaches {label} did not produce a JSON report")
    report_path.write_bytes(result.stdout)
    print(f"Peaches {label}: {'findings reported' if result.returncode else 'completed'}")
    return result.returncode, payload


def _syntax_controls(ev, output):
    controls = (
        ("malformed", "def invalid(:\n", False),
        ("compile-error", "return 1\n", False),
        ("type-default", "type Alias[T = int] = T\n", sys.version_info >= (3, 13)),
        (
            "exception-syntax",
            "try:\n    pass\nexcept ValueError, TypeError:\n    pass\n",
            sys.version_info >= (3, 14),
        ),
    )
    with tempfile.TemporaryDirectory(prefix="evok-syntax-") as directory:
        for name, source, should_pass in controls:
            path = Path(directory) / f"{name}.py"
            path.write_text(source, encoding="utf-8")
            status, report = _run_check(
                ev, name, ("check", str(path)), output / f"syntax-{name}.json"
            )
            if status != int(not should_pass) or report.get("passed") is not should_pass:
                raise SystemExit(f"Peaches syntax control did not match Python {sys.version}: {name}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--ev", type=Path, default=Path(".evok/venv/bin/ev"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--syntax-only", action="store_true")
    mode.add_argument("--advisory-only", action="store_true")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    if not args.advisory_only:
        status, report = _run_check(
            args.ev, "syntax", ("check", *_PATHS), args.output / "syntax.json"
        )
        if status != 0 or report.get("passed") is not True or not report.get("files"):
            raise SystemExit("Peaches syntax verification failed")
        _syntax_controls(args.ev, args.output)
    if args.syntax_only:
        return
    checks = {
        "lint": ("lint", *_PATHS),
        "architecture": ("arch", "--source-root", _ROOTS[0], "--source-root", _ROOTS[1]),
        "advice": ("advise", *_ROOTS),
    }
    for label, command in checks.items():
        _run_check(args.ev, label, command, args.output / f"{label}.json")


if __name__ == "__main__":
    main()
