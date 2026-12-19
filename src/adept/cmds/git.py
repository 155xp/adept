"""Git commands: `ad status`, `ad diff`, and `ad git <subcmd>` with boilerplate-stripped output."""

from __future__ import annotations

import argparse
import re
from collections import OrderedDict

from adept.core import AdeptError, clip_line, emit_bounded, run_cmd, strip_ansi
from adept.formatters import compact_unified_diff, format_line_numbers, format_paths, format_table


def _git(args: list[str], cwd: str | None = None, check: bool = True) -> str:
    res = run_cmd(["git", *args], cwd=cwd)
    if check and res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="replace").strip()
        raise AdeptError(err or f"git {' '.join(args[:2])} failed", code=res.returncode or 2)
    return res.stdout.decode("utf-8", errors="replace")


def _changed_line_ranges(patch: str) -> OrderedDict[str, tuple[list[int], list[int]]]:
    """Extract (deleted_lines, added_lines) per file from a -U0 git diff."""
    result: OrderedDict[str, tuple[list[int], list[int]]] = OrderedDict()
    cur_file = ""
    hunk_re = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            parts = line.split(" b/", 1)
            cur_file = parts[1] if len(parts) == 2 else line[11:]
            result.setdefault(cur_file, ([], []))
        elif cur_file and line.startswith("@@ "):
            m = hunk_re.match(line)
            if m:
                o_s, o_n = int(m.group(1)), int(m.group(2) or "1")
                n_s, n_n = int(m.group(3)), int(m.group(4) or "1")
                if o_n:
                    result[cur_file][0].extend(range(o_s, o_s + o_n))
                if n_n:
                    result[cur_file][1].extend(range(n_s, n_s + n_n))
    return result


