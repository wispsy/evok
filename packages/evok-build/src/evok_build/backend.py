"""PEP 517 hooks for the standalone backend."""

from evok_build.builder import Builder


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    builder = Builder(".")
    plan = builder.plan("wheel")
    return builder.execute(plan, wheel_directory).path.name


def build_sdist(sdist_directory, config_settings=None):
    builder = Builder(".")
    plan = builder.plan("sdist")
    return builder.execute(plan, sdist_directory).path.name
