import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path
from venv import EnvBuilder

import pytest
from evok_build import Builder, backend

from evok.artifact_cache import ArtifactCache
from evok.cli import main
from evok.declared_build import BuildError, install_declared_editable
from evok.project_env import ProjectEnvironments
from evok.resolver import ResolutionError
from evok.wheel_install import execute_wheel_install, plan_wheel_install


def _project(root, build_hook, *, requires="[]"):
    hooks = root / "backend"
    hooks.mkdir(parents=True)
    shutil.copytree(Path(backend.__file__).parent, hooks / "evok_build")
    (hooks / "fixture_backend.py").write_text(build_hook, encoding="utf-8")
    (root / "pyproject.toml").write_text(
        '[project]\nname = "example"\nversion = "1.0"\n'
        f"[build-system]\nrequires = {requires}\n"
        'build-backend = "fixture_backend"\nbackend-path = ["backend"]\n'
        '[tool.evok-build]\nsource-include = ["backend/**"]\n',
        encoding="utf-8",
    )
    package = root / "src/example"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")


def test_declared_build_preview_reads_manifest_without_running_backend(tmp_path, capsys):
    project = tmp_path / "project"
    _project(project, 'raise AssertionError("backend ran")', requires='["unavailable-package"]')
    before = set(project.rglob("*"))
    destination = tmp_path / "distribution"
    arguments = ["build", str(project), "--backend", "declared", "--dry-run"]

    assert main([*arguments, "--dist", str(destination), "--config-setting", "mode=example"]) == 0
    output = capsys.readouterr().out
    assert "Declared backend: fixture_backend" in output
    assert f"Would build wheel and sdist into: {destination}" in output
    assert "Backend path: backend" in output
    assert "Declared build requirements: 1" in output
    assert "Config keys: mode\n" in output
    assert not destination.exists()
    assert set(project.rglob("*")) == before

    receipt = tmp_path / "receipt.json"
    assert main([*arguments, "--receipt", str(receipt)]) == 1
    assert "--receipt requires executing" in capsys.readouterr().err
    assert not receipt.exists()


def test_declared_build_extends_isolated_requirements_and_validates_metadata(
    wheel_index, tmp_path, monkeypatch
):
    wheel_index.add("build-bootstrap", "1.0")
    wheel_index.add("build-addon", "1.0")
    ambient = tmp_path / "ambient"
    ambient.mkdir()
    (ambient / "unlisted.py").touch()
    monkeypatch.setenv("PYTHONPATH", str(ambient))
    project = tmp_path / "project"
    _project(
        project,
        """
import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path
from evok_build.backend import build_wheel as native_wheel, build_sdist as native_sdist
from evok_build.backend import prepare_metadata_for_build_wheel

assert importlib.util.find_spec("unlisted") is None
assert importlib.util.find_spec("build_bootstrap") is not None

def get_requires_for_build_wheel(config_settings=None):
    assert config_settings == {"mode": ["first", "second"]}
    assert importlib.util.find_spec("build_addon") is None
    return ["build-addon"]

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    assert metadata_directory is not None
    python = shutil.which("python")
    assert Path(python).parent == Path(sys.executable).parent
    subprocess.run([python, "-c", "import build_addon"], check=True)
    return native_wheel(wheel_directory, config_settings, metadata_directory)

def build_sdist(sdist_directory, config_settings=None):
    assert importlib.util.find_spec("build_addon") is None
    return native_sdist(sdist_directory, config_settings)
""",
        requires='["build-bootstrap"]',
    )
    receipt = tmp_path / "receipt.json"
    assert (
        main(
            [
                "build",
                str(project),
                "--backend",
                "declared",
                "--index-url",
                wheel_index.url,
                "--config-setting",
                "mode=first",
                "--config-setting",
                "mode=second",
                "--receipt",
                str(receipt),
            ]
        )
        == 0
    )
    data = json.loads(receipt.read_text())
    assert data["backend"] == "fixture_backend"
    assert data["backend_paths"] == ["backend"]
    assert data["cache"] == "disabled"
    assert data["config_keys"] == ["mode"]
    wheel, sdist = data["artifacts"]
    assert wheel["metadata_prepared"] is True
    assert [name for name, _ in wheel["requirements"]] == [
        "build_addon-1.0-py3-none-any.whl",
        "build_bootstrap-1.0-py3-none-any.whl",
    ]
    assert [name for name, _ in sdist["requirements"]] == ["build_bootstrap-1.0-py3-none-any.whl"]
    assert wheel["bootstrap_requirements"] == sdist["requirements"]
    assert sdist["bootstrap_requirements"] == sdist["requirements"]
    assert "source_files" not in wheel
    files = dict(sdist["source_files"])
    assert list(files) == sorted(files)
    assert files["src/example/__init__.py"] == hashlib.sha256(
        (project / "src/example/__init__.py").read_bytes()
    ).hexdigest()
    assert files["pyproject.toml"] == data["pyproject_sha256"]
    for artifact in data["artifacts"]:
        with (project / "dist" / artifact["filename"]).open("rb") as file:
            assert hashlib.file_digest(file, "sha256").hexdigest() == artifact["sha256"]
    assert str(tmp_path) not in receipt.read_text()


