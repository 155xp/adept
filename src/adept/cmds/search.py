"""`ad grep`: grouped-by-file search, context merging, enclosing symbols, and multi-term counts+samples."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from collections import OrderedDict
from pathlib import Path

from adept.core import AdeptError, clip_line, emit_bounded, read_text_file, run_cmd
from adept.formatters import format_line_numbers, format_paths

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "target", "dist", "build", ".mypy_cache", ".pytest_cache"}


def _iter_files(paths: list[str], glob_patterns: list[str], hidden: bool) -> list[str]:
    if not paths:
        paths = ["."]
    if shutil.which("rg"):
        cmd = ["rg", "--files", "--no-config", "--sort=path"]
        if hidden:
            cmd.append("--hidden")
        for g in glob_patterns:
            cmd.extend(["-g", g])
        res = run_cmd([*cmd, "--", *paths])
        if res.returncode in (0, 1):
            return [p for p in res.stdout.decode("utf-8", errors="replace").splitlines() if p]
    import fnmatch

    found: list[str] = []
    for base in paths:
        p = Path(base)
        if p.is_file():
            found.append(str(p))
            continue
        if not p.exists():
            raise AdeptError(f"not found: {base}", code=2)
        for dp, dns, fns in os.walk(base):
            dns[:] = sorted(d for d in dns if d not in SKIP_DIRS and (hidden or not d.startswith(".")))
            for fn in sorted(fns):
                if not hidden and fn.startswith("."):
                    continue
                full = os.path.normpath(os.path.join(dp, fn))
                if glob_patterns and not any(fnmatch.fnmatch(full, g) or fnmatch.fnmatch(fn, g) for g in glob_patterns):
                    continue
                found.append(full)
    return found


def _rg_search(
    pattern: str,
    paths: list[str],
    *,
    fixed: bool,
    ignore_case: bool,
    word: bool,
    glob_patterns: list[str],
    hidden: bool,
) -> OrderedDict[str, list[tuple[int, str]]]:
    """Fast search using ripgrep when available, returning {file: [(lineno, line), ...]}."""
    hits: OrderedDict[str, list[tuple[int, str]]] = OrderedDict()
    targets = paths or ["."]
    if shutil.which("rg") and "-" not in targets:
        cmd = ["rg", "--no-config", "--no-heading", "--with-filename", "--line-number", "--color=never", "--sort=path"]
        if fixed:
            cmd.append("-F")
        if ignore_case:
            cmd.append("-i")
        if word:
            cmd.append("-w")
        if hidden:
            cmd.append("--hidden")
        for g in glob_patterns:
            cmd.extend(["-g", g])
        cmd.extend(["--", pattern, *targets])
        res = run_cmd(cmd)
        if res.returncode == 2:
            err = res.stderr.decode("utf-8", errors="replace").strip()
            raise AdeptError(err or "rg error", code=2)
        for raw in res.stdout.decode("utf-8", errors="replace").splitlines():
            # Format: path:lineno:text
            parts = raw.split(":", 2)
            if len(parts) == 3 and parts[1].isdigit():
                fp, ln, txt = parts[0], int(parts[1]), parts[2]
                if fp.startswith("./"):
                    fp = fp[2:]
                hits.setdefault(fp, []).append((ln, txt))
        return hits

    # Pure Python fallback (also handles stdin '-')
    flags = re.IGNORECASE if ignore_case else 0
    rx_pat = re.escape(pattern) if fixed else pattern
    if word:
        rx_pat = rf"\b{rx_pat}\b"
    try:
        rx = re.compile(rx_pat, flags)
    except re.error as exc:
        raise AdeptError(f"invalid regex: {exc}", code=2) from exc

    if targets == ["-"]:
        for idx, line in enumerate(sys.stdin.read().splitlines(), 1):
            if rx.search(line):
                hits.setdefault("<stdin>", []).append((idx, line))
        return hits

    for fp in _iter_files(targets, glob_patterns, hidden):
        try:
            text = read_text_file(fp, max_bytes=8 * 1024 * 1024)
        except Exception:
            continue
        if "\x00" in text[:1024]:
            continue
        for idx, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                hits.setdefault(fp, []).append((idx, line))
    return hits


def _multi_terms(terms: list[str], paths: list[str], ignore_case: bool, tail: bool, samples: int, width: int, glob_patterns: list[str], hidden: bool) -> int:
    """Count lines per literal term and show N concrete examples in one pass (beats cops 54)."""
    counts = {t: 0 for t in terms}
    examples: dict[str, list[str]] = {t: [] for t in terms}
    needles = [(t, t.casefold() if ignore_case else t) for t in terms]

    sources: list[tuple[str, list[str]]] = []
    if not paths or paths == ["-"]:
        sources.append(("<stdin>", sys.stdin.read().splitlines()))
    else:
        for fp in _iter_files(paths, glob_patterns, hidden):
            try:
                sources.append((fp, read_text_file(fp).splitlines()))
            except Exception:
                continue

    multi_file = len(sources) > 1
    for fp, lines in sources:
        for idx, raw in enumerate(lines, 1):
            hay = raw.casefold() if ignore_case else raw
            for orig, needle in needles:
                if needle in hay:
                    counts[orig] += 1
                    if samples > 0:
                        loc = f"{fp}:{idx}" if multi_file else f"L{idx}"
                        entry = f"{loc}: {clip_line(raw.strip(), width)}"
                        if tail:
                            examples[orig].append(entry)
                            if len(examples[orig]) > samples:
                                examples[orig].pop(0)
                        elif len(examples[orig]) < samples:
                            examples[orig].append(entry)

    out: list[str] = []
    any_hit = False
    for orig in terms:
        cnt = counts[orig]
        if cnt:
            any_hit = True
        if samples == 0:
            out.append(f"{orig}\t{cnt}")
        else:
            out.append(f"{orig} ({cnt})")
            for ex in examples[orig]:
                out.append(f"  {ex}")
    print("\n".join(out))
    return 0 if any_hit else 1


def cmd_grep(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="ad grep", description="Grouped compact search across code and logs")
    p.add_argument("pattern", nargs="?", help="regex or literal pattern (or comma-terms with --terms)")
    p.add_argument("paths", nargs="*", help="files or directories (default .)")
    p.add_argument("-F", "--fixed", action="store_true", help="literal match")
    p.add_argument("-i", "--ignore-case", action="store_true", help="case-insensitive")
    p.add_argument("-w", "--word", action="store_true", help="whole word")
    p.add_argument("-f", "--files", action="store_true", help="list matching files only (compact)")
    p.add_argument("-l", "--locations", action="store_true", help="file:line-ranges only")
    p.add_argument("-c", "--count", action="store_true", help="counts per file + total")
    p.add_argument("-C", "--context", type=int, default=0, metavar="N", help="merged context lines")
    p.add_argument("-S", "--symbols", action="store_true", help="group hits by enclosing function/class")
    p.add_argument("-n", "--limit", type=int, default=80, metavar="N", help="max shown hits globally (default 80)")
    p.add_argument("-p", "--per-file", type=int, default=0, metavar="N", help="max hits per file")
    p.add_argument("-W", "--width", type=int, default=160, metavar="N", help="clip matching lines to N chars")
    p.add_argument("-t", "--tail", action="store_true", help="show last N hits instead of first")
    p.add_argument("-g", "--glob", action="append", default=[], help="ripgrep glob filter")
    p.add_argument("--hidden", action="store_true", help="include hidden files")
    p.add_argument("--terms", metavar="A,B,C", help="count & sample multiple comma-separated literals in 1 pass")
    args = p.parse_args(argv)

    if args.terms:
        terms = [t for t in args.terms.split(",") if t]
        paths = ([args.pattern] if args.pattern else []) + args.paths
        return _multi_terms(terms, paths, args.ignore_case, args.tail, 1 if args.limit else 0, args.width, args.glob, args.hidden)

    if not args.pattern:
        raise AdeptError("pattern required", code=2)

    hits = _rg_search(
        args.pattern,
        args.paths,
        fixed=args.fixed,
        ignore_case=args.ignore_case,
        word=args.word,
        glob_patterns=args.glob,
        hidden=args.hidden,
    )
    if not hits:
        return 1

    total_files = len(hits)
    total_hits = sum(len(v) for v in hits.values())

    if args.files:
        out = f"{total_files} files ({total_hits} hits)\n" + format_paths(list(hits.keys()))
        print(emit_bounded(out, label=f"grep -f {args.pattern}"))
        return 0

    if args.count:
        rows = [f"{fp}\t{len(items)}" for fp, items in hits.items()]
        out = f"{total_hits} hits in {total_files} files\n" + "\n".join(rows[: args.limit or len(rows)])
        if args.limit and len(rows) > args.limit:
            out += f"\n... (+{len(rows) - args.limit} files)"
        print(emit_bounded(out, label=f"grep -c {args.pattern}"))
        return 0

    if args.locations:
        rows = [f"{fp}:{format_line_numbers(ln for ln, _ in items)}" for fp, items in hits.items()]
        out = f"{total_hits} hits in {total_files} files\n" + "\n".join(rows[: args.limit or len(rows)])
        print(emit_bounded(out, label=f"grep -l {args.pattern}"))
        return 0

    if args.symbols:
        from adept.cmds.code import extract_symbols

        out_lines = [f"{total_hits} hits in {total_files} files"]
        shown = 0
        for fp, items in hits.items():
            if shown >= args.limit:
                break
            try:
                src = read_text_file(fp)
                syms = extract_symbols(fp, src)
            except Exception:
                syms = []
            by_sym: OrderedDict[str, list[tuple[int, str]]] = OrderedDict()
            for ln, txt in items:
                enclosing = [s for s in syms if s["start"] <= ln <= s["end"]]
                if enclosing:
                    best = min(enclosing, key=lambda s: s["end"] - s["start"])
                    key = f"{best['name']} ({best['start']}-{best['end']})"
                else:
                    key = "<module>"
                by_sym.setdefault(key, []).append((ln, txt))
            out_lines.append(f"@{fp}")
            for sname, sitems in by_sym.items():
                lns = format_line_numbers(ln for ln, _ in sitems)
                out_lines.append(f"  {sname} [{lns}]")
                for ln, txt in sitems[: (args.per_file or 5)]:
                    if shown >= args.limit:
                        break
                    out_lines.append(f"    {ln}:{clip_line(txt.strip(), args.width)}")
                    shown += 1
        print(emit_bounded("\n".join(out_lines), label=f"grep -S {args.pattern}"))
        return 0

    # Cross-file lossless clustering when exact matching text repeats across 4+ files (no -C context)
    out_lines: list[str] = []
    full_lines: list[str] = []
    for fp, items in hits.items():
        full_lines.append(f"@{fp}")
        for ln, txt in items:
            full_lines.append(f"{ln}:{txt}")

    bulk_texts: set[str] = set()
    if args.context == 0:
        txt_files: OrderedDict[str, OrderedDict[str, list[int]]] = OrderedDict()
        for fp, items in hits.items():
            selected = items[-args.per_file :] if (args.per_file and args.tail) else (items[: args.per_file] if args.per_file else items)
            for ln, txt in selected:
                key = clip_line(txt.strip(), args.width)
                txt_files.setdefault(key, OrderedDict()).setdefault(fp, []).append(ln)
        for key, fp_map in txt_files.items():
            if len(fp_map) >= 4:
                bulk_texts.add(key)
                cnt = sum(len(v) for v in fp_map.values())
                out_lines.append(f"{key} [{cnt}x/{len(fp_map)}f]:")
                # Group files that share identical line-number sets using format_paths!
                by_lns: OrderedDict[str, list[str]] = OrderedDict()
                for fp, lns in fp_map.items():
                    by_lns.setdefault(format_line_numbers(lns), []).append(fp)
                for lns_str, fps in by_lns.items():
                    factored = format_paths(fps).replace("\n", " ; ")
                    out_lines.append(f"  {factored} :{lns_str}")

    shown = 0
    for fp, items in hits.items():
        selected = items[-args.per_file :] if (args.per_file and args.tail) else (items[: args.per_file] if args.per_file else items)
        if bulk_texts:
            selected = [(ln, txt) for ln, txt in selected if clip_line(txt.strip(), args.width) not in bulk_texts]
            if not selected:
                continue

        if args.limit and shown >= args.limit:
            continue
        out_lines.append(f"@{fp}")
        if args.context > 0 and fp != "<stdin>" and os.path.isfile(fp):
            file_lines = read_text_file(fp).splitlines()
            total_l = len(file_lines)
            hit_set = {ln for ln, _ in selected}
            windows: list[tuple[int, int]] = []
            for ln, _ in selected:
                windows.append((max(1, ln - args.context), min(total_l, ln + args.context)))
            merged: list[tuple[int, int]] = [windows[0]]
            for a, b in windows[1:]:
                pa, pb = merged[-1]
                if a <= pb + 1:
                    merged[-1] = (pa, max(pb, b))
                else:
                    merged.append((a, b))
            for a, b in merged:
                if args.limit and shown >= args.limit:
                    break
                win_hits = sorted(h for h in hit_set if a <= h <= b)
                out_lines.append(f"@@{a}-{b}:{','.join(map(str, win_hits))}")
                for cur in range(a, b + 1):
                    mark = ":" if cur in hit_set else "-"
                    out_lines.append(f"{cur}{mark}{clip_line(file_lines[cur - 1], args.width)}")
                    if cur in hit_set:
                        shown += 1
        else:
            by_txt: OrderedDict[str, list[int]] = OrderedDict()
            for ln, txt in selected:
                by_txt.setdefault(clip_line(txt.strip(), args.width), []).append(ln)
            for txt, lns in by_txt.items():
                if args.limit and shown >= args.limit:
                    break
                out_lines.append(f"{format_line_numbers(lns)}:{txt}")
                shown += 1

    if not bulk_texts and total_hits > shown:
        out_lines.append(f"... ({shown}/{total_hits} hits shown across {total_files} files)")
    rendered = "\n".join(out_lines)
    full_rendered = "\n".join(full_lines)
    print(emit_bounded(rendered, full_text=full_rendered, label=f"grep {args.pattern}"))
    return 0
