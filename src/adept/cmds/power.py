"""High-leverage multi-file & workflow commands: `replace`, `trace`, `hist`, `deps`, `routes`, `check`."""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shlex
from collections import OrderedDict
from pathlib import Path

from adept.core import AdeptError, clip_line, emit_bounded, read_text_file, run_cmd, strip_ansi
from adept.formatters import format_paths, format_table


def cmd_replace(argv: list[str]) -> int:
    """`ad replace OLD NEW [PATH...]`: atomic multi-file refactor with syntax guard & optional --check."""
    p = argparse.ArgumentParser(prog="ad replace", description="Atomic multi-file search-and-replace with syntax check")
    p.add_argument("old", help="literal string (or regex with -r) to replace")
    p.add_argument("new", help="replacement text")
    p.add_argument("paths", nargs="*", help="files or directories (default .)")
    p.add_argument("-w", "--word", action="store_true", help="whole-word identifier match only")
    p.add_argument("-r", "--regex", action="store_true", help="treat OLD as Python regex")
    p.add_argument("-g", "--glob", action="append", default=[], help="file glob filter")
    p.add_argument("--dry-run", action="store_true", help="preview matches without writing")
    p.add_argument("--no-syntax", action="store_true", help="skip syntax verification")
    p.add_argument("--check", metavar="CMD", help="run verification command after replacing")
    args = p.parse_args(argv)

    from adept.cmds.edit import _syntax_check
    from adept.cmds.search import _iter_files

    pat = args.old if args.regex else re.escape(args.old)
    if args.word:
        pat = rf"\b{pat}\b"
    try:
        rx = re.compile(pat)
    except re.error as exc:
        raise AdeptError(f"invalid regex: {exc}", code=2) from exc

    files = _iter_files(args.paths or ["."], args.glob, hidden=False)
    staged: list[tuple[str, str, str, int]] = []  # (path, original, updated, count)

    for fp in files:
        try:
            orig = read_text_file(fp, max_bytes=4 * 1024 * 1024)
        except Exception:
            continue
        if "\x00" in orig[:1024]:
            continue
        updated, count = rx.subn(args.new if args.regex else (lambda _m: args.new), orig)
        if count > 0:
            if not args.no_syntax:
                syn_err = _syntax_check(fp, updated)
                if syn_err:
                    raise AdeptError(f"aborted all changes (syntax error in {fp}): {syn_err}", code=2)
            staged.append((fp, orig, updated, count))

    if not staged:
        raise AdeptError(f"no matches for {args.old!r}", code=1)

    total_reps = sum(c for _, _, _, c in staged)
    changed_paths = [fp for fp, _, _, _ in staged]
    summary = f"{'DRY RUN ' if args.dry_run else ''}replaced {total_reps}x in {len(staged)} files:\n" + format_paths(changed_paths)

    if args.dry_run:
        print(summary)
        return 0

    # Atomic-ish write with rollback on OSError
    written: list[tuple[str, str]] = []
    try:
        for fp, orig, updated, _ in staged:
            Path(fp).write_text(updated, encoding="utf-8")
            written.append((fp, orig))
    except OSError as exc:
        for fp, orig in written:
            try:
                Path(fp).write_text(orig, encoding="utf-8")
            except OSError:
                pass
        raise AdeptError(f"write failed (rolled back): {exc}", code=2) from exc

    out = [summary]
    rc = 0
    if args.check:
        from adept.cmds.run import compress_command_output

        cmd_argv = shlex.split(args.check)
        try:
            res = run_cmd(cmd_argv, merge_stderr=True)
            rc = res.returncode
            raw = strip_ansi(res.stdout.decode("utf-8", errors="replace"))
            out.append(f"check({'PASS' if rc == 0 else f'FAIL rc={rc}'}): " + compress_command_output(cmd_argv, raw, rc))
        except AdeptError as exc:
            rc = exc.code
            out.append(f"check(FAIL rc={rc}): {exc.message} (files WERE updated)")

    print(emit_bounded("\n".join(out), label=f"replace {args.old}"))
    return rc