def cmd_status(argv: list[str]) -> int:
    """`ad status`: one-shot repo briefing (branch, ahead/behind, staged/unstaged/untracked, diffstat, symbols, log)."""
    p = argparse.ArgumentParser(prog="ad status", description="Compact one-shot Git repo briefing")
    p.add_argument("dir", nargs="?", default=".")
    p.add_argument("-l", "--log", type=int, default=3, metavar="N", help="include latest N commits (default 3, 0=none)")
    p.add_argument("-S", "--symbols", action="store_true", help="include changed symbol names")
    p.add_argument("-p", "--patch", action="store_true", help="include compact diff hunks")
    p.add_argument("--staged", action="store_true", help="focus on staged changes")
    p.add_argument("-g", "--path", action="append", default=[], help="limit to pathspec")
    args = p.parse_args(argv)

    # Branch + HEAD + upstream ahead/behind via porcelain v2
    raw_st = _git(["status", "--porcelain=v2", "--branch", *(["--", *args.path] if args.path else [])], cwd=args.dir)
    branch = "HEAD"
    oid = ""
    ab = ""
    staged: list[str] = []
    unstaged: list[str] = []
    untracked: list[str] = []
    conflicts: list[str] = []

    for line in raw_st.splitlines():
        if line.startswith("# branch.oid "):
            oid = line[13:20]
        elif line.startswith("# branch.head "):
            branch = line[14:]
        elif line.startswith("# branch.ab "):
            ab = " " + line[12:]
        elif line.startswith("1 ") or line.startswith("2 "):
            parts = line.split(" ", 8)
            xy = parts[1]
            path = parts[8].split("\t")[0]
            if xy[0] != ".":
                staged.append(f"{xy[0]} {path}")
            if xy[1] != ".":
                unstaged.append(f"{xy[1]} {path}")
        elif line.startswith("u "):
            conflicts.append(line.split(" ")[-1])
        elif line.startswith("? "):
            untracked.append(line[2:])

    # Diffstat (numstat) indexed by path so we print each changed path ONCE!
    diff_cmd = ["diff", "--numstat"] + (["--cached"] if args.staged else []) + (["--", *args.path] if args.path else [])
    numstat = _git(diff_cmd, cwd=args.dir, check=False).strip()
    stats_by_path: dict[str, str] = {}
    if numstat:
        for ln in numstat.splitlines():
            a, d, fp = ln.split("\t", 2)
            stats_by_path[fp] = f"+{a}/-{d}"

    syms_by_path: dict[str, str] = {}
    if args.symbols:
        patch_u0 = _git(["diff", "-U0"] + (["--cached"] if args.staged else []) + (["--", *args.path] if args.path else []), cwd=args.dir, check=False)
        changed = _changed_line_ranges(patch_u0)
        if changed:
            from adept.cmds.code import extract_symbols

            for fp, (_, added) in changed.items():
                try:
                    syms = extract_symbols(fp)
                except Exception:
                    syms = []
                hit_syms = [s["name"] for s in syms if any(s["start"] <= ln <= s["end"] for ln in added)]
                if hit_syms:
                    syms_by_path[fp] = ",".join(dict.fromkeys(hit_syms))

    out = [f"{branch}@{oid}{ab}"]
    if conflicts:
        out.append(f"CONFLICTS({len(conflicts)}): " + ", ".join(conflicts))
    if not staged and not unstaged and not untracked and not conflicts:
        out[0] += " clean"
    else:
        seen_paths: set[str] = set()
        for label_prefix, entries in (("S:", staged), ("", unstaged)):
            for entry in entries[:30]:
                st_code, _, fp = entry.partition(" ")
                seen_paths.add(fp)
                stat_s = f" {stats_by_path[fp]}" if fp in stats_by_path else ""
                sym_s = f" [{syms_by_path[fp]}]" if fp in syms_by_path else ""
                out.append(f"{label_prefix}{st_code} {fp}{stat_s}{sym_s}")
        for fp, stat_s in stats_by_path.items():
            if fp not in seen_paths:
                sym_s = f" [{syms_by_path[fp]}]" if fp in syms_by_path else ""
                out.append(f"M {fp} {stat_s}{sym_s}")
        if untracked:
            out.append(f"?({len(untracked)}): " + format_paths(untracked[:30]).replace("\n", " ; "))

    if args.patch:
        patch = _git(["diff", "-U2"] + (["--cached"] if args.staged else []) + (["--", *args.path] if args.path else []), cwd=args.dir, check=False)
        if patch:
            out.append(compact_unified_diff(patch))

    if args.log > 0:
        log_out = _git(["log", f"-n{args.log}", "--format=%h %s", *(["--", *args.path] if args.path else [])], cwd=args.dir, check=False).strip()
        if log_out:
            log_lines = [clip_line(l, 100) for l in log_out.splitlines()]
            if len(log_lines) == 1:
                out.append("log: " + log_lines[0])
            else:
                out.append("log:\n " + "\n ".join(log_lines))

    print(emit_bounded("\n".join(out), label="git status"))
    return 1 if conflicts else 0


