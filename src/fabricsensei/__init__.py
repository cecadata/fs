"""FabricSensei — operate Power BI and Microsoft Fabric estates from the CLI."""

from importlib.metadata import PackageNotFoundError, version


def _installed_version() -> str:
    """`version` of pyproject.toml, as the install wrote it into the metadata.

    It is the one source of the version. A tree that was never installed has
    no metadata, and reads `0+unknown`, never a stale number.
    """
    try:
        return version("fabricsensei")
    except PackageNotFoundError:
        return "0+unknown"


__version__ = _installed_version()
