"""Compare Evok version ordering and explicit match semantics with packaging."""

from importlib.metadata import version as distribution_version
from itertools import product

from packaging.specifiers import InvalidSpecifier
from packaging.specifiers import SpecifierSet as ReferenceSpecifiers
from packaging.version import Version

from evok.pep440 import BitPackedVersion, SpecifierSet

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
)


def main() -> None:
    versions = [(v, BitPackedVersion(v), Version(v)) for v in _VERSIONS]
    for (left, ours, reference), (right, other, reference_other) in product(versions, repeat=2):
        if ((ours < other), (ours == other)) != (
            (reference < reference_other),
            (reference == reference_other),
        ):
            raise SystemExit(f"Version ordering differs for {left} and {right}")
    for expression in _SPECIFIERS:
        ours, reference = SpecifierSet(expression), ReferenceSpecifiers(expression)
        for label, version, ref_version in versions:
            if ours.contains(version, prereleases=True) != reference.contains(
                ref_version, prereleases=True
            ):
                raise SystemExit(f"Specifier decision differs for {expression} and {label}")
    for expression in (">=1.0+local", "<=1.0+local", "~=1.0+local", "==1.0a1.*"):
        for implementation, error in (
            (SpecifierSet, ValueError),
            (ReferenceSpecifiers, InvalidSpecifier),
        ):
            try:
                implementation(expression)
            except error:
                continue
            raise SystemExit(f"{implementation.__module__} accepted {expression}")
    print(
        f"Matched packaging {distribution_version('packaging')} on {len(versions) ** 2} order pairs "
        f"and {len(versions) * len(_SPECIFIERS)} explicit specifier decisions"
    )


if __name__ == "__main__":
    main()
