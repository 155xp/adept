"""`ad test`: universal smart test runner (pytest, unittest, jest/vitest, cargo test, go test) with failure clustering."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from collections import OrderedDict

from adept.core import clip_line, emit_bounded, run_cmd, strip_ansi


def compress_pytest_output(raw: str, rc: int) -> str:
    """Cluster pytest failures by (location, error message), strip passing/header bloat."""
    lines = raw.splitlines()
    # Summary line (e.g. "2 failed, 45 passed in 1.23s")
    summary = ""
    for ln in reversed(lines):
        s = ln.strip("= ")
        if re.search(r"\b(?:passed|failed|error|errors|skipped|xfailed|no tests ran)\b", s) and re.search(r"\bin [\d.]+s\b", s):
            summary = s
            break
    if rc == 0:
        return f"PASS: {summary or 'tests passed'}"

    # Parse FAILED lines from short summary or FAILURES blocks
    # Pattern: "FAILED tests/test_x.py::test_foo - AssertionError: ..."
    fail_rows: list[tuple[str, str, str]] = []  # (nodeid, loc, msg)
    short_re = re.compile(r"^(?:FAILED|ERROR)\s+(\S+)(?:\s+-\s+(.+))?$")
    loc_re = re.compile(r"^([^\s:]+\.py:\d+):\s*(?:in\s+\S+)?\s*(.*)$")

    # Collect per-test crash location & error from FAILURES section
    cur_test = ""
    cur_loc = ""
    cur_err = ""
    in_failures = False
    by_test: OrderedDict[str, tuple[str, str]] = OrderedDict()

    def _store_test(name: str, loc: str, err: str) -> None:
        if not name:
            return
        by_test[name] = (loc, err)
        for pfx in ("ERROR collecting ", "ERROR at setup of ", "ERROR at teardown of "):
            if name.startswith(pfx):
                by_test[name[len(pfx) :]] = (loc, err)
                break

    def _is_stdlib_loc(loc_str: str) -> bool:
        return loc_str.startswith("/") or "site-packages/" in loc_str or "dist-packages/" in loc_str

    for ln in lines:
        if re.match(r"^=+\s+(?:FAILURES|ERRORS)\s+=+$", ln):
            in_failures = True
            continue
        if re.match(r"^=+\s+(?:short test summary|warnings summary|\d+ )", ln):
            _store_test(cur_test, cur_loc, cur_err)
            cur_test = cur_loc = cur_err = ""
            in_failures = False
        if in_failures:
            m_hdr = re.match(r"^_+\s+(.+?)\s+_+$", ln)
            if m_hdr:
                _store_test(cur_test, cur_loc, cur_err)
                cur_test = m_hdr.group(1).strip()
                cur_loc = cur_err = ""
                continue
            if ln.startswith(("During handling of the above exception", "The above exception was the direct cause")):
                cur_err = ""
                continue
            m_loc = loc_re.match(ln)
            if m_loc:
                cand_loc = m_loc.group(1)
                if not cur_loc or not _is_stdlib_loc(cand_loc) or _is_stdlib_loc(cur_loc):
                    cur_loc = cand_loc
                if m_loc.group(2):
                    cur_err = m_loc.group(2).strip()
            elif ln.startswith("E   "):
                e_txt = ln[4:].strip()
                if e_txt:
                    is_exc = bool(re.match(r"^(?:[\w.]*(?:Error|Exception|Warning|Exit)\b|assert )", e_txt))
                    if not cur_err or is_exc:
                        cur_err = f"{cur_err} | {e_txt}" if (cur_err and not is_exc and len(cur_err) < 80 and e_txt not in cur_err) else e_txt
        else:
            m_sh = short_re.match(ln)
            if m_sh:
                node, msg = m_sh.group(1), (m_sh.group(2) or "").strip()
                short_name = node.split("::")[-1]
                loc, err = by_test.get(node) or by_test.get(short_name) or ("", "")
                fail_rows.append((node, loc, err or msg))

    if not fail_rows and by_test:
        for tname, (loc, err) in by_test.items():
            fail_rows.append((tname, loc, err))

    # Deduplicate identical or parameterized-equivalent failures by (loc, normalized error template)
    from adept.formatters import log_template

    clusters: OrderedDict[tuple[str, str], list[tuple[str, str]]] = OrderedDict()
    for node, loc, msg in fail_rows:
        norm = log_template(clip_line(msg, 180)) if msg else ""
        key = (loc, norm)
        clusters.setdefault(key, []).append((node, clip_line(msg, 180)))

    out = [f"FAIL (rc={rc}): {summary or f'{len(fail_rows)} failures'}"]
    for (loc, _norm), items in list(clusters.items())[:12]:
        first_node, first_msg = items[0]
        prefix = f"{len(items)}x " if len(items) > 1 else ""
        loc_part = f" @ {loc}" if loc else ""
        out.append(f"  {prefix}{first_node}{loc_part}")
        if first_msg:
            out.append(f"    {first_msg}")
        if len(items) > 1:
            others = ", ".join(n.split("::")[-1] for n, _ in items[1:4])
            more = f" +{len(items) - 4}" if len(items) > 4 else ""
            out.append(f"    also: {others}{more}")
    if len(clusters) > 12:
        out.append(f"  ... (+{len(clusters) - 12} more failure groups)")

    if not clusters:
        # Collection or syntax error fallback: show last 20 meaningful lines
        tail = [clip_line(l, 160) for l in lines if l.strip()][-20:]
        out.extend(tail)
    return "\n".join(out)


def compress_generic_test(runner: str, raw: str, rc: int) -> str:
    """Compact test compressor for unittest, cargo test, go test, jest/vitest."""
    lines = [l.rstrip() for l in raw.splitlines() if l.strip()]
    if rc == 0:
        # Keep only the final summary lines
        summary_lines = [
            l for l in lines[-12:]
            if re.search(r"\b(?:ok|PASS|passed|test result:|Ran \d+ tests?|Tests:|Test Suites:)\b", l, re.IGNORECASE)
        ]
        return "PASS: " + " | ".join(clip_line(s.strip(), 140) for s in (summary_lines[-3:] or lines[-2:]))

    if runner == "cargo":
        fails = [l for l in lines if l.startswith(("test ", "thread '", "panicked at", "assertion", "left:", "right:", "error[", "test result:")) and not l.endswith("... ok")]
        return f"FAIL (cargo rc={rc}):\n" + "\n".join(clip_line(l, 160) for l in fails[:40])
    if runner == "go":
        fails = [l for l in lines if re.match(r"^(?:--- FAIL:|FAIL\b|\s+\S+\.go:\d+:|panic:)", l)]
        return f"FAIL (go rc={rc}):\n" + "\n".join(clip_line(l, 160) for l in fails[:40])
    if runner in ("jest", "vitest"):
        fails = [l for l in lines if re.search(r"(?:FAIL |● |Expected:|Received:|AssertionError|Tests:|Test Suites:|\bat\s+\S+:\d+)", l)]
        return f"FAIL ({runner} rc={rc}):\n" + "\n".join(clip_line(l, 160) for l in fails[:40])

    # unittest / generic
    from adept.cmds.log import _format_traceback, extract_tracebacks

    tbs = extract_tracebacks(lines)
    out = [f"FAIL ({runner} rc={rc}):"]
    if tbs:
        for tb in tbs[:6]:
            out.append(_format_traceback(tb))
        if len(tbs) > 6:
            out.append(f"... (+{len(tbs) - 6} more tracebacks)")
    else:
        out.extend(clip_line(l, 160) for l in lines[-25:])
    return "\n".join(out)


def _find_pytest_exe() -> str | None:
    for cand in (
        os.path.join(".venv", "bin", "pytest"),
        os.path.join(os.path.dirname(sys.executable), "pytest"),
        shutil.which("pytest") or "",
    ):
        if cand and os.path.isfile(cand):
            return cand
    return None


def _detect_test_cmd(extra: list[str]) -> tuple[str, list[str]]:
    if os.path.exists("Cargo.toml") and shutil.which("cargo"):
        return "cargo", ["cargo", "test", *extra]
    if os.path.exists("go.mod") and shutil.which("go"):
        return "go", ["go", "test", *(extra or ["./..."])]
    if os.path.exists("package.json") and not (os.path.exists("pyproject.toml") or os.path.exists("pytest.ini")):
        if shutil.which("npx"):
            return "vitest", ["npm", "test", "--", *extra]
    py_exe = _find_pytest_exe()
    if py_exe:
        return "pytest", [py_exe, "--tb=short", "--no-header", *extra]
    return "unittest", [sys.executable, "-m", "unittest", *extra]


def cmd_test(argv: list[str]) -> int:
    """`ad test [ARGS...]`: run project tests with failure clustering & lossless @id log."""
    p = argparse.ArgumentParser(prog="ad test", description="Compact smart test runner (auto-detects pytest/cargo/go/jest/unittest)")
    p.add_argument("--runner", choices=["auto", "pytest", "unittest", "cargo", "go", "jest", "vitest"], default="auto")
    args, extra = p.parse_known_args(argv)

    if extra and extra[0] == "--":
        extra = extra[1:]

    if args.runner == "auto":
        runner, cmd = _detect_test_cmd(extra)
    elif args.runner == "pytest":
        exe = _find_pytest_exe() or "pytest"
        tb_flags = [] if any(a.startswith("--tb") for a in extra) else ["--tb=short"]
        hdr_flags = [] if "--no-header" in extra else ["--no-header"]
        runner, cmd = "pytest", [exe, *tb_flags, *hdr_flags, *extra]
    elif args.runner == "unittest":
        runner, cmd = "unittest", [sys.executable, "-m", "unittest", *extra]
    elif args.runner == "cargo":
        runner, cmd = "cargo", ["cargo", "test", *extra]
    elif args.runner == "go":
        runner, cmd = "go", ["go", "test", *(extra or ["./..."])]
    else:
        runner, cmd = args.runner, ["npx", args.runner, *extra]

    res = run_cmd(cmd, merge_stderr=True, timeout=300)
    raw = strip_ansi(res.stdout.decode("utf-8", errors="replace"))
    compact = compress_pytest_output(raw, res.returncode) if runner == "pytest" else compress_generic_test(runner, raw, res.returncode)
    print(emit_bounded(compact, full_text=raw, label="test " + " ".join(extra), force_cache=(res.returncode != 0)))
    return res.returncode
