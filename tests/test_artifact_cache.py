import subprocess

from evok.artifact_cache import ArtifactCache
from evok.cli import main
from evok.project_env import ProjectEnvironments
from evok.venv_paths import python_path


def test_verified_cache_is_shared_repaired_and_pruned(wheel_index, tmp_path, capsys):
    url = wheel_index.add("example-pkg", "1.0")
    artifact = wheel_index.responses[url]
    config = '[project]\nname="demo"\ndependencies=["example-pkg"]\n'
    source = tmp_path / "source"
    source.mkdir()
    (source / "pyproject.toml").write_text(config)
    assert main(["install", str(source), "--index-url", wheel_index.url]) == 0
    lock = (source / "evok.lock").read_bytes()
    cache = ArtifactCache()
    (entry,) = cache.entries()
    path = cache.directory / (entry.sha256 + ".whl")
    assert path.read_bytes() == artifact

    second, third = tmp_path / "second", tmp_path / "third"
    for project in (second, third):
        project.mkdir()
        (project / "pyproject.toml").write_text(config)
        (project / "evok.lock").write_bytes(lock)
    wheel_index.requests.clear()
    wheel_index.responses.pop(url)
    assert main(["sync", str(second)]) == 0
    assert not wheel_index.requests

    path.write_bytes(b"corrupt cache data")
    wheel_index.responses[url] = artifact
    assert main(["sync", str(third)]) == 0
    assert wheel_index.requests == [url]
    assert path.read_bytes() == artifact

    capsys.readouterr()
    assert main(["cache", "info"]) == 0
    assert f"1 cached wheel artifact(s), {len(artifact)} bytes" in capsys.readouterr().out
    assert main(["cache", "prune", "--dry-run", "--older-than-days", "0"]) == 0
    assert f"Would remove {entry.sha256}" in capsys.readouterr().out
    assert path.exists()
    assert main(["cache", "prune", "--apply", "--older-than-days", "0"]) == 0
    assert not path.exists()
    environment = ProjectEnvironments(second).active()
    subprocess.run([python_path(environment), "-I", "-c", "import example_pkg"], check=True)
