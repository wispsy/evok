"""Require Peaches syntax verification and collect advisory reports."""

import argparse
import json
import subprocess
from pathlib import Path

_ROOTS = ("src", "packages/evok-build/src")
_PATHS = (*_ROOTS, "tests")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--ev", type=Path, default=Path(".evok/venv/bin/ev"))
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    checks = {
        "syntax": ("check", *_PATHS),
        "lint": ("lint", *_PATHS),
        "architecture": ("arch", "--source-root", _ROOTS[0], "--source-root", _ROOTS[1]),
        "advice": ("advise", *_ROOTS),
    }
    syntax_failed = False
    for label, command in checks.items():
        report_path = args.output / f"{label}.json"
        report_path.unlink(missing_ok=True)
        result = subprocess.run(
            [str(args.ev), "exec", "peaches", *command, "--json"],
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
        if label == "syntax":
            syntax_failed = result.returncode != 0 or payload.get("passed") is not True
        print(f"Peaches {label}: {'findings reported' if result.returncode else 'completed'}")
    if syntax_failed:
        raise SystemExit("Peaches syntax verification failed")


if __name__ == "__main__":
    main()
