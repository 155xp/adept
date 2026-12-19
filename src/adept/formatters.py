"""BPE-minimal formatters: TOON serialization, prefix-factored paths, log template folding, compact diffs."""

from __future__ import annotations

import os
import re
from collections import OrderedDict
from collections.abc import Iterable, Sequence
from typing import Any

from adept.core import clip_line

# ---------------------------------------------------------------------------
# 1. TOON (Token-Oriented Object Notation) & Compact Tables
# ---------------------------------------------------------------------------


def _toon_scalar(v: Any, max_chars: int = 160) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    s = str(v).replace("\n", "\\n").replace("\r", "").replace("\t", " ")
    s = clip_line(s, max_chars)
    if s == "" or "," in s or ":" in s or s != s.strip():
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return s


def _is_uniform_dict_list(items: list[Any]) -> list[str] | None:
    if not items or not all(isinstance(x, dict) for x in items):
        return None
    # Collect union of keys preserving order, only if reasonably uniform
    keys: list[str] = []
    seen: set[str] = set()
    for row in items:
        for k in row:
            if k not in seen:
                seen.add(k)
                keys.append(str(k))
    if not keys or len(keys) > 20:
        return None
    # Only emit flat tabular TOON when all values are scalars
    for row in items:
        for k in keys:
            v = row.get(k)
            if isinstance(v, (dict, list)):
                return None
    return keys


def to_toon(obj: Any, *, indent: int = 0, max_rows: int = 50, max_cell: int = 160) -> str:
    """Serialize JSON-compatible Python data into ultra-compact TOON notation."""
    pad = " " * indent
    if isinstance(obj, dict):
        if not obj:
            return "{}"
        lines: list[str] = []
        for k, v in obj.items():
            if isinstance(v, list):
                keys = _is_uniform_dict_list(v)
                if keys is not None:
                    shown = v[:max_rows]
                    lines.append(f"{pad}{k}[{len(v)}]{{{','.join(keys)}}}:")
                    for row in shown:
                        vals = ",".join(_toon_scalar(row.get(col), max_cell) for col in keys)
                        lines.append(f"{pad} {vals}")
                    if len(v) > max_rows:
                        lines.append(f"{pad} ... (+{len(v) - max_rows} more)")
                elif not v:
                    lines.append(f"{pad}{k}[0]:")
                elif all(not isinstance(x, (dict, list)) for x in v) and len(v) <= 20:
                    vals = ",".join(_toon_scalar(x, max_cell) for x in v)
                    lines.append(f"{pad}{k}[{len(v)}]: {vals}")
                else:
                    lines.append(f"{pad}{k}[{len(v)}]:")
                    for item in v[:max_rows]:
                        sub = to_toon(item, indent=indent + 2, max_rows=max_rows, max_cell=max_cell)
                        if "\n" in sub:
                            first, _, rest = sub.partition("\n")
                            lines.append(f"{pad} - {first.lstrip()}\n{rest}")
                        else:
                            lines.append(f"{pad} - {sub.lstrip()}")
                    if len(v) > max_rows:
                        lines.append(f"{pad} ... (+{len(v) - max_rows} more)")
            elif isinstance(v, dict):
                if not v:
                    lines.append(f"{pad}{k}: {{}}")
                else:
                    lines.append(f"{pad}{k}:")
                    lines.append(to_toon(v, indent=indent + 1, max_rows=max_rows, max_cell=max_cell))
            else:
                lines.append(f"{pad}{k}: {_toon_scalar(v, max_cell)}")
        return "\n".join(lines)
    if isinstance(obj, list):
        keys = _is_uniform_dict_list(obj)
        if keys is not None:
            shown = obj[:max_rows]
            lines = [f"{pad}[{len(obj)}]{{{','.join(keys)}}}:"]
            for row in shown:
                lines.append(pad + " " + ",".join(_toon_scalar(row.get(col), max_cell) for col in keys))
            if len(obj) > max_rows:
                lines.append(f"{pad}... (+{len(obj) - max_rows} more)")
            return "\n".join(lines)
        if all(not isinstance(x, (dict, list)) for x in obj):
            return pad + ",".join(_toon_scalar(x, max_cell) for x in obj[:max_rows])
        lines = []
        for item in obj[:max_rows]:
            lines.append(f"{pad}- {to_toon(item, indent=indent + 1, max_rows=max_rows, max_cell=max_cell).lstrip()}")
        if len(obj) > max_rows:
            lines.append(f"{pad}... (+{len(obj) - max_rows} more)")
        return "\n".join(lines)
    return pad + _toon_scalar(obj, max_cell)


