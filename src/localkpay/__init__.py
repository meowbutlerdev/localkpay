"""localkpay: Stateful local PG & webhook mock sandbox for Korean payment gateways."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("localkpay")
except PackageNotFoundError:
    __version__ = "0.0.0.dev0"
