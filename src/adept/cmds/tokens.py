"""`ad tokens`: exact BPE token counter and Claude Code / Codex JSONL session comparator."""

from __future__ import annotations

import argparse
import json
import sys

from adept.core import AdeptError, read_text_file
from adept.formatters import format_table


def count_tokens(text: str, encoding: str = "o200k_base") -> tuple[int, str]:
    """Count tokens using tiktoken if available, else a calibrated BPE-approx fallback."""
    try:
        import tiktoken  # type: ignore

        enc = tiktoken.get_encoding(encoding)
        return len(enc.encode(text, disallowed_special=())), encoding
    except Exception:
        # Calibrated code/text approximation (~3.7 chars/token)
        return max(1, int(round(len(text) / 3.7))) if text else 0, "approx"


def _parse_session_jsonl(path: str) -> dict[str, int]:
    """Extract input, cached_input, uncached_input, output, and total tokens from Claude Code or Codex JSONL logs."""
    totals = {"input": 0, "cached": 0, "uncached": 0, "output": 0, "total": 0, "turns": 0}
    text = read_text_file(path)
    for ln in text.splitlines():
        if not ln.strip():
            continue
        try:
            obj = json.loads(ln)
        except json.JSONDecodeError:
            continue
        # Search recursively for usage dicts (handles Claude Code, Codex, OpenAI, Anthropic schemas)
        usage = None
        if isinstance(obj, dict):
            if "usage" in obj and isinstance(obj["usage"], dict):
                usage = obj["usage"]
            elif isinstance(obj.get("message"), dict) and isinstance(obj["message"].get("usage"), dict):
                usage = obj["message"]["usage"]
            elif isinstance(obj.get("payload"), dict) and isinstance(obj["payload"].get("info"), dict):
                info = obj["payload"]["info"]
                if isinstance(info.get("last_token_usage"), dict):
                    usage = info["last_token_usage"]
        if not usage:
            continue
        inp = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
        out = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
        cached = int(
            usage.get("cached_input_tokens")
            or usage.get("cache_read_input_tokens")
            or (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
            or 0
        )
        cache_create = int(usage.get("cache_creation_input_tokens") or 0)
        # Anthropic reports input_tokens as uncached only; OpenAI/Codex includes cached in input_tokens
        if "cache_read_input_tokens" in usage:
            uncached = inp + cache_create
            total_in = uncached + cached
        else:
            total_in = inp
            uncached = max(0, inp - cached)
        totals["input"] += total_in
        totals["cached"] += cached
        totals["uncached"] += uncached
        totals["output"] += out
        totals["total"] += total_in + out
        totals["turns"] += 1
    return totals


def cmd_tokens(argv: list[str]) -> int:
    """`ad tokens FILE...` or `ad tokens before.jsonl :: after.jsonl`."""
    p = argparse.ArgumentParser(prog="ad tokens", description="Count BPE tokens or compare agent session JSONL logs")
    p.add_argument("items", nargs="*", help="files (or '-' for stdin), or BEFORE... :: AFTER... to compare")
    p.add_argument("-e", "--encoding", default="o200k_base", help="tiktoken encoding (default o200k_base)")
    args = p.parse_args(argv)

    if "::" in args.items:
        sep = args.items.index("::")
        before_files = args.items[:sep]
        after_files = args.items[sep + 1 :]
        if not before_files or not after_files:
            raise AdeptError("usage: ad tokens before.jsonl :: after.jsonl", code=2)

        def _sum_group(paths: list[str]) -> dict[str, int]:
            agg = {"input": 0, "cached": 0, "uncached": 0, "output": 0, "total": 0, "turns": 0}
            for fp in paths:
                if fp.endswith(".jsonl"):
                    s = _parse_session_jsonl(fp)
                    for k in agg:
                        agg[k] += s[k]
                else:
                    n, _ = count_tokens(read_text_file(fp), args.encoding)
                    agg["total"] += n
                    agg["uncached"] += n
            return agg

        b = _sum_group(before_files)
        a = _sum_group(after_files)

        def _pct(old: int, new: int) -> str:
            if old == 0:
                return "-"
            diff = (new - old) / old * 100.0
            return f"{diff:+.1f}%"

        rows = [
            ["total", f"{b['total']:,}", f"{a['total']:,}", _pct(b["total"], a["total"])],
            ["uncached+out", f"{b['uncached'] + b['output']:,}", f"{a['uncached'] + a['output']:,}", _pct(b["uncached"] + b["output"], a["uncached"] + a["output"])],
            ["cached", f"{b['cached']:,}", f"{a['cached']:,}", _pct(b["cached"], a["cached"])],
            ["output", f"{b['output']:,}", f"{a['output']:,}", _pct(b["output"], a["output"])],
            ["turns", str(b["turns"]), str(a["turns"]), _pct(b["turns"], a["turns"])],
        ]
        print(format_table(["metric", "before", "after", "delta"], rows))
        return 0

    targets = args.items or ["-"]
    total = 0
    rows = []
    enc_used = args.encoding
    for t in targets:
        txt = sys.stdin.read() if t == "-" else read_text_file(t)
        n, enc_used = count_tokens(txt, args.encoding)
        total += n
        rows.append([t, f"{n:,}", f"{len(txt):,}", str(txt.count("\n") + (1 if txt else 0))])
    if len(rows) == 1:
        print(f"{rows[0][1]} tokens ({enc_used}) | {rows[0][2]} chars | {rows[0][3]}L")
    else:
        rows.append(["TOTAL", f"{total:,}", "-", "-"])
        print(format_table(["file", f"tokens({enc_used})", "chars", "lines"], rows))
    return 0
