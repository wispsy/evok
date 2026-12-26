"""Measure native project provisioning with a local wheel and isolated caches."""

import argparse
import functools
import hashlib
import os
import platform
import random
import statistics
import sys
import tempfile
import threading
import time
import zipfile
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from evok_build import Builder

from evok.index import WheelFile
from evok.install import InstallPlan, execute_install


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


def build_fixture(root: Path, *, payload_bytes: int = 512) -> Path:
    project = root / "fixture"
    package = project / "src" / "benchmark_fixture"
    package.mkdir(parents=True)
    (project / "pyproject.toml").write_text(
        '[project]\nname = "benchmark-fixture"\nversion = "1.0"\n'
    )
    (package / "__init__.py").touch()
    random_bytes = random.Random(0)
    for number in range(128):
        (package / f"module_{number:03}.py").write_text(
            f'PAYLOAD = "{random_bytes.randbytes(payload_bytes).hex()}"\n'
        )
    builder = Builder(project)
    return builder.execute(builder.plan("wheel"), root / "wheels").path


def measure(root: Path, samples: int, wheel: WheelFile, index_url: str) -> None:
    timings = {"Cold archive": [], "Cached archive": [], "Completed environment": []}
    for sample in range(samples):
        sample_root = root / str(sample)
        os.environ["EVOK_CACHE_DIR"] = str(sample_root / "cache")
        for label, project_name in zip(timings, ("cold", "warm", "warm"), strict=True):
            project = sample_root / project_name
            project.mkdir(parents=True, exist_ok=True)
            plan = InstallPlan(project, index_url, Path(sys.executable), (wheel,))
            started = time.perf_counter()
            execute_install(plan)
            timings[label].append((time.perf_counter() - started) * 1000)

    for label, values in timings.items():
        print(f"{label}: {statistics.median(values):.2f} ms ({min(values):.2f}–{max(values):.2f})")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=20)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be positive")

    with tempfile.TemporaryDirectory(prefix="evok-benchmark-") as temporary:
        root = Path(temporary)
        artifact = build_fixture(root)
        content = artifact.read_bytes()
        with zipfile.ZipFile(artifact) as archive:
            metadata = archive.read("benchmark_fixture-1.0.dist-info/METADATA")
        handler = functools.partial(QuietHandler, directory=artifact.parent)
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                base_url = f"http://127.0.0.1:{server.server_port}"
                wheel = WheelFile(
                    artifact.name,
                    f"{base_url}/{artifact.name}",
                    hashlib.sha256(content).hexdigest(),
                    hashlib.sha256(metadata).hexdigest(),
                )
                print(f"{platform.platform()}, Python {platform.python_version()}")
                print(f"{artifact.name} ({len(content):,} bytes), {args.samples} samples per case")
                measure(root, args.samples, wheel, f"{base_url}/simple/")
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    main()
