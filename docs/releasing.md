# Releasing Evok

Evok 0.5.0 adds workspace graphs, editable local projects, dependency groups,
and coordinated builds. Evok and Evok Build use the in-tree Evok Build backend
through PEP 517's `backend-path`. Their source distributions carry the backend
code needed to build a wheel offline.

Evok 0.5.1 fixes repeated base dependency declarations in standalone and
workspace locks. Existing 0.4 and 0.5.0 locks remain usable.

Evok 0.6.0 adds portable single-target locks, extras, hash-pinned direct wheels,
dependency conflict chains, and environment verification and repair. The
Evok-managed development matrix uses committed wheel snapshots. The installed
artifact matrix independently verifies the build with uv and pip.

Evok 0.7.0 adds verified local directories, PEP 517 source dependencies,
and locked PEP 660 editable installations. See the
[changelog](../CHANGELOG.md) and [CLI source contracts](cli.md#local-project-directories).

```sh
uv build --offline --no-sources . --out-dir dist
uv run --no-project python scripts/check_release.py dist --tag v0.7.0
uv run --no-project python scripts/qualify.py dist
uv run --no-project python scripts/qualify_native.py dist
```

The offline build checks that the frontend can use the self-contained sdist.
Qualification installs each artifact outside the checkout, runs
the behavioral suite and both installed CLI entry points, and checks
dependency consistency. Platform and interpreter CI must pass before merging
the release preparation. The native qualification also installs a pinned
platform wheel through the candidate Evok CLI and imports its compiled module.
To repeat the offline pip check from CI, build `packages/evok-build` into
`dist-backend`, then run `python scripts/qualify_pip.py dist dist-backend`.

Publish through `release.yaml`, environment `pypi`. The workflow uploads the same
qualified files and retains SHA256/byte-size receipts. Verify actual PyPI bytes
and install the index version before recording publication as complete.

The tracked Homebrew formula preserves the previous archive identity. Update the
actual tap through a separate PR using the verified new PyPI sdist digest. Supply
that digest explicitly to the rendering helper, or build the exact archive;
a future version cannot reuse the historical 0.1.0 digest. Do not use the helper's
direct push path against protected main.

## Evok Build

Evok Build 0.1.1 fixes the wheel timestamp for the generated `RECORD`
entry. Version 0.1.0 writes the current local time into that ZIP member.
Identical sources built in different two-second ZIP timestamp intervals
can therefore yield different wheel hashes. The installed artifact
qualification checks the fixed timestamp on both distributions. Native
build reproducibility for Evok 0.7 requires Evok Build 0.1.1 or later.

Evok Build 0.1.1 was published from `b8e21aa`. Independent installs
verified the [PyPI files](https://pypi.org/project/evok-build/0.1.1/#files)
against the [release receipt](https://github.com/wispsy/evok/actions/runs/47844626780).
Building from the published sdist produced the published wheel byte for
byte. The controlled-clock fixture also produced identical wheels.

Evok Build releases use tags such as `evok-build-v0.1.1` and the GitHub
Actions environment `pypi-build`. The same release workflow selects the
distribution from the tag, checks the exact artifact pair, and qualifies
both installed builds against a separate fixture before handing the files
to Trusted Publishing.

```sh
uv build --offline --no-sources packages/evok-build --out-dir dist-backend
python scripts/check_release.py dist-backend --distribution evok-build --tag evok-build-v0.1.1
python scripts/qualify_build.py dist-backend
```

Qualify candidate pairs with
`python scripts/qualify.py dist --backend-directory dist-backend`. The Evok
release workflow installs the backend from PyPI. When preparing the Evok
0.7 Homebrew formula, supply the verified backend source artifact using
`--backend-version` and `--backend-sha256`.