def format_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    bare: bool = False,
    sep: str = "\t",
    max_cell: int = 160,
    dedup_long: bool = False,
    factor_const: bool = False,
) -> str:
    """Compact header-once delimited table (optional constant-column factoring & ^ ditto dedup)."""
    # Normalize all cells first
    norm_rows: list[list[str]] = []
    for row in rows:
        norm_row: list[str] = []
        for cell in row:
            if cell is None:
                norm_row.append("")
            else:
                norm_row.append(clip_line(str(cell).replace("\n", "\\n").replace("\r", "").replace("\t", " "), max_cell))
        norm_rows.append(norm_row)

    lines: list[str] = []
    keep_cols = list(range(len(headers)))

    # Constant-column factoring: when >=3 rows share an identical column value, hoist it once to `const:`!
    if factor_const and not bare and headers and len(norm_rows) >= 3:
        const_parts: list[str] = []
        varying_cols: list[int] = []
        for idx, hdr in enumerate(headers):
            vals = {r[idx] if idx < len(r) else "" for r in norm_rows}
            if len(vals) == 1:
                only = next(iter(vals))
                if only != "":
                    const_parts.append(f"{hdr}={only}")
            else:
                varying_cols.append(idx)
        if const_parts:
            lines.append("const: " + " | ".join(const_parts))
            keep_cols = varying_cols
            if not keep_cols:
                lines.append(f"({len(norm_rows)} identical rows)")
                return "\n".join(lines)

    if not bare and headers:
        lines.append(sep.join(str(headers[i]) for i in keep_cols))

    prev_cells: list[str] = []
    for nr in norm_rows:
        cells = []
        raw_kept = []
        for out_idx, col_idx in enumerate(keep_cols):
            s = nr[col_idx] if col_idx < len(nr) else ""
            raw_kept.append(s)
            if dedup_long and len(s) >= 48 and out_idx < len(prev_cells) and s == prev_cells[out_idx]:
                cells.append("^")
            else:
                cells.append(s)
        prev_cells = raw_kept
        lines.append(sep.join(cells))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 2. Prefix-Factored Path Lists & Directory Trees
# ---------------------------------------------------------------------------


def _brace_compact_names(names: list[str]) -> str:
    """Compact filenames sharing common extension into {a,b,c}.ext when shorter."""
    if len(names) == 1:
        return names[0]
    by_ext: OrderedDict[str, list[str]] = OrderedDict()
    for name in names:
        stem, ext = os.path.splitext(name)
        if ext and stem and not name.startswith("."):
            by_ext.setdefault(ext, []).append(stem)
        else:
            by_ext.setdefault("", []).append(name)
    parts: list[str] = []
    for ext, stems in by_ext.items():
        if ext and len(stems) >= 3:
            parts.append("{" + ",".join(stems) + "}" + ext)
        elif ext:
            parts.extend(s + ext for s in stems)
        else:
            parts.extend(stems)
    return " ".join(parts)


