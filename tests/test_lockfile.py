import io
import json
import shutil
import subprocess
import tomllib
from dataclasses import asdict, replace
from urllib.error import HTTPError

import pytest

from evok.cli import main
from evok.lockfile import (
    LOCK_NAME,
    Lockfile,
    LockMatrix,
    load_lock_targets,
    plan_lock,
    plan_lock_matrix,
    plan_sync,
    read_lock_contents,
    write_lock,
)
from evok.markers import marker_applies, marker_environment
from evok.project_env import ProjectEnvironments
from evok.resolver import Requirement, canonical_name
from evok.targets import ResolutionTarget


def test_html_simple_index_locks_verified_artifacts(wheel_index, tmp_path):
    url = wheel_index.add("example-pkg", "1.0")
    wheel_index.add("example-pkg", "2.0")
    old, newer = wheel_index.files["example-pkg"]
    page = io.BytesIO(
        (
            "<!doctype html><html><body>"
            f'<a href="../files/{old["filename"]}#sha256={old["hashes"]["sha256"]}" '
            f'data-dist-info-metadata="sha256={old["core-metadata"]["sha256"]}" '
            'data-requires-python="&gt;=3.11">wheel</a>'
            f'<a href="{newer["url"]}#sha256={newer["hashes"]["sha256"]}" data-yanked>yanked</a>'
            f'<a href="{newer["url"]}" data-core-metadata="true">unhashed</a>'
            f'<a href="{newer["url"]}#sha256={newer["hashes"]["sha256"]}" '
            'data-requires-python="&gt;=99">other Python</a>'
            "</body></html>"
        ).encode()
    )
    page.headers = {"Content-Type": "application/vnd.pypi.simple.v1+html; charset=utf-8"}
    page.url = "https://files.example.test/projects/example-pkg/"
    canonical = f"https://files.example.test/projects/files/{old['filename']}"
    wheel_index.responses[canonical] = wheel_index.responses[url]
    wheel_index.responses[canonical + ".metadata"] = wheel_index.responses[url + ".metadata"]
    open_response = wheel_index.open

    def open_html(request, timeout):
        if request.full_url == wheel_index.url + "example-pkg/":
            assert "text/html" in request.get_header("Accept")
            return page
        return open_response(request, timeout)

    wheel_index.open = open_html
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "consumer"\ndependencies = ["example-pkg"]\n'
    )
    assert main(["lock", str(tmp_path), "--index-url", wheel_index.url]) == 0
    (wheel,) = Lockfile.from_json((tmp_path / LOCK_NAME).read_text()).wheels
    assert wheel.url == canonical
    assert wheel.sha256 == old["hashes"]["sha256"]
    assert wheel.metadata_sha256 == old["core-metadata"]["sha256"]
    assert wheel_index.requests == [canonical + ".metadata"]
    assert main(["sync", str(tmp_path)]) == 0
    assert wheel_index.requests[-1] == canonical


def test_lock_is_deterministic_and_sync_consumes_only_artifacts(wheel_index, tmp_path, capsys):
    url = wheel_index.add("example-pkg", "1.0")
    config = tmp_path / "pyproject.toml"
    text = '[project]\nname = "consumer"\ndependencies = ["example-pkg"]\n'
    config.write_text(text)
    args = ["lock", str(tmp_path), "--index-url", wheel_index.url]
    path = tmp_path / LOCK_NAME
    assert main([*args, "--dry-run"]) == 0
    planned = capsys.readouterr().out
    assert not path.exists()
    assert main(args) == 0
    assert path.read_text() == planned
    assert Lockfile.from_json(planned).to_json() == planned
    lock = json.loads(planned)
    assert lock["project"]["dependencies"] == ["example-pkg"]
    assert plan_sync(tmp_path).wheels[0].url == url

    lock["version"] = 1
    lock["target"] = marker_environment()
    lock["project"].pop("groups")
    lock["project"]["dependencies"] *= 2
    path.write_text(json.dumps(lock))
    wheel_index.requests.clear()
    wheel_index.files.clear()
    assert main(["sync", str(tmp_path), "--dry-run"]) == 0
    assert not wheel_index.requests
    assert main(["sync", str(tmp_path)]) == 0
    assert wheel_index.requests == [url]
    assert json.loads(path.read_text())["project"]["dependencies"] == ["example-pkg"] * 2

    config.write_text(text.replace("example-pkg", "another"))
    assert main(["sync", str(tmp_path)]) == 1
    assert "stale" in capsys.readouterr().err


