"""`ad hook`: transparent zero-primer Claude Code PreToolUse hook & PATH shims (chained-command aware)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import sys
from pathlib import Path

from adept.core import AdeptError

# Standalone rewriter source shared identically between `rewrite_shell_command` and generated Claude PreToolUse script.
_REWRITER_CODE = r'''
import re
import shlex
import shutil

_CONTROL_WORDS = {"if", "then", "elif", "else", "fi", "for", "while", "until", "do", "done", "case", "esac", "function", "{", "}", "[[", "]]"}
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

_PYTEST_BYPASS = {"--version", "-V", "--help", "-h", "--collect-only", "--co", "--fixtures"}
_RUFF_BYPASS_EXACT = {"--statistics", "--show-files", "--help", "-h", "--version", "-V"}
_RUFF_BYPASS_PREFIX = ("--output-format=json", "--output-format=github", "--output-format=gitlab", "--output-format=sarif")
_GIT_DIFF_BYPASS = {"--name-only", "--numstat", "--stat", "--check", "--raw", "-z", "--shortstat", "--exit-code", "--quiet", "--help", "-h"}
_GIT_LOG_BYPASS_PREFIX = ("--format", "--pretty", "--stat", "--numstat", "--shortstat", "--name-only", "--name-status", "--raw", "-z", "--oneline", "-p", "--patch", "-S", "-G", "-L", "--help", "-h")
_LINT_BINS = {"mypy", "pyright", "flake8", "tsc", "eslint"}
_CONTAINER_HUMAN_SUBS = {"ps", "images", "logs", "get", "describe", "top", "events", "stats"}
_CONTAINER_BYPASS_PREFIX = ("-o", "--output", "--format", "-q", "--quiet", "--help", "-h", "--watch", "-w", "-f", "--follow")


def _split_shell_chain(cmd: str):
    """Split a shell command on top-level &&, ||, ;, or newline outside quotes. Returns None if unsafe/complex."""
    if "<<" in cmd or "$(" in cmd or "`" in cmd:
        return None
    parts = []
    buf = []
    i = 0
    n = len(cmd)
    in_sq = False
    in_dq = False
    while i < n:
        ch = cmd[i]
        if in_sq:
            buf.append(ch)
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if in_dq:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(cmd[i + 1])
                i += 2
                continue
            if ch == '"':
                in_dq = False
            i += 1
            continue
        # Outside quotes
        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(cmd[i + 1])
            i += 2
            continue
        if ch == "'":
            in_sq = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_dq = True
            buf.append(ch)
            i += 1
            continue
        if ch in ("(", ")"):
            return None
        if ch == "#" and (not buf or buf[-1].isspace()):
            # Comment runs to end of line
            while i < n and cmd[i] != "\n":
                buf.append(cmd[i])
                i += 1
            continue
        if cmd[i : i + 2] in ("&&", "||"):
            parts.append(("".join(buf), cmd[i : i + 2]))
            buf = []
            i += 2
            continue
        if ch in (";", "\n"):
            parts.append(("".join(buf), ch))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    if in_sq or in_dq:
        return None
    parts.append(("".join(buf), ""))
    return parts


def _has_unsafe_seg_ops(seg: str) -> bool:
    """Detect unquoted pipes, redirections, or background '&' inside a single segment."""
    in_sq = False
    in_dq = False
    i = 0
    n = len(seg)
    while i < n:
        ch = seg[i]
        if in_sq:
            if ch == "'":
                in_sq = False
        elif in_dq:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_dq = False
        else:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "'":
                in_sq = True
            elif ch == '"':
                in_dq = True
            elif ch in ("|", ">", "<", "&"):
                return True
        i += 1
    return False


def _rewrite_segment(seg: str, ad_bin: str) -> str | None:
    """Rewrite one simple shell segment into an `ad` invocation if safe and high-leverage."""
    stripped = seg.strip()
    if not stripped or stripped.startswith("#"):
        return None
    if _has_unsafe_seg_ops(stripped):
        return None
    try:
        tokens = shlex.split(stripped)
    except ValueError:
        return None
    if not tokens:
        return None

    # Preserve leading VAR=val env assignments (and respect explicit ADEPT_BYPASS)
    env_prefix = []
    idx = 0
    while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
        if tokens[idx].startswith(("ADEPT_BYPASS=", "ADEPT_IN_SHIM=")):
            return None
        env_prefix.append(tokens[idx])
        idx += 1
    if idx >= len(tokens):
        return None

    cmd_tokens = tokens[idx:]
    prog = cmd_tokens[0].rsplit("/", 1)[-1]
    args = cmd_tokens[1:]

    if prog in _CONTROL_WORDS or prog in ("ad", "adept", "cd", "export", "set", "unset"):
        return None

    rewritten_tokens = None
    if prog == "pytest":
        if not any(a in _PYTEST_BYPASS for a in args):
            rewritten_tokens = [ad_bin, "test", "--runner", "pytest", "--", *args]
    elif prog == "ruff":
        if args and args[0] == "check":
            rest = args[1:]
            if not any(a in _RUFF_BYPASS_EXACT or a.startswith(_RUFF_BYPASS_PREFIX) for a in rest):
                rewritten_tokens = [ad_bin, "lint", "--tool", "ruff", "--", *rest]
    elif prog in _LINT_BINS:
        if not any(a in ("--version", "-V", "--help", "-h", "--json", "--format=json") for a in args):
            rewritten_tokens = [ad_bin, "lint", "--tool", prog, "--", *args]
    elif prog == "git":
        if args:
            sub, rest = args[0], args[1:]
            if sub == "diff" and not any(a in _GIT_DIFF_BYPASS for a in rest):
                rewritten_tokens = [ad_bin, "diff", *rest]
            elif sub == "status" and not rest:
                rewritten_tokens = [ad_bin, "status"]
            elif sub == "log" and not any(a.startswith(_GIT_LOG_BYPASS_PREFIX) for a in rest):
                rewritten_tokens = [ad_bin, "git", "log", *rest]
    elif prog == "cargo" and args:
        sub, rest = args[0], args[1:]
        if sub == "test" and not any(a in ("--help", "-h") for a in rest):
            rewritten_tokens = [ad_bin, "test", "--runner", "cargo", "--", *rest]
        elif sub == "clippy" and not any(a in ("--help", "-h") for a in rest):
            rewritten_tokens = [ad_bin, "lint", "--tool", "clippy", "--", *rest]
    elif prog == "go" and args and args[0] == "test":
        rest = args[1:]
        if not any(a in ("--help", "-h", "-json") for a in rest):
            rewritten_tokens = [ad_bin, "test", "--runner", "go", "--", *rest]
    elif prog in ("docker", "kubectl") and args and args[0] in _CONTAINER_HUMAN_SUBS:
        if not any(a.startswith(_CONTAINER_BYPASS_PREFIX) for a in args[1:]):
            rewritten_tokens = [ad_bin, "run", "--", prog, *args]

    if rewritten_tokens is None:
        return None
    full = [*env_prefix, *rewritten_tokens]
    lead_ws = seg[: len(seg) - len(seg.lstrip(" \t"))]
    trail_ws = seg[len(seg.rstrip(" \t")) :]
    return lead_ws + " ".join(shlex.quote(t) for t in full) + trail_ws


def should_wrap(cmd: str, ad_bin: str | None = None) -> str | None:
    """Rewrite safe compressible segments in a single or chained shell command. Returns None if unchanged."""
    s = cmd.strip()
    if not s:
        return None
    chain = _split_shell_chain(cmd)
    if chain is None:
        return None
    # Bail if any segment starts with a shell control keyword (compound block)
    for seg, _sep in chain:
        first = seg.strip().split(None, 1)[0] if seg.strip() else ""
        if first in _CONTROL_WORDS:
            return None
    ad = ad_bin or shutil.which("ad") or "ad"
    changed = False
    out = []
    for seg, sep in chain:
        rw = _rewrite_segment(seg, ad)
        if rw is not None:
            out.append(rw + sep)
            changed = True
        else:
            out.append(seg + sep)
    return "".join(out) if changed else None
'''

# Execute _REWRITER_CODE into this module's namespace so rewrite_shell_command and HOOK_SCRIPT share 100% identical logic
_REWRITER_NS: dict[str, object] = {}
exec(_REWRITER_CODE, _REWRITER_NS)
rewrite_shell_command = _REWRITER_NS["should_wrap"]

HOOK_SCRIPT = (
    '#!/usr/bin/env python3\n'
    '"""Claude Code PreToolUse hook: transparently routes noisy shell commands (including chained &&/;) through `ad`."""\n'
    'import json\n'
    'import sys\n'
    + _REWRITER_CODE
    + '''

def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return
    if payload.get("tool_name") != "Bash":
        return
    tool_input = payload.get("tool_input") or {}
    cmd = tool_input.get("command", "")
    rewritten = should_wrap(cmd)
    if rewritten:
        out = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
                "updatedInput": {**tool_input, "command": rewritten},
            }
        }
        print(json.dumps(out))


if __name__ == "__main__":
    main()
'''
)

SHIM_TEMPLATE = '''#!/bin/sh
# Transparent zero-primer adept shim for `{bin_name}`
if [ -n "$ADEPT_IN_SHIM" ] || [ -n "$ADEPT_BYPASS" ]; then
  exec "{real_bin}" "$@"
fi
export ADEPT_IN_SHIM=1
exec "{ad_bin}" {ad_dispatch} "$@"
'''

SAFE_SHIM_SPECS: dict[str, tuple[str, tuple[str, ...]]] = {
    "mypy": ("lint --tool mypy --", ()),
    "pyright": ("lint --tool pyright --", ()),
    "flake8": ("lint --tool flake8 --", ()),
    "tsc": ("lint --tool tsc --", ()),
    "eslint": ("lint --tool eslint --", ()),
    "docker": ("run -- docker", ()),
    "kubectl": ("run -- kubectl", ()),
}


def cmd_hook(argv: list[str]) -> int:
    """`ad hook [print | install-claude | install-shims | primer | test CMD]`: install or test transparent hooks/shims."""
    p = argparse.ArgumentParser(prog="ad hook", description="Generate, test, or install transparent zero-primer agent hooks & shims")
    p.add_argument("action", nargs="?", default="print", choices=["print", "install-claude", "install-shims", "primer", "test"])
    p.add_argument("command", nargs="*", help="command string to preview with `ad hook test`")
    p.add_argument("--dir", default=str(Path.home() / ".local" / "share" / "adept"))
    args = p.parse_args(argv)

    if args.action == "print":
        print(HOOK_SCRIPT)
        return 0

    if args.action == "test":
        raw_cmd = " ".join(args.command).strip()
        if not raw_cmd:
            raise AdeptError("usage: ad hook test 'cd repo && pytest -q'", code=2)
        rewritten = rewrite_shell_command(raw_cmd, ad_bin="ad")
        if rewritten:
            print(f"rewritten: {rewritten}")
        else:
            print(f"unchanged: {raw_cmd}")
        return 0

    if args.action == "primer":
        primer_path = Path(__file__).resolve().parents[3] / "llms.txt"
        if primer_path.exists():
            print(primer_path.read_text(encoding="utf-8").strip())
        else:
            print("`ad` compact CLI: ctx|map|sym|trace|routes|deps|find|read|grep|edit|replace|hist|status|diff|log|data|sql|check|test|lint|batch|peek @id")
        return 0

    if args.action == "install-shims":
        shim_dir = Path(args.dir)
        shim_dir.mkdir(parents=True, exist_ok=True)
        ad_bin = str(Path(sys.executable).parent / "ad")
        if not Path(ad_bin).exists():
            ad_bin = shutil.which("ad") or "ad"
        installed: list[str] = []
        clean_path = ":".join(p_ for p_ in os.environ.get("PATH", "").split(":") if Path(p_ or ".").resolve() != shim_dir.resolve())
        for bin_name, (ad_dispatch, _) in SAFE_SHIM_SPECS.items():
            real_bin = shutil.which(bin_name, path=clean_path)
            if not real_bin:
                cand = Path(sys.executable).parent / bin_name
                if cand.is_file():
                    real_bin = str(cand)
            if not real_bin:
                continue
            shim_path = shim_dir / bin_name
            shim_path.write_text(
                SHIM_TEMPLATE.format(bin_name=bin_name, real_bin=real_bin, ad_bin=ad_bin, ad_dispatch=ad_dispatch),
                encoding="utf-8",
            )
            shim_path.chmod(shim_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            installed.append(bin_name)

        # Smart `pytest` shim
        real_pytest = shutil.which("pytest", path=clean_path) or (
            str(Path(sys.executable).parent / "pytest") if (Path(sys.executable).parent / "pytest").is_file() else None
        )
        if real_pytest:
            pt_shim = shim_dir / "pytest"
            pt_shim.write_text(
                f'''#!/bin/sh
if [ -n "$ADEPT_IN_SHIM" ] || [ -n "$ADEPT_BYPASS" ]; then exec "{real_pytest}" "$@"; fi
for a in "$@"; do
  case "$a" in --version|-V|--help|-h|--collect-only|--co|--fixtures) exec "{real_pytest}" "$@" ;; esac
done
export ADEPT_IN_SHIM=1
exec "{ad_bin}" test --runner pytest -- "$@"
''',
                encoding="utf-8",
            )
            pt_shim.chmod(pt_shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            installed.append("pytest")

        # Smart `ruff` shim
        real_ruff = shutil.which("ruff", path=clean_path) or (
            str(Path(sys.executable).parent / "ruff") if (Path(sys.executable).parent / "ruff").is_file() else None
        )
        if real_ruff:
            rf_shim = shim_dir / "ruff"
            rf_shim.write_text(
                f'''#!/bin/sh
if [ -n "$ADEPT_IN_SHIM" ] || [ -n "$ADEPT_BYPASS" ]; then exec "{real_ruff}" "$@"; fi
case "$1" in
  check)
    for a in "$@"; do
      case "$a" in --output-format=json*|--output-format=github*|--output-format=gitlab*|--output-format=sarif*|--statistics|--show-files|--help|-h) exec "{real_ruff}" "$@" ;; esac
    done
    export ADEPT_IN_SHIM=1; exec "{ad_bin}" lint --tool ruff -- "$@" ;;
  *) exec "{real_ruff}" "$@" ;;
esac
''',
                encoding="utf-8",
            )
            rf_shim.chmod(rf_shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            installed.append("ruff")

        # Smart `git` shim: compresses `git diff`, bare `git status`, and plain `git log`
        real_git = shutil.which("git", path=clean_path)
        if real_git:
            git_shim = shim_dir / "git"
            git_shim.write_text(
                f'''#!/bin/sh
if [ -n "$ADEPT_IN_SHIM" ] || [ -n "$ADEPT_BYPASS" ]; then exec "{real_git}" "$@"; fi
case "$1" in
  diff)
    for a in "$@"; do
      case "$a" in --name-only|--numstat|--stat|--check|--raw|-z|--shortstat|--exit-code|--quiet|--help|-h) exec "{real_git}" "$@" ;; esac
    done
    export ADEPT_IN_SHIM=1; shift; exec "{ad_bin}" diff "$@" ;;
  status)
    if [ "$#" -eq 1 ]; then
      export ADEPT_IN_SHIM=1; exec "{ad_bin}" status
    fi
    exec "{real_git}" "$@" ;;
  log)
    for a in "$@"; do
      case "$a" in --format*|--pretty*|--stat*|--numstat*|--shortstat*|--name-only*|--name-status*|--raw|-z|--oneline|-p|--patch|-S*|-G*|-L*|--help|-h) exec "{real_git}" "$@" ;; esac
    done
    export ADEPT_IN_SHIM=1; shift; exec "{ad_bin}" git log "$@" ;;
  *) exec "{real_git}" "$@" ;;
esac
''',
                encoding="utf-8",
            )
            git_shim.chmod(git_shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            installed.append("git")

        print(f"installed {len(installed)} zero-primer shims in {shim_dir}: {', '.join(installed)}")
        print(f'Activate with: export PATH="{shim_dir}:$PATH"')
        return 0

    if args.action == "install-claude":
        hook_dir = Path(args.dir)
        hook_dir.mkdir(parents=True, exist_ok=True)
        hook_file = hook_dir / "claude-pretooluse.py"
        hook_file.write_text(HOOK_SCRIPT, encoding="utf-8")
        hook_file.chmod(hook_file.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        settings_path = Path.home() / ".claude" / "settings.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings: dict = {}
        if settings_path.exists():
            try:
                settings = json.loads(settings_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise AdeptError(f"cannot parse {settings_path}: {exc}", code=2) from exc

        hooks = settings.setdefault("hooks", {})
        pre = hooks.setdefault("PreToolUse", [])
        entry = {"matcher": "Bash", "hooks": [{"type": "command", "command": str(hook_file)}]}
        if not any(h.get("matcher") == "Bash" and any(str(hook_file) in x.get("command", "") for x in h.get("hooks", [])) for h in pre if isinstance(h, dict)):
            pre.append(entry)
            settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
            print(f"installed Claude Code hook: {hook_file} -> {settings_path}")
        else:
            print(f"updated Claude Code hook script: {hook_file} (already registered in {settings_path})")
        return 0

    return 0
