from evok import Project


def test_inspect_project_with_external_backend_and_dynamic_version(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        """[build-system]
requires = ["flit_core"]
build-backend = "flit_core.buildapi"

[project]
name = "some-project"
dynamic = ["version"]
dependencies = ["another[extra]>=1; python_version > '3.12'"]

[project.optional-dependencies]
test = ["pytest"]

[project.scripts]
some-project = "some_project:main"
""",
        encoding="utf-8",
    )
    project = Project.load(tmp_path)
    assert project.name == "some-project"
    assert project.version is None
    assert project.metadata.dynamic == ("version",)
    assert project.metadata.dependencies == ("another[extra]>=1; python_version > '3.12'",)
    assert project.metadata.optional_dependencies["test"] == ("pytest",)
    assert project.metadata.scripts["some-project"] == "some_project:main"
    assert project.build_system.backend == "flit_core.buildapi"