def test_export_preserves_artifacts_for_the_selected_target(wheel_index, tmp_path, capsys):
    indexed = wheel_index.add("indexed", "1.0")
    direct = wheel_index.add("direct", "2.0")
    indexed_hash = wheel_index.digest(wheel_index.responses[indexed])
    direct_hash = wheel_index.digest(wheel_index.responses[direct])
    manifest = tmp_path / "pyproject.toml"
    manifest.write_text(
        '[project]\nname = "consumer"\ndependencies = ['
        f'"indexed", "direct @ {direct}#sha256={direct_hash}", '
        '"other; sys_platform == \'never\'"]\n'
        f'[tool.evok.indexes]\nmirror = "{wheel_index.url}"\n'
    )
    assert main(["lock", str(tmp_path)]) == 0
    capsys.readouterr()
    lock_path = tmp_path / LOCK_NAME
    before = lock_path.read_bytes()
    wheel_index.requests.clear()
    args = ["export", str(tmp_path)]
    assert main(args) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"direct @ {direct} --hash=sha256:{direct_hash}",
        f"indexed @ {indexed} --hash=sha256:{indexed_hash}",
    ]
    assert main([*args, "--format", "pylock"]) == 0
    output = capsys.readouterr().out
    pylock = tomllib.loads(output)
    assert pylock["requires-python"] == "==" + marker_environment()["python_full_version"]
    assert f"sys_platform == '{marker_environment()['sys_platform']}'" in pylock["environments"][0]
    assert [package["name"] for package in pylock["packages"]] == ["direct", "indexed"]
    chosen_direct, chosen_indexed = pylock["packages"]
    assert "index" not in chosen_direct
    assert chosen_indexed["index"] == wheel_index.url
    for package, url, digest in (
        (chosen_direct, direct, direct_hash), (chosen_indexed, indexed, indexed_hash),
    ):
        (wheel,) = package["wheels"]
        assert wheel == {"name": url.rsplit("/", 1)[1], "url": url, "hashes": {"sha256": digest}}
    assert main([*args, "--format", "pylock"]) == 0
    assert capsys.readouterr().out == output
    assert lock_path.read_bytes() == before and wheel_index.requests == []

    manifest.write_text(manifest.read_text().replace('"indexed"', '"new-package"'))
    assert main(args) == 1
    error = capsys.readouterr()
    assert error.out == "" and "stale" in error.err


def test_export_refuses_query_bearing_artifact_urls(wheel_index, tmp_path, capsys):
    wheel_index.add("indexed", "1.0")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "consumer"\ndependencies = ["indexed"]\n'
    )
    assert main(["lock", str(tmp_path), "--index-url", wheel_index.url]) == 0
    capsys.readouterr()
    path = tmp_path / LOCK_NAME
    lock = json.loads(path.read_text())
    lock["wheels"][0]["url"] += "?sample=opaque"
    path.write_text(json.dumps(lock))
    assert main(["export", str(tmp_path)]) == 1
    error = capsys.readouterr()
    assert error.out == "" and "plain artifact URL" in error.err and "opaque" not in error.err


@pytest.fixture
def named_indexes(wheel_index, tmp_path, monkeypatch):
    from evok.metadata import PyPISimpleClient

    alternate = type(wheel_index)(tmp_path / "alternate")
    alternate.url = "https://other.example.test/simple/"
    original = PyPISimpleClient.__init__

    def setup(client, url=wheel_index.url):
        original(client, url)
        if client.index_url == alternate.url:
            client._opener.open = alternate.open

    monkeypatch.setattr(PyPISimpleClient, "__init__", setup)
    return wheel_index, alternate


