"""uv-refresh: update, test and commit the uv.lock of many uv projects."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("uv-refresh")
except PackageNotFoundError:  # z. B. aus einem Source-Checkout ohne Installation
    __version__ = "0.0.0+unknown"
