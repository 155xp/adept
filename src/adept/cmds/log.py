"""`ad log`: template-masked log clustering, multi-language traceback extraction, error timeline, and edge peek."""

from __future__ import annotations

import argparse
import os
import re

from adept.core import clip_line, emit_bounded, read_lines_file, strip_ansi
from adept.formatters import fold_log_lines

PY_TB_HEADER = "Traceback (most recent call last):"
PY_FRAME_RE = re.compile(r'^\s+File "(.+?)", line (\d+)(?:, in (.+))?$')
PY_ERR_RE = re.compile(r"^[A-Za-z_][\w.]*(?:Error|Exception|Warning|Exit|Interrupt|Failure)(?::.*)?$")
JS_FRAME_RE = re.compile(r"^\s+at\s+(?:(.+?)\s+\()?(.+?):(\d+):(\d+)\)?$")
GO_PANIC_RE = re.compile(r"^panic:\s+(.+)$")
RUST_PANIC_RE = re.compile(r"^thread '.*?' panicked at (.+?):(\d+):(\d+):")


def extract_tracebacks(lines: list[str]) -> list[dict]:
    """Extract Python, JS/Node, Go, and Rust tracebacks/panics with exact file:line and message."""
    tbs: list[dict] = []
    i = 0
    n = len(lines)
    while i < n:
        ln = lines[i]
        # Python traceback
        if PY_TB_HEADER in ln:
            frames = []
            j = i + 1
            err_line = ""
            while j < n:
                cur = lines[j]
                m = PY_FRAME_RE.match(cur)
                if m:
                    stmt = lines[j + 1].strip() if j + 1 < n and lines[j + 1].startswith("    ") else ""
                    frames.append((m.group(1), int(m.group(2)), m.group(3) or "", stmt))
                    j += 2 if stmt else 1
                    continue
                if cur.startswith("    ") or cur.startswith("  ") and "~" in cur:
                    j += 1
                    continue
                if cur.strip():
                    err_line = cur.strip()
                    j += 1
                break
            if frames or err_line:
                # Capture immediately preceding ERROR/WARN lines (up to 5 lines before traceback)
                pre_errs: list[tuple[int, str]] = []
                for k in range(max(0, i - 5), i):
                    if re.search(r"\b(?:ERROR|CRITICAL|FATAL|WARN(?:ING)?|FAIL)\b", lines[k], re.IGNORECASE):
                        pre_errs.append((k + 1, lines[k].strip()))
                tbs.append({"lang": "python", "line": i + 1, "frames": frames, "error": err_line, "pre_errs": pre_errs})
            i = j
            continue
        # Go panic
        m_go = GO_PANIC_RE.match(ln)
        if m_go:
            frames = []
            j = i + 1
            while j < min(n, i + 30):
                fm = re.match(r"^\s+(.+\.go):(\d+)", lines[j])
                if fm:
                    frames.append((fm.group(1), int(fm.group(2)), "", ""))
                elif not lines[j].strip() and frames:
                    break
                j += 1
            tbs.append({"lang": "go", "line": i + 1, "frames": frames, "error": f"panic: {m_go.group(1)}"})
            i = j
            continue
        # Rust panic
        m_rs = RUST_PANIC_RE.match(ln)
        if m_rs:
            msg = lines[i + 1].strip() if i + 1 < n else ""
            tbs.append({"lang": "rust", "line": i + 1, "frames": [(m_rs.group(1), int(m_rs.group(2)), "", "")], "error": msg or ln.strip()})
            i += 2
            continue
        # Node/JS error followed by "    at ..."
        if i + 1 < n and JS_FRAME_RE.match(lines[i + 1]) and ("Error:" in ln or "Exception:" in ln):
            frames = []
            j = i + 1
            while j < n:
                jm = JS_FRAME_RE.match(lines[j])
                if not jm:
                    break
                frames.append((jm.group(2), int(jm.group(3)), jm.group(1) or "", ""))
                j += 1
            tbs.append({"lang": "js", "line": i + 1, "frames": frames, "error": ln.strip()})
            i = j
            continue
        i += 1
    return tbs


def _format_traceback(tb: dict) -> str:
    cwd = os.getcwd().rstrip(os.sep) + os.sep
    frames = tb["frames"]
    # Prefer innermost workspace frame + innermost overall frame
    parts = [f"L{tb['line']} [{tb['lang']}] {clip_line(tb['error'], 200)}"]
    if frames:
        ws = [f for f in frames if not any(x in f[0] for x in ("site-packages", "node_modules", "/usr/lib/", "<frozen"))]
        chosen = ws[-2:] if ws else frames[-2:]
        if frames[-1] not in chosen:
            chosen.append(frames[-1])
        for path, ln, fn, stmt in chosen:
            rel = os.path.relpath(path) if path.startswith(cwd) else path
            loc = f"{rel}:{ln}" + (f" in {fn}" if fn else "")
            if stmt:
                parts.append(f"  {loc} | {clip_line(stmt, 120)}")
            else:
                parts.append(f"  {loc}")
    pre_errs = tb.get("pre_errs") or []
    if pre_errs:
        first_ln, first_txt = pre_errs[0]
        last_ln = pre_errs[-1][0]
        rng = f"L{first_ln}" if len(pre_errs) == 1 else f"{len(pre_errs)}x L{first_ln}-{last_ln}"
        parts.append(f"  prev err ({rng}): {clip_line(first_txt, 160)}")
    return "\n".join(parts)


