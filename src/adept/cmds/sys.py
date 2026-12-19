"""System, network, container, and cloud commands: `proc`, `ports`, `disk`, `svc`, `env`, `http`, `docker`, `kube`, `ssh`."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import urllib.error
import urllib.request

from adept.core import AdeptError, clip_line, emit_bounded, format_bytes, run_cmd, strip_ansi
from adept.formatters import fold_log_lines, format_table, to_toon

SECRET_KEY_RE = re.compile(r"(?:SECRET|TOKEN|KEY|PASS(?:WORD)?|CRED|AUTH|PRIVATE|COOKIE|DSN|APIKEY)", re.IGNORECASE)


def cmd_proc(argv: list[str]) -> int:
    """`ad proc [FILTER]`: compact process table + optional Linux procfs cwd/exe lookup for a PID."""
    p = argparse.ArgumentParser(prog="ad proc", description="Compact process list or PID inspection")
    p.add_argument("target", nargs="?", default="", help="PID or substring filter")
    p.add_argument("-n", "--limit", type=int, default=25)
    args = p.parse_args(argv)

    if args.target.isdigit():
        pid = args.target
        proc_dir = f"/proc/{pid}"
        if os.path.isdir(proc_dir):
            def _readlink(p_: str) -> str:
                try:
                    return os.readlink(p_)
                except OSError:
                    return "?"

            def _read(p_: str) -> str:
                try:
                    return open(p_, "rb").read().replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
                except OSError:
                    return "?"

            print(f"pid:{pid} exe:{_readlink(proc_dir + '/exe')} cwd:{_readlink(proc_dir + '/cwd')}\ncmd: {clip_line(_read(proc_dir + '/cmdline'), 200)}")
            return 0

    res = run_cmd(["ps", "-eo", "pid,pcpu,pmem,rss,comm,args", "--sort=-rss"])
    lines = res.stdout.decode("utf-8", errors="replace").splitlines()[1:]
    filt = args.target.casefold()
    rows = []
    for ln in lines:
        parts = ln.strip().split(None, 5)
        if len(parts) < 5:
            continue
        pid, cpu, mem, rss_kb, comm = parts[:5]
        cmdline = parts[5] if len(parts) > 5 else comm
        if filt and filt not in cmdline.casefold() and filt != pid:
            continue
        rss = format_bytes(int(rss_kb) * 1024) if rss_kb.isdigit() else rss_kb
        rows.append([pid, f"{cpu}%", rss, clip_line(cmdline, 90)])
    if not rows:
        return 1
    out = format_table(["pid", "cpu", "rss", "cmd"], rows[: args.limit])
    if len(rows) > args.limit:
        out += f"\n... (+{len(rows) - args.limit} procs)"
    print(out)
    return 0


def cmd_ports(argv: list[str]) -> int:
    """`ad ports [FILTER]`: compact listening TCP/UDP ports with process names."""
    p = argparse.ArgumentParser(prog="ad ports", description="Listening network ports with PID/process")
    p.add_argument("filter", nargs="?", default="")
    args = p.parse_args(argv)

    if shutil.which("ss"):
        res = run_cmd(["ss", "-tulnpH"])
        lines = res.stdout.decode("utf-8", errors="replace").splitlines()
        rows = []
        for ln in lines:
            parts = ln.split()
            if len(parts) < 5:
                continue
            proto, local = parts[0], parts[4]
            proc_s = " ".join(parts[6:]) if len(parts) > 6 else ""
            m = re.search(r'"([^"]+)",pid=(\d+)', proc_s)
            proc = f"{m.group(1)}({m.group(2)})" if m else proc_s[:30]
            if args.filter and args.filter.casefold() not in f"{proto} {local} {proc}".casefold():
                continue
            rows.append([proto, local, proc])
        print(format_table(["proto", "listen", "proc"], rows) if rows else "no listening ports")
        return 0 if rows else 1
    raise AdeptError("ss command not available", code=2)


def cmd_disk(argv: list[str]) -> int:
    """`ad disk [PATH]`: instant filesystem free/used/total + optional top-level subdir sizes."""
    p = argparse.ArgumentParser(prog="ad disk", description="Compact disk free space and directory usage")
    p.add_argument("path", nargs="?", default=".")
    p.add_argument("-d", "--du", action="store_true", help="include top 10 largest immediate entries")
    args = p.parse_args(argv)

    usage = shutil.disk_usage(args.path)
    pct = (usage.used / usage.total * 100.0) if usage.total else 0.0
    out = [f"disk {args.path}: free={format_bytes(usage.free)} used={format_bytes(usage.used)} ({pct:.1f}%) total={format_bytes(usage.total)}"]
    if args.du:
        res = run_cmd(["du", "-sb", "--max-depth=1", args.path], merge_stderr=False)
        items = []
        for ln in res.stdout.decode("utf-8", errors="replace").splitlines():
            sz_s, _, name = ln.partition("\t")
            if sz_s.isdigit() and name != args.path:
                items.append((int(sz_s), name))
        items.sort(reverse=True)
        for sz, name in items[:10]:
            out.append(f"  {format_bytes(sz):>6s}  {name}")
    print("\n".join(out))
    return 0


def cmd_svc(argv: list[str]) -> int:
    """`ad svc`: compact systemd unit status, logs, or timers (user or --system, local or --host)."""
    p = argparse.ArgumentParser(prog="ad svc", description="Compact systemd service status and logs")
    p.add_argument("unit", nargs="?", default="", help="systemd unit name (or 'timers')")
    p.add_argument("--system", action="store_true", help="use system manager instead of --user")
    p.add_argument("--host", help="run over SSH on HOST")
    p.add_argument("-l", "--logs", type=int, default=0, metavar="N", help="include last N journal lines")
    args = p.parse_args(argv)

    prefix = ["ssh", args.host] if args.host else []
    scope = [] if args.system else ["--user"]

    if args.unit == "timers" or not args.unit:
        cmd = [*prefix, "systemctl", *scope, "list-timers" if args.unit == "timers" else "list-units", "--no-pager", "--no-legend", "--plain"]
        res = run_cmd(cmd, merge_stderr=True)
        lines = [l.strip() for l in res.stdout.decode("utf-8", errors="replace").splitlines() if l.strip()]
        print(emit_bounded("\n".join(clip_line(l, 120) for l in lines[:40]), label="svc list"))
        return res.returncode

    props = "Id,ActiveState,SubState,MainPID,MemoryCurrent,ExecMainStatus"
    cmd = [*prefix, "systemctl", *scope, "show", args.unit, f"-p{props}"]
    res = run_cmd(cmd, merge_stderr=True)
    kv = {}
    for ln in res.stdout.decode("utf-8", errors="replace").splitlines():
        if "=" in ln:
            k, _, v = ln.partition("=")
            kv[k] = v
    mem = format_bytes(int(kv["MemoryCurrent"])) if kv.get("MemoryCurrent", "").isdigit() else "-"
    out = [f"{kv.get('Id', args.unit)} {kv.get('ActiveState', '?')}/{kv.get('SubState', '?')} pid={kv.get('MainPID', '0')} mem={mem} exit={kv.get('ExecMainStatus', '-')}"]

    if args.logs > 0:
        jcmd = [*prefix, "journalctl", *scope, "-u", args.unit, f"-n{args.logs}", "--no-pager", "-o", "short-iso"]
        jres = run_cmd(jcmd, merge_stderr=True)
        jlines = jres.stdout.decode("utf-8", errors="replace").splitlines()
        folded, _ = fold_log_lines(jlines, max_groups=25)
        if folded:
            out.append(folded)
    print("\n".join(out))
    return 0 if kv.get("ActiveState") == "active" else 1


def cmd_env(argv: list[str]) -> int:
    """`ad env [PATTERN]`: filtered environment variables with automatic secret redaction."""
    p = argparse.ArgumentParser(prog="ad env", description="Filtered environment variables (auto-redacts secrets)")
    p.add_argument("pattern", nargs="?", default="", help="regex/substring filter on variable names")
    p.add_argument("--unmask", action="store_true", help="do not redact secret-looking values")
    args = p.parse_args(argv)

    rx = re.compile(args.pattern, re.IGNORECASE) if args.pattern else None
    rows = []
    for k in sorted(os.environ):
        if rx and not rx.search(k):
            continue
        v = os.environ[k]
        if not args.unmask and SECRET_KEY_RE.search(k) and v:
            v = f"<redacted:{len(v)}c>"
        else:
            v = clip_line(v, 100)
        rows.append(f"{k}={v}")
    if not rows:
        return 1
    print(emit_bounded("\n".join(rows), label="env"))
    return 0


def cmd_http(argv: list[str]) -> int:
    """`ad http URL`: compact HTTP status, headers, and TOON/clipped body."""
    p = argparse.ArgumentParser(prog="ad http", description="Compact HTTP probe (status, headers, TOON/clipped body)")
    p.add_argument("url")
    p.add_argument("-X", "--method", default="GET")
    p.add_argument("-H", "--header", action="append", default=[])
    p.add_argument("-d", "--data", help="request body")
    p.add_argument("--head", action="store_true", help="status and headers only (no body)")
    p.add_argument("-t", "--timeout", type=float, default=15.0)
    args = p.parse_args(argv)

    headers = {}
    for h in args.header:
        k, _, v = h.partition(":")
        headers[k.strip()] = v.strip()
    body_bytes = args.data.encode("utf-8") if args.data else None
    method = "HEAD" if args.head else args.method
    req = urllib.request.Request(args.url, data=body_bytes, headers=headers, method=method)

    try:
        with urllib.request.urlopen(req, timeout=args.timeout) as resp:
            status = resp.status
            eff = resp.geturl()
            ctype = resp.headers.get("Content-Type", "")
            raw = b"" if args.head else resp.read(2 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        status = exc.code
        eff = exc.geturl()
        ctype = exc.headers.get("Content-Type", "") if exc.headers else ""
        raw = exc.read(512 * 1024)
    except Exception as exc:
        raise AdeptError(f"http error: {exc}", code=2) from exc

    out = [f"{status} {eff}" + (f" ({ctype.split(';')[0]})" if ctype else "") + f" [{format_bytes(len(raw))}]"]
    if raw:
        txt = raw.decode("utf-8", errors="replace").strip()
        if "json" in ctype or (txt.startswith(("{", "[")) and txt.endswith(("}", "]"))):
            try:
                out.append(to_toon(json.loads(txt)))
            except Exception:
                out.append(txt)
        else:
            out.append(txt)
    print(emit_bounded("\n".join(out), full_text=raw.decode("utf-8", errors="replace"), label=f"http {args.url}"))
    return 0 if 200 <= status < 400 else 1


def cmd_docker(argv: list[str]) -> int:
    """`ad docker <subcmd>`: ultra-compact docker ps, images, logs, stats, compose."""
    if not argv:
        argv = ["ps"]
    sub, *rest = argv
    if sub == "ps":
        res = run_cmd(["docker", "ps", "--format", "{{.ID}}\t{{.Names}}\t{{.Status}}\t{{.Image}}\t{{.Ports}}", *rest], merge_stderr=True)
        raw = res.stdout.decode("utf-8", errors="replace").strip()
        if res.returncode != 0:
            raise AdeptError(raw or "docker ps failed", code=res.returncode)
        rows = [ln.split("\t") for ln in raw.splitlines() if ln.strip()]
        print(format_table(["id", "name", "status", "image", "ports"], rows) if rows else "no containers")
        return 0
    if sub == "images":
        res = run_cmd(["docker", "images", "--format", "{{.Repository}}:{{.Tag}}\t{{.ID}}\t{{.Size}}", *rest], merge_stderr=True)
        raw = res.stdout.decode("utf-8", errors="replace").strip()
        rows = [ln.split("\t") for ln in raw.splitlines() if ln.strip()]
        print(format_table(["image", "id", "size"], rows) if rows else "no images")
        return res.returncode
    if sub == "logs":
        res = run_cmd(["docker", "logs", *rest], merge_stderr=True)
        raw = strip_ansi(res.stdout.decode("utf-8", errors="replace"))
        folded, stats = fold_log_lines(raw.splitlines())
        print(emit_bounded(f"{stats['total']}L -> {stats['groups']} templates ({stats['errors']} err)\n{folded}", full_text=raw, label="docker logs"))
        return res.returncode
    from adept.cmds.run import cmd_run

    return cmd_run(["docker", sub, *rest])


def cmd_kube(argv: list[str]) -> int:
    """`ad kube <subcmd>`: compact kubectl pods, logs, events, get."""
    if not argv:
        argv = ["get", "pods"]
    sub, *rest = argv
    if sub == "pods":
        argv = ["get", "pods", *rest]
    elif sub == "events":
        argv = ["get", "events", "--sort-by=.lastTimestamp", *rest]
    from adept.cmds.run import cmd_run

    return cmd_run(["kubectl", *argv])


def cmd_ssh(argv: list[str]) -> int:
    """`ad ssh HOST [--] COMMAND...`: run a remote command over SSH and compress its output."""
    if len(argv) < 2:
        raise AdeptError("usage: ad ssh HOST COMMAND [ARGS...]", code=2)
    host = argv[0]
    cmd = argv[2:] if argv[1] == "--" else argv[1:]
    from adept.cmds.run import compress_command_output

    res = run_cmd(["ssh", "-o", "BatchMode=yes", host, *cmd], merge_stderr=True)
    raw = strip_ansi(res.stdout.decode("utf-8", errors="replace"))
    compact = compress_command_output(cmd, raw, res.returncode)
    print(emit_bounded(compact, full_text=raw, label=f"ssh {host} {cmd[0]}"))
    return res.returncode