def test_named_indexes_pin_first_match_and_replay_original_artifacts(named_indexes, tmp_path):
    first, second = named_indexes
    old_wheel = first.add("shared", "1.0")
    new_wheel = second.add("shared", "2.0")
    fallback_wheel = second.add("fallback", "3.0")
    config = tmp_path / "pyproject.toml"
    project = """[project]
name = "consumer"
dependencies = ["shared", "fallback"]
"""
    config.write_text(project + f'[tool.evok.indexes]\nfirst = "{first.url}"\nsecond = "{second.url}"\n')
    lock_path = tmp_path / LOCK_NAME
    assert main(["lock", str(tmp_path)]) == 0
    archive = lock_path.read_text()
    records = {wheel.url: wheel.index_url for wheel in Lockfile.from_json(archive).wheels}
    assert json.loads(archive)["version"] == 8
    assert records == {old_wheel: first.url, fallback_wheel: second.url}
    assert second.url + "shared/" not in second.requests
    assert first.url + "fallback/" in first.requests

    with config.open("a") as stream:
        stream.write('[tool.evok.sources]\nshared = { index = "second" }\n')
    assert main(["lock", str(tmp_path)]) == 0
    archive = lock_path.read_text()
    records = {wheel.url: wheel.index_url for wheel in Lockfile.from_json(archive).wheels}
    assert records == {new_wheel: second.url, fallback_wheel: second.url}
    assert Lockfile.from_json(archive).to_json() == archive

    config.write_text(config.read_text().replace(second.url, "https://changed.example.test/simple/"))
    first.requests.clear()
    second.requests.clear()
    assert main(["sync", str(tmp_path)]) == 0
    assert not first.requests
    assert set(second.requests) == {new_wheel, fallback_wheel}
    assert lock_path.read_text() == archive


def test_named_index_errors_never_fall_through_to_overlapping_package(
    named_indexes, tmp_path, monkeypatch, capsys,
):
    first, second = named_indexes
    second.add("shared", "2.0")
    first.add("shared", "1.0", **{"requires-python": ">=99"})
    config = tmp_path / "pyproject.toml"
    body = (
        '[project]\nname = "consumer"\ndependencies = ["shared"]\n'
        f'[tool.evok.indexes]\nfirst = "{first.url}"\nsecond = "{second.url}"\n'
    )
    config.write_text(body)
    args = ["lock", str(tmp_path)]
    assert main(args) == 1
    assert not second.requests
    assert not (tmp_path / LOCK_NAME).exists()

    first.files.clear()
    config.write_text(body + '[tool.evok.sources]\nshared = { index = "first" }\n')
    assert main(args) == 1
    assert not second.requests

    def unavailable(request, timeout):
        raise HTTPError(request.full_url, 503, "Fixture unavailable", {}, None)

    monkeypatch.setattr(first, "open", unavailable)
    config.write_text(body)
    assert main(args) == 1
    assert "503" in capsys.readouterr().err
    assert not second.requests

    config.write_text(body + '[tool.evok.sources]\nshared = { index = "typo" }\n')
    assert main(args) == 1
    assert "Unknown index 'typo' for shared" in capsys.readouterr().err


def test_sync_rejects_wrong_target_and_malformed_artifact(wheel_index, tmp_path, capsys):
    wheel_index.add("example-pkg", "1.0")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="consumer"\ndependencies=["example-pkg"]\n'
    )
    assert main(["lock", str(tmp_path), "--index-url", wheel_index.url]) == 0
    path = tmp_path / LOCK_NAME
    original = path.read_text()
    wrong = json.loads(original)
    wrong["target"]["target"]["architecture"] = "another"
    path.write_text(json.dumps(wrong))
    assert main(["sync", str(tmp_path)]) == 1
    assert "different interpreter or platform" in capsys.readouterr().err
    wrong = json.loads(original)
    wrong["wheels"][0]["filename"] = "../wheel.whl"
    path.write_text(json.dumps(wrong))
    assert main(["sync", str(tmp_path)]) == 1
    assert "Invalid wheel filename" in capsys.readouterr().err
    assert ProjectEnvironments(tmp_path).active() is None