def _py_imports(source: str) -> list[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    imps: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imps.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = ("." * node.level) + (node.module or "")
            names = ",".join(a.name for a in node.names[:4])
            imps.append(f"{mod}:{names}" if names else mod)
    return list(dict.fromkeys(imps))


def _py_callees_in_symbol(source: str, sym_name: str) -> list[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    short = sym_name.split(".")[-1]
    callees: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == short:
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call):
                    if isinstance(sub.func, ast.Name):
                        callees.append(sub.func.id)
                    elif isinstance(sub.func, ast.Attribute):
                        callees.append(sub.func.attr)
    # Filter out trivial builtins
    builtins_skip = {"len", "str", "int", "float", "bool", "list", "dict", "set", "tuple", "range", "max", "min", "round", "print", "isinstance", "getattr", "hasattr", "enumerate", "sorted", "sum", "any", "all"}
    return [c for c in dict.fromkeys(callees) if c not in builtins_skip and c != short]


def cmd_trace(argv: list[str]) -> int:
    """`ad trace TARGET [PATH...]`: trace file imports/importers OR symbol callees/callers in 1 call."""
    p = argparse.ArgumentParser(prog="ad trace", description="Trace file import graph or symbol callers+callees")
    p.add_argument("target", help="file path OR symbol name")
    p.add_argument("paths", nargs="*", help="search scope (default .)")
    args = p.parse_args(argv)

    from adept.cmds.code import _source_files, extract_symbols

    files = _source_files(args.paths, [], hidden=False)

    # Mode 1: File dependency trace
    if os.path.isfile(args.target):
        src = read_text_file(args.target)
        ext = os.path.splitext(args.target)[1].lower()
        if ext == ".py":
            imps = _py_imports(src)
        else:
            imps = re.findall(r"""(?:from\s+['"]([^'"]+)['"]|require\(\s*['"]([^'"]+)['"]\s*\)|import\s+['"]([^'"]+)['"])""", src)
            imps = [next(x for x in tup if x) for tup in imps]
        stem = os.path.splitext(os.path.basename(args.target))[0]
        # Dotted python module tail e.g. pricing.discounts
        norm_no_ext = os.path.splitext(args.target.replace("\\", "/"))[0].lstrip("./")
        mod_tail = ".".join(norm_no_ext.split("/")[-2:]) if "/" in norm_no_ext else stem

        importers: list[str] = []
        for fp in files:
            if os.path.abspath(fp) == os.path.abspath(args.target):
                continue
            try:
                txt = read_text_file(fp, max_bytes=2 * 1024 * 1024)
            except Exception:
                continue
            if re.search(rf"\b(?:import|from|require)\b[^\n]*\b(?:{re.escape(mod_tail)}|{re.escape(stem)})\b", txt):
                importers.append(fp)

        out = [f"@{args.target}"]
        out.append(f"imports({len(imps)}): {', '.join(imps[:25]) or 'none'}")
        out.append(f"imported_by({len(importers)}): " + (format_paths(importers).replace("\n", " ; ") if importers else "none"))
        print("\n".join(out))
        return 0

    # Mode 2: Symbol call-graph trace (def + callees + callers)
    wanted = args.target
    short = wanted.split(".")[-1]
    word_rx = re.compile(rf"\b{re.escape(short)}\b")
    defs: list[tuple[str, dict, list[str]]] = []
    callers: OrderedDict[str, list[str]] = OrderedDict()

    for fp in files:
        try:
            txt = read_text_file(fp, max_bytes=4 * 1024 * 1024)
        except Exception:
            continue
        if short not in txt:
            continue
        syms = extract_symbols(fp, txt)
        def_spans: list[tuple[int, int]] = []
        for s in syms:
            if s["name"] == wanted or s["short"] == wanted:
                callees = _py_callees_in_symbol(txt, s["name"]) if fp.endswith(".py") else []
                defs.append((fp, s, callees))
                def_spans.append((s["start"], s["end"]))
        for idx, line in enumerate(txt.splitlines(), 1):
            if any(a <= idx <= b for a, b in def_spans):
                continue
            if word_rx.search(line):
                enc = [s for s in syms if s["start"] <= idx <= s["end"]]
                cname = min(enc, key=lambda s: s["end"] - s["start"])["name"] if enc else "<module>"
                callers.setdefault(fp, []).append(f"{idx}:{cname}")

    if not defs and not callers:
        raise AdeptError(f"symbol not found: {wanted}", code=1)

    out = []
    for fp, s, callees in defs[:6]:
        out.append(f"def @{fp}:{s['start']}-{s['end']} {s['sig']}")
        if callees:
            out.append(f"  calls -> {', '.join(callees[:20])}")
    if callers:
        tot = sum(len(v) for v in callers.values())
        out.append(f"called_by({tot}):")
        for fp, locs in list(callers.items())[:20]:
            out.append(f"  {fp}: {', '.join(locs[:8])}" + (f" +{len(locs) - 8}" if len(locs) > 8 else ""))
    print(emit_bounded("\n".join(out), label=f"trace {wanted}"))
    return 0


def cmd_hist(argv: list[str]) -> int:
    """`ad hist QUERY [PATH...]`: git history archaeology — find commits that added/changed/deleted matching lines."""
    p = argparse.ArgumentParser(prog="ad hist", description="Find commits that added, modified, or deleted a symbol/pattern")
    p.add_argument("query", help="literal symbol/string (or regex with -r)")
    p.add_argument("paths", nargs="*", help="optional path filters")
    p.add_argument("-r", "--regex", action="store_true", help="treat QUERY as regex")
    p.add_argument("-S", "--pickaxe", action="store_true", help="only commits changing occurrence count (git -S)")
    p.add_argument("-n", "--limit", type=int, default=10, help="max commits (default 10)")
    p.add_argument("-p", "--patch", action="store_true", help="include full matching hunks")
    args = p.parse_args(argv)

    if args.pickaxe:
        flag, git_q = "-S", args.query
    else:
        # Default to -G (line-change regex) so modifications like X=3 -> X=0 are ALWAYS found!
        flag = "-G"
        git_q = args.query if args.regex else re.escape(args.query)
    cmd = ["git", "log", flag, git_q, f"-n{args.limit}", "--date=short", "--format=@@@%h\t%ad\t%an\t%s", "-p", "-U0"]
    if args.paths:
        cmd.extend(["--", *args.paths])
    res = run_cmd(cmd)
    if res.returncode != 0:
        raise AdeptError(res.stderr.decode("utf-8", errors="replace").strip() or "git log failed", code=2)
    raw = res.stdout.decode("utf-8", errors="replace")
    if not raw.strip():
        return 1

    rx = re.compile(args.query) if args.regex else re.compile(re.escape(args.query))
    out: list[str] = []
    blocks = raw.split("@@@")
    for blk in blocks[1:]:
        lines = blk.splitlines()
        if not lines:
            continue
        hdr_parts = lines[0].split("\t", 3)
        sha, date, author, subj = (hdr_parts + ["", "", "", ""])[:4]
        out.append(f"{sha} {date} {author}: {clip_line(subj, 90)}")
        cur_file = ""
        matched_lines: list[str] = []
        for ln in lines[1:]:
            if ln.startswith("diff --git "):
                cur_file = ln.split(" b/", 1)[-1]
            elif ln.startswith(("+", "-")) and not ln.startswith(("+++", "---")):
                if args.patch or rx.search(ln):
                    matched_lines.append(f"  {cur_file} {clip_line(ln, 120)}")
        for ml in matched_lines[:8]:
            out.append(ml)
        if len(matched_lines) > 8:
            out.append(f"  ... (+{len(matched_lines) - 8} changed lines)")

    print(emit_bounded("\n".join(out), full_text=raw, label=f"hist {args.query}"))
    return 0


def cmd_deps(argv: list[str]) -> int:
    """`ad deps [DIR]`: compact project manifest, scripts, and direct dependencies inspector."""
    p = argparse.ArgumentParser(prog="ad deps", description="Inspect project manifests, scripts, and dependencies")
    p.add_argument("dir", nargs="?", default=".")
    args = p.parse_args(argv)

    root = Path(args.dir)
    out: list[str] = []

    pyproj = root / "pyproject.toml"
    if pyproj.is_file():
        import tomllib

        data = tomllib.loads(pyproj.read_text(encoding="utf-8"))
        proj = data.get("project") or {}
        out.append(f"python: {proj.get('name', '?')} v{proj.get('version', '?')} (py {proj.get('requires-python', '*')})")
        deps = proj.get("dependencies") or []
        if deps:
            out.append(f"  deps({len(deps)}): {', '.join(deps[:30])}")
        opt = proj.get("optional-dependencies") or {}
        for k, v in opt.items():
            out.append(f"  extra[{k}]: {', '.join(v[:20])}")
        scripts = proj.get("scripts") or {}
        if scripts:
            out.append("  scripts: " + ", ".join(f"{k}={v}" for k, v in scripts.items()))

    for req_name in ("requirements.txt", "requirements-dev.txt"):
        rf = root / req_name
        if rf.is_file():
            pkgs = [l.strip() for l in rf.read_text(encoding="utf-8").splitlines() if l.strip() and not l.strip().startswith("#")]
            out.append(f"{req_name}({len(pkgs)}): {', '.join(pkgs[:30])}")

    pkg_json = root / "package.json"
    if pkg_json.is_file():
        data = json.loads(pkg_json.read_text(encoding="utf-8"))
        out.append(f"node: {data.get('name', '?')} v{data.get('version', '?')}")
        if data.get("scripts"):
            out.append("  scripts: " + ", ".join(f"{k}=`{clip_line(v, 40)}`" for k, v in list(data["scripts"].items())[:15]))
        for key in ("dependencies", "devDependencies"):
            d = data.get(key) or {}
            if d:
                out.append(f"  {key}({len(d)}): " + ", ".join(f"{k}@{v}" for k, v in list(d.items())[:25]))

    cargo = root / "Cargo.toml"
    if cargo.is_file():
        import tomllib

        data = tomllib.loads(cargo.read_text(encoding="utf-8"))
        pkg = data.get("package") or {}
        out.append(f"rust: {pkg.get('name', '?')} v{pkg.get('version', '?')}")
        deps = data.get("dependencies") or {}
        if deps:
            out.append(f"  deps({len(deps)}): {', '.join(list(deps.keys())[:30])}")

    gomod = root / "go.mod"
    if gomod.is_file():
        lines = gomod.read_text(encoding="utf-8").splitlines()
        mod = next((l.split()[1] for l in lines if l.startswith("module ")), "?")
        reqs = [l.strip().split()[0] for l in lines if re.match(r"^\s+[a-z0-9.-]+\.[a-z]+/", l)]
        out.append(f"go: {mod} ({len(reqs)} deps): {', '.join(reqs[:25])}")

    mk = root / "Makefile"
    if mk.is_file():
        targets = re.findall(r"^([A-Za-z0-9_.-]+)\s*:(?!=)", mk.read_text(encoding="utf-8"), re.MULTILINE)
        targets = [t for t in dict.fromkeys(targets) if not t.startswith(".")]
        if targets:
            out.append("Makefile targets: " + ", ".join(targets[:25]))

    if not out:
        return 1
    print(emit_bounded("\n".join(out), label=f"deps {args.dir}"))
    return 0


_ROUTE_RES: list[tuple[str, re.Pattern[str]]] = [
    # FastAPI / Flask / Blueprint: @app.get("/users") or @router.route("/x", methods=["POST"])
    ("py_dec", re.compile(r"""^\s*@\w+\.(get|post|put|patch|delete|options|head|route|api_route)\(\s*['"]([^'"]+)['"]""", re.IGNORECASE)),
    # Express / Hono / Koa: app.get('/users', handler)
    ("js_route", re.compile(r"""\b(?:app|router|server)\.(get|post|put|patch|delete|all)\(\s*['"`]([^'"`]+)['"`]""", re.IGNORECASE)),
    # Go net/http / gin / echo / chi
    ("go_route", re.compile(r"""\.(GET|POST|PUT|PATCH|DELETE|HandleFunc|Handle)\(\s*"([^"]+)""", re.IGNORECASE)),
    # Rust actix/axum
    ("rs_route", re.compile(r"""#\[(get|post|put|patch|delete)\(\s*"([^"]+)"\s*\)\]""", re.IGNORECASE)),
    # CLI subcommands (argparse / click)
    ("cli", re.compile(r"""add_parser\(\s*['"]([^'"]+)['"]""")),
]


def cmd_routes(argv: list[str]) -> int:
    """`ad routes [PATH...]`: extract HTTP API routes and CLI subcommands with file:line and handler."""
    p = argparse.ArgumentParser(prog="ad routes", description="Extract HTTP routes & CLI subcommands across codebase")
    p.add_argument("paths", nargs="*", help="files or directories (default .)")
    args = p.parse_args(argv)

    from adept.cmds.code import _source_files

    files = _source_files(args.paths, [], hidden=False)
    rows: list[list[str]] = []
    for fp in files:
        try:
            lines = read_text_file(fp, max_bytes=2 * 1024 * 1024).splitlines()
        except Exception:
            continue
        for idx, ln in enumerate(lines, 1):
            for kind, rx in _ROUTE_RES:
                m = rx.search(ln)
                if not m:
                    continue
                if kind == "cli":
                    rows.append(["CLI", m.group(1), f"{fp}:{idx}", ""])
                else:
                    method = m.group(1).upper()
                    route = m.group(2)
                    handler = ""
                    if kind in ("py_dec", "rs_route"):
                        for nxt in lines[idx : idx + 4]:
                            hm = re.search(r"\b(?:def|fn)\s+([A-Za-z_]\w*)", nxt)
                            if hm:
                                handler = hm.group(1)
                                break
                    rows.append([method, route, f"{fp}:{idx}", handler])
                break

    if not rows:
        return 1
    print(emit_bounded(format_table(["method", "route", "loc", "handler"], rows), label="routes"))
    return 0


def cmd_check(argv: list[str]) -> int:
    """`ad check`: one-shot git whitespace check + lint + test verification (~15 tokens on pass)."""
    p = argparse.ArgumentParser(prog="ad check", description="One-shot verification: git diff --check + lint + test")
    p.add_argument("--fix", action="store_true", help="auto-fix lint issues (e.g. ruff --fix) before verifying")
    p.add_argument("--no-lint", action="store_true")
    p.add_argument("--no-test", action="store_true")
    p.add_argument("--no-git", action="store_true")
    args = p.parse_args(argv)

    from adept.cmds.lint import _detect_lint_cmd, compress_lint_output
    from adept.cmds.test import _detect_test_cmd, compress_generic_test, compress_pytest_output

    statuses: list[str] = []
    failures: list[str] = []
    overall_rc = 0

    if not args.no_git and os.path.isdir(".git"):
        gres = run_cmd(["git", "diff", "--check"], merge_stderr=True)
        gout = strip_ansi(gres.stdout.decode("utf-8", errors="replace")).strip()
        if gres.returncode == 0:
            statuses.append("git:ok")
        else:
            overall_rc = overall_rc or gres.returncode
            statuses.append("git:FAIL")
            failures.append("git diff --check:\n" + gout)

    if not args.no_lint:
        try:
            tool, lcmd = _detect_lint_cmd(["--fix"] if args.fix else [])
            lres = run_cmd(lcmd, merge_stderr=True, timeout=120)
            lraw = strip_ansi(lres.stdout.decode("utf-8", errors="replace"))
            if lres.returncode == 0:
                statuses.append(f"{tool}:0")
            else:
                overall_rc = overall_rc or lres.returncode
                statuses.append(f"{tool}:FAIL")
                failures.append(compress_lint_output(tool, lraw, lres.returncode))
        except AdeptError:
            pass

    if not args.no_test:
        runner, tcmd = _detect_test_cmd([])
        tres = run_cmd(tcmd, merge_stderr=True, timeout=300)
        traw = strip_ansi(tres.stdout.decode("utf-8", errors="replace"))
        tcomp = compress_pytest_output(traw, tres.returncode) if runner == "pytest" else compress_generic_test(runner, traw, tres.returncode)
        if tres.returncode == 0:
            statuses.append(tcomp.replace("PASS: ", f"{runner}:"))
        else:
            overall_rc = overall_rc or tres.returncode
            statuses.append(f"{runner}:FAIL")
            failures.append(emit_bounded(tcomp, full_text=traw, label="check test", force_cache=True))

    hdr = ("ALL OK" if overall_rc == 0 else "CHECK FAILED") + " | " + " | ".join(statuses)
    if failures:
        print(hdr + "\n" + "\n---\n".join(failures))
    else:
        print(hdr)
    return overall_rc