def test_declared_build_rejects_a_changed_manifest(tmp_path, capfd):
    _project(tmp_path, """
from pathlib import Path
from evok_build.backend import build_wheel, build_sdist as native_sdist

def build_sdist(sdist_directory, config_settings=None):
    archive = native_sdist(sdist_directory, config_settings)
    with Path("pyproject.toml").open("a", encoding="utf-8") as stream:
        stream.write("# changed during build\\n")
    return archive
""")
    assert main(["build", str(tmp_path), "--backend", "declared"]) == 1
    assert "Project manifest changed" in capfd.readouterr().err
    assert not (tmp_path / "dist").exists()


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("raise RuntimeError('failed first')", "build_sdist exited with status 1"),
        ("return '../outside.tar.gz'", "output basename"),
        (
            (
                "from pathlib import Path\n"
                "    Path(sdist_directory, 'example-1.0.tar.gz').write_text('invalid')\n"
                "    return 'example-1.0.tar.gz'"
            ),
            "Invalid sdist",
        ),
    ],
)
def test_failed_declared_sdist_preserves_existing_artifacts(tmp_path, capfd, body, message):
    _project(
        tmp_path,
        (
            "from evok_build.backend import build_wheel\n"
            "def build_sdist(sdist_directory, config_settings=None):\n"
            f"    {body}\n"
        ),
    )
    dist = tmp_path / "dist"
    dist.mkdir()
    existing = dist / "example-1.0-py3-none-any.whl"
    existing.write_bytes(b"previous build")
    assert main(["build", str(tmp_path), "--backend", "declared"]) == 1
    assert message in capfd.readouterr().err
    assert list(dist.iterdir()) == [existing]
    assert existing.read_bytes() == b"previous build"


def test_declared_backend_path_must_stay_within_project(tmp_path, capsys):
    project = tmp_path / "project"
    _project(project, "")
    (project / "escape").symlink_to(tmp_path, target_is_directory=True)
    config = project / "pyproject.toml"
    config.write_text(
        config.read_text().replace('backend-path = ["backend"]', 'backend-path = ["escape"]')
    )
    assert main(["build", str(project), "--backend", "declared"]) == 1
    assert "backend-path must name directories within the project" in capsys.readouterr().err
    assert not (project / "dist").exists()


