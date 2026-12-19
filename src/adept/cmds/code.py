"""`ad map` & `ad sym`: zero-dependency multi-language AST/structural outlines, symbol lookup, callers & git-diff."""

from __future__ import annotations

import argparse
import ast
import difflib
import os
import re
import shutil
from collections import OrderedDict
from typing import Any

from adept.core import AdeptError, clip_line, emit_bounded, read_text_file, run_cmd
from adept.formatters import format_line_numbers

EXT_LANG: dict[str, str] = {
    ".py": "python", ".pyi": "python",
    ".js": "js", ".jsx": "js", ".mjs": "js", ".cjs": "js",
    ".ts": "ts", ".tsx": "ts", ".mts": "ts", ".cts": "ts",
    ".rs": "rust",
    ".go": "go",
    ".c": "c", ".h": "c", ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp", ".hpp": "cpp",
    ".java": "java", ".kt": "java", ".cs": "csharp",
    ".rb": "ruby",
    ".sh": "bash", ".bash": "bash", ".zsh": "bash",
    ".md": "markdown",
    ".sql": "sql",
}

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "target", "dist", "build"}


def _compact_sig(sig: str, is_method: bool = False, max_len: int = 120) -> str:
    if is_method:
        sig = re.sub(r"\(self,\s*", "(", sig)
        sig = sig.replace("(self)", "()")
    sig = sig.replace(": ", ":").replace(" = ", "=").replace(" -> ", "->")
    if len(sig) > max_len and "(" in sig and ")" in sig:
        lpar = sig.find("(")
        rpar = sig.rfind(")")
        head = sig[: lpar + 1]
        args_str = sig[lpar + 1 : rpar]
        tail = sig[rpar:]
        # Split top-level args respecting brackets
        parts: list[str] = []
        depth = 0
        start = 0
        for i, ch in enumerate(args_str):
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth = max(0, depth - 1)
            elif ch == "," and depth == 0:
                parts.append(args_str[start:i].strip())
                start = i + 1
        if args_str[start:].strip():
            parts.append(args_str[start:].strip())
        budget = max(30, max_len - len(head) - len(tail) - 12)
        kept: list[str] = []
        used = 0
        for p_item in parts:
            add = len(p_item) + (2 if kept else 0)
            if kept and used + add > budget:
                break
            kept.append(p_item)
            used += add
        rem = len(parts) - len(kept)
        if rem > 0:
            sig = f"{head}{', '.join(kept)}, ...+{rem}{tail}"
        else:
            sig = clip_line(sig, max_len)
    return sig


def _py_sig(node: ast.AST, is_method: bool = False) -> str:
    if isinstance(node, ast.ClassDef):
        bases = ",".join(ast.unparse(b) for b in node.bases) if node.bases else ""
        return f"class {node.name}({bases})" if bases else f"class {node.name}"
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        prefix = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
        args = ast.unparse(node.args)
        ret = f"->{ast.unparse(node.returns)}" if node.returns else ""
        return _compact_sig(f"{prefix}{node.name}({args}){ret}", is_method=is_method)
    return ""


def _extract_python(source: str) -> list[dict[str, Any]]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return _extract_regex(source, "python")
    symbols: list[dict[str, Any]] = []

    def visit(body: list[ast.stmt], parent: str = "", depth: int = 0) -> None:
        for node in body:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                qname = f"{parent}.{node.name}" if parent else node.name
                start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                end = getattr(node, "end_lineno", node.lineno) or node.lineno
                kind = "class" if isinstance(node, ast.ClassDef) else "fn"
                sig = _py_sig(node, is_method=(depth > 0))
                doc = ast.get_docstring(node, clean=True) or ""
                first_doc = doc.splitlines()[0].strip() if doc else ""
                symbols.append(
                    {
                        "name": qname,
                        "short": node.name,
                        "kind": kind,
                        "start": start,
                        "end": end,
                        "sig": sig,
                        "doc": first_doc[:80],
                        "depth": depth,
                    }
                )
                if isinstance(node, ast.ClassDef):
                    visit(node.body, qname, depth + 1)

    visit(tree.body)
    return symbols


