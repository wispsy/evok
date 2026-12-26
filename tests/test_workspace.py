import json
from dataclasses import replace
from pathlib import Path
from shutil import copytree

import pytest

from evok.cli import main
from evok.lockfile import Lockfile, plan_lock, plan_sync
from evok.project_env import ProjectEnvironments
from evok.resolver import ResolutionError
from evok.workspace import Workspace


def write_project(path, name, dependencies=(), *, workspace=None, sources=None, implicit=False):
    path.mkdir(parents=True, exist_ok=True)
    config = path / "pyproject.toml"
    text = f'[project]\nname = "{name}"\nversion = "1.0"\ndependencies = {list(dependencies)!r}\n'
    if workspace is not None:
        text += f"\n[tool.evok.workspace]\nmembers = {list(workspace)!r}\n"
        if implicit:
            text += 'source-policy = "implicit"\n'
    if sources:
        text += "\n[tool.evok.sources]\n"
        for distribution, source in sources.items():
            text += f'{distribution} = {{ {source} = true }}\n'
    config.write_text(text)
    package = path / "src" / name.lower().replace("-", "_").replace(".", "_")
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").touch()
    return config


def test_workspace_discovers_members_and_orders_active_edges(tmp_path, capsys):
    write_project(
        tmp_path, "app", ("local_lib>=1",), workspace=("packages/*",),
        sources={"local-lib": "workspace"},
    )
    lib = tmp_path / "packages/lib"
    write_project(lib, "local-lib", ('app; python_version < "2"',))
    unrelated = tmp_path / "unrelated"
    write_project(unrelated, "another")
    assert Workspace.discover(unrelated) is None

    workspace = Workspace.discover(lib / "src")
    assert workspace.root == tmp_path
    assert workspace.graph().order(("APP",)) == ("local-lib", "app")
    assert main(["workspace", "graph", str(lib)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"local-lib ({Path('packages/lib')})",
        "app (.) -> local-lib",
    ]


def test_workspace_reports_cycles_conflicts_and_duplicate_names(tmp_path):
    write_project(tmp_path, "app", ("lib",), workspace=("packages/*",), implicit=True)
    lib = tmp_path / "packages/lib"
    write_project(lib, "lib", ("app",))
    with pytest.raises(ValueError, match="app -> lib -> app"):
        Workspace.discover(lib).graph().order()

    write_project(lib, "lib", ("app>=2",))
    with pytest.raises(ValueError, match="workspace provides app==1.0"):
        Workspace.discover(lib).graph()

    write_project(lib, "APP")
    with pytest.raises(ValueError, match="Duplicate workspace project name"):
        Workspace.discover(tmp_path)


def test_workspace_requires_members_to_stay_under_root(tmp_path):
    config = tmp_path / "pyproject.toml"
    config.write_text('[tool.evok.workspace]\nmembers = ["../outside"]\n')
    with pytest.raises(ValueError, match="Invalid workspace member path"):
        Workspace.discover(tmp_path)


def test_workspace_member_patterns_are_case_sensitive(tmp_path):
    write_project(tmp_path, "app", workspace=("packages/**/Lib",))
    write_project(tmp_path / "packages/nested/Lib", "included")
    write_project(tmp_path / "packages/other/lib", "ignored")

    assert set(Workspace.discover(tmp_path).projects) == {"app", "included"}


def test_workspace_source_requires_a_matching_local_member(wheel_index, tmp_path, capsys):
    config = write_project(tmp_path, "app", ("missing",), workspace=("packages/*",))
    config.write_text(config.read_text() + "\n[tool.evok.sources]\nmissing = {workspace = true}\n")
    write_project(tmp_path / "packages/actual", "actual")
    wheel_index.add("missing", "1.0")
    assert main(["lock", str(tmp_path), "--index-url", wheel_index.url]) == 1
    assert "names a package outside this Evok workspace" in capsys.readouterr().err
    assert not wheel_index.requests


@pytest.mark.parametrize("groups", [(), ("test",)])
def test_workspace_lock_includes_each_projects_requirements_once(wheel_index, tmp_path, groups):
    config = write_project(
        tmp_path, "app", ("local-lib",), workspace=("packages/*",),
        sources={"local-lib": "workspace"},
    )
    config.write_text(config.read_text() + '\n[dependency-groups]\ntest = ["tools"]\n')
    write_project(tmp_path / "packages/library", "local-lib", ("base",))
    wheel_index.add("base", "1.0")
    wheel_index.add("tools", "1.0")

    lock = plan_lock(tmp_path, index_url=wheel_index.url, groups=groups)
    assert lock.dependencies == (("tools",) if groups else ()) + ("base", "local-lib")

    prefix = ("tools",) if groups else ("local-lib",)
    legacy = replace(lock, dependencies=prefix + ("base", "base", "local-lib", "local-lib"))
    data = json.loads(legacy.to_json())
    for item in data["editables"]:
        item["path"] = str(Path(item["path"]))
    (tmp_path / "evok.lock").write_text(json.dumps(data))
    assert plan_sync(tmp_path).wheels == lock.wheels


def test_workspace_lock_sync_and_live_edits_from_member(wheel_index, tmp_path, capfd):
    member = tmp_path / "packages" / "library"
    manifest = write_project(member, "local-lib")
    root = tmp_path / "pyproject.toml"
    root.write_text(
        '[tool.evok.workspace]\nmembers = ["packages/*"]\n'
        '[dependency-groups]\ndev = ["external-pkg"]\n'
        "[tool.evok.sources]\nLocal_Lib = {workspace = true}\n"
    )
    wheel_index.add("local-lib", "9.0")
    wheel = wheel_index.add("external-pkg", "1.0", ["local-lib<2"])

    assert main(["lock", str(member), "--index-url", wheel_index.url, "--group", "dev"]) == 0
    lock = tmp_path / "evok.lock"
    assert not (member / "evok.lock").exists()
    receipt = lock.read_text()
    assert Lockfile.from_json(receipt).to_json() == receipt
    plan = plan_sync(member)
    assert [entry.url for entry in plan.wheels] == [wheel]
    assert [(item.name, item.path) for item in plan.editables] == [
        ("local-lib", "packages/library")
    ]
    assert all("/simple/local-lib/" not in request for request in wheel_index.requests)

    wheel_index.requests.clear()
    assert main(["sync", str(member), "--dry-run"]) == 0
    store = ProjectEnvironments(tmp_path)
    assert store.active() is None
    assert not wheel_index.requests
    assert main(["sync", str(member)]) == 0
    environment = store.active()
    assert environment is not None
    assert wheel_index.requests == [wheel]

    source = member / "src/local_lib/__init__.py"
    script = member / "use.py"
    script.write_text("from local_lib import greeting\nprint(greeting)\n")
    source.write_text('greeting = "live edit"\n')
    assert main(["run", str(script)]) == 0
    assert capfd.readouterr().out.splitlines()[-1] == "live edit"
    assert lock.read_text() == receipt
    assert store.active() == environment
    assert not (member / ".evok").exists()

    manifest.write_text(manifest.read_text().replace('"1.0"', '"1.1"'))
    assert main(["sync", str(member)]) == 1
    assert "stale" in capfd.readouterr().err
    assert store.active() == environment


def test_workspace_builds_selected_project_and_local_build_requirements(tmp_path, capsys):
    app = write_project(
        tmp_path, "app", workspace=("packages/*",), sources={"local-backend": "workspace"}
    )
    app.write_text(app.read_text() + '\n[build-system]\nrequires = ["local-backend"]\n')
    backend = tmp_path / "packages/backend"
    write_project(backend, "local-backend")
    write_project(tmp_path / "packages/other", "other")

    args = ["build", str(backend), "--package", "app"]
    assert main([*args, "--dry-run"]) == 0
    output = capsys.readouterr().out
    assert output.index("local_backend-1.0") < output.index("app-1.0")
    assert "other-1.0" not in output
    dist = tmp_path / "dist"
    assert not dist.exists()

    assert main(args) == 0
    assert sorted(path.name for path in dist.iterdir()) == [
        "app-1.0-py3-none-any.whl",
        "app-1.0.tar.gz",
        "local_backend-1.0-py3-none-any.whl",
        "local_backend-1.0.tar.gz",
    ]
    assert main(["build", str(backend), "--workspace", "--dry-run"]) == 0
    assert "other-1.0" in capsys.readouterr().out


def test_transitive_workspace_collision_requires_a_claim_and_replays_portably(
    wheel_index, tmp_path
):
    root = tmp_path / "original"
    config = write_project(root, "app", ("parent-lib",), workspace=("packages/*",))
    write_project(root / "packages/shared", "shared_lib")
    wheel_index.add("parent-lib", "1.0", ("shared-lib>=1",))
    remote = wheel_index.add("shared-lib", "9.0")
    text = config.read_text()
    with pytest.raises(ResolutionError, match="matching member shared-lib"):
        plan_lock(root, index_url=wheel_index.url)
    assert f"{wheel_index.url}shared-lib/" not in wheel_index.requests

    config.write_text(text + "\n[tool.evok.sources]\nShared_Lib = {index = true}\n")
    lock = plan_lock(root, index_url=wheel_index.url)
    assert [item.name for item in lock.editables] == ["app"]
    assert remote in {wheel.url for wheel in lock.wheels}
    (root / "evok.lock").write_text(lock.to_json())

    moved = tmp_path / "replay"
    copytree(root, moved)
    wheel_index.requests.clear()
    assert plan_sync(moved).wheels == lock.wheels
    assert not wheel_index.requests

    config.write_text(text + "\n[tool.evok.sources]\nshared-lib = {workspace = true}\n")
    with pytest.raises(ValueError, match="stale"):
        plan_sync(root)
    local = plan_lock(root, index_url=wheel_index.url)
    assert {item.name for item in local.editables} == {"app", "shared-lib"}
    assert remote not in {wheel.url for wheel in local.wheels}


def test_index_claim_overrides_legacy_mode_and_conflicting_claims_fail(wheel_index, tmp_path):
    write_project(
        tmp_path, "app", ("library",), workspace=("packages/*",), implicit=True,
        sources={"library": "index"},
    )
    member = tmp_path / "packages/library"
    write_project(member, "library")
    wheel = wheel_index.add("library", "1.0")
    lock = plan_lock(tmp_path, index_url=wheel_index.url)
    assert [item.name for item in lock.editables] == ["app"]
    assert [item.url for item in lock.wheels] == [wheel]

    write_project(member, "library", sources={"Library": "workspace"})
    with pytest.raises(ValueError, match="Conflicting workspace source declarations for library"):
        plan_lock(tmp_path, index_url=wheel_index.url)


def test_explicit_direct_wheel_can_select_an_unclaimed_workspace_name(wheel_index, tmp_path):
    artifact = wheel_index.add("library", "1.0")
    digest = wheel_index.digest(wheel_index.responses[artifact])
    reference = f"Library @ {artifact}#sha256={digest}"
    write_project(tmp_path, "app", (reference,), workspace=("packages/*",))
    write_project(tmp_path / "packages/library", "library")
    lock = plan_lock(tmp_path, index_url=wheel_index.url)
    assert [item.name for item in lock.editables] == ["app"]
    assert [item.direct for item in lock.wheels] == [True]

    write_project(
        tmp_path, "app", (reference,), workspace=("packages/*",), sources={"library": "index"}
    )
    with pytest.raises(ResolutionError, match="conflicts with the index source"):
        plan_lock(tmp_path, index_url=wheel_index.url)


def test_member_local_wheel_claim_uses_manifest_relative_path(wheel_index, tmp_path):
    root = tmp_path / "workspace"
    manifest = write_project(root, "app", ("library",), workspace=("packages/*",))
    member = root / "packages/library"
    config = write_project(member, "library")
    url = wheel_index.add("library", "2.0")
    filename = url.split("/")[-1]
    content = wheel_index.responses[url]
    (root / "artifacts").mkdir()
    (root / "artifacts" / filename).write_bytes(content)
    config.write_text(
        config.read_text() + "\n[tool.evok.sources]\n"
        f'library = {{path = "../../artifacts/{filename}", sha256 = "{wheel_index.digest(content)}"}}\n'
    )
    lock = plan_lock(member, index_url=wheel_index.url)
    assert [item.name for item in lock.editables] == ["app"]
    assert f'"path": "artifacts/{filename}"' in lock.to_json()
    replay = plan_lock(root, snapshot=Lockfile.from_json(lock.to_json()))
    assert replay.to_json() == lock.to_json()
    assert not wheel_index.requests

    manifest.write_text(manifest.read_text() + "\n[tool.evok.sources]\nlibrary = { workspace = true }\n")
    with pytest.raises(ValueError, match="Conflicting workspace source declarations for library"):
        plan_lock(root)


def test_virtual_workspace_root_keeps_declared_requirements_without_an_editable(
    wheel_index, tmp_path
):
    root = tmp_path / "pyproject.toml"
    root.write_text(
        '[project]\nname = "workspace-only"\nversion = "1.0"\n'
        'dependencies = ["library", "external"]\n'
        '[tool.evok.workspace]\nmembers = ["packages/*"]\npackage = false\n'
        '[tool.evok.sources]\nlibrary = { workspace = true }\n'
    )
    write_project(tmp_path / "packages/library", "library")
    wheel = wheel_index.add("external", "1.0")
    assert not Workspace.discover(tmp_path).root_is_package
    lock = plan_lock(tmp_path, index_url=wheel_index.url)
    assert lock.dependencies == ("library", "external")
    assert [project.name for project in lock.editables] == ["library"]
    assert [item.url for item in lock.wheels] == [wheel]
    assert main(["build", str(tmp_path), "--workspace"]) == 0
    assert sorted(path.name for path in (tmp_path / "dist").iterdir()) == [
        "library-1.0-py3-none-any.whl",
        "library-1.0.tar.gz",
    ]
