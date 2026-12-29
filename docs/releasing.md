# Releasing Evok and Evok Build

Evok and Evok Build share a repository and release independently. Evok Build
provides the standalone PEP 517 and PEP 660 backend. Both distributions carry
the in-tree backend in their source archives, which allows a frontend to build
them offline through `backend-path`.

## Qualify a release candidate

Main pull requests run the pinned Linux source checks, installed artifact
checks on Linux and macOS, and a focused Windows x64 job at Python 3.11.
Nested compatibility pull requests run the focused Windows job to verify
platform changes before integration.

Run the [Release qualification workflow](https://github.com/wispsy/evok/actions/workflows/release-qualification.yml)
once for the final candidate. It checks Python 3.11, 3.12, 3.13, and 3.14 on
Linux x64, macOS arm64, and Windows x64. It uses one runner per platform.
Each interpreter builds the frontend and backend from source, verifies their
metadata, and installs the artifacts outside the checkout. The backend checks
cover pip's isolated wheel, source, and editable build paths. Evok imports a
native extension using its own installer, and the Windows checks also exercise
console and GUI launchers, environment repair, and lock replay. On Linux and
macOS the installed artifact suite runs all tests. Windows runs the portable
installation and CLI tests selected by `scripts/qualify.py`.

## Run and roll back the lint gate

The Linux source checks use the released Peaches wheel from the quality
lock. Run the same Core v2 gate from the repository root:

```sh
peaches lint --isolated --profile wispsy-core-v2 --target-version 3.11 \
  src packages/evok-build/src tests pyproject.toml packages/evok-build/pyproject.toml
```

Run the independent broad audit with the manual **Ruff audit** workflow or
with `uvx --from ruff==0.17.6 ruff check --config pyproject.toml --no-cache .`.
The audit includes files and rule families outside the gate roster.

The native test comparison applies the same three explicit exclusions to both
copies of the test suite. The two conditional cases use pytest's
`skipif` marker. The upload-token case uses `monkeypatch.delenv`. The full
pytest job still exercises those cases under their original conditions.

To restore the previous gate, revert the Core v2 adoption commit as a unit.
That restores the prior Peaches quality locks, Core v1 check, and Ruff step.

To build and check both distributions locally with Python 3.11, run:

```sh
uv build --offline --no-sources --python 3.11 packages/evok-build --out-dir dist-backend
uv build --offline --no-sources --python 3.11 . --out-dir dist
python3.11 scripts/check_release.py dist-backend --distribution evok-build --tag evok-build-v0.2.0 --output backend.json
python3.11 scripts/check_release.py dist --tag v0.9.0 --output frontend.json
python3.11 scripts/qualify_build.py dist-backend
python3.11 scripts/qualify_pip.py dist dist-backend
python3.11 scripts/qualify_native.py dist --backend-directory dist-backend
```

## Publish GitHub and GitLab releases

Use the same qualified main commit on both forges for each release. Tag Evok
0.9.0 as `v0.9.0`. Attach its wheel, source distribution, and checksum receipt
from the qualified Linux Python 3.11 artifacts to each release. Evok 0.9.0
uses the published Evok Build 0.2.0 baseline. For future backend releases,
publish any required backend version before its frontend. Verify the tag and
uploaded files on both forges. The Markdown documentation travels with main and the source
archives.

## Publish to PyPI

When publishing to PyPI, manually dispatch the workflow in `release.yaml`
with the verified tag. The workflow asks Trusted Publishing to publish the
selected distribution from that tag through the `pypi-build` or `pypi`
environment. Publish Evok Build to PyPI before publishing a frontend that
requires it. Compare the downloaded PyPI files with the workflow receipt and
install the index version to check the published package.

Update the Homebrew tap separately using the verified PyPI source archive
digests for both distributions. The formula tracked here records a historical
release. The tap update belongs in its own pull request.

Evok Build 0.1.1 fixed the generated wheel RECORD timestamp. The published
[0.1.1 files](https://pypi.org/project/evok-build/0.1.1/#files) matched the
[Trusted Publishing receipt](https://github.com/wispsy/evok/actions/runs/47844626780),
and its source distribution reproduced the published wheel byte for byte.
