"""`ad data` (and aliases `json`, `csv`, `yaml`, `toml`, `sql`): structured data inspection in TOON/TSV."""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from adept.core import AdeptError, clip_line, emit_bounded, read_text_file
from adept.formatters import format_table, to_toon


def _select_path(obj: Any, dotted: str | None) -> Any:
    if not dotted:
        return obj
    cur = obj
    for part in dotted.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.lstrip("-").isdigit():
            idx = int(part)
            cur = cur[idx]
        else:
            return None
    return cur


def _load_structured(path: str) -> tuple[Any, str]:
    """Load JSON, JSONL/NDJSON, CSV, TSV, TOML, or simple YAML (transparent .gz & stdin)."""
    raw = sys.stdin.read() if path == "-" else read_text_file(path)
    low = path.lower().removesuffix(".gz")

    if low.endswith((".jsonl", ".ndjson")):
        rows = [json.loads(ln) for ln in raw.splitlines() if ln.strip()]
        return rows, "jsonl"
    if low.endswith(".csv"):
        return list(csv.DictReader(io.StringIO(raw))), "csv"
    if low.endswith(".tsv"):
        return list(csv.DictReader(io.StringIO(raw), delimiter="\t")), "tsv"
    if low.endswith(".toml"):
        import tomllib

        return tomllib.loads(raw), "toml"
    if low.endswith((".yaml", ".yml")):
        try:
            import yaml  # type: ignore

            return yaml.safe_load(raw), "yaml"
        except ImportError:
            # Minimal fallback for flat key: value YAML configs
            out: dict[str, Any] = {}
            for ln in raw.splitlines():
                s = ln.strip()
                if not s or s.startswith("#") or ":" not in s:
                    continue
                k, _, v = s.partition(":")
                out[k.strip()] = v.strip().strip("'\"")
            return out, "yaml"

    # Default: try JSON, then JSONL
    stripped = raw.strip()
    if not stripped:
        return None, "json"
    try:
        return json.loads(stripped), "json"
    except json.JSONDecodeError:
        try:
            rows = [json.loads(ln) for ln in raw.splitlines() if ln.strip()]
            return rows, "jsonl"
        except Exception as exc:
            raise AdeptError(f"cannot parse structured data in {path}: {exc}", code=2) from exc


def _match_where(row: Any, filters: list[str]) -> bool:
    for cond in filters:
        m = re.match(r"^([^=!<>~]+?)(!=|>=|<=|~|=|>|<)(.*)$", cond)
        if not m:
            raise AdeptError(f"invalid filter: {cond} (expected KEY=VAL, KEY!=VAL, KEY>N, KEY~REGEX)", code=2)
        key, op, expected = m.group(1).strip(), m.group(2), m.group(3)
        val = _select_path(row, key)
        sval = "" if val is None else str(val)
        if op == "=":
            if sval != expected:
                return False
        elif op == "!=":
            if sval == expected:
                return False
        elif op == "~":
            if not re.search(expected, sval):
                return False
        else:
            try:
                fval, fexp = float(val), float(expected)
            except (TypeError, ValueError):
                return False
            if op == ">" and not (fval > fexp):
                return False
            if op == "<" and not (fval < fexp):
                return False
            if op == ">=" and not (fval >= fexp):
                return False
            if op == "<=" and not (fval <= fexp):
                return False
    return True


def _describe_schema(val: Any, depth: int = 0) -> Any:
    if isinstance(val, dict):
        if depth >= 3:
            return f"object[{len(val)}]"
        return {k: _describe_schema(v, depth + 1) for k, v in list(val.items())[:30]}
    if isinstance(val, list):
        if not val:
            return "array[0]"
        return {"array": len(val), "sample": _describe_schema(val[0], depth + 1)}
    if isinstance(val, bool):
        return "bool"
    if isinstance(val, int):
        return "int"
    if isinstance(val, float):
        return "float"
    if isinstance(val, str):
        return f"str[{len(val)}]"
    if val is None:
        return "null"
    return type(val).__name__


def _semantic_diff(a: Any, b: Any, prefix: str = "") -> list[str]:
    diffs: list[str] = []
    if type(a) is not type(b):
        diffs.append(f"~ {prefix or '$'}: {json.dumps(a)} -> {json.dumps(b)}")
        return diffs
    if isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            p = f"{prefix}.{k}" if prefix else str(k)
            if k not in a:
                diffs.append(f"+ {p}: {clip_line(json.dumps(b[k]), 100)}")
            elif k not in b:
                diffs.append(f"- {p}: {clip_line(json.dumps(a[k]), 100)}")
            else:
                diffs.extend(_semantic_diff(a[k], b[k], p))
    elif isinstance(a, list):
        if len(a) != len(b):
            diffs.append(f"~ {prefix or '$'} len: {len(a)} -> {len(b)}")
        for i in range(min(len(a), len(b))):
            if a[i] != b[i]:
                diffs.extend(_semantic_diff(a[i], b[i], f"{prefix}[{i}]"))
                if len(diffs) > 80:
                    break
    elif a != b:
        diffs.append(f"~ {prefix or '$'}: {clip_line(json.dumps(a), 80)} -> {clip_line(json.dumps(b), 80)}")
    return diffs


