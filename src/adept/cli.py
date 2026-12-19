"""Ultra-fast lazy CLI dispatcher for `ad` / `adept`."""

from __future__ import annotations

import importlib
import sys

# Map command names -> (module_path, function_name)
# Kept purely as strings so startup never imports unused modules (~15-20ms cold start).
COMMANDS: dict[str, tuple[str, str]] = {
    # Code & reading
    "read": ("adept.cmds.read", "cmd_read"),
    "grep": ("adept.cmds.search", "cmd_grep"),
    "map": ("adept.cmds.code", "cmd_map"),
    "sym": ("adept.cmds.code", "cmd_sym"),
    "ctx": ("adept.cmds.files", "cmd_ctx"),
    "edit": ("adept.cmds.edit", "cmd_edit"),
    "replace": ("adept.cmds.power", "cmd_replace"),
    "trace": ("adept.cmds.power", "cmd_trace"),
    "routes": ("adept.cmds.power", "cmd_routes"),
    "deps": ("adept.cmds.power", "cmd_deps"),
    # Filesystem & docs
    "find": ("adept.cmds.files", "cmd_find"),
    "tree": ("adept.cmds.files", "cmd_tree"),
    "ls": ("adept.cmds.files", "cmd_ls"),
    "stat": ("adept.cmds.files", "cmd_stat"),
    "wc": ("adept.cmds.files", "cmd_wc"),
    "hash": ("adept.cmds.files", "cmd_hash"),
    "md": ("adept.cmds.files", "cmd_md"),
    # Git & GitHub
    "status": ("adept.cmds.git", "cmd_status"),
    "diff": ("adept.cmds.git", "cmd_diff"),
    "git": ("adept.cmds.git", "cmd_git"),
    "hist": ("adept.cmds.power", "cmd_hist"),
    "gh": ("adept.cmds.gh", "cmd_gh"),
    # Logs & structured data
    "log": ("adept.cmds.log", "cmd_log"),
    "data": ("adept.cmds.data", "cmd_data"),
    "json": ("adept.cmds.data", "cmd_data"),
    "csv": ("adept.cmds.data", "cmd_data"),
    "yaml": ("adept.cmds.data", "cmd_data"),
    "toml": ("adept.cmds.data", "cmd_data"),
    "sql": ("adept.cmds.data", "cmd_sql"),
    # Testing, linting & universal proxy
    "test": ("adept.cmds.test", "cmd_test"),
    "lint": ("adept.cmds.lint", "cmd_lint"),
    "check": ("adept.cmds.power", "cmd_check"),
    "run": ("adept.cmds.run", "cmd_run"),
    # System, containers, network
    "proc": ("adept.cmds.sys", "cmd_proc"),
    "ports": ("adept.cmds.sys", "cmd_ports"),
    "disk": ("adept.cmds.sys", "cmd_disk"),
    "svc": ("adept.cmds.sys", "cmd_svc"),
    "env": ("adept.cmds.sys", "cmd_env"),
    "http": ("adept.cmds.sys", "cmd_http"),
    "docker": ("adept.cmds.sys", "cmd_docker"),
    "kube": ("adept.cmds.sys", "cmd_kube"),
    "ssh": ("adept.cmds.sys", "cmd_ssh"),
    # Batching, lossless cache drilldown, tokens, hooks
    "batch": ("adept.cmds.batch", "cmd_batch"),
    "peek": ("adept.cmds.batch", "cmd_peek"),
    "tokens": ("adept.cmds.tokens", "cmd_tokens"),
    "hook": ("adept.cmds.hook", "cmd_hook"),
}

# 1-letter power aliases (all 1 token in BPE!)
ALIASES: dict[str, str] = {
    "r": "read",
    "g": "grep",
    "m": "map",
    "s": "sym",
    "f": "find",
    "t": "test",
    "d": "diff",
    "st": "status",
    "l": "log",
    "j": "data",
    "e": "edit",
    "b": "batch",
    "p": "peek",
    "x": "run",
    "c": "ctx",
    "k": "kube",
}

HELP_TEXT = """adept (`ad`): token-minimal, lossless-recoverable shell toolkit for coding agents.
Code:  ctx [KW] | map [PATH] | sym NAME | trace FILE|SYM | routes [PATH] | deps [DIR] | read FILE[:1-30,-5] | grep PAT
Edit:  edit FILE -o OLD -n NEW [--check CMD] | replace OLD NEW [PATH] [-w -r --dry-run --check CMD]
Files: find [PAT] | tree [DIR] | ls [DIR] | stat FILE... | wc FILE... | hash FILE... | md FILE [HEADING]
Git:   status [-S -p -l N] | diff [-L -S --staged] | hist QUERY [PATH] | git <subcmd> | gh <pr|issue|checks|runs|comments|files>
Data:  log FILE [--tb|--errors|--edges N] | data <shape|rows|tally|stats|get|diff> FILE | sql DB [QUERY]
Exec:  check | test [ARGS] | lint [ARGS] | run [-q] CMD... | batch CMD1 :: CMD2 | peek @ID [RANGE|/PAT/]
Sys:   proc [PAT] | ports | disk [-d] | svc [UNIT] | env [PAT] | http URL | docker | kube | ssh HOST CMD
Meta:  tokens FILE... | tokens A.jsonl :: B.jsonl | hook <print|install-claude|primer>
Tip:   Any other command (`ad pytest`, `ad cargo build`, `ad npm test`) auto-routes through `ad run`.
       Compressed outputs emit [@id NL]; drill down losslessly with `ad peek @id [RANGE|/PAT/]`.
"""


def dispatch(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help", "help"):
        if len(argv) >= 2 and argv[0] == "help":
            target = ALIASES.get(argv[1], argv[1])
            if target in COMMANDS:
                return dispatch([target, "--help"])
        sys.stdout.write(HELP_TEXT)
        return 0
    if argv[0] in ("-V", "--version", "version"):
        from adept import __version__

        print(f"adept {__version__}")
        return 0

    verb = argv[0]
    rest = argv[1:]
    resolved = ALIASES.get(verb, verb)

    if resolved in COMMANDS:
        mod_name, fn_name = COMMANDS[resolved]
        mod = importlib.import_module(mod_name)
        return int(getattr(mod, fn_name)(rest))

    # Seamless auto-proxy fallback: `ad pytest -q`, `ad cargo build`, `ad npm test`, etc.
    from adept.cmds.run import cmd_run

    return cmd_run(["--", verb, *rest])


def main(argv: list[str] | None = None) -> None:
    from adept.core import AdeptError

    args = sys.argv[1:] if argv is None else argv
    try:
        rc = dispatch(args)
    except AdeptError as exc:
        print(exc.render(), file=sys.stderr)
        sys.exit(exc.code)
    except KeyboardInterrupt:
        sys.exit(130)
    except BrokenPipeError:
        sys.exit(0)
    sys.exit(rc)


if __name__ == "__main__":
    main()
