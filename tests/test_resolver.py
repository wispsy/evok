import pytest

from evok.pep440 import BitPackedVersion
from evok.resolver import InMemoryProvider, Requirement, ResolutionError, Resolver


def test_requirement_parsing() -> None:
    req = Requirement.parse("httpx>=0.24.0,<1.0.0")
    assert req.name == "httpx"
    assert req.specifier.contains("0.24.0")
    assert req.specifier.contains("0.27.0")
    assert not req.specifier.contains("1.0.0")


def test_shared_requirement_parsing_is_independent_of_marker_evaluation() -> None:
    requirement = Requirement.parse("Name.Mixed[Fast_CPU]===vendor-build; extras == 'fast-cpu'")
    assert requirement.name == "name-mixed"
    assert requirement.extras == frozenset({"fast-cpu"})
    assert requirement.specifier.contains("Vendor-Build")
    assert requirement.marker == "extras == 'fast-cpu'"


@pytest.mark.parametrize("expression", ["name;", "name; unknown == 'x'", "name 1.0", "name>=1,,"])
def test_shared_requirement_rejects_invalid_syntax(expression) -> None:
    with pytest.raises(ValueError):
        Requirement.parse(expression)


def test_resolver_simple_resolution() -> None:
    provider = InMemoryProvider(
        {
            "pkg-a": {"1.0.0": ["pkg-b>=2.0"], "0.9.0": []},
            "pkg-b": {"2.1.0": [], "2.0.0": [], "1.5.0": []},
        }
    )

    resolver = Resolver(provider=provider)
    graph = resolver.resolve(["pkg-a>=0.9.0"])

    assert "pkg-a" in graph
    assert graph.get("pkg-a").version == BitPackedVersion("1.0.0")
    assert "pkg-b" in graph
    assert graph.get("pkg-b").version == BitPackedVersion("2.1.0")


def test_resolver_backtracking_conflict() -> None:
    # pkg-a 2.0 requires pkg-c==1.0
    # pkg-a 1.0 requires pkg-c==2.0
    # root requires pkg-b which requires pkg-c>=2.0
    # Resolver should backtrack from pkg-a 2.0 to 1.0 to satisfy pkg-c>=2.0!
    provider = InMemoryProvider(
        {
            "pkg-a": {
                "2.0.0": ["pkg-c==1.0.0"],
                "1.0.0": ["pkg-c==2.0.0"],
            },
            "pkg-b": {
                "1.0.0": ["pkg-c>=2.0.0"],
            },
            "pkg-c": {
                "2.0.0": [],
                "1.0.0": [],
            },
        }
    )

    resolver = Resolver(provider=provider)
    graph = resolver.resolve(["pkg-a", "pkg-b"])

    assert graph.get("pkg-a").version == BitPackedVersion("1.0.0")
    assert graph.get("pkg-b").version == BitPackedVersion("1.0.0")
    assert graph.get("pkg-c").version == BitPackedVersion("2.0.0")


def test_resolver_unsatisfiable() -> None:
    provider = InMemoryProvider(
        {
            "pkg-a": {"1.0.0": ["pkg-b<1.0"]},
            "pkg-b": {"2.0.0": []},
        }
    )
    resolver = Resolver(provider=provider)
    with pytest.raises(ResolutionError):
        resolver.resolve(["pkg-a"])


def test_index_resolver_backtracks_when_a_candidate_requires_a_missing_extra(wheel_index):
    from evok.index import PyPIProvider

    wheel_index.add("project", "1.0", ["leaf"])
    wheel_index.add("project", "2.0", ["leaf[unsupported]"])
    wheel_index.add("leaf", "1.0")
    resolver = Resolver(PyPIProvider(wheel_index.url))
    graph = resolver.resolve(["project"])
    assert graph.get("project").version == "1.0"
    assert graph.get("leaf").version == "1.0"
    with pytest.raises(ResolutionError, match="does not provide extra"):
        resolver.resolve(["project>=2"])


def test_conditional_requirements_use_marker_precedence():
    requirement = Requirement.for_current_environment
    assert requirement("example; python_version >= '3.11' or extra == 'x' and extra == 'y'")
    assert (
        requirement("absent[x]; (python_version >= '3.11' or extra == 'x') and extra == 'y'")
        is None
    )
    with pytest.raises(ValueError, match="marker"):
        requirement("example; python_version >= '3.11' or unknown == 'x'")


def test_index_resolver_propagates_extra_requests_through_selected_packages(wheel_index):
    from evok.index import PyPIProvider

    wheel_index.add(
        "base", "1.0", extras={"a_tools": ["leaf"], "plugins": ["base[a-tools]", "plug"]}
    )
    wheel_index.add("helper", "1.0", ["base[plugins]"])
    wheel_index.add("leaf", "1.0")
    wheel_index.add("plug", "1.0")
    graph = Resolver(PyPIProvider(wheel_index.url)).resolve(["base", "helper"])
    assert set(graph.packages) == {"base", "helper", "leaf", "plug"}
    assert any("leaf" in dep for dep in graph.to_lock_dict()["base"]["dependencies"])


@pytest.mark.parametrize("on_index", [False, True])
def test_transitive_direct_reference_selects_the_hashed_wheel(wheel_index, on_index):
    from evok.index import PyPIProvider

    url = wheel_index.add("leaf", "1.0")
    if on_index:
        wheel_index.add("leaf", "2.0")
    else:
        wheel_index.files.pop("leaf")
    reference = f"leaf @ {url}#sha256={wheel_index.digest(wheel_index.responses[url])}"
    wheel_index.add("parent", "1.0", [reference])
    graph = Resolver(PyPIProvider(wheel_index.url)).resolve(["leaf", "parent"])
    assert graph.get("leaf").wheel.direct
    assert graph.get("leaf").version == "1.0"


def test_conflict_reports_root_and_transitive_requirements():
    provider = InMemoryProvider(
        {
            "leaf": {"1.0": [], "2.0": []},
            "app": {"1.0": ["helper"]},
            "helper": {"1.0": ["leaf>=2"]},
        }
    )
    with pytest.raises(ResolutionError) as failure:
        Resolver(provider).resolve(["leaf<2", "app"])
    error = str(failure.value)
    assert "selected leaf==1.0 conflicts" in error
    assert "  - leaf<2" in error
    assert "  - app==1.0 -> helper==1.0 -> leaf>=2" in error
