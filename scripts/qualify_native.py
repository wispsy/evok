"""Qualify native wheel selection and installation from an exact Evok artifact."""

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

from qualify import backend_wheels, run

PROJECT = """[project]
name = "native-wheel-qualification"
version = "1"
dependencies = ["markupsafe==3.0.4"]
"""

PROBE = """from importlib.metadata import distribution
from importlib.util import find_spec
from pathlib import Path
import os

import markupsafe._speedups

extension = Path(markupsafe._speedups.__file__)
assert extension.suffix == (".pyd" if os.name == "nt" else ".so"), extension
assert distribution("markupsafe").read_text("INSTALLER") == "evok\\n"
assert find_spec("pip") is None
print(extension.name)
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--backend-directory", type=Path)
    args = parser.parse_args()
    wheels = list(args.directory.resolve().glob("evok-*.whl"))
    if len(wheels) != 1:
        raise ValueError("Select exactly one Evok wheel")
    with tempfile.TemporaryDirectory(prefix="evok-native-") as scratch:
        root = Path(scratch)
        os.environ["EVOK_CACHE_DIR"] = str(root / "artifact-cache")
        environment = root / "tool"
        run(["uv", "venv", str(environment), "--python", sys.executable], root)
        scripts = environment / ("Scripts" if os.name == "nt" else "bin")
        extension = ".exe" if os.name == "nt" else ""
        run(
            ["uv", "pip", "install", "--python", str(scripts / ("python" + extension)), str(wheels[0]),
             *backend_wheels(args.backend_directory)],
            root,
        )

        project = root / "project"
        project.mkdir()
        (project / "pyproject.toml").write_text(PROJECT, encoding="utf-8")
        probe = project / "probe.py"
        probe.write_text(PROBE, encoding="utf-8")
        ev = str(scripts / ("ev" + extension))
        run([ev, "install", str(project)], root)
        lock = json.loads((project / "evok.lock").read_text(encoding="utf-8"))
        (artifact,) = lock["wheels"]
        assert artifact["filename"].endswith(".whl") and not artifact["filename"].endswith(
            "-any.whl"
        )
        run([ev, "run", str(probe)], root)
        run([ev, "env", "verify", "--project", str(project)], root)
        print(json.dumps({"platform": sys.platform, "wheel": artifact["filename"]}), flush=True)


if __name__ == "__main__":
    main()