def format_paths(paths: Sequence[str], *, compact: bool = True) -> str:
    """Group paths by directory and brace-factor shared extensions to cut 40-65% of tokens."""
    if not paths:
        return ""
    if not compact or len(paths) <= 2:
        return "\n".join(paths)
    by_dir: OrderedDict[str, list[str]] = OrderedDict()
    for raw in paths:
        p = raw.replace("\\", "/")
        if "/" in p:
            d, fn = p.rsplit("/", 1)
            by_dir.setdefault(d + "/", []).append(fn)
        else:
            by_dir.setdefault("", []).append(p)
    out: list[str] = []
    for d, files in by_dir.items():
        if not d:
            out.append(_brace_compact_names(files) if len(files) >= 3 else "\n".join(files))
        elif len(files) == 1:
            out.append(d + files[0])
        else:
            inline = _brace_compact_names(files)
            if len(d) + len(inline) <= 110:
                out.append(f"{d} {inline}")
            else:
                out.append(d)
                # Wrap into compact lines of ~100 chars
                cur = " "
                for token in inline.split(" "):
                    if len(cur) + len(token) + 1 > 105 and cur.strip():
                        out.append(cur)
                        cur = " " + token
                    else:
                        cur = (cur + " " + token) if cur.strip() else (" " + token)
                if cur.strip():
                    out.append(cur)
    return "\n".join(out)


def format_line_numbers(nums: Iterable[int]) -> str:
    """Compact sorted integer sequence like [1,2,3,7,9,10] -> '1-3,7,9-10'."""
    unique = sorted(set(nums))
    if not unique:
        return ""
    parts: list[str] = []
    start = prev = unique[0]
    for n in unique[1:]:
        if n == prev + 1:
            prev = n
        else:
            parts.append(str(start) if start == prev else f"{start}-{prev}")
            start = prev = n
    parts.append(str(start) if start == prev else f"{start}-{prev}")
    return ",".join(parts)


# ---------------------------------------------------------------------------
# 3. Drain-Style Log Template Clustering (Variable-Masked Log Folding)
# ---------------------------------------------------------------------------

_LOG_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"), "<TS>"),
    (re.compile(r"\b\d{2}:\d{2}:\d{2}(?:\.\d+)?\b"), "<T>"),
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"), "<UUID>"),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b"), "<IP>"),
    (re.compile(r"\b0x[0-9a-fA-F]+\b"), "<N>"),
    (re.compile(r"(?<=[_-])(?=[0-9a-fA-F]*\d)[0-9a-fA-F]{4,}\b"), "<N>"),
    (re.compile(r"\b(?=[0-9a-fA-F]*\d)(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{6,}\b"), "<N>"),
    (re.compile(r"\b\d+(?:\.\d+)?(?:ms|us|ns|s|KB|MB|GB|B|%)\b"), "<QTY>"),
    (re.compile(r"(?<=[=:/#(\s])\d+(?:\.\d+)?\b"), "<N>"),
    (re.compile(r"\b\d+\b"), "<N>"),
]

_IMPORTANT_RE = re.compile(
    r"\b(?:ERROR|CRITICAL|FATAL|PANIC|FAIL(?:ED|URE)?|Traceback|Exception|AssertionError|KeyError|"
    r"ValueError|TypeError|RuntimeError|ImportError|SyntaxError|Segfault|OOM|Killed)\b",
    re.IGNORECASE,
)


def log_template(line: str) -> str:
    """Convert a log line into its structural template by masking volatile tokens."""
    t = line.strip()
    for rx, repl in _LOG_PATTERNS:
        t = rx.sub(repl, t)
    return t


