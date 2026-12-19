"""`ad batch` (multi-command execution in 1 process) & `ad peek` (lossless @id handle drilldown)."""

from __future__ import annotations

import argparse
import io
import json
import re
import shlex
import sys
from contextlib import redirect_stderr, redirect_stdout

from adept.cache import list_blobs, load_blob
from adept.core import AdeptError, clip_line, emit_bounded, format_bytes, parse_range_spec


def cmd_peek(argv: list[str]) -> int:
    """`ad peek @ID [RANGE | /PATTERN/]`: lossless drilldown into any cached output handle."""
    p = argparse.ArgumentParser(prog="ad peek", description="Inspect full cached output by @id handle without re-running")
    p.add_argument("handle", nargs="?", default="list", help="@id handle or 'list'")
    p.add_argument("selector", nargs="?", default="", help="line range (e.g. 50-120,-20) or /regex/")
    p.add_argument("-t", "--tail", type=int, default=0, help="last N lines")
    p.add_argument("-H", "--head", type=int, default=0, help="first N lines")
    p.add_argument("-C", "--context", type=int, default=2, help="context lines around /regex/ matches")
    p.add_argument("--raw", action="store_true", help="dump full raw output without truncation")
    args = p.parse_args(argv)

    if args.handle == "list":
        blobs = list_blobs(20)
        if not blobs:
            print("cache empty")
            return 0
        for b in blobs:
            print(f"@{b['id']}\t{b.get('lines', '?')}L\t{format_bytes(b.get('bytes', 0))}\t{b.get('meta', '')}")
        return 0

    text, meta = load_blob(args.handle)
    if args.raw:
        sys.stdout.write(text)
        return 0

    lines = text.splitlines()
    total = len(lines)
    sel = args.selector.strip()

    if sel.startswith("/") and len(sel) >= 2:
        pat = sel[1:-1] if sel.endswith("/") else sel[1:]
        rx = re.compile(pat, re.IGNORECASE)
        hits = [i for i, ln in enumerate(lines, 1) if rx.search(ln)]
        if not hits:
            return 1
        out = [f"@{meta.get('id')} {len(hits)} hits in {total}L"]
        shown_idx: set[int] = set()
        for h in hits[:40]:
            for j in range(max(1, h - args.context), min(total, h + args.context) + 1):
                if j not in shown_idx:
                    shown_idx.add(j)
                    mark = ":" if j == h else "-"
                    out.append(f"{j}{mark}{clip_line(lines[j - 1], 180)}")
        print("\n".join(out))
        return 0

    if args.tail > 0:
        sel = f"-{args.tail}"
    elif args.head > 0:
        sel = f"1-{args.head}"

    if sel:
        ranges = parse_range_spec(sel, total)
        out = [f"@{meta.get('id')} ({total}L | {meta.get('meta', '')})"]
        for a, b in ranges:
            for ln_no in range(a, b + 1):
                out.append(f"{ln_no}:{lines[ln_no - 1]}")
        print(emit_bounded("\n".join(out), limit_chars=12000, label=f"peek {args.handle}"))
        return 0

    # Default: head 25 + tail 25
    if total <= 60:
        print("\n".join(f"{i}:{l}" for i, l in enumerate(lines, 1)))
    else:
        head = [f"{i}:{lines[i - 1]}" for i in range(1, 26)]
        tail = [f"{i}:{lines[i - 1]}" for i in range(total - 24, total + 1)]
        print("\n".join([f"@{meta.get('id')} ({total}L | {meta.get('meta', '')})", *head, f"... ({total - 50}L omitted)", *tail]))
    return 0


def cmd_batch(argv: list[str]) -> int:
    """`ad batch CMD1 [ARGS] :: CMD2 [ARGS]`: run multiple ad commands in 1 process call."""
    p = argparse.ArgumentParser(prog="ad batch", description="Execute multiple ad commands separated by '::' in one call")
    p.add_argument("--json", action="store_true", help="emit JSON array of results")
    p.add_argument("-q", "--quiet-headers", action="store_true", help="minimal separators")
    p.add_argument("rest", nargs=argparse.REMAINDER, help="commands separated by '::'")
    args = p.parse_args(argv)

    from adept.cli import dispatch

    # Split args.rest on '::'
    groups: list[list[str]] = []
    cur: list[str] = []
    for tok in args.rest:
        if tok == "::":
            if cur:
                groups.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        groups.append(cur)

    if not groups:
        raise AdeptError("usage: ad batch map app.py :: status :: grep TODO src", code=2)

    # Normalize each group: support quoted single-string commands AND accidental leading `ad`/`adept`
    normalized_groups: list[list[str]] = []
    for grp in groups:
        if len(grp) == 1 and (" " in grp[0] or "\t" in grp[0]):
            try:
                grp = shlex.split(grp[0])
            except ValueError:
                pass
        if grp and grp[0] in ("ad", "adept"):
            grp = grp[1:]
        if grp:
            normalized_groups.append(grp)

    results = []
    overall_rc = 0
    for cmd_tokens in normalized_groups:
        buf_out = io.StringIO()
        buf_err = io.StringIO()
        with redirect_stdout(buf_out), redirect_stderr(buf_err):
            try:
                rc = dispatch(cmd_tokens)
            except SystemExit as exc:
                rc = int(exc.code) if isinstance(exc.code, int) else 1
            except AdeptError as exc:
                buf_err.write(exc.render() + "\n")
                rc = exc.code
        out_s = buf_out.getvalue().rstrip("\n")
        err_s = buf_err.getvalue().rstrip("\n")
        overall_rc = overall_rc or rc
        results.append({"cmd": " ".join(cmd_tokens), "rc": rc, "out": out_s, "err": err_s})

    if args.json:
        print(json.dumps(results, ensure_ascii=False, separators=(",", ":")))
        return overall_rc

    blocks: list[str] = []
    for r in results:
        hdr = f"$ {r['cmd']}" + (f" [rc={r['rc']}]" if r["rc"] else "")
        body = r["out"]
        if r["err"]:
            body = f"{body}\n{r['err']}" if body else r["err"]
        blocks.append(f"{hdr}\n{body}" if body else hdr)

    print(emit_bounded("\n".join(blocks), label="batch"))
    return overall_rc
