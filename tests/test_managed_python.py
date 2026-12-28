import hashlib
import io
import platform
import sys
import tarfile
from dataclasses import replace

import pytest

from evok import interpreters, managed_python
from evok.cli import main
from evok.interpreters import Interpreter
from evok.managed_python import ManagedPythons
from evok.python_releases import PythonRelease


def _fixture_archive(executable, additions=()):
    with io.BytesIO() as stream:
        with tarfile.open(fileobj=stream, mode="w:gz") as archive:
            interpreter = tarfile.TarInfo("python/" + executable.as_posix())
            contents = b"fixture interpreter"
            interpreter.size = len(contents)
            interpreter.mode = 0o755
            archive.addfile(interpreter, io.BytesIO(contents))
            for member in additions:
                archive.addfile(member)
        return stream.getvalue()


@pytest.fixture
def managed(tmp_path, monkeypatch):
    variant = "x86_64-pc-windows-msvc" if sys.platform == "win32" else "fixture-posix"
    release = PythonRelease("3.11.18", variant, "", 0)
    archive = _fixture_archive(release.executable)
    release = replace(release, sha256=hashlib.sha256(archive).hexdigest(), size=len(archive))
    monkeypatch.setattr(managed_python, "_host_variant", lambda: variant)
    monkeypatch.setattr(managed_python, "BUNDLED_RELEASES", (release,))
    monkeypatch.setattr(managed_python, "_inspect", lambda executable: Interpreter(executable, [
        str(executable), "cpython", release.version, sys.platform, platform.machine().lower(), 64,
    ]))
    return ManagedPythons(tmp_path / "managed"), release, archive


def test_version_selection_keeps_exact_installations_and_reuses_available_patch_offline(
    managed, monkeypatch, capsys,
):
    store, release, archive = managed
    older = replace(release, version="3.11.9")
    other_host = replace(release, version="3.11.19", variant="another-host")
    monkeypatch.setattr(managed_python, "BUNDLED_RELEASES", (older, release, other_host))
    monkeypatch.setenv("EVOK_PYTHON_DIR", str(store.root))
    requests = []

    def open_response(_client, url):
        requests.append(url)
        return io.BytesIO(archive)

    monkeypatch.setattr(managed_python.PyPISimpleClient, "open_response", open_response)
    assert main(["python", "list", "--available"]) == 0
    assert capsys.readouterr().out.splitlines() == [release.version, older.version]
    assert not store.root.exists()
    inspect = managed_python._inspect

    def inspect_older(executable):
        candidate = inspect(executable)
        candidate.identity[2] = older.version
        return candidate

    with monkeypatch.context() as patch:
        patch.setattr(managed_python, "_inspect", inspect_older)
        first = store.install(older.version)
    assert store.install("3.11", offline=True) == first
    second = store.install("3.11")
    assert store.installed() == (second, first)
    assert store.install("3.11", offline=True) == second
    assert requests == [older.url, release.url]
    store.remove(older.version)
    assert store.installed() == (second,)


def test_managed_python_install_verifies_archive_and_recovers_from_interruption(managed, monkeypatch):
    store, release, archive = managed
    streams = iter((b"?" + archive[1:], archive, archive))
    requests = []

    def open_response(_client, url):
        requests.append(url)
        return io.BytesIO(next(streams))

    monkeypatch.setattr(managed_python.PyPISimpleClient, "open_response", open_response)
    with pytest.raises(ValueError, match="unavailable offline"):
        store.install("3.11", offline=True)
    with pytest.raises(ValueError, match="unavailable in the managed Python inventory"):
        store.install("3.12")
    assert requests == [] and not store.root.exists()
    with pytest.raises(ValueError, match="SHA256"):
        store.install("3.11")
    assert not store.installed()
    inspect = managed_python._inspect

    def interrupted(_executable):
        raise KeyboardInterrupt

    monkeypatch.setattr(managed_python, "_inspect", interrupted)
    with pytest.raises(KeyboardInterrupt):
        store.install("3.11")
    assert not store.installed()
    assert not list(store.root.glob(".install-*"))

    monkeypatch.setattr(managed_python, "_inspect", inspect)
    installed = store.install("3.11")
    assert installed.executable == store.root / release.version / release.executable
    assert store.installed() == (installed,)
    assert store.install(release.version, offline=True) == installed
    assert requests == [release.url] * 3
    installed.executable.write_bytes(b"changed interpreter")
    with pytest.raises(ValueError, match="does not match its receipt"):
        store.installed()