def test_dependency_groups_are_selected_and_replayed(wheel_index, tmp_path, capsys):
    wheel_index.add("example-pkg", "1.0")
    wheel_index.add("another-pkg", "1.0")
    config = tmp_path / "pyproject.toml"
    text = """[project]
name = "consumer"
[dependency-groups]
lint = ["example-pkg"]
Dev_Tools = [{include-group = "lint"}, "another-pkg"]
cycle = [{include-group = "cycle"}]
"""
    config.write_text(text)
    args = ["lock", str(tmp_path), "--index-url", wheel_index.url]
    assert main(args) == 0
    path = tmp_path / LOCK_NAME
    assert json.loads(path.read_text())["version"] == 3
    assert main([*args, "--group", "DEV-tools"]) == 0
    lock = Lockfile.from_json(path.read_text())
    assert lock.groups == ("dev-tools",)
    assert len(plan_sync(tmp_path).wheels) == 2

    assert main([*args, "--group", "cycle"]) == 1
    assert "Dependency group cycle" in capsys.readouterr().err
    assert main([*args, "--group", "unknown"]) == 1
    assert "Unknown dependency group" in capsys.readouterr().err
    config.write_text(text.replace('"example-pkg"', '"example-pkg>=2"'))
    assert main(["sync", str(tmp_path), "--dry-run"]) == 1
    assert "stale" in capsys.readouterr().err


def test_lock_matrix_preserves_exact_named_snapshots(tmp_path, wheel_index):
    (tmp_path / "pyproject.toml").write_text('[project]\nname="consumer"\n', encoding="utf-8")
    first = plan_lock(tmp_path, index_url=wheel_index.url)
    second = plan_lock(
        tmp_path, index_url=wheel_index.url, target=ResolutionTarget("3.14", "cpython", "linux", "x86_64")
    )
    matrix = LockMatrix((("native", first), ("linux", second)))

    assert read_lock_contents(first.to_json()) == first
    assert read_lock_contents(matrix.to_json()) == matrix
    assert matrix.to_json() == LockMatrix((("linux", second), ("native", first))).to_json()
    assert matrix.select("native") == first
    with pytest.raises(ValueError, match="Select a lock target"):
        matrix.select(None)
    with pytest.raises(ValueError, match="Unknown lock target"):
        matrix.select("other")
    with pytest.raises(ValueError, match="distinct target names"):
        LockMatrix((("native", first), ("native", second)))
    with pytest.raises(ValueError, match="Duplicate field"):
        read_lock_contents(matrix.to_json().replace('"native":', '"linux":'))


def test_matrix_host_selection_refuses_overlaps_and_uncovered_hosts(tmp_path, wheel_index):
    (tmp_path / "pyproject.toml").write_text('[project]\nname="consumer"\n', encoding="utf-8")
    host = ResolutionTarget.current()
    local = plan_lock(tmp_path, index_url=wheel_index.url, target=host)
    with pytest.raises(ValueError, match=r"Multiple lock targets match.*first, second"):
        LockMatrix((("second", local), ("first", local))).select("@host")

    other_version = "3.11" if host.tags.minor != 11 else "3.12"
    foreign = plan_lock(tmp_path, index_url=wheel_index.url, target=replace(host, python=other_version))
    with pytest.raises(ValueError, match="No lock target matches"):
        LockMatrix((("first", foreign), ("second", foreign))).select("@host")


def test_matrix_host_selection_distinguishes_python_full_version_markers(tmp_path, wheel_index):
    host = ResolutionTarget.current()
    future = f"3.{host.tags.minor}.999"
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='consumer'\ndependencies=["
        f"'example==1; python_full_version < \"{future}\"',"
        f"'example==2; python_full_version >= \"{future}\"']\n", encoding="utf-8",
    )
    for version in ("1", "2"):
        wheel_index.add("example", version)
    matrix = plan_lock_matrix(
        tmp_path, {"future": replace(host, python=future), "local": host}, index_url=wheel_index.url
    )
    assert matrix.select("@host") == matrix.select("local")
    assert matrix.select("future").wheels[0].filename == "example-2-py3-none-any.whl"