def cmd_data(argv: list[str]) -> int:
    """`ad data`: shape | rows | tally | stats | get | diff on JSON, JSONL, CSV, TSV, YAML, TOML."""
    p = argparse.ArgumentParser(prog="ad data", description="Inspect, query, aggregate & diff structured data in TOON/TSV")
    sub = p.add_subparsers(dest="action", required=True)

    ps = sub.add_parser("shape", help="schema, types, lengths without value bloat")
    ps.add_argument("file")
    ps.add_argument("field", nargs="?")

    pr = sub.add_parser("rows", help="project rows into compact TSV/TOON with filtering")
    pr.add_argument("file")
    pr.add_argument("columns", nargs="*", help="dot-paths to project (default: all top keys)")
    pr.add_argument("-p", "--path", help="dot path to array")
    pr.add_argument("-w", "--where", action="append", default=[], help="filter KEY=VAL, KEY!=VAL, KEY>N, KEY~REGEX")
    pr.add_argument("-n", "--limit", type=int, default=20)
    pr.add_argument("-t", "--tail", action="store_true")
    pr.add_argument("-c", "--count", action="store_true")
    pr.add_argument("-b", "--bare", action="store_true")
    pr.add_argument("--toon", action="store_true")

    pt = sub.add_parser("tally", help="frequency counts grouped by field")
    pt.add_argument("file")
    pt.add_argument("field", nargs="?", help="dot-path to group by")
    pt.add_argument("-p", "--path")
    pt.add_argument("-w", "--where", action="append", default=[])
    pt.add_argument("-n", "--limit", type=int, default=20)

    pst = sub.add_parser("stats", help="count/sum/min/max/avg/p95 of numeric fields (omit columns to auto-detect)")
    pst.add_argument("file")
    pst.add_argument("columns", nargs="*", help="numeric columns (omit to auto-detect all numeric columns)")
    pst.add_argument("-p", "--path")
    pst.add_argument("-w", "--where", action="append", default=[])
    pst.add_argument("-g", "--group", help="group by field")

    pg = sub.add_parser("get", help="extract value at dot-path rendered in TOON")
    pg.add_argument("file")
    pg.add_argument("field", nargs="?")
    pg.add_argument("--json", action="store_true", help="compact JSON instead of TOON")

    pd = sub.add_parser("diff", help="semantic structural diff between two data files")
    pd.add_argument("old")
    pd.add_argument("new")

    # Allow shorthand `ad data file.json` -> shape
    if argv and argv[0] not in ("shape", "rows", "tally", "stats", "get", "diff", "-h", "--help"):
        argv = ["shape", *argv]

    args = p.parse_args(argv)

    if args.action == "diff":
        a, _ = _load_structured(args.old)
        b, _ = _load_structured(args.new)
        diffs = _semantic_diff(a, b)
        print("\n".join(diffs) if diffs else "identical")
        return 1 if diffs else 0

    data, kind = _load_structured(args.file)

    if args.action == "shape":
        target = _select_path(data, args.field)
        schema = _describe_schema(target)
        print(emit_bounded(f"[{kind}] {to_toon(schema)}", label=f"data shape {args.file}"))
        return 0

    if args.action == "get":
        val = _select_path(data, args.field)
        if val is None and args.field:
            raise AdeptError(f"missing field: {args.field}", code=1)
        out = json.dumps(val, ensure_ascii=False, separators=(",", ":")) if args.json else to_toon(val)
        print(emit_bounded(out, label=f"data get {args.file}"))
        return 0

    rows = _select_path(data, getattr(args, "path", None))
    if not isinstance(rows, list):
        raise AdeptError("target is not a list/array of records (use -p FIELD)", code=2)
    if getattr(args, "where", None):
        rows = [r for r in rows if _match_where(r, args.where)]

    if args.action == "tally":
        if not args.field:
            if not rows or not isinstance(rows[0], dict):
                print(len(rows))
                return 0
            # Auto-tally low-cardinality categorical fields so `ad data tally FILE` works in 1 shot
            keys = list(rows[0].keys())[:16]
            lines_out = [f"rows={len(rows)}"]
            for k in keys:
                vals = [r.get(k) for r in rows if isinstance(r, dict) and k in r]
                if not vals or any(isinstance(v, (dict, list)) for v in vals[:20]):
                    continue
                c = Counter(str(v) for v in vals)
                if 1 <= len(c) <= min(12, max(2, len(rows) // 2)):
                    summary = ", ".join(f"{clip_line(val, 40)}={cnt}" for val, cnt in c.most_common(args.limit))
                    lines_out.append(f"{k}: {summary}")
            print(emit_bounded("\n".join(lines_out), label=f"data tally {args.file}"))
            return 0
        counts = Counter(str(_select_path(r, args.field)) for r in rows)
        top = counts.most_common(args.limit)
        out = f"{len(rows)} rows ({len(counts)} distinct)\n" + format_table([args.field, "count"], [[k, v] for k, v in top])
        print(emit_bounded(out, label=f"data tally {args.file}"))
        return 0

    if args.action == "stats":
        cols = list(args.columns)
        if not cols and rows:
            # Auto-detect numeric columns from first 20 rows
            seen_cols: list[str] = []
            for r in rows[:20]:
                if not isinstance(r, dict):
                    continue
                for k, v in r.items():
                    if k in seen_cols or isinstance(v, bool) or v is None:
                        continue
                    try:
                        float(v)
                        seen_cols.append(k)
                    except (TypeError, ValueError):
                        pass
            cols = seen_cols
        if not cols:
            print(f"{len(rows)} rows (no numeric columns)")
            return 0
        groups: dict[str, list[Any]] = {}
        for r in rows:
            gkey = str(_select_path(r, args.group)) if args.group else "all"
            groups.setdefault(gkey, []).append(r)
        out_rows = []
        for gkey, grows in groups.items():
            for col in cols:
                nums = []
                for r in grows:
                    v = _select_path(r, col)
                    try:
                        if v is not None and not isinstance(v, bool):
                            nums.append(float(v))
                    except (TypeError, ValueError):
                        pass
                if not nums:
                    out_rows.append([gkey, col, "0", "-", "-", "-", "-", "-"])
                else:
                    nums.sort()
                    s = sum(nums)
                    p95 = nums[min(len(nums) - 1, int(len(nums) * 0.95))]
                    out_rows.append([
                        gkey,
                        col,
                        str(len(nums)),
                        f"{s:g}",
                        f"{nums[0]:g}",
                        f"{nums[-1]:g}",
                        f"{s / len(nums):.3g}",
                        f"{p95:g}",
                    ])
        hdrs = (["group"] if args.group else []) + ["col", "n", "sum", "min", "max", "avg", "p95"]
        final_rows = out_rows if args.group else [r[1:] for r in out_rows]
        print(emit_bounded(format_table(hdrs, final_rows), label=f"data stats {args.file}"))
        return 0

    if args.action == "rows":
        total = len(rows)
        cols = args.columns
        if not cols and rows and isinstance(rows[0], dict):
            cols = list(rows[0].keys())[:12]
        selected = rows[-args.limit :] if args.tail else rows[: args.limit]
        if args.toon:
            projected = [{c: _select_path(r, c) for c in cols} for r in selected]
            out = to_toon(projected, max_rows=args.limit)
        else:
            table_rows = [[_select_path(r, c) for c in cols] for r in selected]
            out = format_table(cols, table_rows, bare=args.bare, dedup_long=True, factor_const=True)
        if args.count or total > len(selected):
            out = f"{total} rows (showing {len(selected)})\n{out}"
        print(emit_bounded(out, label=f"data rows {args.file}"))
        return 0

    return 0


def cmd_sql(argv: list[str]) -> int:
    """`ad sql`: inspect SQLite database schema+counts or run a compact read-only query."""
    p = argparse.ArgumentParser(prog="ad sql", description="Compact SQLite schema inspector and query runner")
    p.add_argument("db", help="path to SQLite database")
    p.add_argument("query", nargs="?", help="SQL query (omit to inspect tables, columns, and row counts)")
    p.add_argument("-n", "--limit", type=int, default=40, help="max returned rows (default 40)")
    p.add_argument("--rw", action="store_true", help="allow write queries (default: read-only)")
    args = p.parse_args(argv)

    if not os.path.exists(args.db):
        raise AdeptError(f"database not found: {args.db}", code=1)

    uri = f"file:{Path(args.db).resolve()}" + ("" if args.rw else "?mode=ro")
    conn = sqlite3.connect(uri, uri=True)
    try:
        cur = conn.cursor()
        if not args.query or args.query.strip().lower() in (".schema", ".tables"):
            tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()]
            if not tables:
                print("0 tables")
                return 0
            out = []
            for tbl in tables:
                cnt = cur.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0]
                cols = [f"{r[1]}:{r[2]}" for r in cur.execute(f'PRAGMA table_info("{tbl}")').fetchall()]
                out.append(f"{tbl} ({cnt} rows): {', '.join(cols)}")
            print(emit_bounded("\n".join(out), label=f"sql {args.db}"))
            return 0

        cur.execute(args.query)
        if cur.description is None:
            if args.rw:
                conn.commit()
            print(f"ok ({cur.rowcount} affected)")
            return 0
        cols = [d[0] for d in cur.description]
        rows = cur.fetchmany(args.limit + 1)
        more = len(rows) > args.limit
        shown = rows[: args.limit]
        out = format_table(cols, shown)
        if more:
            out += f"\n... (truncated at {args.limit} rows)"
        print(emit_bounded(out, label=f"sql {args.db}"))
        return 0
    except sqlite3.Error as exc:
        raise AdeptError(f"sqlite: {exc}", code=2) from exc
    finally:
        conn.close()