@pytest.mark.parametrize("direct", [False, True])
def test_sdist_dependency_uses_isolated_metadata_and_replays_offline(
    wheel_index, tmp_path, direct,
):
    source = tmp_path / "source"
    _project(
        source,
        """\
import importlib.util
from pathlib import Path
from evok_build.backend import build_wheel as native_wheel
from evok_build.backend import prepare_metadata_for_build_wheel as native_metadata

assert importlib.util.find_spec("foundation") is not None

def get_requires_for_build_wheel(config_settings=None):
    assert importlib.util.find_spec("addon") is None
    return ["addon"]

def prepare_metadata_for_build_wheel(metadata_directory, config_settings=None):
    assert importlib.util.find_spec("addon") is not None
    manifest = Path("pyproject.toml")
    manifest.write_text(manifest.read_text().replace(
        'version = "1.0"', 'version = "1.0"\\n'
        'dependencies = ["runtime; python_version >= \\'3.11\\'"]'
    ))
    return native_metadata(metadata_directory, config_settings)

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    return native_wheel(wheel_directory, config_settings, metadata_directory)
""",
        requires='["foundation"]',
    )
    builder = Builder(source)
    sdist = builder.execute(builder.plan("sdist"), tmp_path / "source-dist").path
    source_content = sdist.read_bytes()
    url = wheel_index.offer("example", sdist.name, source_content, sidecar=False)
    digest = wheel_index.digest(source_content)
    for package in ("foundation", "addon", "runtime"):
        wheel_index.add(package, "1.0")
    if direct:
        wheel_index.add("example", "5.0")
    root = tmp_path / "consumer"
    root.mkdir()
    requirement = f"example @ {url}#sha256={digest}" if direct else "example>=1"
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "consumer"\ndependencies = {json.dumps([requirement])}\n'
    )
    assert main(["lock", str(root), "--index-url", wheel_index.url]) == 0
    lock = json.loads((root / "evok.lock").read_text())
    built, runtime = lock["wheels"]
    assert lock["version"] == 6
    assert built["source"] == {"filename": sdist.name, "url": url, "sha256": digest}
    assert built["sha256"] != digest
    assert [name for name, _ in built["build_requirements"]] == [
        "addon-1.0-py3-none-any.whl", "foundation-1.0-py3-none-any.whl",
    ]
    assert runtime["filename"] == "runtime-1.0-py3-none-any.whl"
    assert main(["sync", str(root)]) == 0
    installed = root / ".evok/venv"
    command = [installed / "bin/python", "-I", "-c", "from example import VALUE; import runtime; assert VALUE == 1"]
    subprocess.run(command, check=True)
    if direct:
        provenance = next(installed.glob("lib/python*/site-packages/example-*.dist-info/direct_url.json"))
        assert json.loads(provenance.read_text())["archive_info"]["hashes"]["sha256"] == digest
    wheel_index.responses.clear()
    wheel_index.requests.clear()
    moved = root.rename(tmp_path / "relocated")
    assert main(["sync", str(moved)]) == 0
    assert not wheel_index.requests


def test_changed_direct_sdist_digest_refreshes_installed_provenance(wheel_index, tmp_path):
    source = tmp_path / "project"
    _project(source, "from evok_build.backend import build_wheel\n")
    builder = Builder(source)
    archive = builder.execute(builder.plan("sdist"), tmp_path / "dist").path
    content = archive.read_bytes()
    url = wheel_index.offer("example", archive.name, content, sidecar=False)
    root = tmp_path / "consumer"
    root.mkdir()
    manifest = root / "pyproject.toml"
    lock = root / "evok.lock"

    def install(archive_content):
        digest = wheel_index.digest(archive_content)
        requirement = f"example @ {url}#sha256={digest}"
        manifest.write_text(
            f'[project]\nname = "consumer"\ndependencies = {json.dumps([requirement])}\n'
        )
        wheel_index.responses[url] = archive_content
        assert main(["install", str(root), "--index-url", wheel_index.url]) == 0
        wheel_hash = json.loads(lock.read_bytes())["wheels"][0]["sha256"]
        installed = root / ".evok/venv"
        direct_url = next(installed.glob("lib/python*/site-packages/example-*.dist-info/direct_url.json"))
        assert json.loads(direct_url.read_bytes())["archive_info"]["hashes"]["sha256"] == digest
        return wheel_hash

    first = install(content)
    # Changing the gzip timestamp changes the sdist identity without
    # changing the extracted files or wheel produced by this backend.
    updated = content[:4] + bytes([content[4] ^ 1]) + content[5:]
    assert install(updated) == first