def fold_log_lines(
    lines: Sequence[str],
    *,
    template_mode: bool = True,
    max_groups: int = 60,
    width: int = 160,
) -> tuple[str, dict[str, int]]:
    """Cluster noisy log lines by structural template while preserving all errors & line coordinates."""
    if not lines:
        return "", {"total": 0, "shown": 0, "errors": 0}

    # First pass: group globally by template (preserving first-seen order),
    # keeping exact error lines distinct by normalized error signature.
    groups: OrderedDict[str, dict[str, Any]] = OrderedDict()
    error_lines: list[tuple[int, str]] = []

    for idx, raw in enumerate(lines, 1):
        line = raw.rstrip()
        if not line:
            continue
        is_err = bool(_IMPORTANT_RE.search(line))
        key = log_template(line) if template_mode else line
        if is_err:
            error_lines.append((idx, line))
        g = groups.get(key)
        if g is None:
            groups[key] = {
                "first": idx,
                "last": idx,
                "count": 1,
                "sample": line,
                "last_sample": line,
                "is_err": is_err,
            }
        else:
            g["last"] = idx
            g["count"] += 1
            g["last_sample"] = line
            if is_err:
                g["is_err"] = True

    # Sort or preserve chronological order; always prioritize error groups if over max_groups
    items = list(groups.items())
    if len(items) > max_groups:
        err_items = [it for it in items if it[1]["is_err"]]
        normal_items = [it for it in items if not it[1]["is_err"]]
        # Keep top most frequent + first/last normal items
        budget = max(10, max_groups - len(err_items))
        head_n = budget // 3
        tail_n = budget // 3
        top_n = budget - head_n - tail_n
        chosen_ids: set[str] = set()
        selected: list[tuple[str, dict[str, Any]]] = []
        for k, g in normal_items[:head_n]:
            chosen_ids.add(k)
            selected.append((k, g))
        for k, g in sorted(normal_items, key=lambda x: x[1]["count"], reverse=True):
            if len(selected) >= head_n + top_n:
                break
            if k not in chosen_ids:
                chosen_ids.add(k)
                selected.append((k, g))
        for k, g in normal_items[-tail_n:]:
            if k not in chosen_ids:
                chosen_ids.add(k)
                selected.append((k, g))
        for k, g in err_items:
            if k not in chosen_ids:
                chosen_ids.add(k)
                selected.append((k, g))
        selected.sort(key=lambda x: x[1]["first"])
        omitted_groups = len(items) - len(selected)
    else:
        selected = items
        omitted_groups = 0

    out: list[str] = []
    for tmpl, g in selected:
        cnt = g["count"]
        first, last = g["first"], g["last"]
        if cnt == 1:
            out.append(f"L{first} {clip_line(g['sample'], width)}")
        else:
            # Show template if variable, or exact line if identical
            display = tmpl if template_mode and g["sample"] != g["last_sample"] else g["sample"]
            tag = "!" if g["is_err"] else ""
            out.append(f"{tag}x{cnt} L{first}-{last} {clip_line(display, width)}")
            if g["is_err"] or (template_mode and g["sample"] != g["last_sample"] and cnt <= 5000):
                # Include compact concrete first example for variable error lines
                if g["is_err"]:
                    out.append(f"  ex L{first}: {clip_line(g['sample'], width)}")
                    if g["last_sample"] != g["sample"]:
                        out.append(f"  last L{last}: {clip_line(g['last_sample'], width)}")

    if omitted_groups > 0:
        out.append(f"... (+{omitted_groups} other unique templates omitted)")

    stats = {"total": len(lines), "groups": len(groups), "shown": len(selected), "errors": len(error_lines)}
    return "\n".join(out), stats


# ---------------------------------------------------------------------------
# 4. Boilerplate-Stripped Unified Diff Compactor
# ---------------------------------------------------------------------------


def compact_unified_diff(patch: str, *, max_lines: int = 400) -> str:
    """Strip git diff boilerplate (diff --git, index, redundant ---/+++) while keeping exact hunks."""
    if not patch.strip():
        return ""
    out: list[str] = []
    cur_file = ""
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            # Extract b/path
            parts = line.split(" b/", 1)
            cur_file = parts[1] if len(parts) == 2 else line[11:]
            out.append(f"@{cur_file}")
        elif line.startswith(("index ", "--- a/", "+++ b/")):
            continue
        elif line.startswith(("--- /dev/null", "+++ /dev/null")):
            out.append("  [new]" if line.startswith("--- ") else "  [deleted]")
        elif line.startswith(("new file mode", "deleted file mode", "old mode", "new mode")):
            continue
        elif line.startswith(("rename from ", "rename to ", "Binary files ")):
            out.append(f"  {line}")
        else:
            out.append(line)
        if max_lines > 0 and len(out) >= max_lines:
            remaining = patch.count("\n") - len(out)
            if remaining > 0:
                out.append(f"... (+{remaining} diff lines omitted)")
            break
    return "\n".join(out)
