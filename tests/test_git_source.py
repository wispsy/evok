import io
import subprocess
import tarfile

import pytest

from evok.git_source import GitReference, archive_commit


@pytest.fixture
def repository(tmp_path):
    source = tmp_path / "space in name"
    source.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(source), *args], text=True).strip()

    git("init", "--template=")
    git("config", "user.name", "Source fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "commit.gpgsign", "false")
    return source, git


def test_git_snapshot_uses_exact_committed_contents(tmp_path, repository):
    source, git = repository
    tracked = source / "sample.txt"
    tracked.write_bytes(b"original\n")
    git("add", "sample.txt")
    git("commit", "-m", "original")
    reference = GitReference.parse(f"git+{source.as_uri()}@{git('rev-parse', 'HEAD')}")
    tracked.write_bytes(b"changed\n")
    git("commit", "-am", "changed")
    (source / "untracked.txt").touch()

    state = tmp_path / "state"
    state.mkdir()
    data = archive_commit(reference, state, limit=4096)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        assert archive.getnames() == ["source", "source/sample.txt"]
        assert archive.extractfile("source/sample.txt").read() == b"original\n"


@pytest.mark.parametrize("reference", [
    "git+https://example.invalid/sample.git@main",
    "git+http://example.invalid/sample.git@" + "0" * 40,
    "git+https://name@example.invalid/sample.git@" + "0" * 40,
    "git+file://remote/sample.git@" + "0" * 40,
    "git+file:////remote/sample.git@" + "0" * 40,
])
def test_git_reference_refuses_unsupported_locations_and_revisions(reference):
    with pytest.raises(ValueError, match="Git sources require"):
        GitReference.parse(reference)


def test_git_snapshot_refuses_unavailable_commit(tmp_path, repository):
    source, _ = repository
    reference = GitReference.parse(f"git+{source.as_uri()}@{'0' * 40}")
    state = tmp_path / "state"
    state.mkdir()
    with pytest.raises(ValueError, match="Cannot fetch Git source"):
        archive_commit(reference, state, limit=4096)