def test_sdist_rejects_links_before_backend_execution(wheel_index, tmp_path, capsys):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        link = tarfile.TarInfo("example-1.0/pyproject.toml")
        link.type = tarfile.SYMTYPE
        link.linkname = "../outside"
        archive.addfile(link)
    wheel_index.offer("example", "example-1.0.tar.gz", buffer.getvalue(), sidecar=False)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "consumer"\ndependencies = ["example"]\n'
    )
    assert main(["lock", str(tmp_path), "--index-url", wheel_index.url]) == 1
    assert "Unsupported source distribution member" in capsys.readouterr().err
    assert not (tmp_path / "evok.lock").exists()


@pytest.mark.parametrize("direct", [False, True])
def test_zip_source_dependency_locks_and_replays(wheel_index, tmp_path, direct, capsys):
    source = tmp_path / "example-1.0"
    _project(source, "from evok_build.backend import build_wheel\n")
    (source / "PKG-INFO").write_text(
        "Metadata-Version: 2.4\nName: example\nVersion: 1.0\n", encoding="utf-8",
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for file in sorted(source.rglob("*.py")) + [source / "PKG-INFO", source / "pyproject.toml"]:
            archive.write(file, file.relative_to(tmp_path).as_posix())
    content = buffer.getvalue()
    filename = "example-1.0.zip"
    url = wheel_index.offer("example", filename, content, sidecar=False)
    digest = wheel_index.digest(content)
    requirement = f"example @ {url}#sha256={digest}" if direct else "example"
    root = tmp_path / "consumer"
    root.mkdir()
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "consumer"\ndependencies = {json.dumps([requirement])}\n'
    )
    wheel_index.responses[url] = content + b"changed"
    assert main(["lock", str(root), "--index-url", wheel_index.url]) == 1
    assert "SHA256 mismatch" in capsys.readouterr().err
    assert not (root / "evok.lock").exists()
    wheel_index.responses[url] = content
    assert main(["lock", str(root), "--index-url", wheel_index.url]) == 0
    (wheel,) = json.loads((root / "evok.lock").read_text())["wheels"]
    assert wheel["source"] == {"filename": filename, "url": url, "sha256": digest}
    wheel_index.responses.clear()
    wheel_index.requests.clear()
    assert main(["sync", str(root)]) == 0
    assert not wheel_index.requests


def test_zip_source_requires_a_matching_root(wheel_index, tmp_path, capsys):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("unwrapped/pyproject.toml", "[project]\n")
    wheel_index.offer("example", "example-1.0.zip", buffer.getvalue(), sidecar=False)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "consumer"\ndependencies = ["example"]\n'
    )
    assert main(["lock", str(tmp_path), "--index-url", wheel_index.url]) == 1
    assert "Unsupported source distribution member" in capsys.readouterr().err
    assert not (tmp_path / "evok.lock").exists()


def test_git_source_dependency_locks_and_replays(wheel_index, tmp_path, capsys):
    source = tmp_path / "source with spaces"
    _project(source, "from evok_build.backend import build_wheel\n")

    def git(*args):
        return subprocess.check_output(["git", "-C", str(source), *args], text=True).strip()

    git("init", "--template=")
    git("add", "pyproject.toml", "backend", "src")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-m", "fixture")
    commit = git("rev-parse", "HEAD")
    origin = source.as_uri()
    root = tmp_path / "consumer"
    root.mkdir()
    manifest = root / "pyproject.toml"
    manifest.write_text(
        '[project]\nname = "consumer"\n'
        f'dependencies = {json.dumps([f"example @ git+{origin}@{commit}"])}\n',
        encoding="utf-8",
    )

    assert main(["lock", str(root), "--index-url", wheel_index.url]) == 0
    lock = root / "evok.lock"
    snapshot = lock.read_bytes()
    record = json.loads(snapshot)
    assert record["version"] == 9
    (wheel,) = record["wheels"]
    digest = wheel["source"]["sha256"]
    assert len(digest) == 64
    assert wheel["source"] == {"url": origin, "commit": commit, "sha256": digest}

    source.rename(tmp_path / "unavailable")
    wheel_index.requests.clear()
    assert main(["sync", str(root)]) == 0
    assert main(["env", "verify", "--project", str(root)]) == 0
    assert lock.read_bytes() == snapshot
    assert not wheel_index.requests
    active = ProjectEnvironments(root).active()
    assert active is not None
    location, = active.rglob("example-1.0.dist-info/direct_url.json")
    assert json.loads(location.read_bytes()) == {
        "url": origin, "vcs_info": {"vcs": "git", "commit_id": commit},
    }
    python = active / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    subprocess.run([python, "-I", "-c", "import example; assert example.VALUE == 1"], check=True)

    original = manifest.read_bytes()
    manifest.write_bytes(original.replace(commit.encode(), b"0" * 40))
    assert main(["sync", str(root)]) == 1
    assert "stale" in capsys.readouterr().err
    assert lock.read_bytes() == snapshot
    manifest.write_bytes(original)

    wheel["source"]["commit"] = "0" * 40
    lock.write_text(json.dumps(record), encoding="utf-8")
    assert main(["sync", str(root)]) == 1
    assert "Locked Git source changed" in capsys.readouterr().err
    lock.write_bytes(snapshot)
    assert ProjectEnvironments(root).active() == active

    fresh = tmp_path / "fresh"
    fresh.mkdir()
    (fresh / "pyproject.toml").write_bytes(original)
    (fresh / "evok.lock").write_bytes(snapshot)
    cached = ArtifactCache().directory / f"{wheel['sha256']}.whl"
    cached.write_bytes(b"corrupt cache entry")
    assert main(["sync", str(fresh)]) == 1
    assert "absent from the artifact cache" in capsys.readouterr().err
    assert ProjectEnvironments(fresh).active() is None


