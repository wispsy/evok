# Releasing Evok

Evok 0.4.0 ships a native wheel installer, a shared SHA256 artifact cache, and
compatible CPython platform wheel selection. Evok’s wheel, source distribution,
and editable installation use the published `evok-build==0.1.0` backend.

```sh
uv build --no-sources --package evok --out-dir dist
uv run --no-project python scripts/check_release.py dist --tag v0.4.0
uv run --no-project python scripts/qualify.py dist
uv run --no-project python scripts/qualify_native.py dist
```

`--no-sources` selects published build requirements instead of workspace
overrides. Qualification installs each artifact outside the checkout, runs
the behavioral suite and both installed CLI entry points, and checks
dependency consistency. Platform and interpreter CI must pass before merging
the release preparation. The native qualification also installs a pinned
platform wheel through the candidate Evok CLI and imports its compiled module.

Publish through `release.yaml`, environment `pypi`. The workflow uploads the same
qualified files and retains SHA256/byte-size receipts. Verify actual PyPI bytes
and install the index version before recording publication as complete.

The tracked Homebrew formula preserves the previous archive identity. Update the
actual tap through a separate PR using the verified new PyPI sdist digest. Supply
that digest explicitly to the rendering helper, or build the exact archive;
a future version cannot reuse the historical 0.1.0 digest. Do not use the helper's
direct push path against protected main.

## Evok Build

Evok Build releases use tags such as `evok-build-v0.1.0` and the GitHub
Actions environment `pypi-build`. The same release workflow selects the
distribution from the tag, checks the exact artifact pair, and qualifies
both installed builds against a separate fixture before handing the files
to Trusted Publishing.

```sh
uv build --package evok-build --out-dir dist-backend
python scripts/check_release.py dist-backend --distribution evok-build --tag evok-build-v0.1.0
python scripts/qualify_build.py dist-backend
```

If a future Evok release requires a new `evok-build` release, qualify the local
artifact pair with `python scripts/qualify.py dist --backend-directory dist-backend`
and publish the backend before Evok. Include the verified backend sdist as a
formula resource when preparing Evok for Homebrew.
