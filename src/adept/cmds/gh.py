"""`ad gh`: ultra-compact GitHub CLI wrapper (PRs, issues, checks, runs, comments, files, reviews)."""

from __future__ import annotations

import argparse
import json
from collections import OrderedDict

from adept.core import AdeptError, clip_line, emit_bounded, run_cmd
from adept.formatters import format_paths, format_table


def _gh(args: list[str], repo: str | None = None) -> tuple[int, str, str]:
    cmd = ["gh", *args]
    if repo and "-R" not in args and "--repo" not in args:
        cmd.extend(["-R", repo])
    res = run_cmd(cmd)
    return res.returncode, res.stdout.decode("utf-8", errors="replace"), res.stderr.decode("utf-8", errors="replace")


def _gh_json(args: list[str], repo: str | None = None):
    rc, out, err = _gh(args, repo=repo)
    if rc != 0:
        raise AdeptError(err.strip() or f"gh {' '.join(args[:2])} failed", code=rc or 2)
    return json.loads(out) if out.strip() else None


def cmd_gh(argv: list[str]) -> int:
    """`ad gh <subcmd>`: pr | issue | checks | runs | jobs | comments | files | info | workflows."""
    p = argparse.ArgumentParser(prog="ad gh", description="Token-minimal GitHub reads via gh CLI")
    p.add_argument("-R", "--repo", help="target OWNER/REPO")
    sub = p.add_subparsers(dest="action", required=True)

    p_pr = sub.add_parser("pr", help="PR summary or list")
    p_pr.add_argument("number", nargs="?", help="PR number (omit to list open PRs)")
    p_pr.add_argument("-n", "--limit", type=int, default=15)
    p_pr.add_argument("--body", action="store_true", help="include PR body")

    p_is = sub.add_parser("issue", help="issue summary or list")
    p_is.add_argument("number", nargs="?", help="issue number (omit to list open issues)")
    p_is.add_argument("-n", "--limit", type=int, default=15)
    p_is.add_argument("--body", action="store_true")

    p_ch = sub.add_parser("checks", help="PR checks grouped by state")
    p_ch.add_argument("number")

    p_ru = sub.add_parser("runs", help="recent workflow runs or inspect run ID")
    p_ru.add_argument("run_id", nargs="?")
    p_ru.add_argument("-n", "--limit", type=int, default=10)

    p_cm = sub.add_parser("comments", help="issue/PR comments (recent N)")
    p_cm.add_argument("number")
    p_cm.add_argument("-n", "--limit", type=int, default=5)
    p_cm.add_argument("--kind", choices=["issue", "pr"], default="issue")

    p_fl = sub.add_parser("files", help="changed files in a PR (prefix-factored)")
    p_fl.add_argument("number")

    sub.add_parser("info", help="repo name, default branch, visibility")

    args = p.parse_args(argv)

    if args.action == "info":
        data = _gh_json(["repo", "view", "--json", "nameWithOwner,defaultBranchRef,visibility,url"], args.repo)
        branch = (data.get("defaultBranchRef") or {}).get("name", "")
        print(f"{data.get('nameWithOwner')} default:{branch} {data.get('visibility')}")
        return 0

    if args.action == "pr":
        if not args.number:
            rows = _gh_json(["pr", "list", "--limit", str(args.limit), "--json", "number,state,title,headRefName,author"], args.repo) or []
            tbl = [[r["number"], r["state"], (r.get("author") or {}).get("login", ""), r.get("headRefName", ""), clip_line(r.get("title", ""), 80)] for r in rows]
            print(emit_bounded(format_table(["#", "state", "author", "branch", "title"], tbl), label="gh pr list"))
            return 0
        fields = "number,state,title,baseRefName,headRefName,headRefOid,mergeable,isDraft,author,labels,reviewDecision"
        if args.body:
            fields += ",body"
        d = _gh_json(["pr", "view", args.number, "--json", fields], args.repo)
        labels = ",".join(l["name"] for l in d.get("labels", []))
        out = [
            f"PR#{d['number']} {d['state']}" + (" DRAFT" if d.get("isDraft") else "") + f" | {d.get('headRefName')}->{d.get('baseRefName')} ({(d.get('headRefOid') or '')[:7]})",
            f"title: {d.get('title')}",
            f"author: {(d.get('author') or {}).get('login', '')} review: {d.get('reviewDecision') or '-'} mergeable: {d.get('mergeable') or '-'}" + (f" labels: {labels}" if labels else ""),
        ]
        if args.body and d.get("body"):
            out.append("---\n" + d["body"].strip())
        print(emit_bounded("\n".join(out), label=f"gh pr {args.number}"))
        return 0

    if args.action == "issue":
        if not args.number:
            rows = _gh_json(["issue", "list", "--limit", str(args.limit), "--json", "number,state,title,labels,author"], args.repo) or []
            tbl = [[r["number"], r["state"], (r.get("author") or {}).get("login", ""), ",".join(l["name"] for l in r.get("labels", [])), clip_line(r.get("title", ""), 80)] for r in rows]
            print(emit_bounded(format_table(["#", "state", "author", "labels", "title"], tbl), label="gh issue list"))
            return 0
        fields = "number,state,title,author,labels,assignees" + (",body" if args.body else "")
        d = _gh_json(["issue", "view", args.number, "--json", fields], args.repo)
        labels = ",".join(l["name"] for l in d.get("labels", []))
        assignees = ",".join(a["login"] for a in d.get("assignees", []))
        out = [
            f"#{d['number']} {d['state']} | {d.get('title')}",
            f"author: {(d.get('author') or {}).get('login', '')}" + (f" labels: {labels}" if labels else "") + (f" assignees: {assignees}" if assignees else ""),
        ]
        if args.body and d.get("body"):
            out.append("---\n" + d["body"].strip())
        print(emit_bounded("\n".join(out), label=f"gh issue {args.number}"))
        return 0

    if args.action == "checks":
        rc, out, err = _gh(["pr", "checks", args.number, "--json", "name,state,bucket,workflow"], args.repo)
        if not out.strip():
            raise AdeptError(err.strip() or "no checks", code=rc or 1)
        items = json.loads(out)
        by_bucket: OrderedDict[str, list[str]] = OrderedDict()
        for it in items:
            b = it.get("bucket") or it.get("state") or "unknown"
            by_bucket.setdefault(b, []).append(it.get("name", ""))
        lines = [f"{b}({len(names)}): {', '.join(names[:20])}" + (f" +{len(names) - 20}" if len(names) > 20 else "") for b, names in by_bucket.items()]
        print("\n".join(lines))
        return rc

    if args.action == "runs":
        if not args.run_id:
            rows = _gh_json(["run", "list", "--limit", str(args.limit), "--json", "databaseId,workflowName,status,conclusion,headBranch"], args.repo) or []
            tbl = [[r["databaseId"], r.get("status", ""), r.get("conclusion") or "-", r.get("headBranch", ""), clip_line(r.get("workflowName", ""), 50)] for r in rows]
            print(format_table(["id", "status", "concl", "branch", "workflow"], tbl))
            return 0
        d = _gh_json(["run", "view", args.run_id, "--json", "databaseId,status,conclusion,workflowName,jobs"], args.repo)
        out = [f"run {d['databaseId']} {d.get('workflowName')} | {d.get('status')}/{d.get('conclusion') or '-'}"]
        for job in d.get("jobs", []):
            out.append(f"  job {job.get('name')} [{job.get('status')}/{job.get('conclusion') or '-'}]")
            for st in job.get("steps", []):
                if st.get("conclusion") not in ("success", "skipped"):
                    out.append(f"    #{st.get('number')} {st.get('name')} [{st.get('status')}/{st.get('conclusion') or '-'}]")
        print(emit_bounded("\n".join(out), label=f"gh run {args.run_id}"))
        return 0

    if args.action == "comments":
        d = _gh_json([args.kind, "view", args.number, "--json", "comments"], args.repo)
        comments = (d or {}).get("comments", [])
        tail = comments[-args.limit :]
        out = [f"{len(comments)} comments (showing last {len(tail)})"]
        for c in tail:
            author = (c.get("author") or {}).get("login", "?")
            ts = (c.get("createdAt") or "")[:10]
            body = clip_line(" ".join((c.get("body") or "").split()), 240)
            out.append(f"@{author} {ts}: {body}")
        print(emit_bounded("\n".join(out), label=f"gh comments {args.number}"))
        return 0

    if args.action == "files":
        d = _gh_json(["pr", "view", args.number, "--json", "files"], args.repo)
        files = [f["path"] for f in (d or {}).get("files", [])]
        print(emit_bounded(f"{len(files)} files\n" + format_paths(files), full_text="\n".join(files), label=f"gh files {args.number}"))
        return 0

    return 0