@pytest.mark.parametrize("editable", [False, True])
def test_directory_dependency_replays_after_remap(wheel_index, tmp_path, capsys, editable):
    source = tmp_path / "project"
    _project(
        source, "from evok_build.backend import build_editable, build_wheel\n",
    )
    manifest = source / "pyproject.toml"
    manifest.write_text(
        manifest.read_text().replace('version = "1.0"', 'version = "1.0"\ndependencies = ["runtime"]')
    )
    wheel_index.add("runtime", "1.0")
    wheel_index.add("example", "9.0")
    root = tmp_path / "consumer"
    root.mkdir()
    path = str(source) if editable else "../project"
    (root / "pyproject.toml").write_text(
        '[project]\nname = "consumer"\ndependencies = ["example>=1"]\n'
        f"[tool.evok.sources]\nexample = {{path = {json.dumps(path)}, editable = {str(editable).lower()}}}\n"
    )
    assert main(["install", str(root), "--index-url", wheel_index.url]) == 0
    lock = root / "evok.lock"
    before = lock.read_bytes()
    record = json.loads(before)
    assert record["version"] == 7
    assert (record["editables"][0] if editable else record["wheels"][0]["source"])["path"] == path
    assert any(wheel["filename"].startswith("runtime-") for wheel in record["wheels"])
    assert "file://" not in before.decode()

    active = (root / ".evok/venv").resolve()
    moved = source.rename(tmp_path / "moved")
    assert main(["sync", str(root)]) == 1
    assert (root / ".evok/venv").resolve() == active
    assert "supply a source map" in capsys.readouterr().err
    (root / ".evok/source-map.toml").write_text(f"example = {json.dumps(str(moved))}\n")
    wheel_index.responses.clear()
    wheel_index.requests.clear()
    assert main(["sync", str(root)]) == 0
    assert main(["env", "verify", "--project", str(root)]) == 0
    assert lock.read_bytes() == before
    assert not wheel_index.requests
    active = (root / ".evok/venv").resolve()
    provenance = next(active.glob("lib/python*/site-packages/example-1.0.dist-info/direct_url.json"))
    assert json.loads(provenance.read_text()) == {
        "url": moved.as_uri(), "dir_info": {"editable": True} if editable else {},
    }
    (moved / "src/example/__init__.py").write_text("VALUE = 42\n")
    probe = f"import example, runtime; assert example.VALUE == {42 if editable else 1}"
    subprocess.run([active / "bin/python", "-I", "-c", probe], check=True)
    assert main(["sync", str(root)]) == (0 if editable else 1)
    manifest = moved / "pyproject.toml"
    manifest.write_text(manifest.read_text().replace('"runtime"', '"other-runtime"'))
    assert main(["sync", str(root)]) == 1
    assert (root / ".evok/venv").resolve() == active
    assert lock.read_bytes() == before


