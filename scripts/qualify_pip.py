"""Smoke-test the exact Evok distributions with pip in a standard virtual environment."""

import argparse
import subprocess
import sys
import tempfile
import tomllib
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("backend_directory", type=Path)
    args = parser.parse_args()
    artifacts = sorted(args.directory.resolve().glob("evok-*.whl")) + sorted(
        args.directory.resolve().glob("evok-*.tar.gz")
    )
    if len(artifacts) != 2:
        raise ValueError("Select one Evok wheel and one sdist")
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]
    for artifact in artifacts:
        with tempfile.TemporaryDirectory(prefix="evok-pip-") as temporary:
            outside = Path(temporary)
            environment = outside / "env"
            venv.EnvBuilder(with_pip=True).create(environment)
            scripts = environment / ("Scripts" if sys.platform == "win32" else "bin")
            python = scripts / ("python.exe" if sys.platform == "win32" else "python")
            subprocess.run(
                [
                    str(python),
                    "-I",
                    "-m",
                    "pip",
                    "install",
                    "--no-index",
                    "--no-build-isolation",
                    "--find-links",
                    str(args.backend_directory.resolve()),
                    str(artifact),
                ],
                cwd=outside,
                check=True,
                timeout=120,
            )
            subprocess.run(
                [str(python), "-I", "-m", "pip", "check"], cwd=outside, check=True, timeout=60
            )
            command = scripts / ("ev.exe" if sys.platform == "win32" else "ev")
            result = subprocess.run(
                [str(command), "--version"],
                cwd=outside,
                check=True,
                stdout=subprocess.PIPE,
                text=True,
                timeout=60,
            )
            if result.stdout.strip() != f"evok {version}":
                raise ValueError(
                    f"Unexpected installed version from {artifact.name}: {result.stdout}"
                )
            print(f"pip verified {artifact.name}", flush=True)


if __name__ == "__main__":
    main()