def test_lock_resolves_explicit_target_manifest_atomically(tmp_path, wheel_index, capsys):
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='consumer'\ndependencies=["
        "'example==1; sys_platform == \"linux\"',"
        "'example==2; sys_platform == \"win32\"']\n", encoding="utf-8",
    )
    for version in ("1", "2"):
        wheel_index.add("example", version)
    manifest = tmp_path / "targets.toml"
    linux = "[targets.linux]\npython='3.12'\nplatform='linux'\narchitecture='x86_64'\n"
    windows = "[targets.windows]\npython='3.14'\nplatform='windows'\narchitecture='AMD64'\n"
    manifest.write_text(windows + linux, encoding="utf-8")
    args = ["lock", str(tmp_path), "--targets", str(manifest), "--index-url", wheel_index.url]
    path = tmp_path / LOCK_NAME
    assert main([*args, "--dry-run"]) == 0
    planned = capsys.readouterr().out
    assert not path.exists()
    manifest.write_text(linux + windows, encoding="utf-8")
    assert main(args) == 0
    assert path.read_text(encoding="utf-8") == planned
    matrix = read_lock_contents(planned)
    assert isinstance(matrix, LockMatrix)
    assert [lock.wheels[0].filename for _, lock in matrix.targets] == [
        "example-1-py3-none-any.whl", "example-2-py3-none-any.whl",
    ]
    manifest.write_text(linux + windows.replace("'3.14'", "'invalid'"), encoding="utf-8")
    assert main(args) == 1
    assert "Invalid lock target 'windows'" in capsys.readouterr().err
    assert path.read_text(encoding="utf-8") == planned


_PARTITIONS = """\
[matrix]
python = ["3.13", "3.12"]

[platforms.linux]
platform = "linux"
architecture = "x86_64"
platform_version = "2.17"

[platforms.windows]
platform = "windows"
architecture = "AMD64"

[partitions]
legacy = "python_version < '3.13'"
modern = "python_version >= '3.13'"
"""


@pytest.fixture
def partitioned_project(tmp_path, wheel_index):
    project = tmp_path / "pyproject.toml"
    project.write_text("""\
[project]
name = "consumer"
version = "1.0"
requires-python = ">=3.12,<3.14"
dependencies = [
    "engine>=1",
    "engine<3; sys_platform == 'linux'",
    "switcher[legacy]; python_version < '3.13'",
    "switcher[modern]; python_version >= '3.13'",
    "transport==1; sys_platform == 'linux'",
    "transport==2; sys_platform == 'win32'",
]

[tool.uv]
environments = [
    "sys_platform == 'linux' and python_version >= '3.12' and python_version < '3.14'",
    "sys_platform == 'win32' and python_version >= '3.12' and python_version < '3.14'",
]
""", encoding="utf-8")
    for name in ("engine", "transport"):
        for version in ("1", "2"):
            wheel_index.add(name, version)
    wheel_index.add("switcher", "1", extras={"legacy": ["engine==1"], "modern": ["engine==2"]})
    manifest = tmp_path / "targets.toml"
    manifest.write_text(_PARTITIONS, encoding="utf-8")
    return manifest


def test_partitioned_matrix_resolves_disjoint_extras_and_preserves_old_lock_on_conflict(
    tmp_path, wheel_index, partitioned_project, capsys,
):
    args = ["lock", str(tmp_path), "--targets", str(partitioned_project), "--index-url", wheel_index.url]
    assert main(args) == 0
    lock_path = tmp_path / LOCK_NAME
    locked = lock_path.read_text(encoding="utf-8")
    matrix = read_lock_contents(locked)
    chosen = {}
    for label, snapshot in matrix.targets:
        chosen[label] = [wheel.filename.split("-")[0:2] for wheel in snapshot.wheels]
    assert chosen == {
        "legacy-linux-py3_12": [["engine", "1"], ["switcher", "1"], ["transport", "1"]],
        "legacy-windows-py3_12": [["engine", "1"], ["switcher", "1"], ["transport", "2"]],
        "modern-linux-py3_13": [["engine", "2"], ["switcher", "1"], ["transport", "1"]],
        "modern-windows-py3_13": [["engine", "2"], ["switcher", "1"], ["transport", "2"]],
    }
    partitioned_project.write_text(
        _PARTITIONS.replace('"3.13", "3.12"', '"3.12", "3.13"'), encoding="utf-8",
    )
    capsys.readouterr()
    assert main([*args, "--dry-run"]) == 0
    assert capsys.readouterr().out == locked

    project = tmp_path / "pyproject.toml"
    project.write_text(project.read_text(encoding="utf-8").replace(
        "switcher[modern]; python_version >= '3.13'", "switcher[modern]",
    ), encoding="utf-8")
    assert main(args) == 1
    assert "Lock target 'legacy-linux-py3_12'" in capsys.readouterr().err
    assert lock_path.read_text(encoding="utf-8") == locked


