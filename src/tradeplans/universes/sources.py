"""Transport for public reference files, independent of broker authentication."""
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable
import requests


class SourceError(RuntimeError):
    """A reference source could not provide a usable response."""


@dataclass(frozen=True)
class Download:
    source: str
    url: str
    retrieved_at: datetime
    content: bytes


def download(source: str, url: str, *, params=None,
             get: Callable = requests.get, timeout: float = 30,
             max_bytes: int = 32 * 1024 * 1024) -> Download:
    """Fetch bounded data without credentials, retries or implicit persistence."""
    if not url.startswith("https://") or timeout <= 0 or max_bytes <= 0:
        raise ValueError("HTTPS, positive timeout and size limit required")
    try:
        with get(url, params=params, timeout=timeout, stream=True) as response:
            response.raise_for_status()
            if not response.url.startswith("https://"):
                raise SourceError(f"{source}: insecure redirect")
            if "html" in response.headers.get("Content-Type", "").lower():
                raise SourceError(f"{source}: unexpected HTML response")
            content = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                content.extend(chunk)
                if len(content) > max_bytes:
                    raise SourceError(f"{source}: download exceeds size limit")
            if not content or not content.strip():
                raise SourceError(f"{source}: empty download")
            if content.lstrip().lower().startswith((b"<!doctype html", b"<html")):
                raise SourceError(f"{source}: unexpected HTML response")
            return Download(source, response.url, datetime.now(timezone.utc), bytes(content))
    except requests.RequestException as exc:
        raise SourceError(f"{source}: download failed") from exc