@pytest.mark.parametrize("path", ["python/../escape", "/outside", "other/child", "python\\escape"])
def test_managed_python_refuses_archive_paths(managed, tmp_path, path):
    _, release, _ = managed
    archive = tmp_path / "python.tgz"
    archive.write_bytes(_fixture_archive(release.executable, [tarfile.TarInfo(path)]))
    stage = tmp_path / "stage"
    stage.mkdir()
    with pytest.raises(ValueError, match="Unsupported Python archive path"):
        managed_python._extract(archive, stage)
    assert not (stage / "escape").exists()
    assert not (tmp_path / "escape").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="the Windows release contains regular files")
def test_managed_python_extracts_links_without_directory_members(managed, tmp_path):
    _, release, _ = managed
    link = tarfile.TarInfo("python/aliases/nested/python")
    link.type = tarfile.SYMTYPE
    link.linkname = "../../" + release.executable.as_posix()
    archive = tmp_path / "python.tgz"
    archive.write_bytes(_fixture_archive(release.executable, [link]))
    source = managed_python._extract(archive, tmp_path / "stage")
    assert (source / "aliases/nested/python").resolve() == source / release.executable
    assert (source / "aliases/nested/python").read_bytes() == b"fixture interpreter"


def test_python_commands_and_selection_preserve_system_interpreters(
    managed, monkeypatch, tmp_path, capsys,
):
    store, release, archive = managed
    monkeypatch.setenv("EVOK_PYTHON_DIR", str(store.root))
    monkeypatch.setattr(
        managed_python.PyPISimpleClient, "open_response", lambda *_: io.BytesIO(archive),
    )
    monkeypatch.setattr(interpreters, "_inspect", managed_python._inspect)
    monkeypatch.setattr(interpreters, "_path_candidates", lambda: ())
    monkeypatch.setattr(platform, "python_version", lambda: "3.14.0")
    assert main(["python", "list"]) == 0
    assert capsys.readouterr().out == ""
    assert main(["python", "install", "3.11", "--offline"]) == 1
    assert "unavailable offline" in capsys.readouterr().err
    assert main(["python", "install", "3.11"]) == 0

    runtime, = store.installed()
    capsys.readouterr()
    assert main(["python", "list"]) == 0
    assert capsys.readouterr().out == f"{release.version}\t{runtime.executable}\n"
    assert interpreters.select_interpreter(None, tmp_path, None) is None
    (tmp_path / ".python-version").write_text("3.11\n", encoding="utf-8")
    selected = interpreters.select_interpreter(None, tmp_path, None)
    assert selected.executable == runtime.executable
    assert main(["python", "remove", "3.11"]) == 1
    assert "exact version" in capsys.readouterr().err

    other = store.root / "3.11.19"
    other.mkdir()
    system_python = tmp_path / "system-python"
    system_python.write_bytes(b"outside the managed Python store")
    with monkeypatch.context() as patch:
        patch.setattr(sys, "_base_executable", str(runtime.executable))
        assert main(["python", "remove", release.version]) == 1
        assert "different Python interpreter" in capsys.readouterr().err
    runtime.executable.unlink()
    assert main(["python", "remove", release.version]) == 0
    assert store.installed() == ()
    assert other.is_dir() and system_python.is_file()
    with pytest.raises(ValueError, match="No installed CPython matching 3.11"):
        interpreters.select_interpreter(None, tmp_path, None)