@pytest.mark.parametrize(("old", "new", "error"), [
    ("< '3.13'", "<= '3.13'", "Overlapping lock partitions for linux-py3_13"),
    (">= '3.13'", "> '3.13'", "No lock partition covers linux-py3_13"),
    ("python_version <", "extra <", "Unavailable dependency marker variable: 'extra'"),
    ('"3.13", "3.12"', '"3.12.1", "3.12.4"', "one version per Python minor"),
    ('platform = "windows"\narchitecture = "AMD64"',
     'platform = "linux"\narchitecture = "x86_64"', "Duplicate platform ABI"),
], ids=["overlap", "gap", "extra-predicate", "patch-variants", "duplicate-platform"])
def test_partition_manifest_rejects_uncovered_or_ambiguous_targets(tmp_path, old, new, error):
    manifest = tmp_path / "targets.toml"
    manifest.write_text(_PARTITIONS.replace(old, new), encoding="utf-8")
    with pytest.raises(ValueError, match=error):
        load_lock_targets(manifest)


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv reference resolver is unavailable")
def test_partitioned_selections_match_uv_universal_export(
    tmp_path, wheel_index, partitioned_project, monkeypatch,
):
    project = tmp_path / "pyproject.toml"
    project.write_text(
        project.read_text(encoding="utf-8").replace('">=3.12,<3.14"', '">=3.11"'),
        encoding="utf-8",
    )
    links = tmp_path / "fixture-index" / "wheels"
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv-cache"))
    uv_lock = subprocess.run(
        ["uv", "lock", "--offline", "--no-index", "--no-python-downloads", "--find-links", str(links)],
        cwd=tmp_path, check=False, capture_output=True, text=True, timeout=60,
    )
    assert uv_lock.returncode == 0, uv_lock.stderr
    uv_export = subprocess.run(
        ["uv", "export", "--frozen", "--offline", "--no-hashes", "--no-emit-project"],
        cwd=tmp_path, check=False, capture_output=True, text=True, timeout=60,
    )
    assert uv_export.returncode == 0, uv_export.stderr
    reference = [
        Requirement.parse(line) for line in uv_export.stdout.splitlines()
        if line and not line.startswith((" ", "#"))
    ]
    targets = load_lock_targets(partitioned_project)
    matrix = plan_lock_matrix(tmp_path, targets, index_url=wheel_index.url)
    for label, lock in matrix.targets:
        expected = {
            (canonical_name(req.name), req.specifier.raw.removeprefix("=="))
            for req in reference
            if not req.marker or marker_applies(req.marker, targets[label].markers())
        }
        selected = {tuple(wheel.filename.split("-")[:2]) for wheel in lock.wheels}
        assert selected == expected, label