def cmd_diff(argv: list[str]) -> int:
    """`ad diff`: boilerplate-stripped diff, changed line ranges (-L), or changed symbols (-S)."""
    p = argparse.ArgumentParser(prog="ad diff", description="Compact boilerplate-free Git diff")
    p.add_argument("refs", nargs="*", help="optional rev/range and/or paths")
    p.add_argument("--staged", "--cached", action="store_true", help="staged changes")
    p.add_argument("-U", "--unified", type=int, default=2, help="context lines (default 2)")
    p.add_argument("-L", "--locations", action="store_true", help="changed line ranges only")
    p.add_argument("-S", "--symbols", action="store_true", help="changed symbol names only")
    p.add_argument("--stat", action="store_true", help="compact numstat only")
    p.add_argument("--names", action="store_true", help="changed file paths only")
    p.add_argument("-n", "--limit", type=int, default=400, help="max diff lines (default 400)")
    args, passthrough = p.parse_known_args(argv)

    base = ["diff"]
    if args.staged:
        base.append("--cached")
    refs = [*passthrough, *args.refs]

    if args.names:
        out = _git([*base, "--name-only", *refs]).splitlines()
        print(format_paths(out) if out else "no changes")
        return 0

    if args.stat:
        raw = _git([*base, "--numstat", *refs]).strip()
        if not raw:
            print("no changes")
            return 0
        rows = [ln.split("\t", 2) for ln in raw.splitlines()]
        print(format_table(["file", "+", "-"], [[r[2], r[0], r[1]] for r in rows]))
        return 0

    if args.locations or args.symbols:
        raw = _git([*base, "-U0", *refs])
        changed = _changed_line_ranges(raw)
        if not changed:
            print("no changes")
            return 0
        if args.locations:
            lines = []
            for fp, (old_l, new_l) in changed.items():
                parts = []
                if old_l:
                    parts.append("-" + format_line_numbers(old_l))
                if new_l:
                    parts.append("+" + format_line_numbers(new_l))
                lines.append(f"{fp}: {' '.join(parts)}")
            print("\n".join(lines))
            return 0
        from adept.cmds.code import extract_symbols

        lines = []
        for fp, (_, new_l) in changed.items():
            try:
                syms = extract_symbols(fp)
            except Exception:
                syms = []
            hits = [f"{s['name']}({s['start']}-{s['end']})" for s in syms if any(s["start"] <= ln <= s["end"] for ln in new_l)]
            lines.append(f"{fp}: {', '.join(dict.fromkeys(hits)) or 'module-level'}")
        print("\n".join(lines))
        return 0

    raw = _git([*base, f"-U{args.unified}", *refs])
    if not raw.strip():
        print("no changes")
        return 0
    compact = compact_unified_diff(raw, max_lines=args.limit)
    print(emit_bounded(compact, full_text=raw, label="git diff"))
    return 0