# Regex patterns for brace/indent languages when tree-sitter is absent
_LANG_DECL_RES: dict[str, list[tuple[str, re.Pattern[str]]]] = {
    "js": [
        ("class", re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)")),
        ("fn", re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s*\*?\s+([A-Za-z_$][\w$]*)\s*\(")),
        ("fn", re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>")),
        ("iface", re.compile(r"^\s*(?:export\s+)?(?:interface|type)\s+([A-Za-z_$][\w$]*)")),
        ("method", re.compile(r"^[ \t]+(?:(?:public|private|protected|static|readonly|override|abstract|async|get|set)\s+)*([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*\([^)]*\)\s*(?::[^{=]+)?\{")),
    ],
    "rust": [
        ("struct", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait|union)\s+([A-Za-z_]\w*)")),
        ("impl", re.compile(r"^\s*impl(?:<[^>]*>)?\s+(?:[A-Za-z_][\w:<>]*\s+for\s+)?([A-Za-z_]\w*)")),
        ("fn", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?(?:const\s+)?fn\s+([A-Za-z_]\w*)")),
        ("mod", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_]\w*)")),
    ],
    "go": [
        ("type", re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b")),
        ("fn", re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*\(")),
    ],
    "c": [
        ("struct", re.compile(r"^\s*(?:typedef\s+)?(?:struct|enum|union|class)\s+([A-Za-z_]\w*)")),
        ("fn", re.compile(r"^(?:[A-Za-z_][\w\s\*&:<>,]*?)\s+([A-Za-z_]\w*)\s*\([^;]*\)\s*(?:const\s*)?\{?\s*$")),
    ],
    "java": [
        ("class", re.compile(r"^\s*(?:public|private|protected|internal|abstract|final|static|sealed|data|\s)*(?:class|interface|enum|record)\s+([A-Za-z_]\w*)")),
        ("fn", re.compile(r"^\s*(?:public|private|protected|internal|static|final|async|override|virtual|synchronized|\s)+(?:[\w<>\[\],\?\s]+)\s+([A-Za-z_]\w*)\s*\([^;]*$")),
    ],
    "ruby": [
        ("class", re.compile(r"^\s*(?:class|module)\s+([A-Za-z_][\w:]*)")),
        ("fn", re.compile(r"^\s*def\s+(?:self\.)?([A-Za-z_]\w*[!?=]?)")),
    ],
    "bash": [
        ("fn", re.compile(r"^\s*(?:function\s+)?([A-Za-z_]\w*)\s*\(\s*\)\s*\{?")),
    ],
    "markdown": [
        ("h", re.compile(r"^(#{1,6})\s+(.+?)\s*$")),
    ],
    "sql": [
        ("tbl", re.compile(r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+)?(?:TABLE|VIEW|INDEX|FUNCTION|PROCEDURE)\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_\"`\.\w]+)", re.IGNORECASE)),
    ],
    "python": [
        ("class", re.compile(r"^\s*class\s+([A-Za-z_]\w*)")),
        ("fn", re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)")),
    ],
}


def _find_brace_end(lines: list[str], start_idx: int) -> int:
    depth = 0
    seen_open = False
    for i in range(start_idx, len(lines)):
        ln = lines[i]
        for ch in ln:
            if ch == "{":
                depth += 1
                seen_open = True
            elif ch == "}":
                depth -= 1
                if seen_open and depth <= 0:
                    return i + 1
        if not seen_open and i - start_idx > 3:
            return start_idx + 1
    return len(lines)


def _extract_regex(source: str, lang: str) -> list[dict[str, Any]]:
    key = "js" if lang == "ts" else ("c" if lang == "cpp" else ("java" if lang == "csharp" else lang))
    pats = _LANG_DECL_RES.get(key, [])
    lines = source.splitlines()
    symbols: list[dict[str, Any]] = []
    if lang == "markdown":
        for idx, line in enumerate(lines, 1):
            m = pats[0][1].match(line)
            if m:
                level = len(m.group(1))
                symbols.append(
                    {"name": m.group(2), "short": m.group(2), "kind": f"h{level}", "start": idx, "end": idx, "sig": line.strip(), "doc": "", "depth": level - 1}
                )
        for i, s in enumerate(symbols):
            s["end"] = (symbols[i + 1]["start"] - 1) if i + 1 < len(symbols) else len(lines)
        return symbols

    brace_lang = key in {"js", "rust", "go", "c", "java", "bash"}
    for idx, line in enumerate(lines, 1):
        for kind, rx in pats:
            m = rx.match(line)
            if m:
                name = m.group(1)
                if name in {"if", "for", "while", "switch", "catch", "return", "else"}:
                    continue
                end = _find_brace_end(lines, idx - 1) if brace_lang else idx
                sig = clip_line(line.strip().rstrip("{").strip(), 110)
                indent = len(line) - len(line.lstrip())
                symbols.append(
                    {"name": name, "short": name, "kind": kind, "start": idx, "end": end, "sig": sig, "doc": "", "depth": 1 if indent >= 2 else 0}
                )
                break
    return symbols


def extract_symbols(path: str, source: str | None = None) -> list[dict[str, Any]]:
    ext = os.path.splitext(path)[1].lower()
    lang = EXT_LANG.get(ext)
    if not lang:
        return []
    text = source if source is not None else read_text_file(path)
    if lang == "python":
        return _extract_python(text)
    return _extract_regex(text, lang)


def _source_files(paths: list[str], glob_patterns: list[str], hidden: bool) -> list[str]:
    targets = paths or ["."]
    if all(os.path.isfile(t) for t in targets):
        return targets
    if shutil.which("rg"):
        cmd = ["rg", "--files", "--no-config", "--sort=path"]
        if hidden:
            cmd.append("--hidden")
        for g in glob_patterns:
            cmd.extend(["-g", g])
        res = run_cmd([*cmd, "--", *targets])
        if res.returncode in (0, 1):
            return [p for p in res.stdout.decode("utf-8", errors="replace").splitlines() if os.path.splitext(p)[1].lower() in EXT_LANG]
    out: list[str] = []
    for base in targets:
        if os.path.isfile(base):
            out.append(base)
            continue
        for dp, dns, fns in os.walk(base):
            dns[:] = sorted(d for d in dns if d not in SKIP_DIRS and (hidden or not d.startswith(".")))
            for fn in sorted(fns):
                if os.path.splitext(fn)[1].lower() in EXT_LANG:
                    out.append(os.path.normpath(os.path.join(dp, fn)))
    return out


def cmd_map(argv: list[str]) -> int:
    """`ad map`: ultra-compact multi-language AST/structural outline."""
    p = argparse.ArgumentParser(prog="ad map", description="Compact multi-language code outline with line ranges")
    p.add_argument("paths", nargs="*", help="files or directories (default .)")
    p.add_argument("-m", "--match", default="", help="filter declarations containing TEXT (case-insensitive)")
    p.add_argument("-l", "--locations", action="store_true", help="names and line ranges only (no signatures)")
    p.add_argument("-c", "--count", action="store_true", help="count matching declarations")
    p.add_argument("-d", "--docs", action="store_true", help="include 1-line docstrings")
    p.add_argument("-n", "--limit", type=int, default=100, help="max declarations (default 100)")
    p.add_argument("-g", "--glob", action="append", default=[])
    p.add_argument("-G", "--git", action="store_true", help="read REV:FILE from git")
    p.add_argument("--hidden", action="store_true")
    args = p.parse_args(argv)

    match_cf = args.match.casefold()
    files: list[tuple[str, str | None]] = []
    if args.git:
        for spec in args.paths:
            if ":" in spec and not os.path.exists(spec):
                res = run_cmd(["git", "show", spec])
                if res.returncode != 0:
                    raise AdeptError(res.stderr.decode("utf-8", errors="replace").strip() or f"git show failed: {spec}", code=2)
                files.append((spec, res.stdout.decode("utf-8", errors="replace")))
            else:
                files.append((spec, None))
    else:
        for fp in _source_files(args.paths, args.glob, args.hidden):
            files.append((fp, None))

    out: list[str] = []
    total = 0
    shown = 0
    for fp, content in files:
        # For REV:FILE extract extension from path part
        ext_path = fp.partition(":")[2] if (args.git and ":" in fp) else fp
        try:
            syms = extract_symbols(ext_path, content)
        except Exception:
            continue
        if match_cf:
            syms = [s for s in syms if match_cf in s["name"].casefold()]
        if not syms:
            continue
        total += len(syms)
        if args.count:
            out.append(f"{fp}\t{len(syms)}")
            continue
        if shown >= args.limit:
            continue
        out.append(f"@{fp}")
        for s in syms:
            if shown >= args.limit:
                break
            pad = "  " * s["depth"]
            rng = f"{s['start']}-{s['end']}" if s["end"] != s["start"] else str(s["start"])
            if args.locations:
                out.append(f"{pad}{rng} {s['name']}")
            else:
                doc_part = f" # {s['doc']}" if (args.docs and s.get("doc")) else ""
                out.append(f"{pad}{rng} {s['sig']}{doc_part}")
            shown += 1

    if total == 0:
        return 1
    if args.count:
        out.insert(0, f"{total} declarations")
    elif total > shown:
        out.append(f"... ({shown}/{total} declarations shown)")
    print(emit_bounded("\n".join(out), label="map " + " ".join(args.paths)))
    return 0


def cmd_sym(argv: list[str]) -> int:
    """`ad sym`: read symbol definition(s) + grouped call sites + git-diff + fuzzy hints on miss."""
    p = argparse.ArgumentParser(prog="ad sym", description="Find symbol definitions, callers, and diffs")
    p.add_argument("names", help="symbol name(s), comma-separated (e.g. Parser.parse or foo,bar)")
    p.add_argument("paths", nargs="*", help="files or directories (default .)")
    p.add_argument("-s", "--signatures", action="store_true", help="show signatures instead of full bodies")
    p.add_argument("-l", "--locations", action="store_true", help="line ranges and ref locations only")
    p.add_argument("-r", "--refs", type=int, default=12, help="max reference lines (default 12, 0=none)")
    p.add_argument("-a", "--all-refs", action="store_true", help="show all references")
    p.add_argument("-e", "--grep", metavar="PATTERN", help="grep lines inside matched definitions")
    p.add_argument("-d", "--diff", action="store_true", help="diff symbol across two files or git REV:FILE specs")
    p.add_argument("-n", "--limit", type=int, default=6, help="max definitions (default 6)")
    p.add_argument("-g", "--glob", action="append", default=[])
    args = p.parse_args(argv)

    wanted = [w.strip() for w in args.names.split(",") if w.strip()]
    if not wanted:
        raise AdeptError("symbol name required", code=2)

    if args.diff:
        if len(args.paths) != 2:
            raise AdeptError("-d requires exactly TWO paths (e.g. HEAD:app.py app.py)", code=2)
        snippets: list[tuple[str, list[str]]] = []
        for spec in args.paths:
            if ":" in spec and not os.path.exists(spec):
                res = run_cmd(["git", "show", spec])
                if res.returncode != 0:
                    raise AdeptError(f"git show failed: {spec}", code=2)
                src = res.stdout.decode("utf-8", errors="replace")
                ext_path = spec.partition(":")[2]
            else:
                src = read_text_file(spec)
                ext_path = spec
            syms = extract_symbols(ext_path, src)
            matched = [s for s in syms if s["name"] in wanted or s["short"] in wanted]
            if not matched:
                raise AdeptError(f"symbol {args.names} not found in {spec}", code=1)
            src_lines = src.splitlines()
            s = matched[0]
            snippets.append((f"{spec}:{s['start']}-{s['end']}", src_lines[s["start"] - 1 : s["end"]]))
        diff_lines = list(
            difflib.unified_diff(snippets[0][1], snippets[1][1], fromfile=snippets[0][0], tofile=snippets[1][0], lineterm="")
        )
        print("\n".join(diff_lines) if diff_lines else "unchanged")
        return 0

    files = _source_files(args.paths, args.glob, hidden=False)
    defs: list[tuple[str, dict[str, Any], list[str]]] = []
    all_sym_names: list[tuple[str, str, int]] = []

    short_terms = {w.split(".")[-1] for w in wanted}
    found_names: set[str] = set()
    # Pre-filter files quickly using substring check
    candidate_texts: list[tuple[str, str, list[str]]] = []
    for fp in files:
        try:
            text = read_text_file(fp, max_bytes=4 * 1024 * 1024)
        except Exception:
            continue
        if not any(t in text for t in short_terms):
            continue
        syms = extract_symbols(fp, text)
        lines = text.splitlines()
        candidate_texts.append((fp, text, lines))
        for s in syms:
            if s["name"] in wanted or s["short"] in wanted:
                defs.append((fp, s, lines))
                found_names.add(s["name"])
                found_names.add(s["short"])

    # Fallback for module-level constants / top-level assignments (e.g. `MAX_BATCH_RETRY = 1` or `export const FOO = ...`)
    missing_terms = [w for w in wanted if w not in found_names and w.split(".")[-1] not in found_names]
    if missing_terms:
        const_rxs = [
            (w, re.compile(rf"^(?:export\s+)?(?:const|let|var\s+)?{re.escape(w.split('.')[-1])}\s*(?::[^=\n]+)?="))
            for w in missing_terms
        ]
        for fp, _text, lines in candidate_texts:
            for idx, ln in enumerate(lines, 1):
                for w, rx in const_rxs:
                    if rx.match(ln):
                        # Include 1-2 preceding comment lines for documented constants
                        start = idx
                        while start > 1 and lines[start - 2].lstrip().startswith(("#", "//")):
                            start -= 1
                            if idx - start >= 2:
                                break
                        defs.append((
                            fp,
                            {"name": w, "short": w.split(".")[-1], "sig": ln.strip(), "start": start, "end": idx, "depth": 0},
                            lines,
                        ))
                        found_names.add(w)
                        break

    if not defs:
        # Collect fuzzy suggestions across candidate files (bounded to stay fast)
        for fp in files[:250]:
            try:
                for s in extract_symbols(fp):
                    all_sym_names.append((s["name"], fp, s["start"]))
            except Exception:
                continue
        query = wanted[0].casefold()
        scored = []
        for sname, fp, ln in all_sym_names:
            ratio = difflib.SequenceMatcher(None, query, sname.casefold()).ratio()
            if query in sname.casefold() or ratio >= 0.55:
                scored.append((-(1.0 if query in sname.casefold() else ratio), sname, fp, ln))
        scored.sort()
        hint = None
        if scored:
            top = [f"{n} ({fp}:{ln})" for _, n, fp, ln in scored[:4]]
            hint = "similar: " + ", ".join(top)
        raise AdeptError(f"symbol not found: {args.names}", code=1, hint=hint)

    out: list[str] = []
    def_ranges: dict[str, list[tuple[int, int]]] = {}
    for fp, s, lines in defs[: args.limit]:
        def_ranges.setdefault(fp, []).append((s["start"], s["end"]))
        header = f"@{fp}:{s['start']}-{s['end']} {s['name']}"
        if args.locations:
            out.append(header)
        elif args.signatures:
            out.append(f"{header} | {s['sig']}")
        elif args.grep:
            rx = re.compile(args.grep)
            out.append(header)
            for ln_no in range(s["start"], min(s["end"], len(lines)) + 1):
                if rx.search(lines[ln_no - 1]):
                    out.append(f"  {ln_no}:{clip_line(lines[ln_no - 1].strip(), 160)}")
        else:
            out.append(header)
            for ln_no in range(s["start"], min(s["end"], len(lines)) + 1):
                out.append(f"{ln_no}:{lines[ln_no - 1]}")

    if len(defs) > args.limit:
        out.append(f"... (+{len(defs) - args.limit} more definitions)")

    # Lexical references outside definition bodies
    ref_budget = 10_000 if args.all_refs else args.refs
    if ref_budget > 0 and not args.grep:
        ref_pat = "|".join(re.escape(t) for t in sorted(short_terms))
        word_rx = re.compile(rf"\b(?:{ref_pat})\b")
        refs_by_file: OrderedDict[str, list[tuple[int, str]]] = OrderedDict()
        ref_total = 0
        for fp in files:
            try:
                text = read_text_file(fp, max_bytes=4 * 1024 * 1024)
            except Exception:
                continue
            if not any(t in text for t in short_terms):
                continue
            skip_spans = def_ranges.get(fp, [])
            fp_syms: list[dict[str, Any]] | None = None
            for idx, line in enumerate(text.splitlines(), 1):
                if any(a <= idx <= b for a, b in skip_spans):
                    continue
                if word_rx.search(line):
                    if fp_syms is None:
                        fp_syms = extract_symbols(fp, text)
                    enclosing = [s for s in fp_syms if s["start"] <= idx <= s["end"]]
                    caller = min(enclosing, key=lambda s: s["end"] - s["start"])["name"] if enclosing else ""
                    label = f"[{caller}] {line.strip()}" if caller else line.strip()
                    refs_by_file.setdefault(fp, []).append((idx, label))
                    ref_total += 1
        if ref_total > 0:
            out.append(f"refs({ref_total}):")
            shown = 0
            for fp, items in refs_by_file.items():
                if shown >= ref_budget:
                    break
                if args.locations:
                    out.append(f"{fp}:{format_line_numbers(ln for ln, _ in items)}")
                    shown += len(items)
                else:
                    out.append(f"@{fp}")
                    for ln, txt in items:
                        if shown >= ref_budget:
                            break
                        out.append(f"{ln}:{clip_line(txt, 140)}")
                        shown += 1
            if ref_total > shown:
                out.append(f"... (+{ref_total - shown} more refs)")

    print(emit_bounded("\n".join(out), label=f"sym {args.names}"))
    return 0
