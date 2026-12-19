"""`ad edit`: surgical verified file edit + instant syntax check + optional `--check CMD` in one turn."""

from __future__ import annotations

import argparse
import ast
import difflib
import json
import os
import shlex
import sys
from pathlib import Path

from adept.core import AdeptError, emit_bounded, read_text_file, run_cmd, strip_ansi
from adept.formatters import compact_unified_diff


def _syntax_check(path: str, content: str) -> str | None:
    ext = os.path.splitext(path)[1].lower()
    if ext == ".py":
        try:
            ast.parse(content, filename=path)
        except SyntaxError as exc:
            return f"SyntaxError {path}:{exc.lineno}: {exc.msg}"
    elif ext == ".json":
        try:
            json.loads(content)
        except json.JSONDecodeError as exc:
            return f"JSONError {path}:{exc.lineno}: {exc.msg}"
    elif ext == ".toml":
        try:
            import tomllib

            tomllib.loads(content)
        except Exception as exc:
            return f"TOMLError {path}: {exc}"
    return None


def cmd_edit(argv: list[str]) -> int:
    """`ad edit FILE`: exact replace, line-range replace/delete/insert, auto syntax check, optional --check."""
    p = argparse.ArgumentParser(prog="ad edit", description="Surgical verified edit with instant syntax check")
    p.add_argument("file", help="target file path")
    p.add_argument("-o", "--old", action="append", default=[], help="exact substring to replace (repeatable)")
    p.add_argument("-n", "--new", action="append", default=[], help="replacement text (repeatable, or '-' for stdin)")
    p.add_argument("-a", "--all", action="store_true", help="replace all occurrences (default: require unique match)")
    p.add_argument("-L", "--lines", metavar="START-END", help="replace inclusive 1-based line range with --new")
    p.add_argument("--insert", type=int, metavar="LINE", help="insert --new before 1-based LINE (0=append)")
    p.add_argument("--dry-run", action="store_true", help="preview diff without writing")
    p.add_argument("-v", "--diff", action="store_true", help="print compact diff hunk after writing (default: 1-line receipt)")
    p.add_argument("--no-syntax", action="store_true", help="skip automatic syntax check")
    p.add_argument("--check", metavar="CMD", help="run verification command after edit (compact output)")
    args = p.parse_args(argv)

    original = read_text_file(args.file)
    new_list = [sys.stdin.read() if n == "-" else n for n in args.new]
    new_text = new_list[0] if new_list else ""

    if args.old:
        if len(new_list) > len(args.old):
            raise AdeptError("more --new than --old arguments", code=2)
        updated = original
        for i, old_s in enumerate(args.old):
            rep_s = new_list[i] if i < len(new_list) else ""
            count = updated.count(old_s)
            if count == 0:
                raise AdeptError(f"target text #{i + 1} not found in {args.file}", code=1)
            if count > 1 and not args.all:
                raise AdeptError(f"target #{i + 1} matched {count} times in {args.file} (use --all or more context)", code=2)
            updated = updated.replace(old_s, rep_s) if args.all else updated.replace(old_s, rep_s, 1)
    elif args.lines:
        parts = args.lines.split("-")
        a = int(parts[0])
        b = int(parts[1]) if len(parts) > 1 else a
        orig_lines = original.splitlines(keepends=True)
        if a < 1 or b < a or b > len(orig_lines):
            raise AdeptError(f"range {args.lines} out of bounds ({len(orig_lines)}L)", code=2)
        ins = new_text.splitlines(keepends=True)
        if ins and not ins[-1].endswith("\n"):
            ins[-1] += "\n"
        updated = "".join([*orig_lines[: a - 1], *ins, *orig_lines[b:]])
    elif args.insert is not None:
        orig_lines = original.splitlines(keepends=True)
        ins = new_text.splitlines(keepends=True)
        if ins and not ins[-1].endswith("\n"):
            ins[-1] += "\n"
        if args.insert <= 0 or args.insert > len(orig_lines):
            if orig_lines and not orig_lines[-1].endswith("\n"):
                orig_lines[-1] += "\n"
            updated = "".join([*orig_lines, *ins])
        else:
            updated = "".join([*orig_lines[: args.insert - 1], *ins, *orig_lines[args.insert - 1 :]])
    else:
        raise AdeptError("specify --old, --lines, or --insert", code=2)

    if not args.no_syntax:
        syn_err = _syntax_check(args.file, updated)
        if syn_err:
            raise AdeptError(f"aborted (syntax error): {syn_err}", code=2)

    diff = "\n".join(
        difflib.unified_diff(
            original.splitlines(),
            updated.splitlines(),
            fromfile=f"a/{args.file}",
            tofile=f"b/{args.file}",
            n=1,
            lineterm="",
        )
    )
    if not diff:
        print(f"unchanged: {args.file}")
        return 0

    if args.dry_run:
        print("DRY RUN:\n" + compact_unified_diff(diff))
        return 0

    Path(args.file).write_text(updated, encoding="utf-8")
    # Compute ultra-compact 1-line receipt (changed line count + hunk anchors) unless --diff requested
    added = sum(1 for ln in diff.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff.splitlines() if ln.startswith("-") and not ln.startswith("---"))
    import re as _re

    hunk_lns = _re.findall(r"^@@ -\d+(?:,\d+)? \+(\d+)", diff, _re.MULTILINE)
    loc_s = " L" + ",".join(hunk_lns) if hunk_lns else ""
    out = [f"edited {args.file}{loc_s} (+{added}/-{removed})"]
    if args.diff:
        out.append(compact_unified_diff(diff))

    rc = 0
    if args.check:
        from adept.cmds.run import compress_command_output

        cmd_argv = shlex.split(args.check)
        res = run_cmd(cmd_argv, merge_stderr=True)
        rc = res.returncode
        raw = strip_ansi(res.stdout.decode("utf-8", errors="replace"))
        out.append(f"--- check ({'PASS' if rc == 0 else f'FAIL rc={rc}'}) ---")
        out.append(compress_command_output(cmd_argv, raw, rc))

    print(emit_bounded("\n".join(out), label=f"edit {args.file}"))
    return rc
