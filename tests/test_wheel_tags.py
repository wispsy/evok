from evok.index import PyPIProvider
from evok.resolver import Resolver
from evok.targets import ResolutionTarget
from evok.wheel_tags import HostTags, WheelName


def test_linux_abi_and_glibc_floors():
    linux = HostTags(14, "cpython", "linux", "aarch64", (2, 31))
    native = linux.preference((("cp314", "cp314", "manylinux_2_28_aarch64"),))
    abi3 = linux.preference((("cp39", "abi3", "manylinux2014_aarch64"),))
    assert native > abi3 > linux.preference((("py3", "none", "any"),))
    for tag in ("manylinux_2_34_aarch64", "manylinux_2_17_x86_64", "musllinux_1_2_aarch64"):
        assert linux.preference((("cp314", "cp314", tag),)) is None
    assert linux.preference((("cp313", "cp313", "manylinux2014_aarch64"),)) is None
    threaded = HostTags(14, "cpython", "linux", "aarch64", (2, 31), free_threaded=True)
    assert threaded.preference((("cp314", "cp314t", "manylinux2014_aarch64"),))
    assert threaded.preference((("cp39", "abi3", "manylinux2014_aarch64"),)) is None


def test_macos_architecture_and_compressed_tags():
    mac = HostTags(14, "cpython", "darwin", "arm64", (14, 3))
    assert mac.preference((("cp314", "cp314", "macosx_14_0_arm64"),))
    assert mac.preference((("cp314", "cp314", "macosx_10_9_universal2"),))
    assert mac.preference((("cp314", "cp314", "macosx_14_4_arm64"),)) is None
    assert mac.preference((("cp314", "cp314", "macosx_14_0_x86_64"),)) is None
    name = WheelName.parse("example-1.0-py2.py3-none-any.whl")
    assert mac.preference(name.tags) == (1, 14, 0, 0, 0, 0)
    assert WheelName.parse("../example-1.0-py3-none-any.whl") is None


def test_windows_tags_use_the_targets_interpreter_architecture():
    x64 = ResolutionTarget("3.11", "cpython", "windows", "AMD64").tags
    arm = ResolutionTarget("3.11", "cpython", "windows", "ARM64").tags
    native = ("cp311", "cp311", "win_amd64")
    assert x64.preference((native,)) > x64.preference((("cp38", "abi3", "win_amd64"),))
    assert arm.preference((native,)) is None
    assert arm.preference((("cp311", "cp311", "win_arm64"),)) is not None
    assert x64.preference((("cp311", "cp311", "win32"),)) is None


def test_index_prefers_compatible_native_wheel_for_same_version(wheel_index):
    pure = wheel_index.add("example", "1.0")
    payload = wheel_index.responses[pure]
    name = "example-1.0-cp314-cp314-macosx_11_0_arm64.whl"
    wheel_index.offer("example", name, payload)
    wrong = "example-1.0-cp314-cp314-macosx_13_0_x86_64.whl"
    wheel_index.offer("example", wrong, payload)
    provider = PyPIProvider(wheel_index.url)
    provider.host = HostTags(14, "cpython", "darwin", "arm64", (14, 0))
    graph = Resolver(provider).resolve(["example"])
    assert graph.get("example").wheel.filename == name
