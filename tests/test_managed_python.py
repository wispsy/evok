import hashlib
import io
import platform
import sys
import tarfile
from dataclasses import replace

import pytest

from evok import managed_python
from evok.interpreters import Interpreter
from evok.managed_python import ManagedPythons, PythonRelease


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
    monkeypatch.setattr(managed_python, "_host_release", lambda: release)
    monkeypatch.setattr(managed_python, "_inspect", lambda executable: Interpreter(executable, [
        str(executable), "cpython", release.version, sys.platform, platform.machine().lower(), 64,
    ]))
    return ManagedPythons(tmp_path / "managed"), release, archive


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
