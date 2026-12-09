"""Shared explicit catalog initialization."""
from tradeplans.analytics.catalogs import initialize
from tradeplans.analytics.symbols import fetch_directories, SourceError


def initialize_catalogs(*, populate=False, offline=False):
    root = initialize()
    print(f"Catalog directory: {root}")
    if populate:
        try:
            directories = fetch_directories(offline=offline)
        except SourceError as exc:
            raise ValueError(f"Catalog initialization failed: {exc}") from exc
        print(f"Nasdaq Trader: {sum(len(d.listings) for d in directories)} listings")