def test_directory_source_refuses_symlinks_and_identity_substitution(tmp_path, capsys):
    source = tmp_path / "project"
    _project(source, "from evok_build.backend import build_wheel\n")
    root = tmp_path / "consumer"
    root.mkdir()
    (root / "pyproject.toml").write_text(
        '[project]\nname = "consumer"\ndependencies = ["different"]\n'
        '[tool.evok.sources]\ndifferent = {path = "../project"}\n'
    )
    link = source / "jump"
    link.symlink_to(root / "pyproject.toml")
    assert main(["lock", str(root)]) == 1
    assert "Cannot read local project source: jump" in capsys.readouterr().err
    link.unlink()
    assert main(["lock", str(root)]) == 1
    assert "Local source metadata does not identify different" in capsys.readouterr().err


def test_recursive_sdist_build_requirements_report_a_cycle(wheel_index, tmp_path, capsys):
    for name, dependency in (("first", "second"), ("second", "first")):
        project = tmp_path / name
        _project(project, "", requires=json.dumps([dependency]))
        config = project / "pyproject.toml"
        config.write_text(config.read_text().replace('name = "example"', f'name = "{name}"'))
        (project / "src/example").rename(project / "src" / name)
        builder = Builder(project)
        archive = builder.execute(builder.plan("sdist"), tmp_path / "dist").path
        wheel_index.offer(name, archive.name, archive.read_bytes(), sidecar=False)
    consumer = tmp_path / "consumer"
    consumer.mkdir()
    (consumer / "pyproject.toml").write_text(
        '[project]\nname = "consumer"\ndependencies = ["first"]\n'
    )
    assert main(["install", str(consumer), "--index-url", wheel_index.url]) == 1
    assert "Source build dependency cycle: first -> second -> first" in capsys.readouterr().err


def test_locked_declared_editable_keeps_live_source_and_replays_build_inputs(
    wheel_index, tmp_path, capsys,
):
    root = tmp_path / "consumer"
    _project(
        root,
        """\
import importlib.util
from evok_build.backend import build_editable as native_editable
from evok_build.backend import prepare_metadata_for_build_editable

assert importlib.util.find_spec("build_bootstrap") is not None

def get_requires_for_build_editable(config_settings=None):
    assert importlib.util.find_spec("build_addon") is None
    return ["build-addon"]

def build_editable(wheel_directory, config_settings=None, metadata_directory=None):
    assert importlib.util.find_spec("build_addon") is not None
    assert metadata_directory is not None
    return native_editable(wheel_directory, config_settings, metadata_directory)
""",
        requires='["build-bootstrap"]',
    )
    config = root / "pyproject.toml"
    config.write_text(
        config.read_text().replace('version = "1.0"', 'version = "1.0"\ndependencies = ["runtime"]')
        + "\n[tool.evok.workspace]\nmembers = []\n"
    )
    for name in ("build-bootstrap", "build-addon", "runtime"):
        wheel_index.add(name, "1.0")
    assert main(["install", str(root), "--index-url", wheel_index.url]) == 0
    lock = root / "evok.lock"
    before = lock.read_bytes()
    record = json.loads(before)["editables"][0]["build"]
    assert [wheel["filename"] for wheel in record["bootstrap"]] == [
        "build_bootstrap-1.0-py3-none-any.whl",
    ]
    assert [wheel["filename"] for wheel in record["build"]] == [
        "build_addon-1.0-py3-none-any.whl", "build_bootstrap-1.0-py3-none-any.whl",
    ]
    old_env = (root / ".evok/venv").resolve()
    source = root / "src/example/__init__.py"
    source.write_text("VALUE = 400\n")
    probe = "import example, runtime; assert example.VALUE == 400"
    subprocess.run([old_env / "bin/python", "-I", "-c", probe], check=True)
    assert main(["sync", str(root)]) == 0
    assert (root / ".evok/venv").resolve() == old_env
    wheel_index.requests.clear()
    wheel_index.responses.clear()
    support = next(old_env.glob("lib/python*/site-packages/*editable*.pth"), None)
    if support is None:
        support = next(old_env.glob("lib/python*/site-packages/example.pth"))
    support.write_text("# damaged\n")
    assert main(["sync", str(root)]) == 0
    current = (root / ".evok/venv").resolve()
    assert current != old_env
    subprocess.run([current / "bin/python", "-I", "-c", probe], check=True)
    assert not wheel_index.requests
    assert lock.read_bytes() == before
    hook = root / "backend/fixture_backend.py"
    hook.write_text(hook.read_text() + "\nraise RuntimeError('failed edited backend')\n")
    assert main(["sync", str(root)]) == 1
    assert "stale" in capsys.readouterr().err
    assert main(["install", str(root), "--index-url", wheel_index.url]) == 1
    assert (root / ".evok/venv").resolve() == current
    assert lock.read_bytes() == before


