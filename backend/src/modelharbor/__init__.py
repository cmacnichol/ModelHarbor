"""ModelHarbor: model browser, catalog and storage-tier manager."""

from importlib.metadata import PackageNotFoundError, version

# The version has one source, backend/pyproject.toml: this reads what was installed from it.
try:
    __version__ = version("modelharbor")
except PackageNotFoundError:   # the source run without being installed
    __version__ = "unknown"
