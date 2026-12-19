"""`ad run`: universal command proxy & semantic compressor for 25+ everyday CLI tools."""

from __future__ import annotations

import argparse
import os
import re
import sys

from adept.core import AdeptError, clip_line, collapse_blank_lines, emit_bounded, run_cmd, strip_ansi
from adept.formatters import compact_unified_diff, fold_log_lines, format_paths, format_table


def _compress_pkg_install(tool: str, raw: str, rc: int) -> str:
    """Compress pip/uv/npm/pnpm/yarn/bun/cargo/go install & build logs."""
    lines = [l.strip() for l in raw.splitlines() if l.strip()]
    if rc == 0:
        # Keep summary / installed count lines, drop Downloading/Compiling/Progress noise
        keep = [
            l for l in lines
            if re.search(
                r"(?:Installed|Audited|Prepared|Resolved|Successfully installed|added \d+ package|"
                r"up to date|Finished\b|Done in|Built |Updated |Uninstalled |Nothing to|packages are looking)",
                l,
                re.IGNORECASE,
            )
            and not re.match(r"^(?:Downloading|Compiling|Checking|Fetching|Extracting|Using cached|Requirement already satisfied)\b", l)
        ]
        summary = keep[-6:] if keep else lines[-4:]
        return f"OK ({tool}):\n" + "\n".join(clip_line(l, 150) for l in summary)
    # On failure: keep error/warning lines + last 20 lines
    errs = [l for l in lines if re.search(r"(?:error|ERR!|failed|cannot|conflict|not found|denied|fatal)", l, re.IGNORECASE)]
    chosen = errs[-25:] if errs else lines[-25:]
    return f"FAIL ({tool} rc={rc}):\n" + "\n".join(clip_line(l, 160) for l in chosen)


def _compress_docker_table(raw: str) -> str:
    """Compress space-padded `docker ps` / `docker images` / `kubectl get` tables into zero-padding TSV."""
    lines = [l.rstrip() for l in raw.splitlines() if l.strip()]
    if len(lines) <= 1:
        return raw.strip()
    rows = [re.split(r"\s{2,}", ln.strip()) for ln in lines]
    if len(rows[0]) >= 2:
        return format_table(rows[0], rows[1:])
    return raw.strip()


def _compress_rg_output(raw: str) -> str:
    """Group standard `rg`/`grep -n` `file:line:text` output by file (path printed once)."""
    from collections import OrderedDict

    grouped: OrderedDict[str, list[str]] = OrderedDict()
    other: list[str] = []
    for ln in raw.splitlines():
        parts = ln.split(":", 2)
        if len(parts) == 3 and parts[1].isdigit():
            grouped.setdefault(parts[0], []).append(f"{parts[1]}:{clip_line(parts[2].strip(), 150)}")
        else:
            other.append(ln)
    if not grouped:
        return raw.strip()
    out = []
    for fp, hits in grouped.items():
        out.append(f"@{fp}")
        out.extend(hits[:40])
        if len(hits) > 40:
            out.append(f"  ... (+{len(hits) - 40} hits)")
    if other:
        out.extend(other[:10])
    return "\n".join(out)


def _compress_make_build(tool: str, raw: str, rc: int) -> str:
    lines = [l.rstrip() for l in raw.splitlines() if l.strip()]
    if rc == 0:
        return f"OK ({tool}): " + (clip_line(lines[-1], 140) if lines else "done")
    diags = [
        l for l in lines
        if re.search(r"(?:error:|fatal error:|undefined reference|Stop\.|Error \d+|FAILED:|ninja: build stopped)", l, re.IGNORECASE)
    ]
    chosen = diags[:30] if diags else lines[-25:]
    return f"FAIL ({tool} rc={rc}):\n" + "\n".join(clip_line(l, 160) for l in chosen)


