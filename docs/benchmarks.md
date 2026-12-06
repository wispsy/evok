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
