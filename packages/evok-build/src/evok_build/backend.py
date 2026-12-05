"""PEP 517 hooks for the standalone backend."""

from evok_build.builder import Builder


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    builder = Builder(".")
    return builder.execute(
        builder.plan("wheel"), wheel_directory, metadata_directory=metadata_directory
    ).path.name


def prepare_metadata_for_build_wheel(metadata_directory, config_settings=None):
    builder = Builder(".")
    return builder.prepare_metadata(builder.plan("wheel"), metadata_directory)


def build_editable(wheel_directory, config_settings=None, metadata_directory=None):
    builder = Builder(".")
    return builder.execute(
        builder.plan("editable"), wheel_directory, metadata_directory=metadata_directory
    ).path.name


def prepare_metadata_for_build_editable(metadata_directory, config_settings=None):
    builder = Builder(".")
    return builder.prepare_metadata(builder.plan("editable"), metadata_directory)


def build_sdist(sdist_directory, config_settings=None):
    builder = Builder(".")
    plan = builder.plan("sdist")
    return builder.execute(plan, sdist_directory).path.name
