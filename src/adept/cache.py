"""Lossless spillover handle cache (@id) so aggressive compression never loses data."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import time
from pathlib import Path

MAX_BLOBS = 200


def cache_dir() -> Path:
    custom = os.environ.get("ADEPT_CACHE_DIR")
    if custom:
        d = Path(custom)
    else:
        xdg = os.environ.get("XDG_CACHE_HOME")
        base = Path(xdg) if xdg else Path.home() / ".cache"
        d = base / "adept" / "blobs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _prune(directory: Path) -> None:
    try:
        entries = sorted(directory.glob("*.txt.gz"), key=lambda p: p.stat().st_mtime, reverse=True)
        for stale in entries[MAX_BLOBS:]:
            stale.unlink(missing_ok=True)
            stale.with_suffix("").with_suffix(".meta").unlink(missing_ok=True)
    except OSError:
        pass


def save_blob(content: str | bytes, meta: str = "") -> str:
    """Save full raw output to a gzipped cache blob and return its short 4-6 char handle ID."""
    data = content.encode("utf-8", errors="replace") if isinstance(content, str) else content
    digest = hashlib.blake2b(data, digest_size=6).hexdigest()
    blob_id = digest[:5]
    d = cache_dir()
    blob_path = d / f"{blob_id}.txt.gz"
    meta_path = d / f"{blob_id}.meta"
    if not blob_path.exists():
        tmp = d / f".{blob_id}.{os.getpid()}.tmp"
        try:
            with gzip.open(tmp, "wb", compresslevel=3) as fh:
                fh.write(data)
            os.replace(tmp, blob_path)
        finally:
            tmp.unlink(missing_ok=True)
    else:
        # Refresh mtime for LRU
        try:
            os.utime(blob_path, None)
        except OSError:
            pass
    info = {
        "id": blob_id,
        "meta": meta[:160],
        "bytes": len(data),
        "lines": data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0),
        "ts": int(time.time()),
    }
    try:
        meta_path.write_text(json.dumps(info, separators=(",", ":")), encoding="utf-8")
    except OSError:
        pass
    _prune(d)
    return blob_id


def resolve_blob_path(handle: str) -> Path | None:
    clean = handle.lstrip("@").strip()
    if not clean:
        return None
    d = cache_dir()
    exact = d / f"{clean}.txt.gz"
    if exact.exists():
        return exact
    matches = sorted(d.glob(f"{clean}*.txt.gz"), key=lambda p: p.stat().st_mtime, reverse=True)
    return matches[0] if matches else None


def load_blob(handle: str) -> tuple[str, dict]:
    """Load full text and metadata for a handle like '@a3f12' or 'a3f12'."""
    path = resolve_blob_path(handle)
    if path is None:
        from adept.core import AdeptError

        recent = [b["id"] for b in list_blobs(limit=5)]
        hint = f"recent: {', '.join('@' + r for r in recent)}" if recent else "cache empty"
        raise AdeptError(f"unknown handle: {handle}", code=1, hint=hint)
    with gzip.open(path, "rb") as fh:
        text = fh.read().decode("utf-8", errors="replace")
    meta_path = path.with_name(path.name.removesuffix(".txt.gz") + ".meta")
    meta: dict = {"id": path.name.removesuffix(".txt.gz")}
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return text, meta


def list_blobs(limit: int = 15) -> list[dict]:
    """Return most recent cached blobs."""
    d = cache_dir()
    items: list[dict] = []
    for meta_path in sorted(d.glob("*.meta"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]:
        try:
            items.append(json.loads(meta_path.read_text(encoding="utf-8")))
        except Exception:
            continue
    return items
