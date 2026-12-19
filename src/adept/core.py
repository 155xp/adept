"""Core utilities for adept: fast execution, text hygiene, fuzzy recovery, and bounded output."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import subprocess

ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
DEFAULT_CHAR_LIMIT = 6000
DEFAULT_LINE_WIDTH = 180


class AdeptError(Exception):
    """Structured error with explicit exit code and optional remediation hint."""

    def __init__(self, message: str, code: int = 2, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.hint = hint

    def render(self) -> str:
        if self.hint:
            return f"err: {self.message} | {self.hint}"
        return f"err: {self.message}"


def strip_ansi(text: str) -> str:
    """Strip ANSI escape codes and simulate carriage-return overwrites (spinners/progress bars)."""
    if "\x1b" in text:
        text = ANSI_RE.sub("", text)
    if "\r" in text:
        out_lines: list[str] = []
        for raw_line in text.split("\n"):
            if "\r" in raw_line:
                # Normalize CRLF first, then keep only the last non-empty CR overwrite segment.
                raw_line = raw_line.rstrip("\r")
                if "\r" in raw_line:
                    parts = [p for p in raw_line.split("\r") if p]
                    raw_line = parts[-1] if parts else ""
            out_lines.append(raw_line)
        text = "\n".join(out_lines)
    return text


def clip_line(line: str, width: int = DEFAULT_LINE_WIDTH) -> str:
    """Smart head+tail clip for overlong lines so trailing error messages/tokens aren't lost."""
    if width <= 0 or len(line) <= width:
        return line
    if width < 20:
        return line[: max(1, width - 1)] + "…"
    head = int(width * 0.72)
    tail = width - head - 1
    return f"{line[:head]}…{line[-tail:]}"


def collapse_blank_lines(text: str, max_consecutive: int = 1) -> str:
    """Collapse runs of blank lines."""
    lines = text.splitlines()
    out: list[str] = []
    blanks = 0
    for line in lines:
        if not line.strip():
            blanks += 1
            if blanks <= max_consecutive:
                out.append("")
        else:
            blanks = 0
            out.append(line.rstrip())
    return "\n".join(out).strip("\n")


def format_bytes(n: int) -> str:
    """Compact human byte size (e.g. 512B, 4.2K, 1.8M)."""
    if n < 1024:
        return f"{n}B"
    for unit in ("K", "M", "G", "T"):
        n_f = n / 1024.0
        if n_f < 1024.0 or unit == "T":
            return f"{n_f:.1f}{unit}" if n_f < 10 else f"{int(round(n_f))}{unit}"
        n = int(n_f)
    return f"{n}B"


def read_text_file(path: str | Path, max_bytes: int = 32 * 1024 * 1024) -> str:
    """Read a UTF-8 text file (transparently decompressing .gz files)."""
    p = Path(path)
    if not p.exists():
        hint = suggest_path_hint(str(path))
        raise AdeptError(f"not found: {path}", code=1, hint=hint)
    if p.is_dir():
        raise AdeptError(f"is a directory: {path}", code=2)
    if str(p).endswith(".gz"):
        import gzip

        with gzip.open(p, "rb") as fh:
            data = fh.read(max_bytes + 1)
    else:
        with p.open("rb") as fh:
            data = fh.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise AdeptError(f"{path} exceeds {format_bytes(max_bytes)} limit", code=2)
    return data.decode("utf-8", errors="replace")


def read_lines_file(path: str | Path) -> list[str]:
    """Read lines from a file or '-' for stdin."""
    if str(path) == "-":
        return sys.stdin.read().splitlines()
    return read_text_file(path).splitlines()


def _candidate_files(root: str = ".", limit: int = 4000) -> list[str]:
    """Fast file inventory via git ls-files or bounded os.walk."""
    import subprocess

    try:
        res = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=2,
        )
        if res.returncode == 0 and res.stdout:
            return res.stdout.splitlines()[:limit]
    except Exception:
        pass
    out: list[str] = []
    skip = {".git", "node_modules", ".venv", "venv", "__pycache__", "target", "dist", "build"}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip]
        rel_dir = os.path.relpath(dirpath, root)
        for fn in filenames:
            out.append(fn if rel_dir == "." else os.path.join(rel_dir, fn))
            if len(out) >= limit:
                return out
    return out


def suggest_paths(missing: str, root: str = ".", limit: int = 3) -> list[str]:
    """Return top fuzzy/basename matching file paths for a missing file."""
    target = missing.strip()
    if not target:
        return []
    base = os.path.basename(target).casefold()
    target_cf = target.casefold()
    candidates = _candidate_files(root)
    if not candidates:
        return []
    scored: list[tuple[int, int, str]] = []
    from difflib import SequenceMatcher

    for cand in candidates:
        cbase = os.path.basename(cand).casefold()
        if cbase == base:
            scored.append((0, len(cand), cand))
        elif base and base in cbase:
            scored.append((1, len(cand), cand))
        elif base and cbase in base:
            scored.append((2, len(cand), cand))
        else:
            ratio = SequenceMatcher(None, base or target_cf, cbase).ratio()
            if ratio >= 0.62:
                scored.append((3, int((1.0 - ratio) * 1000), cand))
    scored.sort()
    return [c for _, _, c in scored[:limit]]


