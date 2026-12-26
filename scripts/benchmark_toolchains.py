"""Compare Evok and uv on a fixed, hash-identified package workload."""

import argparse
import functools
import hashlib
import json
import os
import platform
import statistics
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path

from benchmark_install import QuietHandler, build_fixture


class ArtifactHandler(QuietHandler):
    def end_headers(self):
        self.send_header("Cache-Control", "public, max-age=3600, immutable")
        super().end_headers()


def measure(commands: list[list[str]], environment: dict[str, str]) -> tuple[float, int]:
    result = subprocess.run(
        [sys.executable, __file__, "--measure"],
        input=json.dumps(commands), encoding="utf-8", env=environment,
        capture_output=True, timeout=180, check=False,
    )
    if result.returncode:
        sys.stderr.write(result.stderr)
        result.check_returncode()
    elapsed, peak = json.loads(result.stdout)
    return elapsed, peak


def run_sample():
    import resource

    commands = json.load(sys.stdin)
    started = time.perf_counter()
    for command in commands:
        subprocess.run(command, stdout=subprocess.DEVNULL, check=True)
    milliseconds = (time.perf_counter() - started) * 1000
    peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    print(json.dumps([milliseconds, peak if sys.platform == "darwin" else peak * 1024]))


def package_payload(wheel: Path) -> dict[str, str]:
    with zipfile.ZipFile(wheel) as archive:
        return {
            name: hashlib.sha256(archive.read(name)).hexdigest()
            for name in archive.namelist() if name.startswith("benchmark_fixture/") and not name.endswith("/")
        }


def source_payload(sdist: Path) -> dict[str, str]:
    payload = {}
    with tarfile.open(sdist, mode="r:gz") as archive:
        for member in archive:
            _, _, relative = member.name.partition("/src/")
            if member.isfile() and relative.startswith("benchmark_fixture/"):
                with archive.extractfile(member) as stream:
                    payload[relative] = hashlib.file_digest(stream, "sha256").hexdigest()
    return payload


def run_comparison(root: Path, uv: str, uv_version: str, samples: int, base_url: str, wheel: Path):
    project = root / "fixture"
    metadata = project / "pyproject.toml"
    metadata.write_text(
        metadata.read_text(encoding="utf-8")
        + f'\n[build-system]\nrequires = ["uv_build=={uv_version}"]\nbuild-backend = "uv_build"\n',
        encoding="utf-8",
    )
    with wheel.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    url = f"{base_url}/{wheel.name}"
    requirement = f"benchmark-fixture @ {url}#sha256={digest}"
    requirements = root / "requirements.txt"
    requirements.write_text(f"{requirement} --hash=sha256:{digest}\n", encoding="utf-8")
    print(f"Install input {wheel.name} ({wheel.stat().st_size:,} bytes) SHA256 {digest}")
    expected_payload = package_payload(wheel)
    evok = [sys.executable, "-m", "evok"]
    reference = [uv, "--no-config", "--no-python-downloads"]
    records = {}
    outputs = {}
    for number in range(samples):
        for label in (("Evok", "uv") if number % 2 == 0 else ("uv", "Evok")):
            sample = root / f"{label}-{number}"
            sample.mkdir()
            environment = os.environ | {
                "EVOK_CACHE_DIR": str(sample / "evok-cache"),
                "EVOK_MAX_WHEEL_BYTES": str(64 * 1024**2),
                "UV_CACHE_DIR": str(sample / "uv-cache"),
                "UV_NO_PROGRESS": "1",
                "SOURCE_DATE_EPOCH": "315532800",
            }
            environment.pop("UV_NO_CACHE", None)
            environment.pop("UV_OFFLINE", None)
            for state in ("cold", "warm"):
                install = sample / f"install-{state}"
                install.mkdir()
                (install / "pyproject.toml").write_text(
                    f'[project]\nname = "consumer"\ndependencies = {json.dumps([requirement])}\n',
                    encoding="utf-8",
                )
                if label == "Evok":
                    commands = [[*evok, "install", str(install), "--index-url", f"{base_url}/simple/"]]
                    python = install / ".evok/venv/bin/python"
                else:
                    python = install / "venv/bin/python"
                    commands = [
                        [*reference, "venv", "--python", sys.executable, str(python.parent.parent)],
                        [*reference, "pip", "install", "--python", str(python), "--no-index",
                         "--no-deps", "--require-hashes", "-r", str(requirements)],
                    ]
                records.setdefault((label, "install", state), []).append(measure(commands, environment))
                subprocess.run(
                    [str(python), "-I", "-c",
                     "from importlib.metadata import version; assert version('benchmark-fixture') == '1.0'"],
                    check=True, timeout=30,
                )
                dist = sample / f"build-{state}"
                if label == "Evok":
                    command = [*evok, "build", str(project), "--cache", "--dist", str(dist)]
                else:
                    command = [*reference, "build", "--offline", "--wheel", "--sdist",
                               "--python", sys.executable, "--out-dir", str(dist), str(project)]
                records.setdefault((label, "build", state), []).append(measure([command], environment))
                assert package_payload(dist / wheel.name) == expected_payload
                (sdist,) = dist.glob("*.tar.gz")
                assert source_payload(sdist) == expected_payload
                for path in (dist / wheel.name, sdist):
                    with path.open("rb") as stream:
                        outputs.setdefault((label, path.name), set()).add(
                            hashlib.file_digest(stream, "sha256").hexdigest()
                        )
    for (label, operation, state), values in sorted(records.items()):
        elapsed, memory = zip(*values, strict=True)
        print(
            f"{label:4} {operation:7} {state}: {statistics.median(elapsed):.1f} ms, "
            f"{statistics.median(memory) / 1024**2:.1f} MiB peak RSS"
        )
    for (label, filename), digests in sorted(outputs.items()):
        for digest in sorted(digests):
            print(f"{label} built {filename} SHA256 {digest}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uv", default="uv")
    parser.add_argument("--samples", type=int, default=5)
    parser.add_argument("--payload-bytes", type=int, default=64 * 1024, help="Generated bytes per module")
    args = parser.parse_args()
    if sys.platform not in {"darwin", "linux"}:
        parser.error("Peak process RSS measurement requires macOS or Linux")
    if args.samples < 1 or not 1 <= args.payload_bytes <= 256 * 1024:
        parser.error("Use at least one sample and 1–262144 generated bytes per module")
    uv = subprocess.check_output([args.uv, "--version"], text=True, timeout=15)
    print(f"{platform.platform()}, Python {platform.python_version()}, {uv.strip()}")
    with tempfile.TemporaryDirectory(prefix="evok-toolchain-benchmark-") as temporary:
        root = Path(temporary)
        wheel = build_fixture(root, payload_bytes=args.payload_bytes)
        handler = functools.partial(ArtifactHandler, directory=wheel.parent)
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                run_comparison(root, args.uv, uv.split()[1], args.samples,
                               f"http://127.0.0.1:{server.server_port}", wheel)
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    if sys.argv[1:] == ["--measure"]:
        run_sample()
    else:
        main()