def test_workspace_replaces_locked_declared_editable_with_wheel_and_back(tmp_path):
    member = tmp_path / "member"
    _project(member, "from evok_build.backend import build_editable\n")
    manifest = tmp_path / "pyproject.toml"
    workspace = (
        '[project]\nname = "consumer"\ndependencies = ["example"]\n'
        '[tool.evok.workspace]\npackage = false\nmembers = ["member"]\n'
        '[tool.evok.sources]\n'
    )
    declared = workspace + "example = {workspace = true}\n"
    manifest.write_text(declared)
    command = ["install", str(tmp_path)]
    assert main(command) == 0
    link = tmp_path / ".evok/venv"
    editable = link.resolve()
    provenance = next(editable.glob("lib/python*/site-packages/example-*.dist-info/direct_url.json"))
    assert json.loads(provenance.read_text())["dir_info"] == {"editable": True}
    builder = Builder(member)
    artifact = builder.execute(builder.plan("wheel"), tmp_path / "wheels")
    path = artifact.path.relative_to(tmp_path).as_posix()
    manifest.write_text(
        workspace + f'example = {{path = "{path}", sha256 = "{artifact.sha256}"}}\n'
    )
    assert main(command) == 0
    assert link.resolve() != editable
    provenance = next(link.glob("lib/python*/site-packages/example-*.dist-info/direct_url.json"))
    assert json.loads(provenance.read_text())["archive_info"]["hashes"] == {"sha256": artifact.sha256}
    manifest.write_text(declared)
    assert main(command) == 0
    assert link.resolve() == editable


def test_declared_build_installs_explicit_workspace_build_requirements(wheel_index, tmp_path):
    workspace = tmp_path / "workspace"
    backend_member = workspace / "backend"
    shutil.copytree(Path(backend.__file__).parent, backend_member / "src/evok_build")
    (backend_member / "pyproject.toml").write_text(
        '[project]\nname = "evok-build"\nversion = "1.0"\n'
        '[build-system]\nrequires = []\nbuild-backend = "evok_build.backend"\n'
        'backend-path = ["src"]\n'
    )
    consumer = workspace / "consumer"
    _project(consumer, "")
    (consumer / "pyproject.toml").write_text(
        '[project]\nname = "example"\nversion = "1.0"\n'
        '[build-system]\nrequires = ["local-build>=1"]\nbuild-backend = "local_build"\n'
    )
    for member, dependencies in (("local-build", ["evok-build"]), ("local-helper", [])):
        module = member.replace("-", "_")
        root = workspace / member
        package = root / "src" / module
        package.mkdir(parents=True)
        (root / "pyproject.toml").write_text(
            f'[project]\nname = "{member}"\nversion = "1.0"\n'
            f"dependencies = {json.dumps(dependencies)}\n"
            '[build-system]\nrequires = ["evok-build"]\nbuild-backend = "evok_build.backend"\n'
        )
        (package / "__init__.py").touch()
    (workspace / "local-build/src/local_build/__init__.py").write_text(
        """\
import importlib.util
from pathlib import Path
from evok_build import backend

def get_requires_for_build_wheel(config_settings=None):
    assert importlib.util.find_spec("local_helper") is None
    return ["local-helper"]

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    import local_helper
    assert Path(local_helper.__file__).is_relative_to(Path(__file__).parents[1])
    return backend.build_wheel(wheel_directory, config_settings, metadata_directory)

build_sdist = backend.build_sdist
"""
    )
    manifest = workspace / "pyproject.toml"
    manifest.write_text(
        '[tool.evok.workspace]\npackage = false\n'
        'members = ["backend", "consumer", "local-build", "local-helper"]\n'
        '[tool.evok.sources]\n'
        "evok-build = { workspace = true }\n"
        "local-build = { workspace = true }\n"
        "local-helper = { workspace = true }\n"
    )
    wheel_index.add("local-build", "9.0")
    receipt = tmp_path / "receipt.json"
    command = [
        "build", str(consumer), "--backend", "declared", "--receipt", str(receipt),
        "--index-url", wheel_index.url,
    ]
    assert main(command) == 0
    assert not wheel_index.requests
    wheel, sdist = json.loads(receipt.read_text())["artifacts"]
    assert [p["path"] for p in wheel["workspace_requirements"]] == [
        "backend", "local-build", "local-helper",
    ]
    assert [p["path"] for p in sdist["workspace_requirements"]] == ["backend", "local-build"]
    local_build = wheel["workspace_requirements"][1]
    assert local_build["filename"] == "local_build-1.0-py3-none-any.whl"
    assert local_build["workspace_requirements"][0]["path"] == "backend"
    assert str(workspace) not in receipt.read_text()
    manifest.write_text(manifest.read_text().replace(
        "local-build = { workspace = true }", "local-build = { index = true }"
    ))
    assert main(command) == 1
    assert wheel_index.url + "local-build/" in wheel_index.requests


