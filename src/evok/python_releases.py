"""Verified Python Build Standalone release records."""

from dataclasses import dataclass
from pathlib import Path

_RELEASE_URL = "https://github.com/astral-sh/python-build-standalone/releases/download"

HOST_VARIANTS = {
    ("linux", "x86_64"): "x86_64-unknown-linux-gnu",
    ("darwin", "arm64"): "aarch64-apple-darwin",
    ("win32", "amd64"): "x86_64-pc-windows-msvc",
}


@dataclass(frozen=True)
class PythonRelease:
    version: str
    variant: str
    sha256: str
    size: int
    tag: str = "20261215"

    @property
    def url(self) -> str:
        filename = f"cpython-{self.version}%2B{self.tag}-{self.variant}-install_only.tar.gz"
        return f"{_RELEASE_URL}/{self.tag}/{filename}"

    @property
    def executable(self) -> Path:
        if self.variant.endswith("-windows-msvc"):
            return Path("python.exe")
        return Path("bin") / f"python{self.series}"

    @property
    def series(self) -> str:
        return self.version.rsplit(".", 1)[0]

    @property
    def version_key(self) -> tuple[int, ...]:
        return tuple(map(int, self.version.split(".")))


# Sizes and SHA-256 digests from the upstream 20261215 release assets.
BUNDLED_RELEASES = (
    PythonRelease(
        "3.11.18", "x86_64-unknown-linux-gnu",
        "ef9f5f57239a37e2b2cb0d8b46224e0d42726a6cf052eb66031674138bc35388", 44991897,
    ),
    PythonRelease(
        "3.11.18", "aarch64-apple-darwin",
        "d9fcb9ccd4e3bc66bc775bdf595789bc5bd1a12716d2742a0f071e7f8502446f", 24648928,
    ),
    PythonRelease(
        "3.11.18", "x86_64-pc-windows-msvc",
        "5a58e2f6b1dae96d8c6494b9d6452ef428498a6513a6097a157a6569f7aeb489", 49197934,
    ),
    PythonRelease(
        "3.12.16", "x86_64-unknown-linux-gnu",
        "bcf13b51a5db1de95ae4e72498c0d46f14dd79a7fee55b58cb7f4166687b9093", 59846364,
    ),
    PythonRelease(
        "3.12.16", "aarch64-apple-darwin",
        "8f49cf65aeaf5f9e412ba809c8fd298bdd062e51995dcbe68fc566d70495ead4", 22885300,
    ),
    PythonRelease(
        "3.12.16", "x86_64-pc-windows-msvc",
        "b5bd28026facbca690b9bd546d98e638a1fa9351298de0896f0d31073c4e7a81", 47572318,
    ),
    PythonRelease(
        "3.13.18", "x86_64-unknown-linux-gnu",
        "f047c0214cc4e037b2189b0d48be9e499bb51d8342fe981d4584b2e1414f9740", 67613864,
    ),
    PythonRelease(
        "3.13.18", "aarch64-apple-darwin",
        "181427362c2020b901e316118aecf7f1c8960a5cba34981c597e2dde35b01793", 23102466,
    ),
    PythonRelease(
        "3.13.18", "x86_64-pc-windows-msvc",
        "92289fa6f7d1a60d0f2d16518af4e18061a6a2f9408876ff8b74a7c7e87c212b", 48533034,
    ),
    PythonRelease(
        "3.14.11", "x86_64-unknown-linux-gnu",
        "a4077fcbc4043af06bde0e6739bacc660dcbacb52d39d0f69287031f6113d018", 68364258,
    ),
    PythonRelease(
        "3.14.11", "aarch64-apple-darwin",
        "1484d8e95022ead98930a7adb668a33f318c23e99ac148b416d8b9c31f37fcd9", 24283713,
    ),
    PythonRelease(
        "3.14.11", "x86_64-pc-windows-msvc",
        "39653187e85c3a2adb2367e20129da5f8a643625ff2d4b39296d865d9ce088e9", 51811021,
    ),
)
