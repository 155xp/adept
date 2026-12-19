"""`ad lint`: grouped-by-file, deduplicated linter & typechecker output (ruff, mypy, pyright, tsc, eslint, clippy)."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from collections import Counter, OrderedDict

from adept.core import clip_line, emit_bounded, run_cmd, strip_ansi

# Matches: path:line[:col]: [severity] [code] message
DIAG_RE = re.compile(
    r"^(?P<file>[^\s:(][^:(]*?)(?:\((?P<line2>\d+),(?P<col2>\d+)\)|:(?P<line>\d+)(?::(?P<col>\d+))?)\s*:\s*"
    r"(?:(?P<sev>error|warning|note|info)\s*:?\s*)?(?:(?P<code>[A-Z]{1,4}\d{2,5}|TS\d+|E\d+|W\d+|F\d+|\[[\w-]+\])\s*:?\s*)?(?P<msg>.+)$",
    re.IGNORECASE,
)


def compress_lint_output(tool: str, raw: str, rc: int) -> str:
    """Group diagnostics by file (printing each path once) + tally rule codes."""
    lines = [l.rstrip() for l in raw.splitlines() if l.strip()]
    if rc == 0 and not lines:
        return f"OK ({tool}): 0 issues"

    by_file: OrderedDict[str, list[tuple[str, str, str]]] = OrderedDict()
    code_counts: Counter[str] = Counter()
    unparsed: list[str] = []

    for ln in lines:
        m = DIAG_RE.match(ln)
        if m:
            fp = m.group("file").lstrip("./")
            line_no = m.group("line") or m.group("line2") or "?"
            code = (m.group("code") or "").strip("[]")
            msg = m.group("msg").strip()
            # Also pull trailing [rule-code] (mypy/ruff style)
            m_tail = re.search(r"\s+\[([A-Za-z0-9_-]+)\]$", msg)
            if not code and m_tail:
                code = m_tail.group(1)
                msg = msg[: m_tail.start()].strip()
            by_file.setdefault(fp, []).append((line_no, code, msg))
            if code:
                code_counts[code] += 1
        elif not ln.startswith(("Found ", "Success:", "All checks passed")):
            # Keep short non-diagnostic lines if few
            if not ln.startswith(("   |", "  -->", "   =", "help:")):
                unparsed.append(ln)

    total = sum(len(v) for v in by_file.values())
    if total == 0:
        if rc == 0:
            return f"OK ({tool}): 0 issues"
        return f"{tool} (rc={rc}):\n" + "\n".join(clip_line(l, 160) for l in lines[:30])

    top_rules = ", ".join(f"{c}({n})" for c, n in code_counts.most_common(6))
    header = f"{tool}: {total} issues in {len(by_file)} files" + (f" | {top_rules}" if top_rules else "")
    out = [header]

    # Cluster identical (code, msg) diagnostics that repeat across 4+ files
    msg_locs: OrderedDict[tuple[str, str], list[tuple[str, str]]] = OrderedDict()
    for fp, items in by_file.items():
        for line_no, code, msg in items:
            clean_msg = msg.removeprefix("[*] ").strip()
            msg_locs.setdefault((code, clean_msg), []).append((fp, line_no))

    from adept.formatters import format_paths

    bulk_keys = {k for k, locs in msg_locs.items() if len(locs) >= 4}
    for (code, msg), locs in msg_locs.items():
        if (code, msg) not in bulk_keys:
            continue
        cpart = f"[{code}] " if code else ""
        # Group files sharing the exact same line numbers using brace-factored paths!
        f_lns: OrderedDict[str, list[str]] = OrderedDict()
        for fp, ln in locs:
            f_lns.setdefault(fp, []).append(ln)
        by_ln_sig: OrderedDict[str, list[str]] = OrderedDict()
        for fp, lns in f_lns.items():
            by_ln_sig.setdefault(",".join(lns), []).append(fp)
        out.append(f"{len(locs)}x {cpart}{clip_line(msg, 120)}")
        for ln_sig, fps in by_ln_sig.items():
            factored = format_paths(fps).replace("\n", " ; ")
            out.append(f"  {factored} :{ln_sig}")

    # When few non-bulk issues remain (<=5), include the exact source line inline to save a follow-up `read` turn!
    remaining_total = sum(
        sum(1 for _, code, msg in items if (code, msg.removeprefix("[*] ").strip()) not in bulk_keys)
        for items in by_file.values()
    )
    inline_src = 0 < remaining_total <= 5

    shown = 0
    for fp, items in by_file.items():
        rem = [(ln, code, msg) for ln, code, msg in items if (code, msg.removeprefix("[*] ").strip()) not in bulk_keys]
        if not rem:
            continue
        if shown >= 60:
            break
        src_lines: list[str] | None = None
        if inline_src and os.path.isfile(fp):
            try:
                with open(fp, encoding="utf-8", errors="replace") as fh:
                    src_lines = fh.read().splitlines()
            except OSError:
                src_lines = None
        out.append(f"@{fp} ({len(rem)})")
        for line_no, code, msg in rem[:15]:
            if shown >= 60:
                break
            cpart = f"[{code}] " if code else ""
            snip = ""
            if src_lines and line_no.isdigit():
                idx = int(line_no) - 1
                if 0 <= idx < len(src_lines):
                    snip = f" | {clip_line(src_lines[idx].strip(), 110)}"
            out.append(f"  {line_no}:{cpart}{clip_line(msg, 130)}{snip}")
            shown += 1
        if len(rem) > 15:
            out.append(f"  ... (+{len(rem) - 15} more in {fp})")
    return "\n".join(out)


def _find_ruff_exe() -> str | None:
    for cand in (
        os.path.join(".venv", "bin", "ruff"),
        os.path.join(os.path.dirname(sys.executable), "ruff"),
        shutil.which("ruff") or "",
    ):
        if cand and os.path.isfile(cand):
            return cand
    return None


def _detect_lint_cmd(extra: list[str]) -> tuple[str, list[str]]:
    ruff_exe = _find_ruff_exe()
    if ruff_exe:
        return "ruff", [ruff_exe, "check", "--output-format=concise", *extra]
    if os.path.exists("tsconfig.json") and shutil.which("npx"):
        return "tsc", ["npx", "tsc", "--noEmit", *extra]
    if os.path.exists("Cargo.toml") and shutil.which("cargo"):
        return "clippy", ["cargo", "clippy", "--message-format=short", *extra]
    if shutil.which("flake8"):
        return "flake8", ["flake8", *extra]
    return "mypy", ["mypy", *extra]


def cmd_lint(argv: list[str]) -> int:
    """`ad lint [ARGS...]`: run linter/typechecker with grouped, deduplicated diagnostics."""
    p = argparse.ArgumentParser(prog="ad lint", description="Compact grouped linter/typechecker wrapper")
    p.add_argument("--tool", choices=["auto", "ruff", "mypy", "pyright", "tsc", "eslint", "flake8", "clippy"], default="auto")
    args, extra = p.parse_known_args(argv)

    if extra and extra[0] == "--":
        extra = extra[1:]

    if args.tool == "auto":
        tool, cmd = _detect_lint_cmd(extra)
    elif args.tool == "ruff":
        exe = _find_ruff_exe() or "ruff"
        if extra and extra[0] == "check":
            extra = extra[1:]
        fmt = [] if any(a.startswith("--output-format") for a in extra) else ["--output-format=concise"]
        tool, cmd = "ruff", [exe, "check", *fmt, *extra]
    elif args.tool == "clippy":
        tool, cmd = "clippy", ["cargo", "clippy", "--message-format=short", *extra]
    elif args.tool == "tsc":
        tool, cmd = "tsc", ["npx", "tsc", "--noEmit", *extra]
    else:
        tool, cmd = args.tool, [args.tool, *extra]

    res = run_cmd(cmd, merge_stderr=True, timeout=180)
    raw = strip_ansi(res.stdout.decode("utf-8", errors="replace"))
    compact = compress_lint_output(tool, raw, res.returncode)
    print(emit_bounded(compact, full_text=raw, label=f"lint {tool}", force_cache=(res.returncode != 0)))
    return res.returncode
