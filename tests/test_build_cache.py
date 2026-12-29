import hashlib
import json
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import evok_build
import pytest
from evok_build import Builder

from evok import build_cache
from evok.build_cache import build_declared_cached, build_native_cached
from evok.cli import main
from evok.declared_build import BuildError, build_declared


def test_native_cache_rebuilds_when_inputs_or_cached_bytes_change(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    monkeypatch.setenv("EVOK_CACHE_DIR", str(cache))
    project = tmp_path / "project"
    module = project / "src" / "example"
    module.mkdir(parents=True)
    source = module / "__init__.py"
    source.write_text("value = 1\n")
    metadata = project / "pyproject.toml"
    metadata.write_text('[project]\nname="example"\nversion="1.0"\nreadme="README.md"\n')
    readme = project / "README.md"
    readme.write_text("# Example")
    dist = project / "dist"

    first = build_native_cached(project, dist)
    assert [item.cache for item in first.artifacts] == ["miss", "miss"]
    assert len({item.input_sha256 for item in first.artifacts}) == 2
    receipt = tmp_path / "receipt.json"
    first.artifacts[0].path.write_bytes(b"wrong destination bytes")
    assert main(["build", str(project), "--cache", "--receipt", str(receipt)]) == 0
    hit = json.loads(receipt.read_text())
    assert [item["cache"] for item in hit["artifacts"]] == ["hit", "hit"]
    assert first.artifacts[0].path.read_bytes() != b"wrong destination bytes"
    assert str(project) not in receipt.read_text()

    cached = cache / "builds" / first.artifacts[0].input_sha256 / first.artifacts[0].path.name
    cached.write_bytes(b"tampered cache bytes")
    repaired = build_native_cached(project, dist)
    assert [item.cache for item in repaired.artifacts] == ["miss", "hit"]
    assert repaired.artifacts[0].sha256 == first.artifacts[0].sha256

    source.write_text("value = 2\n")
    changed_source = build_native_cached(project, dist)
    assert [item.cache for item in changed_source.artifacts] == ["miss", "miss"]
    assert changed_source.artifacts[0].sha256 != first.artifacts[0].sha256
    source.chmod(0o755)
    assert [item.cache for item in build_native_cached(project, dist).artifacts] == ["miss", "miss"]
    readme.write_text("# Changed metadata")
    changed_metadata = build_native_cached(project, dist)
    assert [item.cache for item in changed_metadata.artifacts] == ["miss", "miss"]

    monkeypatch.setattr(
        "evok.build_cache._backend_fingerprint", lambda: (("backend.py", "changed"),)
    )
    changed_backend = build_native_cached(project, dist)
    assert [item.cache for item in changed_backend.artifacts] == ["miss", "miss"]
    assert changed_backend.artifacts[0].sha256 == changed_metadata.artifacts[0].sha256
    assert changed_backend.artifacts[0].input_sha256 != changed_metadata.artifacts[0].input_sha256


def test_declared_cache_matches_independent_hooks_and_recovers(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    monkeypatch.setenv("EVOK_CACHE_DIR", str(cache))
    project = tmp_path / "project"
    package = project / "src" / "example"
    package.mkdir(parents=True)
    source = package / "__init__.py"
    source.write_text("value = 1\n", encoding="utf-8")
    vendored = project / "vendor" / "evok_build"
    shutil.copytree(
        Path(evok_build.__file__).parent, vendored,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    (project / "pyproject.toml").write_text(
        '[project]\nname = "example"\nversion = "1.0"\n'
        '[build-system]\nrequires = []\nbuild-backend = "evok_build.backend"\n'
        'backend-path = ["vendor"]\n[tool.evok-build]\nsource-include = ["vendor/**"]\n',
        encoding="utf-8",
    )
    independent = tmp_path / "independent"
    independent.mkdir()
    subprocess.run(
        [sys.executable, "-I", "-B", "-c", """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from evok_build.backend import build_sdist, build_wheel, prepare_metadata_for_build_wheel
output = Path(sys.argv[2])
prepared = output / "prepared"
prepared.mkdir()
metadata = prepare_metadata_for_build_wheel(prepared)
build_wheel(output, metadata_directory=prepared / metadata)
build_sdist(output)
""", str(vendored.parent), str(independent)],
        cwd=project, check=True, timeout=30,
    )

    def build(name):
        return build_declared_cached(
            project, tmp_path / name, index_url="https://index.example.test/simple/",
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        reports = tuple(executor.map(build, ("first", "second")))
    for first, second in zip(*(report.artifacts for report in reports), strict=True):
        assert {first.cache, second.cache} == {"miss", "hit"}
        assert first.path.read_bytes() == second.path.read_bytes()
        assert first.path.read_bytes() == (independent / first.path.name).read_bytes()

    receipt = tmp_path / "declared.json"
    args = ["build", str(project), "--backend", "declared", "--cache", "--receipt", str(receipt)]
    assert main(args) == 0
    report = json.loads(receipt.read_bytes())
    assert report["backend"] == "evok_build.backend"
    assert report["backend_paths"] == ["vendor"]
    assert [item["cache"] for item in report["artifacts"]] == ["hit", "hit"]
    assert all(item["bootstrap_requirements"] == [] for item in report["artifacts"])
    assert "src/example/__init__.py" in dict(report["artifacts"][1]["source_files"])

    # Source policy still applies when a vendored backend has no build wheels.
    manifest = project / "pyproject.toml"
    original = manifest.read_text(encoding="utf-8")
    manifest.write_text(
        original + '\n[tool.evok.sources]\npackaging = {index = "missing"}\n', encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Unknown index 'missing' for packaging"):
        build("bad-policy")
    assert not (tmp_path / "bad-policy").exists()
    manifest.write_text(original, encoding="utf-8")

    wheel, source_archive = report["artifacts"]
    stored_wheel = cache / "builds" / wheel["input_sha256"] / wheel["filename"]
    stored_wheel.write_bytes(b"corrupt")
    (cache / "builds" / source_archive["input_sha256"] / "receipt.json").unlink()
    repaired = build("repaired")
    assert [item.cache for item in repaired.artifacts] == ["miss", "miss"]
    assert [item.sha256 for item in repaired.artifacts] == [wheel["sha256"], source_archive["sha256"]]

    interrupted_cache = tmp_path / "retry"
    monkeypatch.setenv("EVOK_CACHE_DIR", str(interrupted_cache))

    def fail_receipt(path, _data):
        assert path.name == "receipt.json"
        assert (path.parent / wheel["filename"]).read_bytes() == (independent / wheel["filename"]).read_bytes()
        raise OSError("interrupted cache receipt write")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(build_cache, "replace_project_file", fail_receipt)
        with pytest.raises(OSError, match="interrupted cache receipt write"):
            build("interrupted")
    assert not (tmp_path / "interrupted").exists()
    assert not list(interrupted_cache.rglob("receipt.json"))
    retried = build("retried")
    assert [item.cache for item in retried.artifacts] == ["miss", "miss"]
    assert [item.sha256 for item in retried.artifacts] == [wheel["sha256"], source_archive["sha256"]]
    assert [item.cache for item in build("replayed").artifacts] == ["hit", "hit"]
    monkeypatch.setenv("EVOK_CACHE_DIR", str(cache))

    source.write_text("value = 2\n", encoding="utf-8")
    changed = build("changed")
    assert [item.cache for item in changed.artifacts] == ["miss", "miss"]
    assert changed.artifacts[0].sha256 != repaired.artifacts[0].sha256

    with (vendored / "backend.py").open("a", encoding="utf-8") as backend:
        backend.write("\n# Different declared source\n")
    assert main(args) == 0
    assert [item["cache"] for item in json.loads(receipt.read_bytes())["artifacts"]] == [
        "disabled", "disabled",
    ]

    shutil.rmtree(vendored / "__pycache__", ignore_errors=True)
    unqualified = tuple(
        (path.name, hashlib.sha256(path.read_bytes()).hexdigest())
        for path in sorted(vendored.glob("*.py"))
    )
    monkeypatch.setattr("evok.build_cache._backend_fingerprint", lambda: unqualified)
    assert main(args) == 0
    assert [item["cache"] for item in json.loads(receipt.read_bytes())["artifacts"]] == [
        "disabled", "disabled",
    ]


def test_declared_cache_checks_the_selected_pinned_backend(wheel_index, tmp_path, monkeypatch):
    backend = tmp_path / "backend"
    shutil.copytree(
        Path(evok_build.__file__).parent, backend / "src/evok_build",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    (backend / "pyproject.toml").write_text('[project]\nname="evok-build"\nversion="0.2.2"\n')
    builder = Builder(backend)
    wheel = builder.execute(builder.plan("wheel"), tmp_path / "backend-dist")
    wheel_url = wheel_index.offer("evok-build", wheel.path.name, wheel.path.read_bytes())
    dependency = (wheel.path.name, wheel.sha256)
    monkeypatch.setattr("evok.build_cache._QUALIFIED_BACKEND_WHEEL", dependency)

    project = tmp_path / "project"
    package = project / "src/example"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("value = 1\n")
    manifest = project / "pyproject.toml"
    pinned = (
        '[project]\nname="example"\nversion="1.0"\n[build-system]\n'
        'requires=["evok-build==0.2.2"]\nbuild-backend="evok_build.backend"\n'
    )
    manifest.write_text(pinned)

    settings = {"option": ["first", "second"], "another": "test-value"}
    cold = build_declared_cached(
        project, tmp_path / "cold", index_url=wheel_index.url, config_settings=settings,
    )
    assert wheel_url in wheel_index.requests
    warm = build_declared_cached(
        project, tmp_path / "warm", index_url=wheel_index.url,
        config_settings=dict(reversed(tuple(settings.items()))),
    )
    independent = build_declared(
        project, tmp_path / "independent", index_url=wheel_index.url, config_settings=settings,
    )
    changed_settings = build_declared_cached(
        project, tmp_path / "settings", index_url=wheel_index.url,
        config_settings=settings | {"option": ["second", "first"]},
    )
    native = build_native_cached(project, tmp_path / "native")
    assert cold.backend_paths == warm.backend_paths == ()
    assert cold.config_keys == warm.config_keys == independent.config_keys == ("another", "option")
    assert "test-value" not in cold.to_json()
    assert [item.cache for item in changed_settings.artifacts] == ["miss", "miss"]
    assert [item.sha256 for item in changed_settings.artifacts] == [item.sha256 for item in cold.artifacts]
    for miss, hit, uncached, other in zip(
        cold.artifacts, warm.artifacts, independent.artifacts, native.artifacts, strict=True,
    ):
        assert (miss.cache, hit.cache, uncached.cache, other.cache) == (
            "miss", "hit", "disabled", "miss",
        )
        assert miss.input_sha256 == hit.input_sha256 != other.input_sha256
        assert miss.requirements == hit.bootstrap_requirements == uncached.requirements == (dependency,)
        assert miss.path.read_bytes() == hit.path.read_bytes() == uncached.path.read_bytes()

    # A new artifact at the same index version cannot hit the old cache entry.
    (backend / "src/evok_build/__init__.py").write_text("# Different backend wheel\n")
    rebuilt = builder.execute(builder.plan("wheel"), tmp_path / "rebuilt")
    wheel_index.files.clear()
    wheel_index.offer("evok-build", rebuilt.path.name, rebuilt.path.read_bytes())
    changed = build_declared_cached(project, tmp_path / "changed", index_url=wheel_index.url)
    assert [item.cache for item in changed.artifacts] == ["disabled", "disabled"]
    assert all(item.requirements == ((rebuilt.path.name, rebuilt.sha256),) for item in changed.artifacts)

    wheel_index.files.clear()
    wheel_index.offer("evok-build", wheel.path.name, wheel.path.read_bytes())
    manifest.write_text(pinned.replace("==", ">="))
    floating = build_declared_cached(project, tmp_path / "floating", index_url=wheel_index.url)
    assert [item.cache for item in floating.artifacts] == ["disabled", "disabled"]


@pytest.mark.parametrize("scope", ["standalone", "workspace", "named"])
def test_declared_cache_verifies_the_entire_bootstrap_set(tmp_path, wheel_index, monkeypatch, scope):
    project = tmp_path / "project"
    package = project / "src" / "example"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("value = 1\n", encoding="utf-8")
    backend = project / "vendor" / "evok_build"
    shutil.copytree(Path(evok_build.__file__).parent, backend, ignore=shutil.ignore_patterns("__pycache__"))
    manifest = project / "pyproject.toml"
    manifest.write_text(
        '[project]\nname="example"\nversion="1.0"\n'
        '[build-system]\nrequires=["Packaging == 26.4"]\nbuild-backend="evok_build.backend"\n'
        'backend-path=["vendor"]\n[tool.evok-build]\nsource-include=["vendor/**"]\n',
        encoding="utf-8",
    )
    root_manifest = tmp_path / "pyproject.toml"
    root_config = '[tool.evok.workspace]\npackage=false\nmembers=["project"]\n'
    if scope == "named":
        root_config += (
            '\n[tool.evok.indexes]\nother="https://other.example.test/simple/"\n'
            f'pinned="{wheel_index.url}"\n[tool.evok.sources]\npackaging={{index="pinned"}}\n'
        )
    if scope != "standalone":
        root_manifest.write_text(root_config, encoding="utf-8")
    index_url = "https://default.example.test/simple/" if scope == "named" else wheel_index.url
    wheel_url = wheel_index.add("packaging", "26.4")
    record, = wheel_index.files["packaging"]
    dependency = record["filename"], record["hashes"]["sha256"]
    monkeypatch.setattr("evok.build_cache._QUALIFIED_BOOTSTRAP_WHEEL", dependency)

    cold = build_declared_cached(project, tmp_path / "cold", index_url=index_url)
    warm = build_declared_cached(project, tmp_path / "warm", index_url=index_url)
    ordinary = build_declared(project, tmp_path / "ordinary", index_url=index_url)
    assert wheel_url in wheel_index.requests
    assert not any(url.startswith(("https://other.", "https://default.")) for url in wheel_index.requests)
    for miss, hit, built in zip(cold.artifacts, warm.artifacts, ordinary.artifacts, strict=True):
        assert (miss.cache, hit.cache, built.cache) == ("miss", "hit", "disabled")
        assert hit.bootstrap_requirements == hit.requirements == built.requirements == (dependency,)
        assert hit.sha256 == miss.sha256 == built.sha256

    if scope != "standalone":
        shutil.rmtree(backend / "__pycache__", ignore_errors=True)
        stage = build_cache._stage
        changed_config = (
            root_config.replace('packaging={index="pinned"}', 'packaging={index="other"}')
            if scope == "named"
            else root_config + '\n[tool.evok.sources]\npackaging = {index = true}\n'
        )

        def configure_source_after_hit(*args, **kwargs):
            artifact = stage(*args, **kwargs)
            assert artifact.cache == "hit"
            root_manifest.write_text(changed_config, encoding="utf-8")
            return artifact

        with monkeypatch.context() as changed:
            changed.setattr(build_cache, "_stage", configure_source_after_hit)
            with pytest.raises(BuildError, match="Declared backend changed"):
                build_declared_cached(project, tmp_path / "changed-sources", index_url=index_url)
        assert not (tmp_path / "changed-sources").exists()
        if scope == "workspace":
            overridden = build_declared_cached(project, tmp_path / "overridden", index_url=index_url)
            assert [item.cache for item in overridden.artifacts] == ["hit", "hit"]
            assert [item.sha256 for item in overridden.artifacts] == [item.sha256 for item in warm.artifacts]
        root_manifest.write_text(root_config, encoding="utf-8")

    monkeypatch.setattr(
        "evok.build_cache._QUALIFIED_BOOTSTRAP_WHEEL", (dependency[0], "0" * 64),
    )
    other_wheel = build_declared_cached(project, tmp_path / "other-wheel", index_url=index_url)
    assert [item.cache for item in other_wheel.artifacts] == ["disabled", "disabled"]
    assert all(item.requirements == (dependency,) for item in other_wheel.artifacts)


def test_declared_cache_rechecks_local_bootstrap_wheels(tmp_path, wheel_index, monkeypatch):
    package = tmp_path / "project/src/example"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("value = 1\n", encoding="utf-8")
    project = tmp_path / "project"
    backend = project / "vendor/evok_build"
    shutil.copytree(Path(evok_build.__file__).parent, backend, ignore=shutil.ignore_patterns("__pycache__"))
    (project / "pyproject.toml").write_text(
        '[project]\nname="example"\nversion="1.0"\n'
        '[build-system]\nrequires=["packaging==26.4"]\nbuild-backend="evok_build.backend"\n'
        'backend-path=["vendor"]\n[tool.evok-build]\nsource-include=["vendor/**"]\n',
        encoding="utf-8",
    )
    url = wheel_index.add("packaging", "26.4")
    record, = wheel_index.files["packaging"]
    dependency = record["filename"], record["hashes"]["sha256"]
    monkeypatch.setattr(build_cache, "_QUALIFIED_BOOTSTRAP_WHEEL", dependency)
    wheel = tmp_path / dependency[0]
    content = wheel_index.responses[url]
    wheel.write_bytes(content)
    (tmp_path / "pyproject.toml").write_text(
        '[tool.evok.workspace]\npackage=false\nmembers=["project"]\n'
        f'[tool.evok.sources]\npackaging={{path="{wheel.name}",sha256="{dependency[1]}"}}\n',
        encoding="utf-8",
    )

    def build(name):
        return build_declared_cached(project, tmp_path / name, index_url=wheel_index.url)

    cold = build("cold")
    warm = build("warm")
    ordinary = build_declared(project, tmp_path / "ordinary", index_url=wheel_index.url)
    assert not wheel_index.requests
    for miss, hit, built in zip(cold.artifacts, warm.artifacts, ordinary.artifacts, strict=True):
        assert (miss.cache, hit.cache, built.cache) == ("miss", "hit", "disabled")
        assert hit.requirements == hit.bootstrap_requirements == built.requirements == (dependency,)
        assert hit.sha256 == miss.sha256 == built.sha256
    shutil.rmtree(backend / "__pycache__", ignore_errors=True)

    stage = build_cache._stage

    def tamper_after_hit(*args, **kwargs):
        artifact = stage(*args, **kwargs)
        assert artifact.cache == "hit"
        wheel.write_bytes(b"wrong wheel bytes")
        return artifact

    with monkeypatch.context() as changed:
        changed.setattr(build_cache, "_stage", tamper_after_hit)
        with pytest.raises(ValueError, match="SHA256 mismatch for local wheel"):
            build("changed")
    assert not (tmp_path / "changed").exists()
    wheel.write_bytes(content)
    assert [artifact.cache for artifact in build("recovered").artifacts] == ["hit", "hit"]

    monkeypatch.setattr(build_cache, "_QUALIFIED_BOOTSTRAP_WHEEL", (wheel.name, "0" * 64))
    unqualified = build("unqualified")
    assert [artifact.cache for artifact in unqualified.artifacts] == ["disabled", "disabled"]
    assert all(artifact.requirements == (dependency,) for artifact in unqualified.artifacts)


def test_declared_cache_uses_verified_workspace_backend(tmp_path, wheel_index, monkeypatch):
    monkeypatch.setenv("EVOK_CACHE_DIR", str(tmp_path / "cache"))
    project = tmp_path / "app"
    package = project / "src/example"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("value = 1\n", encoding="utf-8")
    (project / "pyproject.toml").write_text(
        '[project]\nname="example"\nversion="1.0"\n'
        '[build-system]\nrequires=["evok-build==0.2.2"]\nbuild-backend="evok_build.backend"\n',
        encoding="utf-8",
    )
    backend = tmp_path / "backend"
    shutil.copytree(
        Path(evok_build.__file__).parent, backend / "src/evok_build",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    backend_manifest = backend / "pyproject.toml"
    backend_manifest.write_text(
        '[project]\nname="evok-build"\nversion="0.2.2"\n'
        '[build-system]\nrequires=[]\nbuild-backend="evok_build.backend"\nbackend-path=["src"]\n',
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text(
        '[tool.evok.workspace]\npackage=false\nmembers=["app", "backend"]\n'
        '[tool.evok.sources]\nevok-build={workspace=true}\n', encoding="utf-8",
    )
    builder = Builder(backend)
    wheel = builder.execute(builder.plan("wheel"), tmp_path / "wheels")
    dependency = wheel.path.name, wheel.sha256
    monkeypatch.setattr(build_cache, "_QUALIFIED_BACKEND_WHEEL", dependency)
    monkeypatch.setattr(build_cache, "_QUALIFIED_WORKSPACE_PAYLOAD", build_cache._workspace_wheel_payload(wheel.path))

    def build(name):
        return build_declared_cached(project, tmp_path / name, index_url=wheel_index.url)

    cold = build("cold")
    warm = build("warm")
    isolated = build_declared(project, tmp_path / "isolated", index_url=wheel_index.url)
    backend_package = backend / "src/evok_build"
    shutil.rmtree(backend_package / "__pycache__", ignore_errors=True)
    assert not wheel_index.requests
    for miss, hit, built in zip(cold.artifacts, warm.artifacts, isolated.artifacts, strict=True):
        assert (miss.cache, hit.cache, built.cache) == ("miss", "hit", "disabled")
        assert miss.sha256 == hit.sha256 == built.sha256
        assert hit.input_sha256 == miss.input_sha256
        assert hit.requirements == hit.bootstrap_requirements == (dependency,)
        assert miss.workspace_requirements == hit.workspace_requirements == built.workspace_requirements
        provenance, = hit.workspace_requirements
        assert provenance.path == "backend"
        assert provenance.pyproject_sha256 == hashlib.sha256(backend_manifest.read_bytes()).hexdigest()

    original = backend_manifest.read_text(encoding="utf-8")
    changed = original + "\n# A workspace input can change without changing the wheel bytes.\n"
    stage = build_cache._stage

    def change_member_after_hit(builder, plan, *args, **kwargs):
        artifact = stage(builder, plan, *args, **kwargs)
        assert artifact.cache == "hit"
        if plan.project_root == project.resolve():
            backend_manifest.write_text(changed, encoding="utf-8")
        return artifact

    with monkeypatch.context() as mutation:
        mutation.setattr(build_cache, "_stage", change_member_after_hit)
        with pytest.raises(BuildError, match="Workspace bootstrap inputs changed"):
            build("changed")
    assert not (tmp_path / "changed").exists()

    rebuilt = build("rebuilt")
    assert [artifact.cache for artifact in rebuilt.artifacts] == ["miss", "miss"]
    for old, new in zip(warm.artifacts, rebuilt.artifacts, strict=True):
        assert new.requirements == old.requirements and new.sha256 == old.sha256
        assert new.input_sha256 != old.input_sha256
        assert new.workspace_requirements != old.workspace_requirements

    with (backend_package / "__init__.py").open("a", encoding="utf-8") as source:
        source.write("\n# Changed workspace backend source\n")
    fallback = build("fallback")
    assert [artifact.cache for artifact in fallback.artifacts] == ["disabled", "disabled"]
    assert all(artifact.requirements[0] != dependency for artifact in fallback.artifacts)