def suggest_path_hint(missing: str, root: str = ".") -> str | None:
    hits = suggest_paths(missing, root=root)
    return f"try: {', '.join(hits)}" if hits else None


def run_cmd(
    argv: Sequence[str],
    *,
    cwd: str | None = None,
    timeout: float = 120.0,
    input_bytes: bytes | None = None,
    env: dict[str, str] | None = None,
    merge_stderr: bool = False,
) -> subprocess.CompletedProcess[bytes]:
    """Run a subprocess cleanly without shell injection."""
    import subprocess

    try:
        return subprocess.run(
            list(argv),
            cwd=cwd,
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
            timeout=timeout,
            env=env,
        )
    except FileNotFoundError as exc:
        raise AdeptError(f"command not found: {argv[0]}", code=127) from exc
    except subprocess.TimeoutExpired as exc:
        raise AdeptError(f"timed out after {timeout:.0f}s: {' '.join(argv[:3])}", code=124) from exc


def emit_bounded(
    text: str,
    *,
    full_text: str | None = None,
    limit_chars: int | None = None,
    label: str = "",
    force_cache: bool = False,
) -> str:
    """Return compact text, saving full output to a lossless @id handle whenever shortened."""
    from adept.cache import save_blob

    if limit_chars is None:
        limit_chars = int(os.environ.get("ADEPT_CHAR_LIMIT", str(DEFAULT_CHAR_LIMIT)))
    raw = full_text if full_text is not None else text
    was_compressed = full_text is not None and len(full_text) > len(text) + 120

    if limit_chars > 0 and len(text) > limit_chars:
        lines = text.splitlines()
        head_budget = int(limit_chars * 0.65)
        tail_budget = int(limit_chars * 0.28)
        head_lines: list[str] = []
        used = 0
        for ln in lines:
            if used + len(ln) + 1 > head_budget and head_lines:
                break
            head_lines.append(ln)
            used += len(ln) + 1
        tail_lines: list[str] = []
        used_t = 0
        for ln in reversed(lines[len(head_lines) :]):
            if used_t + len(ln) + 1 > tail_budget and tail_lines:
                break
            tail_lines.append(ln)
            used_t += len(ln) + 1
        tail_lines.reverse()
        omitted = len(lines) - len(head_lines) - len(tail_lines)
        blob_id = save_blob(raw, meta=label)
        raw_lines = raw.count("\n") + (1 if raw and not raw.endswith("\n") else 0)
        mid = f"... ({omitted} lines omitted)" if omitted > 0 else "..."
        parts = [*head_lines, mid, *tail_lines, f"[@{blob_id} {raw_lines}L | ad peek @{blob_id}]"]
        return "\n".join(parts)

    if force_cache or (was_compressed and len(raw) > 800):
        blob_id = save_blob(raw, meta=label)
        raw_lines = raw.count("\n") + (1 if raw and not raw.endswith("\n") else 0)
        suffix = f"[@{blob_id} {raw_lines}L]"
        return f"{text}\n{suffix}" if text else suffix
    return text


def parse_range_spec(spec: str, total_lines: int) -> list[tuple[int, int]]:
    """Parse range spec like '1-10,25,-5' into sorted merged 1-based inclusive (start, end) tuples."""
    if total_lines <= 0:
        return []
    ranges: list[tuple[int, int]] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if part.startswith("-") and part[1:].isdigit():
            n = int(part[1:])
            start = max(1, total_lines - n + 1)
            ranges.append((start, total_lines))
        elif "-" in part:
            a_s, _, b_s = part.partition("-")
            a = int(a_s) if a_s else 1
            b = int(b_s) if b_s else total_lines
            if a < 0:
                a = max(1, total_lines + a + 1)
            if b < 0:
                b = max(1, total_lines + b + 1)
            a = max(1, min(a, total_lines))
            b = max(1, min(b, total_lines))
            if a <= b:
                ranges.append((a, b))
        elif part.isdigit():
            idx = int(part)
            if 1 <= idx <= total_lines:
                ranges.append((idx, idx))
        else:
            raise AdeptError(f"invalid line range: {part}", code=2)
    return merge_ranges(ranges)


def merge_ranges(ranges: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge overlapping or adjacent 1-based inclusive ranges."""
    sorted_r = sorted(ranges)
    if not sorted_r:
        return []
    merged: list[tuple[int, int]] = [sorted_r[0]]
    for start, end in sorted_r[1:]:
        prev_s, prev_e = merged[-1]
        if start <= prev_e + 1:
            merged[-1] = (prev_s, max(prev_e, end))
        else:
            merged.append((start, end))
    return merged
