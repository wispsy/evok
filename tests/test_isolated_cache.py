import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import evok_build
import pytest
from evok_build import Builder

from evok import isolated_cache
from evok.build_cache import build_declared_cached
from evok.declared_build import BuildError, build_declared


@pytest.mark.parametrize("kind", ["directory", "file", "hardlink"])
def test_isolated_inventory_refuses_source_links(tmp_path, kind):
    root = tmp_path / "project"
    root.mkdir()
    target = tmp_path / "outside"
    if kind == "directory":
        target.mkdir()
    else:
        target.write_text("source", encoding="utf-8")
    assert isolated_cache._inventory(root) is not None

    link = root / "linked"
    try:
        if kind == "hardlink":
            os.link(target, link)
        else:
            link.symlink_to(target, target_is_directory=kind == "directory")
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"Cannot create {kind} link: {error}")

    assert isolated_cache._inventory(root) is None


def test_isolated_cache_replays_verified_artifacts(tmp_path, wheel_index, monkeypatch):
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1700000000")
    monkeypatch.setenv("EVOK_CACHE_DIR", str(tmp_path / "c"))
    backend = tmp_path / "be"
    hooks = backend / "src/flit_core"
    hooks.mkdir(parents=True)
    (hooks / "__init__.py").touch()
    (hooks / "buildapi.py").write_text(
        """\
from pathlib import Path
from evok_build import backend

build_sdist = backend.build_sdist

def prepare_metadata_for_build_wheel(metadata_directory, config_settings=None):
    name = backend.prepare_metadata_for_build_wheel(metadata_directory, config_settings)
    metadata = Path(metadata_directory, name, 'METADATA')
    metadata.write_bytes(metadata.read_bytes().replace(b'\\n', b'\\r\\n'))
    return name

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    return backend.build_wheel(wheel_directory, config_settings)
""",
        encoding="utf-8",
    )
    shutil.copytree(
        Path(evok_build.__file__).parent, backend / "src/evok_build",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    (backend / "pyproject.toml").write_text(
        '[project]\nname="flit-core"\nversion="3.12.0"\n'
        '[tool.evok-build]\nmodule-name=["evok_build", "flit_core"]\n',
        encoding="utf-8",
    )
    builder = Builder(backend)
    wheel = builder.execute(builder.plan("wheel"), tmp_path / "w")
    url = wheel_index.offer("flit-core", wheel.path.name, wheel.path.read_bytes())
    dependency = wheel.path.name, wheel.sha256
    monkeypatch.setattr(isolated_cache, "_FLIT_WHEEL", dependency)
    project = tmp_path / "app"
    package = project / "src/example"
    package.mkdir(parents=True)
    source = package / "__init__.py"
    source.write_text("value = 1\n", encoding="utf-8")
    (project / "pyproject.toml").write_text(
        '[project]\nname="example"\nversion="1.0"\ndescription="Example"\n'
        '[build-system]\nrequires=["flit-core==3.12.0"]\nbuild-backend="flit_core.buildapi"\n',
        encoding="utf-8",
    )

    def build(name):
        return build_declared_cached(project, tmp_path / name, index_url=wheel_index.url)

    with ThreadPoolExecutor(max_workers=2) as executor:
        cold, warm = sorted(executor.map(build, ("first", "second")), key=lambda report: report.artifacts[0].cache, reverse=True)
    ordinary = build_declared(project, tmp_path / "normal", index_url=wheel_index.url)
    assert url in wheel_index.requests
    for miss, hit, isolated in zip(cold.artifacts, warm.artifacts, ordinary.artifacts, strict=True):
        assert (miss.cache, hit.cache, isolated.cache) == ("miss", "hit", "disabled")
        assert hit.input_sha256 == miss.input_sha256
        assert hit.sha256 == isolated.sha256
        assert hit.requirements == hit.bootstrap_requirements == (dependency,)
        assert hit.metadata_prepared == isolated.metadata_prepared
        assert hit.source_files == isolated.source_files

    stored, = (tmp_path / "c" / "builds").glob(f"*/{cold.artifacts[0].path.name}")
    stored.write_bytes(b"invalid cache contents")
    assert [item.cache for item in build("repair").artifacts] == ["miss", "miss"]

    read = isolated_cache._read_artifacts

    def modify_on_hit(*args):
        artifacts = read(*args)
        assert artifacts is not None
        source.write_text("value = 2\n", encoding="utf-8")
        return artifacts

    with monkeypatch.context() as changed:
        changed.setattr(isolated_cache, "_read_artifacts", modify_on_hit)
        with pytest.raises(BuildError, match="Isolated build inputs changed"):
            build("changed")
    assert not (tmp_path / "changed").exists()
    invalidated = build("new")
    assert [item.cache for item in invalidated.artifacts] == ["miss", "miss"]
    assert invalidated.artifacts[0].sha256 != cold.artifacts[0].sha256

    with monkeypatch.context() as changed:
        changed.setattr(isolated_cache, "_FLIT_WHEEL", (wheel.path.name, "0" * 64))
        fallback = build("unqualified-wheel")
        assert [item.cache for item in fallback.artifacts] == ["disabled", "disabled"]
        assert [item.sha256 for item in fallback.artifacts] == [item.sha256 for item in invalidated.artifacts]
        assert all(item.input_sha256 is None and item.requirements == (dependency,) for item in fallback.artifacts)
    assert [item.cache for item in build("qualified-again").artifacts] == ["hit", "hit"]

    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1700000002")

    def interrupt(*args):
        raise OSError("interrupted receipt publication")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(isolated_cache, "replace_project_file", interrupt)
        with pytest.raises(OSError, match="interrupted receipt publication"):
            build("interrupted")
    assert not (tmp_path / "interrupted").exists()
    assert [item.cache for item in build("retry").artifacts] == ["miss", "miss"]
    assert [item.cache for item in build("replay").artifacts] == ["hit", "hit"]
    monkeypatch.delenv("SOURCE_DATE_EPOCH")
    assert [item.cache for item in build("no-epoch").artifacts] == ["disabled", "disabled"]