def cmd_git(argv: list[str]) -> int:
    """`ad git <subcmd>`: high-signal compact Git commands + compressed passthrough."""
    if not argv:
        return cmd_status([])
    sub, *rest = argv

    if sub in ("st", "status", "review"):
        return cmd_status(rest)
    if sub == "diff":
        return cmd_diff(rest)
    if sub == "root":
        print(_git(["rev-parse", "--show-toplevel"]).strip())
        return 0
    if sub == "branch":
        print(_git(["branch", "--show-current"]).strip())
        return 0
    if sub == "branches":
        raw = _git(["for-each-ref", "--format=%(HEAD)%(refname:short)\t%(objectname:short)\t%(upstream:trackshort)", "refs/heads"])
        print(raw.strip())
        return 0
    if sub == "upstream":
        print(_git(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"]).strip())
        return 0
    if sub == "origin":
        print(_git(["remote", "get-url", "origin"]).strip())
        return 0
    if sub == "sha":
        revs = rest or ["HEAD"]
        print(_git(["rev-parse", *revs]).strip())
        return 0
    if sub == "log":
        n = "15"
        extra = []
        has_limit = False
        for tok in rest:
            if tok.isdigit():
                n = tok
            else:
                if tok == "-n" or tok.startswith(("-n", "--max-count")) or (tok.startswith("-") and tok[1:].isdigit()):
                    has_limit = True
                extra.append(tok)
        limit_args = [] if has_limit else [f"-n{n}"]
        raw = _git(["log", *limit_args, "--format=%h %ad %an: %s", "--date=short", *extra])
        print(emit_bounded(raw.strip(), label="git log"))
        return 0
    if sub == "show":
        rev = rest[0] if rest else "HEAD"
        hdr = _git(["show", "-s", "--format=%h %ad %an: %s", "--date=short", rev]).strip()
        raw = _git(["show", "--format=", "-U2", *rest])
        print(emit_bounded(f"{hdr}\n{compact_unified_diff(raw)}", full_text=raw, label=f"git show {rev}"))
        return 0
    if sub == "blame":
        if not rest:
            raise AdeptError("usage: ad git blame FILE [-L start,end]", code=2)
        raw = _git(["blame", "--line-porcelain", *rest])
        # Compact blame: group consecutive lines by commit+author
        rows = []
        cur_sha = cur_author = cur_ln = ""
        for line in raw.splitlines():
            if re.match(r"^[0-9a-f]{40} \d+ \d+", line):
                parts = line.split()
                cur_sha, cur_ln = parts[0][:7], parts[2]
            elif line.startswith("author "):
                cur_author = line[7:].split()[0]
            elif line.startswith("\t"):
                rows.append(f"{cur_ln}:{cur_sha}({cur_author}) {clip_line(line[1:], 120)}")
        print(emit_bounded("\n".join(rows), label="git blame"))
        return 0
    if sub == "files":
        rev = rest[0] if rest else "HEAD"
        out = _git(["ls-tree", "-r", "--name-only", rev]).splitlines()
        print(emit_bounded(f"{len(out)} tracked\n" + format_paths(out), full_text="\n".join(out), label=f"git files {rev}"))
        return 0
    if sub == "untracked":
        out = _git(["ls-files", "--others", "--exclude-standard"]).splitlines()
        print(format_paths(out) if out else "none")
        return 0
    if sub == "commit-files":
        rev = rest[0] if rest else "HEAD"
        out = _git(["show", "--pretty=", "--name-only", rev]).splitlines()
        print(format_paths([o for o in out if o]))
        return 0
    if sub == "divergence":
        if len(rest) != 2:
            raise AdeptError("usage: ad git divergence LEFT RIGHT", code=2)
        print(_git(["rev-list", "--left-right", "--count", f"{rest[0]}...{rest[1]}"]).strip())
        return 0
    if sub == "count":
        rev = rest[0] if rest else "HEAD"
        print(_git(["rev-list", "--count", rev]).strip())
        return 0
    if sub == "worktrees":
        raw = _git(["worktree", "list", "--porcelain"])
        wt_rows = []
        cur_p = cur_b = ""
        for ln in raw.splitlines():
            if ln.startswith("worktree "):
                cur_p = ln[9:]
            elif ln.startswith("branch "):
                cur_b = ln[7:].removeprefix("refs/heads/")
            elif ln == "detached":
                cur_b = "(detached)"
            elif not ln and cur_p:
                wt_rows.append(f"{cur_p}\t{cur_b}")
                cur_p = cur_b = ""
        if cur_p:
            wt_rows.append(f"{cur_p}\t{cur_b}")
        print("\n".join(wt_rows))
        return 0
    if sub == "stash":
        if not rest or rest[0] == "list":
            raw = _git(["stash", "list", "--format=%gd %gs"]).strip()
            print(raw or "empty")
            return 0
    if sub == "check":
        res = run_cmd(["git", "diff", "--check", *rest])
        out = strip_ansi(res.stdout.decode("utf-8", errors="replace")).strip()
        print(out or "ok")
        return res.returncode

    # Transparent compressed passthrough for any other git subcommand (commit, push, pull, fetch, merge, rebase, etc.)
    res = run_cmd(["git", sub, *rest], merge_stderr=True)
    raw = strip_ansi(res.stdout.decode("utf-8", errors="replace")).strip()
    # Strip progress noise from clone/fetch/push
    cleaned_lines = [
        ln for ln in raw.splitlines()
        if not re.match(r"^(?:Enumerating|Counting|Compressing|Receiving|Resolving|Writing|Delta compression|Unpacking) ", ln)
    ]
    compact = "\n".join(cleaned_lines).strip() or raw
    if compact:
        print(emit_bounded(compact, full_text=raw, label=f"git {sub}"))
    return res.returncode
