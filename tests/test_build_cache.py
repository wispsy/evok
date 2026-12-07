import json

from evok.build_cache import build_native_cached
from evok.cli import main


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
