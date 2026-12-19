"""File & repo navigation commands: `find`, `tree`, `ls`, `stat`, `wc`, `hash`, `md`, `ctx`."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import stat as stat_mod
import time
from pathlib import Path

from adept.core import AdeptError, clip_line, emit_bounded, format_bytes, read_text_file, run_cmd
from adept.formatters import format_paths, format_table

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "target", "dist", "build", ".pytest_cache", ".ruff_cache"}


def _list_repo_files(root: str = ".", hidden: bool = False) -> list[str]:
    if shutil.which("rg"):
        cmd = ["rg", "--files", "--no-config", "--sort=path"]
        if hidden:
            cmd.append("--hidden")
        res = run_cmd([*cmd, "--", root])
        if res.returncode in (0, 1):
            out = []
            for p in res.stdout.decode("utf-8", errors="replace").splitlines():
                out.append(p[2:] if p.startswith("./") else p)
            return out
    found: list[str] = []
    for dp, dns, fns in os.walk(root):
        dns[:] = sorted(d for d in dns if d not in SKIP_DIRS and (hidden or not d.startswith(".")))
        for fn in sorted(fns):
            if not hidden and fn.startswith("."):
                continue
            rel = os.path.relpath(os.path.join(dp, fn), root)
            found.append(rel)
    return found


def cmd_find(argv: list[str]) -> int:
    """`ad find`: prefix-factored compact file search."""
    p = argparse.ArgumentParser(prog="ad find", description="Find files with prefix-factored compact output")
    p.add_argument("pattern", nargs="?", default="", help="regex or glob substring to match path")
    p.add_argument("dir", nargs="?", default=".", help="search root")
    p.add_argument("-e", "--ext", default="", help="filter by extension (e.g. py or py,ts)")
    p.add_argument("-c", "--count", action="store_true", help="count only")
    p.add_argument("-t", "--newest", type=int, default=0, metavar="N", help="show N newest files")
    p.add_argument("-n", "--limit", type=int, default=120, help="max files (default 120)")
    p.add_argument("-s", "--skip", type=int, default=0, help="skip first N matches")
    p.add_argument("--raw", action="store_true", help="one path per line without factoring")
    p.add_argument("--hidden", action="store_true")
    args = p.parse_args(argv)

    files = _list_repo_files(args.dir, hidden=args.hidden)
    if args.ext:
        exts = {("." + e.lstrip(".")).lower() for e in args.ext.split(",") if e}
        files = [f for f in files if os.path.splitext(f)[1].lower() in exts]
    if args.pattern:
        try:
            rx = re.compile(args.pattern, re.IGNORECASE)
            files = [f for f in files if rx.search(f)]
        except re.error:
            pat = args.pattern.casefold()
            files = [f for f in files if pat in f.casefold()]

    total = len(files)
    if args.count:
        print(total)
        return 0 if total else 1
    if not files:
        return 1

    if args.newest > 0:
        with_mt: list[tuple[float, str]] = []
        for f in files:
            full = os.path.join(args.dir, f) if args.dir != "." and not os.path.exists(f) else f
            try:
                with_mt.append((os.stat(full).st_mtime, f))
            except OSError:
                continue
        with_mt.sort(reverse=True)
        files = [f for _, f in with_mt[: args.newest]]
        print("\n".join(files))
        return 0

    page = files[args.skip : args.skip + args.limit]
    header = f"{total} files" + (f" (showing {args.skip + 1}-{args.skip + len(page)})" if total > len(page) else "")
    body = format_paths(page, compact=not args.raw)
    print(emit_bounded(f"{header}\n{body}", full_text="\n".join(files), label=f"find {args.pattern}"))
    return 0


def cmd_tree(argv: list[str]) -> int:
    """`ad tree`: path-collapsed compact directory tree."""
    p = argparse.ArgumentParser(prog="ad tree", description="Compact directory tree collapsing single-child chains")
    p.add_argument("dir", nargs="?", default=".")
    p.add_argument("-d", "--depth", type=int, default=4, help="max depth (default 4)")
    p.add_argument("--hidden", action="store_true")
    p.add_argument("--files", action="store_true", help="include filenames (brace-grouped)")
    args = p.parse_args(argv)

    root = Path(args.dir)
    if not root.is_dir():
        raise AdeptError(f"not a directory: {args.dir}", code=2)

    lines: list[str] = []

    def walk_dir(cur: Path, depth: int, prefix: str) -> None:
        if depth > args.depth:
            return
        try:
            entries = sorted(cur.iterdir(), key=lambda x: (not x.is_dir(), x.name.casefold()))
        except OSError:
            return
        dirs = [e for e in entries if e.is_dir() and e.name not in SKIP_DIRS and (args.hidden or not e.name.startswith("."))]
        files = [e.name for e in entries if e.is_file() and (args.hidden or not e.name.startswith("."))]

        # Collapse single-child directory chains when no files exist at intermediate levels
        label_parts = [cur.name or str(cur)]
        while len(dirs) == 1 and not files and depth < args.depth:
            nxt = dirs[0]
            label_parts.append(nxt.name)
            cur = nxt
            depth += 1
            try:
                entries = sorted(cur.iterdir(), key=lambda x: (not x.is_dir(), x.name.casefold()))
            except OSError:
                break
            dirs = [e for e in entries if e.is_dir() and e.name not in SKIP_DIRS and (args.hidden or not e.name.startswith("."))]
            files = [e.name for e in entries if e.is_file() and (args.hidden or not e.name.startswith("."))]

        label = "/".join(label_parts) + "/"
        if args.files and files:
            from adept.formatters import _brace_compact_names

            lines.append(f"{prefix}{label} ({len(files)}): {clip_line(_brace_compact_names(files), 90)}")
        elif files:
            lines.append(f"{prefix}{label} ({len(files)}f)")
        else:
            lines.append(f"{prefix}{label}")
        for d in dirs:
            walk_dir(d, depth + 1, prefix + "  ")

    walk_dir(root, 0, "")
    print(emit_bounded("\n".join(lines), label=f"tree {args.dir}"))
    return 0


def cmd_ls(argv: list[str]) -> int:
    """`ad ls`: ultra-compact directory listing without repetitive owner/permission bloat."""
    p = argparse.ArgumentParser(prog="ad ls", description="Compact directory listing")
    p.add_argument("path", nargs="?", default=".")
    p.add_argument("-a", "--all", action="store_true", help="include dotfiles")
    p.add_argument("-l", "--long", action="store_true", help="include size, mode, age")
    p.add_argument("-t", "--time", action="store_true", help="sort newest first")
    p.add_argument("-n", "--limit", type=int, default=60)
    args = p.parse_args(argv)

    target = Path(args.path)
    if target.is_file():
        st = target.lstat()
        print(f"{target}\t{format_bytes(st.st_size)}\t{oct(st.st_mode & 0o7777)[2:]}")
        return 0
    if not target.is_dir():
        raise AdeptError(f"not found: {args.path}", code=1)

    entries = [e for e in target.iterdir() if args.all or not e.name.startswith(".")]
    if args.time:
        entries.sort(key=lambda e: e.lstat().st_mtime, reverse=True)
    else:
        entries.sort(key=lambda e: (not e.is_dir(), e.name.casefold()))

    total = len(entries)
    shown = entries[: args.limit]
    if not args.long:
        names = [e.name + ("/" if e.is_dir() else "") for e in shown]
        out = " ".join(names)
        if total > len(shown):
            out += f" ... (+{total - len(shown)})"
        print(out)
        return 0

    now = time.time()
    rows = []
    for e in shown:
        st = e.lstat()
        kind = "d" if stat_mod.S_ISDIR(st.st_mode) else ("l" if stat_mod.S_ISLNK(st.st_mode) else "-")
        age_s = max(0, int(now - st.st_mtime))
        age = f"{age_s}s" if age_s < 60 else (f"{age_s // 60}m" if age_s < 3600 else (f"{age_s // 3600}h" if age_s < 86400 else f"{age_s // 86400}d"))
        name = e.name + ("/" if kind == "d" else "")
        rows.append([name, kind, format_bytes(st.st_size), oct(st.st_mode & 0o777)[2:], age])
    out = format_table(["name", "t", "size", "mode", "age"], rows)
    if total > len(shown):
        out += f"\n... (+{total - len(shown)})"
    print(out)
    return 0


def cmd_stat(argv: list[str]) -> int:
    """`ad stat`: batch file size, lines, mode, sha256."""
    p = argparse.ArgumentParser(prog="ad stat", description="Compact batch file metadata")
    p.add_argument("files", nargs="+")
    p.add_argument("--hash", action="store_true", help="include sha256 prefix")
    args = p.parse_args(argv)
    rows = []
    headers = ["file", "size", "lines", "mode"] + (["sha256"] if args.hash else [])
    for fp in args.files:
        path = Path(fp)
        if not path.exists():
            raise AdeptError(f"not found: {fp}", code=1)
        st = path.lstat()
        lines_n = "-"
        digest = "-"
        if path.is_file():
            data = path.read_bytes()
            lines_n = str(data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0))
            if args.hash:
                digest = hashlib.sha256(data).hexdigest()[:12]
        row = [fp, format_bytes(st.st_size), lines_n, oct(st.st_mode & 0o7777)[2:]]
        if args.hash:
            row.append(digest)
        rows.append(row)
    print(format_table(headers, rows))
    return 0


def cmd_wc(argv: list[str]) -> int:
    """`ad wc`: compact batch line/byte counts."""
    p = argparse.ArgumentParser(prog="ad wc", description="Count lines and bytes across files")
    p.add_argument("files", nargs="+")
    args = p.parse_args(argv)
    total_l = total_b = 0
    rows = []
    for fp in args.files:
        data = Path(fp).read_bytes()
        ln = data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
        total_l += ln
        total_b += len(data)
        rows.append([fp, str(ln), format_bytes(len(data))])
    if len(rows) > 1:
        rows.append(["TOTAL", str(total_l), format_bytes(total_b)])
    print(format_table(["file", "lines", "size"], rows))
    return 0


def cmd_hash(argv: list[str]) -> int:
    """`ad hash`: SHA-256 digests for files."""
    p = argparse.ArgumentParser(prog="ad hash", description="SHA-256 hash of files")
    p.add_argument("files", nargs="+")
    p.add_argument("--algo", default="sha256", choices=["sha256", "md5", "sha1"])
    args = p.parse_args(argv)
    for fp in args.files:
        h = hashlib.new(args.algo, Path(fp).read_bytes()).hexdigest()
        print(f"{h}\t{fp}" if len(args.files) > 1 else h)
    return 0


def cmd_md(argv: list[str]) -> int:
    """`ad md`: Markdown outline or exact heading/section extraction."""
    p = argparse.ArgumentParser(prog="ad md", description="List Markdown headings or extract sections")
    p.add_argument("file", help="Markdown file")
    p.add_argument("headings", nargs="*", help="heading titles or substrings to extract")
    args = p.parse_args(argv)

    lines = read_text_file(args.file).splitlines()
    hdr_re = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
    sections: list[dict] = []
    in_fence = False
    for idx, line in enumerate(lines, 1):
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = hdr_re.match(line)
        if m:
            sections.append({"level": len(m.group(1)), "title": m.group(2), "start": idx, "end": len(lines)})
    for i, s in enumerate(sections):
        for nxt in sections[i + 1 :]:
            if nxt["level"] <= s["level"]:
                s["end"] = nxt["start"] - 1
                break

    if not args.headings:
        out = [f"{s['start']}-{s['end']} {'#' * s['level']} {s['title']}" for s in sections]
        print("\n".join(out))
        return 0 if out else 1

    blocks: list[str] = []
    for query in args.headings:
        q = query.casefold()
        exact = [s for s in sections if s["title"].casefold() == q]
        matched = exact or [s for s in sections if q in s["title"].casefold()]
        if not matched:
            raise AdeptError(f"heading not found: {query}", code=1)
        for s in matched:
            blocks.append(f"@@{args.file}:{s['start']}-{s['end']}")
            blocks.extend(lines[s["start"] - 1 : s["end"]])
    print(emit_bounded("\n".join(blocks), label=f"md {args.file}"))
    return 0


def cmd_ctx(argv: list[str]) -> int:
    """`ad ctx`: one-shot project/task context packer (git status + tree + ranked files + outlines)."""
    p = argparse.ArgumentParser(prog="ad ctx", description="Pack relevant repo context for a task in 1 call")
    p.add_argument("terms", nargs="*", help="task keywords or module names")
    p.add_argument("-d", "--dir", default=".")
    p.add_argument("-n", "--limit", type=int, default=6, help="max top files to outline (default 6)")
    p.add_argument("-b", "--budget", type=int, default=4200, help="character budget (default 4200)")
    args = p.parse_args(argv)

    from adept.cmds.code import extract_symbols

    parts: list[str] = []

    # 1. Brief git summary if inside a git repo
    g_branch = run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=args.dir)
    if g_branch.returncode == 0:
        branch = g_branch.stdout.decode().strip()
        g_st = run_cmd(["git", "status", "--short"], cwd=args.dir)
        dirty = [ln for ln in g_st.stdout.decode("utf-8", errors="replace").splitlines() if ln.strip()]
        parts.append(f"git:{branch} dirty:{len(dirty)}")
        if dirty:
            parts.extend(" " + ln for ln in dirty[:15])

    # 2. Compact file list (collapse large docs/examples/asset dirs on big repos so core source stays visible)
    files = _list_repo_files(args.dir)
    keywords = [t.casefold() for t in args.terms if len(t) >= 2]
    parts.append(f"files ({len(files)}):")
    if len(files) > 35 and not keywords:
        by_top: dict[str, list[str]] = {}
        for fp in files:
            top = fp.split("/", 1)[0] if "/" in fp else ""
            by_top.setdefault(top, []).append(fp)
        collapsed_notes: list[str] = []
        shown_files: list[str] = []
        for top, grp in by_top.items():
            if top in {"docs", "doc", "examples", "example", "fixtures", "assets", "scripts", "benchmarks"} and len(grp) > 6:
                collapsed_notes.append(f"{top}/ ({len(grp)} files)")
            else:
                shown_files.extend(grp)
        if shown_files:
            parts.append(format_paths(shown_files[:60]))
        if collapsed_notes:
            parts.append("dirs: " + " ; ".join(collapsed_notes))
    else:
        parts.append(format_paths(files[:60]))

    # 3. Rank files by keyword relevance (path + content match)
    scored: list[tuple[int, str]] = []
    for fp in files:
        score = 0
        fp_cf = fp.casefold()
        for kw in keywords:
            if kw in fp_cf:
                score += 10
        full = os.path.join(args.dir, fp) if args.dir != "." else fp
        if keywords and os.path.isfile(full) and os.path.getsize(full) < 200_000:
            try:
                txt = read_text_file(full).casefold()
                for kw in keywords:
                    c = txt.count(kw)
                    if c:
                        score += min(c, 10)
            except Exception:
                pass
        elif not keywords:
            # Prefer core source files (src/, lib/, app/, pkg/) over docs/examples/tests
            if os.path.splitext(fp)[1].lower() in {".py", ".ts", ".tsx", ".js", ".go", ".rs", ".c", ".cpp", ".java"}:
                score += 5
                top = fp.split("/", 1)[0] if "/" in fp else ""
                if top in {"src", "lib", "app", "pkg", "cmd", "internal"}:
                    score += 10
                elif top in {"docs", "doc", "examples", "example", "tests", "test", "benchmarks"}:
                    score -= 3
        if score > 0:
            scored.append((score, fp))

    scored.sort(key=lambda x: (-x[0], len(x[1]), x[1]))
    top_files = [fp for _, fp in scored[: args.limit]]

    if top_files:
        parts.append("outlines:")
        for fp in top_files:
            full = os.path.join(args.dir, fp) if args.dir != "." else fp
            try:
                syms = extract_symbols(full)
            except Exception:
                syms = []
            if syms:
                parts.append(f"@{fp}")
                for s in syms[:14]:
                    pad = "  " * s["depth"]
                    parts.append(f"{pad}{s['start']}-{s['end']} {s['sig']}")

    out = "\n".join(parts)
    print(emit_bounded(out, limit_chars=args.budget, label="ctx " + " ".join(args.terms)))
    return 0
