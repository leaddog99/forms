"""book_media.py — the book's pictures, served from our own origin.

WHY. The dish photo is the page's largest paint. Straight from the S3 bucket it
stalled ~10 s in 2 of 6 cold browser loads on 2026-12-02 (curl to the same
addresses never did; cause not pinned). Served from here it rides the page's
own connection, and Cloudflare caches it at the edge for every later reader.

HOW. `local_url(url)` turns an address in OUR store into `/book/media/<key>`;
anything else (another host, a local /generated/ path) is returned unchanged.
`read(key)` answers from a disk copy under cache/book_media/, fetching it from
the store once (authenticated, through the store's own client) when it is
missing or older than REFRESH_AFTER. If the store cannot be reached, a stale
copy is served rather than nothing.

NOT AN OPEN PROXY. Only keys under our own prefixes are served, and only from
our own bucket; the route takes a key, never a URL.
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Optional

from input.pipeline.image_store import get_image_store

ROUTE = "/book/media/"
# The store's key shapes (image_store.py docstring). Nothing else is served.
ALLOWED_PREFIXES = ("og-thumbs/", "recipe-thumbs/", "generated/", "screenshots/")
# Screenshots and recipe-thumbs are re-put under the same key when recaptured,
# so neither the disk copy nor the browser may keep one forever.
REFRESH_AFTER = 7 * 86400
CACHE_CONTROL = "public, max-age=86400, stale-while-revalidate=604800"
CACHE_DIR = Path(__file__).resolve().parents[2] / "cache" / "book_media"

_TYPES = {".webp": "image/webp", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
          ".png": "image/png", ".gif": "image/gif", ".avif": "image/avif"}
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def allowed(key: str) -> bool:
    k = key or ""
    return (k.startswith(ALLOWED_PREFIXES) and ".." not in k and "\\" not in k
            and not k.startswith("/") and os.path.splitext(k)[1].lower() in _TYPES)


def content_type(key: str) -> str:
    return _TYPES.get(os.path.splitext(key)[1].lower(), "application/octet-stream")


def _base() -> str:
    try:
        return get_image_store().base_url()
    except Exception:  # noqa: BLE001  - no store configured: nothing is ours to rewrite
        return ""


def local_url(url: str) -> str:
    """Our store's address for a picture -> the same picture on our origin."""
    u = (url or "").strip()
    base = _base()
    if base and base.startswith("http") and u.startswith(base):
        key = u[len(base):].split("?", 1)[0]
        if allowed(key):
            return ROUTE + key
    return u


def _lock(key: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def read(key: str) -> Optional[bytes]:
    """The picture's bytes, from the disk copy or (once) from the store."""
    if not allowed(key):
        return None
    path = CACHE_DIR / key
    try:
        fresh = (time.time() - path.stat().st_mtime) < REFRESH_AFTER
    except FileNotFoundError:
        fresh = None
    if fresh:
        return path.read_bytes()
    with _lock(key):            # one fetch per key, however many readers arrive
        try:
            if (time.time() - path.stat().st_mtime) < REFRESH_AFTER:
                return path.read_bytes()
        except FileNotFoundError:
            pass
        data = get_image_store().get(key)
        if data:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, path)
            return data
    # The store failed: a stale copy beats a broken picture.
    return path.read_bytes() if fresh is False else None