@pytest.mark.parametrize("partitioned", [False, True], ids=["explicit", "partitioned"])
def test_matrix_replay_requires_explicit_compatible_target(tmp_path, wheel_index, capfd, partitioned):
    host = ResolutionTarget.current()
    other = replace(host, python="3.11" if host.tags.minor != 11 else "3.12")
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='consumer'\ndependencies=["
        f"'example==1; python_version == \"3.{host.tags.minor}\"',"
        f"'example==2; python_version == \"3.{other.tags.minor}\"']\n", encoding="utf-8",
    )
    local_url = wheel_index.add("example", "1.0")
    other_url = wheel_index.add("example", "2.0")
    local_name, other_name = "local", "other"
    targets = {local_name: host, other_name: other}
    if partitioned:
        manifest = tmp_path / "targets.toml"
        python_versions = [f"3.{host.tags.minor}", other.python]
        fields = "\n".join(
            f"{key} = {json.dumps(value, ensure_ascii=False)}" for key, value in asdict(host).items()
            if key != "python" and value is not None
        )
        manifest.write_text(
            f"[matrix]\npython = {json.dumps(python_versions)}\n"
            f"[platforms.native]\n{fields}\n[partitions]\n"
            f'''local = "python_version == '3.{host.tags.minor}'"\n'''
            f'''other = "python_version == '3.{other.tags.minor}'"\n''',
            encoding="utf-8",
        )
        local_name = f"local-native-py3_{host.tags.minor}"
        other_name = f"other-native-py3_{other.tags.minor}"
        targets = load_lock_targets(manifest)
    lock = plan_lock_matrix(tmp_path, targets, index_url=wheel_index.url)
    path = write_lock(tmp_path, lock)
    before = path.read_bytes()
    wheel_index.requests.clear()
    wheel_index.files.clear()
    sync = ["sync", str(tmp_path)]
    store = ProjectEnvironments(tmp_path)

    for selection, error in (
        ([], "Select a lock target"),
        (["--lock-target", "missing"], "Unknown lock target"),
        (["--lock-target", other_name], "different interpreter or platform"),
    ):
        assert main([*sync, *selection]) == 1
        assert error in capfd.readouterr().err
        assert store.active() is None
        assert not wheel_index.requests

    assert main([*sync, "--lock-target", "@host", "--dry-run"]) == 0
    assert "example-1.0" in capfd.readouterr().out
    assert not wheel_index.requests
    assert main([*sync, "--lock-target", "@host"]) == 0
    assert store.active() is not None
    assert wheel_index.requests == [local_url]
    assert path.read_bytes() == before
    assert main(["env", "verify", "--project", str(tmp_path), "--lock-target", "@host"]) == 0
    capfd.readouterr()
    assert main(["export", str(tmp_path), "--lock-target", other_name]) == 0
    assert other_url in capfd.readouterr().out
    script = tmp_path / "example_command.py"
    script.write_text("from importlib.metadata import version\nprint(version('example'))\n", encoding="utf-8")
    assert main(["run", "--lock-target", local_name, str(script)]) == 0
    assert capfd.readouterr().out.strip() == "1.0"
    assert wheel_index.requests == [local_url]


def test_foreign_target_locks_linux_wheel_and_marker_dependencies(wheel_index, tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="consumer"\nrequires-python=">=3.12"\n'
        "dependencies=['example; sys_platform == \"linux\"', "
        "'unavailable; sys_platform == \"win32\"']\n"
    )
    pure = wheel_index.add("example", "1.0", ['leaf; python_version == "3.14"'])
    native = "example-1.0-cp314-cp314-manylinux_2_17_aarch64.whl"
    wheel_index.offer(
        "example", native, wheel_index.responses[pure], **{"requires-python": ">=3.14"}
    )
    wheel_index.add("leaf", "1.0")

    assert (
        main(
            [
                "lock",
                str(tmp_path),
                "--index-url",
                wheel_index.url,
                "--python",
                "3.14",
                "--platform",
                "linux",
                "--arch",
                "aarch64",
                "--platform-version",
                "2.17",
            ]
        )
        == 0
    )
    lock = Lockfile.from_json((tmp_path / LOCK_NAME).read_text())
    assert [wheel.filename for wheel in lock.wheels] == [native, "leaf-1.0-py3-none-any.whl"]
    assert all("unavailable" not in request for request in wheel_index.requests)


@pytest.mark.parametrize("new_version,compatible", [("99.1", True), ("1.0", False)])
def test_portable_lock_replay_rechecks_marker_outcomes(
    wheel_index, tmp_path, monkeypatch, new_version, compatible
):
    target = replace(ResolutionTarget.current(), platform_release="99.0")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="consumer"\ndependencies=[\'example; platform_release >= "90.0"\']\n'
    )
    wheel_index.add("example", "1.0")
    lock = plan_lock(tmp_path, index_url=wheel_index.url, target=target)
    actual = marker_environment() | {"platform_release": new_version}
    monkeypatch.setattr("evok.targets.marker_environment", lambda: actual)
    if compatible:
        assert lock.install_plan(tmp_path).wheels == lock.wheels
    else:
        with pytest.raises(ValueError, match="marker or Requires-Python outcome changed"):
            lock.install_plan(tmp_path)