def test_declared_build_detects_workspace_build_cycles(tmp_path, capsys):
    (tmp_path / "pyproject.toml").write_text(
        '[tool.evok.workspace]\npackage = false\nmembers = ["first", "second"]\n'
        '[tool.evok.sources]\nfirst = { workspace = true }\nsecond = { workspace = true }\n'
    )
    for name, requirement in (("first", "second"), ("second", "first")):
        root = tmp_path / name
        root.mkdir()
        (root / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "1.0"\n'
            f'[build-system]\nrequires = ["{requirement}"]\nbuild-backend = "{requirement}"\n'
        )
    assert main(["build", str(tmp_path / "first"), "--backend", "declared"]) == 1
    assert "Workspace build dependency cycle: first -> second -> first" in capsys.readouterr().err
    assert not (tmp_path / "first/dist").exists()


def test_editable_hook_installs_live_source_and_persists_provenance(wheel_index, tmp_path):
    root = tmp_path / "project"
    _project(
        root, "from evok_build.backend import build_editable, prepare_metadata_for_build_editable\n"
    )
    manifest = root / "pyproject.toml"
    manifest.write_text(
        manifest.read_text().replace(
            'version = "1.0"', 'version = "1.0"\ndependencies = ["runtime-example>=1"]'
        )
    )
    environment = tmp_path / "environment"
    EnvBuilder(symlinks=True).create(environment)
    with pytest.raises(ResolutionError, match="runtime-example"):
        install_declared_editable(root, environment, index_url=wheel_index.url)
    artifact = wheel_index.add("runtime-example", "1.0")
    content = wheel_index.responses[artifact]
    dependency = plan_wheel_install(environment, artifact.split("/")[-1], content)
    execute_wheel_install(dependency, content)
    plan = install_declared_editable(root, environment, index_url=wheel_index.url)
    provenance = environment / plan.record.with_name("direct_url.json")
    assert json.loads(provenance.read_text()) == {
        "url": root.as_uri(),
        "dir_info": {"editable": True},
    }
    python = environment / "bin" / "python"
    command = [str(python), "-I", "-c", "from example import VALUE; print(VALUE)"]
    assert subprocess.check_output(command, cwd=tmp_path).strip() == b"1"
    (root / "src/example/__init__.py").write_text("VALUE = 40\n", encoding="utf-8")
    assert subprocess.check_output(command, cwd=tmp_path).strip() == b"40"
    assert not list(root.glob("dist/*"))
    with pytest.raises(BuildError, match="already present"):
        install_declared_editable(root, environment, index_url=wheel_index.url)
