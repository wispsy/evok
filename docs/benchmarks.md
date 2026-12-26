# Native installer benchmarks

These measurements cover project provisioning from a preselected wheel.
Evok creates the environment, verifies the archive and wheel metadata,
validates `RECORD`, installs files, and activates the environment. A matching
completed environment can be reused directly. The project installer caches
verified wheel archives by SHA256.

## Provisioning one wheel

Measured with Evok 0.5 on an Apple M2 Pro (arm64 macOS 27.2.1), CPython 3.14.7, with 20 samples
per case. The fixture wheel contains 128 generated Python modules and is
106,213 bytes compressed.

| Operation | Median | Range |
| --- | ---: | ---: |
| Fresh environment, empty artifact cache, loopback HTTP | 39.04 ms | 37.66–46.82 ms |
| Fresh environment, cached wheel archive | 37.59 ms | 36.40–47.30 ms |
| Reuse the completed environment | 0.41 ms | 0.32–0.54 ms |

```sh
PYTHONPATH=src:packages/evok-build/src uv run --no-project python scripts/benchmark_install.py --samples 20
```

The benchmark times `execute_install()` in one Python process. Each sample
starts with its own cache directory, uses a second project directory for the
cached install, then replays that project's plan. The timings exclude fixture
construction, dependency resolution, CLI startup, and remote network latency.
Evok 0.6 adds file integrity verification to the completed-environment case.
Comparative pip and uv results require equivalent workloads and separate
measurements.

## Fixed-wheel install and distribution build comparison

```sh
PYTHONPATH=src:packages/evok-build/src uv run --no-project python scripts/benchmark_toolchains.py --samples 5
```

The comparison serves one 9,654,460-byte SHA256-pinned wheel over
loopback HTTP. Each install creates a fresh environment and verifies the
installed package version. Each build writes a wheel and source archive
to an empty output directory and checks both package payloads against
the fixture. The command prints tool versions, input and output hashes,
median elapsed time, and median peak RSS on macOS or Linux.

Cold samples use empty tool caches. Warm samples reuse those caches, with
fresh environments and output directories. Evok uses `ev build --cache`.
The uv reference uses its bundled `uv_build` version in an offline build of
both distributions. Install timings include environment creation and each
tool's CLI startup. Peak RSS is the maximum of the measured child processes.

Five alternating samples on arm64 macOS 27.2.1 with CPython 3.14.7,
Evok 0.10.0 development sources and uv 0.14.0 yielded these medians.

| Operation | Evok ms | Evok MiB | uv ms | uv MiB |
| --- | ---: | ---: | ---: | ---: |
| Cold install | 242.0 | 59.8 | 222.0 | 34.1 |
| Warm install | 230.6 | 57.8 | 51.6 | 27.0 |
| Cold build | 1,135.9 | 45.1 | 456.7 | 24.7 |
| Warm build | 176.9 | 34.9 | 453.0 | 24.7 |