def compress_command_output(cmd: list[str], raw: str, rc: int) -> str:
    """Route any command's output through a format-aware semantic compressor."""
    clean = strip_ansi(raw)
    if not clean.strip():
        return "ok" if rc == 0 else f"exited {rc} (no output)"

    prog = os.path.basename(cmd[0]) if cmd else ""
    sub = cmd[1] if len(cmd) > 1 else ""

    # 1. Test runners
    if prog in ("pytest", "py.test") or (prog.startswith("python") and len(cmd) >= 3 and cmd[1] == "-m" and cmd[2] == "pytest"):
        from adept.cmds.test import compress_pytest_output

        return compress_pytest_output(clean, rc)
    if prog == "cargo" and sub == "test":
        from adept.cmds.test import compress_generic_test

        return compress_generic_test("cargo", clean, rc)
    if prog == "go" and sub == "test":
        from adept.cmds.test import compress_generic_test

        return compress_generic_test("go", clean, rc)
    if prog in ("jest", "vitest") or (prog in ("npm", "pnpm", "yarn", "bun") and sub == "test"):
        from adept.cmds.test import compress_generic_test

        return compress_generic_test("jest", clean, rc)

    # 2. Linters & typecheckers
    if prog in ("ruff", "mypy", "pyright", "tsc", "eslint", "flake8") or (prog == "cargo" and sub == "clippy"):
        from adept.cmds.lint import compress_lint_output

        return compress_lint_output(prog, clean, rc)

    # 3. Git diff / status / log
    if prog == "git":
        if sub in ("diff", "show"):
            return compact_unified_diff(clean) or clean.strip()
        if sub in ("clone", "fetch", "pull", "push"):
            lines = [
                l for l in clean.splitlines()
                if not re.match(r"^(?:Enumerating|Counting|Compressing|Receiving|Resolving|Writing|Delta compression|Unpacking) ", l)
            ]
            return "\n".join(lines).strip() or clean.strip()

    # 4. Package managers & builds
    if prog in ("pip", "pip3", "uv", "npm", "pnpm", "yarn", "bun", "poetry") and sub in ("install", "add", "sync", "update", "upgrade", "ci", "build", "pip"):
        return _compress_pkg_install(prog, clean, rc)
    if prog in ("cargo", "go") and sub in ("build", "check", "install", "run"):
        return _compress_pkg_install(f"{prog} {sub}", clean, rc)
    if prog in ("make", "cmake", "ninja", "gradle", "mvn"):
        return _compress_make_build(prog, clean, rc)

    # 5. Docker / Kubernetes
    if prog == "docker" and sub in ("ps", "images", "network", "volume", "stats"):
        return _compress_docker_table(clean)
    if prog in ("kubectl", "k") and sub in ("get", "top"):
        return _compress_docker_table(clean)
    if (prog == "docker" and sub == "logs") or (prog in ("kubectl", "k") and sub == "logs"):
        folded, stats = fold_log_lines(clean.splitlines())
        return f"{stats['total']}L -> {stats['groups']} templates ({stats['errors']} err)\n{folded}"

    # 6. Search & file listings
    if prog in ("rg", "grep", "ag"):
        if "--files" in cmd or "-l" in cmd:
            return format_paths(clean.splitlines())
        return _compress_rg_output(clean)
    if prog == "find":
        paths = [l.lstrip("./") for l in clean.splitlines() if l.strip()]
        return f"{len(paths)} paths\n" + format_paths(paths[:200])

    # 7. JSON stdout (e.g. curl / gh api / jq)
    stripped = clean.strip()
    if (stripped.startswith("{") and stripped.endswith("}")) or (stripped.startswith("[") and stripped.endswith("]")):
        try:
            import json

            from adept.formatters import to_toon

            parsed = json.loads(stripped)
            toon = to_toon(parsed)
            if len(toon) < len(stripped):
                return toon
        except Exception:
            pass

    # 8. Generic fallback: collapse blank lines + template-fold if long/repetitive
    lines = collapse_blank_lines(clean).splitlines()
    if len(lines) > 60:
        folded, stats = fold_log_lines(lines, max_groups=50)
        if stats["groups"] < len(lines) * 0.65:
            return f"{stats['total']}L -> {stats['groups']} templates ({stats['errors']} err)\n{folded}"
        # Otherwise smart head+tail preview
        head = [clip_line(l, 160) for l in lines[:25]]
        tail = [clip_line(l, 160) for l in lines[-25:]]
        return "\n".join([*head, f"... ({len(lines) - 50} lines omitted)", *tail])

    return "\n".join(clip_line(l, 180) for l in lines)


def cmd_run(argv: list[str]) -> int:
    """`ad run [OPTS] COMMAND [ARGS...]`: execute any shell command with semantic compression + @id cache."""
    p = argparse.ArgumentParser(prog="ad run", description="Run any command with semantic output compression & lossless @id cache")
    p.add_argument("-q", "--quiet", action="store_true", help="on exit 0 print only 'ok' (keeps full failure output)")
    p.add_argument("-k", "--keep", action="store_true", help="always save full output to @id cache")
    p.add_argument("-t", "--timeout", type=float, default=180.0, help="timeout seconds (default 180)")
    p.add_argument("--raw", action="store_true", help="bypass compression")
    p.add_argument("cmd", nargs=argparse.REMAINDER, help="command and arguments")
    args = p.parse_args(argv)

    cmd = list(args.cmd)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        raise AdeptError("usage: ad run COMMAND [ARGS...]", code=2)

    res = run_cmd(cmd, merge_stderr=True, timeout=args.timeout)
    raw = strip_ansi(res.stdout.decode("utf-8", errors="replace"))

    if args.raw:
        sys.stdout.write(raw)
        return res.returncode

    if args.quiet and res.returncode == 0:
        out = "ok"
        print(emit_bounded(out, full_text=raw, label=" ".join(cmd[:3]), force_cache=args.keep))
        return 0

    compact = compress_command_output(cmd, raw, res.returncode)
    print(emit_bounded(compact, full_text=raw, label=" ".join(cmd[:3]), force_cache=args.keep or (res.returncode != 0 and len(raw) > 800)))
    return res.returncode
