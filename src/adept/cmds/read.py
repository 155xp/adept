"""`ad read`: multi-file range reader, head/tail edge preview, git blobs, enclosing symbols."""

from __future__ import annotations

import argparse
import os
import re
import sys

from adept.core import (
    AdeptError,
    clip_line,
    emit_bounded,
    merge_ranges,
    parse_range_spec,
    read_text_file,
    run_cmd,
)

RANGE_SUFFIX_RE = re.compile(r"^(.*):([0-9,-]+)$")


def _parse_target(spec: str, git_mode: bool) -> tuple[str | None, str, str | None]:
    """Parse '[REV:]FILE[:RANGES]' -> (rev_or_none, path, ranges_or_none)."""
    ranges: str | None = None
    body = spec
    m = RANGE_SUFFIX_RE.match(spec)
    if m and not os.path.exists(spec):
        body, ranges = m.group(1), m.group(2)
    rev: str | None = None
    if git_mode and ":" in body and not os.path.exists(body):
        rev_part, _, path_part = body.partition(":")
        rev, body = rev_part, path_part
    return rev, body, ranges


def _load_lines(rev: str | None, path: str) -> list[str]:
    if rev is not None:
        obj = f"{rev}:{path}"
        res = run_cmd(["git", "show", obj])
        if res.returncode != 0:
            err = res.stderr.decode("utf-8", errors="replace").strip()
            raise AdeptError(err or f"git show failed: {obj}", code=2)
        return res.stdout.decode("utf-8", errors="replace").splitlines()
    if path == "-":
        return sys.stdin.read().splitlines()
    return read_text_file(path).splitlines()


def cmd_read(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="ad read", description="Read files, exact ranges, edges, or git blobs")
    p.add_argument("targets", nargs="+", metavar="FILE[:RANGES]", help="e.g. app.py:1-30,-10 other.py:42")
    p.add_argument("-C", "--context", type=int, default=0, metavar="N", help="context lines around requested ranges")
    p.add_argument("-e", "--edges", type=int, default=0, metavar="N", help="show N head + N tail lines of each range")
    p.add_argument("-b", "--bare", action="store_true", help="omit line numbers")
    p.add_argument("-W", "--width", type=int, default=0, metavar="N", help="clip long lines to N chars")
    p.add_argument("-G", "--git", action="store_true", help="allow REV:FILE and :FILE git blob reads")
    p.add_argument("-s", "--symbol", action="store_true", help="expand ranges to enclosing function/class")
    p.add_argument("-n", "--limit", type=int, default=0, help="max output chars (0=default)")
    args = p.parse_args(argv)

    blocks: list[str] = []
    full_blocks: list[str] = []

    for spec in args.targets:
        rev, path, range_spec = _parse_target(spec, args.git)
        lines = _load_lines(rev, path)
        total = len(lines)
        label = f"{rev}:{path}" if rev is not None else path

        if range_spec:
            ranges = parse_range_spec(range_spec, total)
            if not ranges:
                raise AdeptError(f"{label}: range {range_spec} out of bounds (file has {total} lines)", code=1)
        else:
            ranges = [(1, total)] if total > 0 else []

        if args.symbol and ranges and rev is None:
            from adept.cmds.code import extract_symbols

            syms = extract_symbols(path, "\n".join(lines))
            expanded: list[tuple[int, int]] = []
            for a, b in ranges:
                matched = [s for s in syms if s["start"] <= b and s["end"] >= a]
                if matched:
                    # Pick innermost enclosing declarations for each endpoint
                    for s in matched:
                        expanded.append((s["start"], s["end"]))
                else:
                    expanded.append((a, b))
            ranges = merge_ranges(expanded)

        if args.context > 0 and ranges:
            ranges = merge_ranges([(max(1, a - args.context), min(total, b + args.context)) for a, b in ranges])

        out_lines: list[str] = []
        raw_lines_acc: list[str] = []
        clipped_any = False

        if len(ranges) == 1:
            a, b = ranges[0]
            hdr = f"@{label}:{a}-{b}" if range_spec else f"@{label} ({total}L)"
            out_lines.append(hdr)
            raw_lines_acc.append(hdr)
        elif ranges:
            hdr = f"@{label}"
            out_lines.append(hdr)
            raw_lines_acc.append(hdr)

        for a, b in ranges:
            if len(ranges) > 1:
                out_lines.append(f"@@{a}-{b}")
                raw_lines_acc.append(f"@@{a}-{b}")
            selected = list(range(a, b + 1))
            for ln_no in selected:
                raw_txt = lines[ln_no - 1]
                raw_lines_acc.append(raw_txt if args.bare else f"{ln_no}:{raw_txt}")

            if args.edges > 0 and len(selected) > args.edges * 2 + 1:
                clipped_any = True
                head_idx = selected[: args.edges]
                tail_idx = selected[-args.edges :]
                gap_s, gap_e = head_idx[-1] + 1, tail_idx[0] - 1
                for ln_no in head_idx:
                    txt = clip_line(lines[ln_no - 1], args.width) if args.width > 0 else lines[ln_no - 1]
                    out_lines.append(txt if args.bare else f"{ln_no}:{txt}")
                out_lines.append(f"... {gap_s}-{gap_e} ({gap_e - gap_s + 1}L)")
                for ln_no in tail_idx:
                    txt = clip_line(lines[ln_no - 1], args.width) if args.width > 0 else lines[ln_no - 1]
                    out_lines.append(txt if args.bare else f"{ln_no}:{txt}")
            else:
                for ln_no in selected:
                    raw_line = lines[ln_no - 1]
                    txt = clip_line(raw_line, args.width) if args.width > 0 else raw_line
                    if txt != raw_line:
                        clipped_any = True
                    out_lines.append(txt if args.bare else f"{ln_no}:{txt}")

        blocks.append("\n".join(out_lines))
        full_blocks.append("\n".join(raw_lines_acc))

    rendered = "\n".join(blocks)
    full_rendered = "\n".join(full_blocks) if clipped_any else None
    limit = args.limit if args.limit > 0 else None
    print(emit_bounded(rendered, full_text=full_rendered, limit_chars=limit, label="read " + " ".join(args.targets)))
    return 0