def test_direct_wheel_provenance_is_locked_and_installed(wheel_index, tmp_path):
    url = wheel_index.add("example-pkg", "1.0")
    digest = wheel_index.digest(wheel_index.responses[url])
    wheel_index.files.clear()
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname="consumer"\ndependencies=["example-pkg @ {url}#sha256={digest}"]\n'
    )
    assert main(["lock", str(tmp_path), "--index-url", wheel_index.url]) == 0
    lock = Lockfile.from_json((tmp_path / LOCK_NAME).read_text())
    assert lock.wheels[0].direct and lock.wheels[0].sha256 == digest
    assert main(["sync", str(tmp_path)]) == 0
    environment = ProjectEnvironments(tmp_path).active()
    origin = next(environment.rglob("*.dist-info/direct_url.json"))
    assert json.loads(origin.read_text()) == {
        "url": url,
        "archive_info": {"hashes": {"sha256": digest}},
    }
    assert not any("/simple/" in request for request in wheel_index.requests)


@pytest.mark.parametrize("absolute", [False, True])
def test_locked_local_wheel_relocation_and_remapping(wheel_index, tmp_path, absolute):
    url = wheel_index.add("example-pkg", "1.0")
    wheel_index.add("example-pkg", "9.0")
    content = wheel_index.responses[url]
    digest = wheel_index.digest(content)
    root = tmp_path / "project"
    wheel_directory = tmp_path / "external" if absolute else root / "wheels"
    wheel_directory.mkdir(parents=True)
    root.mkdir(exist_ok=True)
    wheel = wheel_directory / url.split("/")[-1]
    wheel.write_bytes(content)
    logical_path = wheel if absolute else wheel.relative_to(root)
    (root / "pyproject.toml").write_text(
        '[project]\nname = "consumer"\ndependencies = ["example-pkg>=1"]\n'
        '[tool.evok.sources]\n'
        f'example-pkg = {{path = {json.dumps(logical_path.as_posix())}, sha256 = "{digest}"}}\n'
    )
    command = ["lock", str(root), "--index-url", wheel_index.url]
    assert main(command) == 0
    contents = (root / LOCK_NAME).read_text()
    entry, = json.loads(contents)["wheels"]
    assert entry["path"] == logical_path.as_posix()
    assert "url" not in entry
    legacy = json.loads(contents)
    legacy["wheels"][0]["path"] = str(logical_path)
    assert Lockfile.from_json(json.dumps(legacy)).to_json() == contents
    moved_root = root.rename(tmp_path / "moved-project")
    if absolute:
        moved_wheel = wheel_directory.rename(tmp_path / "moved-external") / wheel.name
        assert main(["sync", str(moved_root)]) == 1
        state = moved_root / ".evok"
        state.mkdir(exist_ok=True)
        (state / "source-map.toml").write_text(
            f'example-pkg = {json.dumps(moved_wheel.as_posix())}\n'
        )
    else:
        moved_wheel = moved_root / logical_path
    assert main(["sync", str(moved_root)]) == 0
    assert (moved_root / LOCK_NAME).read_text() == contents
    store = ProjectEnvironments(moved_root)
    previous = store.active()
    installed = next(previous.rglob("*.dist-info/direct_url.json"))
    assert json.loads(installed.read_text())["url"] == moved_wheel.resolve().as_uri()
    assert not wheel_index.requests
    moved_wheel.write_bytes(b"substituted artifact")
    assert main(["sync", str(moved_root)]) == 1
    assert store.active() == previous
    assert (moved_root / LOCK_NAME).read_text() == contents
    if not absolute:
        moved_wheel.unlink()
        other = tmp_path / wheel.name
        other.write_bytes(content)
        try:
            moved_wheel.symlink_to(other)
        except OSError as error:
            if getattr(error, "winerror", None) != 1314:
                raise
        else:
            assert main(["sync", str(moved_root)]) == 1
    assert not wheel_index.requests


def test_install_from_locked_wheels_replays_artifact_without_index_queries(wheel_index, tmp_path):
    url = wheel_index.add("example", "1.0")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="consumer"\ndependencies=["example"]\n'
    )
    snapshot = tmp_path / "ci.lock"
    snapshot.write_text(plan_lock(tmp_path, index_url=wheel_index.url).to_json())
    wheel_index.add("example", "2.0")
    wheel_index.requests.clear()
    assert main(["install", str(tmp_path), "--locked-wheels", str(snapshot)]) == 0
    assert plan_sync(tmp_path).wheels[0].url == url
    assert wheel_index.requests == [url]
