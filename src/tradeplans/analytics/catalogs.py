"""Environment-local raw reference files. Validate before atomic publication."""
from pathlib import Path
import hashlib
import os
import tempfile

from tradeplans import conf


def catalog_dir():
    return (conf.ENV_DIR or conf.CONFIG_PATH.parent) / "catalogs"


def initialize():
    root = catalog_dir()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def cache_path(provider, filename):
    for value in (provider, filename):
        if not value or value in {".", ".."} or Path(value).name != value:
            raise ValueError("Invalid catalog path component")
    return catalog_dir() / provider / filename


def url_filename(url):
    """Stable URL-specific key; different endpoints cannot alias one another."""
    from urllib.parse import urlsplit
    parsed = urlsplit(url)
    suffix = Path(parsed.path).suffix.lower()
    if suffix not in {".csv", ".xlsx", ".zip", ".txt", ".xml"}:
        suffix = ".data"
    return hashlib.sha256(url.encode()).hexdigest()[:24] + suffix


def publish(path, content):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".download-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
