"""Compare Evok version ordering and explicit match semantics with packaging."""

from importlib.metadata import version as distribution_version
from itertools import product

from packaging.markers import Marker
from packaging.requirements import Requirement as ReferenceRequirement
from packaging.specifiers import InvalidSpecifier
from packaging.specifiers import SpecifierSet as ReferenceSpecifiers
from packaging.utils import canonicalize_name
from packaging.version import Version

from evok.markers import marker_applies, validate_marker
from evok.pep440 import BitPackedVersion, SpecifierSet
from evok.requirements import Requirement, canonical_name

_VERSIONS = (
    "0.9",
    "1.0.dev0",
    "1.0.dev1",
    "1.0a1",
    "1.0a1+local",
    "1.0a1.post1.dev0",
    "1.0a1.post1",
    "1.0rc1",
    "1.0",
    "1.0+2",
    "1.0+10",
    "1.0.post1.dev0",
    "1.0.post1",
    "1.0-2",
    "1.0.0.1",
    "1.1.dev1",
    "2.0",
    "1!1.0",
    "256!1.0",
    "v02!01.002RC04.post03.dev02+ABC_01",
)

_SPECIFIERS = (
    "<1.0",
    "<1.0a1",
    "<1.0.post1",
    "<=1.0",
    ">1.0",
    ">1.0a1",
    ">1.0.dev1",
    ">1.0.post1",
    ">=1.0",
    ">=1.0rc1,<2.0",
    "==1.0+2",
    "==v1.0.*",
    "!=1!1.*",
    "!=1.0a1",
    "~=1.0",
    "~=1.0.post1",
    "===1.0",
)

_REQUIREMENTS = (
    " Name.Mixed_parts [Fast_CPU,fast-cpu] (>=1.2,!=2.*); python_version >= '3.12' ",
    "name @ https://example.org/dist;part?x=1 ; sys_platform == 'win32'",
    "name @ ../relative/file.whl",
    "name===vendor-build",
    "name[]",
    "name>=1,",
    "name>=1,,",
    "name[extra,]",
    "_bad-name",
    "name===",
    "name 1.0",
    "name >=",
    "name;",
    "name; unknown == 'x'",
    "name; extras == 'x'",
    "name; python_version >= '3.12' and (sys.platform == 'linux' or extra == 'docs')",
    "name; os_name === 'posix'",
    "name; os_name = 'posix'",
    "name; python_version and '3.12'",
    "name; 'x' == 'x'\n",
    "name @ https://example.org/dist; sys_platform == 'linux'",
)

_MARKERS = (
    "python_version >= '3.12' or extra == 'x' and extra == 'y'",
    "(python_version >= '3.12' or extra == 'x') and extra == 'y'",
    "'3.10' <= python_version",
    "sys.platform in 'linux,win32'",
    "os_name not in 'nt'",
    "extra == 'Fast_CPU'",
    "python_implementation == 'CPython'",
)


def _parsed(parser, value):
    try:
        return parser(value)
    except ValueError:
        return None


def qualify_requirements():
    for declaration in _REQUIREMENTS:
        ours = _parsed(Requirement.parse, declaration)
        reference = _parsed(ReferenceRequirement, declaration)
        if (ours is None) != (reference is None):
            raise SystemExit(f"Requirement acceptance differs for {declaration!r}")
        if ours is not None and (
            ours.name, ours.extras, ours.url, ours.marker is None,
        ) != (
            canonicalize_name(reference.name),
            frozenset(map(canonicalize_name, reference.extras)),
            reference.url,
            reference.marker is None,
        ):
            raise SystemExit(f"Requirement fields differ for {declaration!r}")
    for name in ("Name.Mixed_parts", "a", "a--b___c", "bad-", "-bad", "name\n", "café"):
        ours = _parsed(lambda text: canonical_name(text, validate=True), name)
        expected = _parsed(lambda text: canonicalize_name(text, validate=True), name)
        if ours != expected:
            raise SystemExit(f"Distribution name validation differs for {name!r}")
    environment = {
        "python_version": "3.12", "sys_platform": "linux", "os_name": "posix",
        "extra": "fast-cpu", "platform_python_implementation": "CPython",
    }
    for expression in _MARKERS:
        validate_marker(expression)
        if marker_applies(expression, environment) != Marker(expression).evaluate(environment):
            raise SystemExit(f"Marker evaluation differs for {expression!r}")
    print(f"Matched requirement syntax on {len(_REQUIREMENTS)} cases and {len(_MARKERS)} marker decisions")


def main() -> None:
    if distribution_version("packaging") != "26.4":
        raise SystemExit("Expected packaging 26.4")
    versions = [(v, BitPackedVersion(v), Version(v)) for v in _VERSIONS]
    for label, ours, reference in versions:
        if ours.normalized != str(reference):
            raise SystemExit(f"Version normalization differs for {label!r}")
    for (left, ours, reference), (right, other, reference_other) in product(versions, repeat=2):
        if ((ours < other), (ours == other)) != (
            (reference < reference_other),
            (reference == reference_other),
        ):
            raise SystemExit(f"Version ordering differs for {left} and {right}")
    for expression in _SPECIFIERS:
        ours, reference = SpecifierSet(expression), ReferenceSpecifiers(expression)
        for label, version, _ in versions:
            if ours.contains(version, prereleases=True) != reference.contains(label, prereleases=True):
                raise SystemExit(f"Specifier decision differs for {expression} and {label}")
    for expression in (">=1.0+local", "<=1.0+local", "~=1.0+local", "==1.0a1.*", "1.0"):
        for implementation, error in (
            (SpecifierSet, ValueError),
            (ReferenceSpecifiers, InvalidSpecifier),
        ):
            try:
                implementation(expression)
            except error:
                continue
            raise SystemExit(f"{implementation.__module__} accepted {expression}")
    for candidate in ("Vendor-Build", "vendor_build", "1.0"):
        if SpecifierSet("===vendor-build").contains(candidate) != ReferenceSpecifiers(
            "===vendor-build"
        ).contains(candidate):
            raise SystemExit(f"Arbitrary equality differs for {candidate!r}")
    qualify_requirements()
    print(
        f"Matched packaging {distribution_version('packaging')} on {len(versions) ** 2} order pairs "
        f"and {len(versions) * len(_SPECIFIERS)} explicit specifier decisions"
    )


if __name__ == "__main__":
    main()