def cmd_log(argv: list[str]) -> int:
    """`ad log`: compress noisy logs via template clustering, extract tracebacks, or peek edges."""
    p = argparse.ArgumentParser(prog="ad log", description="Smart log clustering, traceback extraction, and edge peek")
    p.add_argument("file", nargs="?", default="-", help="log file (.gz supported) or '-' for stdin")
    p.add_argument("--tb", action="store_true", help="extract tracebacks/panics only (last by default, --all for all)")
    p.add_argument("--all", action="store_true", help="with --tb, show all tracebacks instead of just the last")
    p.add_argument("--errors", action="store_true", help="show only ERROR/WARN/CRITICAL/FAIL lines (deduplicated)")
    p.add_argument("--edges", type=int, default=0, metavar="N", help="peek N head + N tail lines")
    p.add_argument("--exact", action="store_true", help="fold exact duplicates only (disable template masking)")
    p.add_argument("-n", "--limit", type=int, default=60, help="max template groups (default 60)")
    p.add_argument("-W", "--width", type=int, default=240, help="clip line width (default 240)")
    args = p.parse_args(argv)

    raw_lines = [strip_ansi(l) for l in read_lines_file(args.file)]
    # Auto-detect JSONL structured logs (e.g. {"ts":..., "level":"ERROR", "msg":...})
    sample_nonempty = [l.strip() for l in raw_lines[:10] if l.strip()]
    if sample_nonempty and all(s.startswith("{") and s.endswith("}") for s in sample_nonempty):
        import json as _json

        flat_lines: list[str] = []
        for raw in raw_lines:
            s = raw.strip()
            if not s:
                continue
            try:
                obj = _json.loads(s)
            except Exception:
                flat_lines.append(raw)
                continue
            if not isinstance(obj, dict):
                flat_lines.append(raw)
                continue
            ts = obj.get("ts") or obj.get("timestamp") or obj.get("time") or ""
            lvl = obj.get("level") or obj.get("severity") or obj.get("lvl") or ""
            msg = obj.get("msg") or obj.get("message") or obj.get("event") or ""
            err = obj.get("error") or obj.get("err") or obj.get("traceback") or ""
            extras = [
                f"{k}={v}"
                for k, v in obj.items()
                if k not in ("ts", "timestamp", "time", "level", "severity", "lvl", "msg", "message", "event", "error", "err", "traceback")
                and v is not None
            ]
            line_txt = " ".join(str(x) for x in (ts, str(lvl).upper() if lvl else "", msg, " ".join(extras[:8])) if x)
            if isinstance(err, str) and err:
                err_lines = err.splitlines()
                embedded_tbs = extract_tracebacks(err_lines)
                if embedded_tbs:
                    tb = embedded_tbs[-1]
                    loc_s = ""
                    if tb["frames"]:
                        p_f, ln_f, fn_f, _ = tb["frames"][-1]
                        loc_s = f" @ {p_f}:{ln_f}" + (f"({fn_f})" if fn_f else "")
                    line_txt += f" | {clip_line(tb['error'], 120)}{loc_s}"
                else:
                    line_txt += f" | {clip_line(err_lines[-1].strip(), 120)}"
            flat_lines.append(line_txt)
        raw_lines = flat_lines

    full_text = "\n".join(raw_lines)

    if args.edges > 0:
        n = args.edges
        total = len(raw_lines)
        if total <= n * 2 + 1:
            out = "\n".join(f"{i}:{clip_line(l, args.width)}" for i, l in enumerate(raw_lines, 1))
        else:
            head = [f"{i}:{clip_line(raw_lines[i - 1], args.width)}" for i in range(1, n + 1)]
            tail = [f"{i}:{clip_line(raw_lines[i - 1], args.width)}" for i in range(total - n + 1, total + 1)]
            out = "\n".join([*head, f"... {n + 1}-{total - n} ({total - 2 * n}L omitted)", *tail])
        print(emit_bounded(out, full_text=full_text, label=f"log --edges {args.file}"))
        return 0

    if args.tb:
        tbs = extract_tracebacks(raw_lines)
        if not tbs:
            return 1
        selected = tbs if args.all else [tbs[-1]]
        out = "\n".join(_format_traceback(tb) for tb in selected)
        if not args.all and len(tbs) > 1:
            out = f"({len(tbs)} tracebacks; showing last)\n{out}"
        print(emit_bounded(out, full_text=full_text, label=f"log --tb {args.file}"))
        return 0

    if args.errors:
        err_rx = re.compile(r"\b(?:ERROR|WARN(?:ING)?|CRITICAL|FATAL|PANIC|FAIL(?:ED|URE)?|Exception|Traceback)\b", re.IGNORECASE)
        filtered = [ln for ln in raw_lines if err_rx.search(ln)]
        if not filtered:
            print(f"0 error/warn lines in {len(raw_lines)}L")
            return 1
        folded, stats = fold_log_lines(filtered, template_mode=not args.exact, max_groups=args.limit, width=args.width)
        hdr = f"{len(filtered)} error/warn lines -> {stats['groups']} groups (of {len(raw_lines)}L)"
        print(emit_bounded(f"{hdr}\n{folded}", full_text=full_text, label=f"log --errors {args.file}"))
        return 0

    # Default: template-masked log folding + automatic trailing traceback highlight
    folded, stats = fold_log_lines(raw_lines, template_mode=not args.exact, max_groups=args.limit, width=args.width)
    tbs = extract_tracebacks(raw_lines)
    parts = [f"{stats['total']}L -> {stats['groups']} templates ({stats['errors']} err lines)"]
    if folded:
        parts.append(folded)
    if tbs:
        parts.append(f"--- last traceback ({len(tbs)} total) ---")
        parts.append(_format_traceback(tbs[-1]))
    print(emit_bounded("\n".join(parts), full_text=full_text, label=f"log {args.file}"))
    return 0
