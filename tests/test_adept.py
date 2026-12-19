"""Comprehensive unit and integration tests for adept."""

from __future__ import annotations

import gzip
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from adept.core import clip_line, parse_range_spec, strip_ansi
from adept.formatters import compact_unified_diff, fold_log_lines, format_paths, to_toon

AD = str(Path(sys.executable).parent / "ad")


def run_ad(*args: str, cwd: Path | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run([AD, *args], cwd=cwd, env=merged_env, capture_output=True, text=True, timeout=30)


@pytest.fixture
def sample_repo(tmp_path: Path) -> Path:
    """Create a realistic mini Git repo with Python, TS, logs, JSONL, CSV, Markdown, SQLite, and tests."""
    (tmp_path / "src" / "auth").mkdir(parents=True)
    (tmp_path / "tests").mkdir()
    (tmp_path / "docs").mkdir()

    (tmp_path / "src" / "auth" / "tokens.py").write_text(
        '"""JWT token helpers."""\n'
        "import hashlib\n\n"
        "class TokenManager:\n"
        '    """Manage signed tokens."""\n'
        "    def __init__(self, secret: str) -> None:\n"
        "        self.secret = secret\n\n"
        "    def sign(self, user_id: int) -> str:\n"
        '        raw = f"{user_id}:{self.secret}".encode()\n'
        "        return hashlib.sha256(raw).hexdigest()[:16]\n\n"
        "    def verify(self, user_id: int, token: str) -> bool:\n"
        "        return self.sign(user_id) == token\n\n"
        "def helper_sum(a: int, b: int) -> int:\n"
        "    return a + b\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "auth" / "login.py").write_text(
        "from src.auth.tokens import TokenManager\n\n"
        "def authenticate(user_id: int, token: str, secret: str) -> bool:\n"
        "    mgr = TokenManager(secret)\n"
        "    return mgr.verify(user_id, token)\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "auth" / "logout.py").write_text("def logout(uid: int) -> bool:\n    return True\n", encoding="utf-8")
    (tmp_path / "src" / "auth" / "session.py").write_text("def start_session(uid: int) -> dict:\n    return {'uid': uid}\n", encoding="utf-8")
    (tmp_path / "src" / "client.ts").write_text(
        "export interface Config { url: string; retries: number; }\n"
        "export class ApiClient {\n"
        "  fetch(path: string) {\n"
        "    return path;\n"
        "  }\n"
        "}\n"
        "export function buildUrl(base: string, p: string) {\n"
        "  return base + p;\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "docs" / "GUIDE.md").write_text(
        "# Project Guide\nIntro text.\n\n"
        "## Authentication\nUse TokenManager.sign() to create tokens.\n\n"
        "### Token Rotation\nRotate weekly.\n\n"
        "## Deployment\nRun docker compose up.\n",
        encoding="utf-8",
    )

    # Noisy timestamped log with 500 repetitive INFO lines + 2 errors + Python traceback
    log_lines = []
    for i in range(500):
        log_lines.append(
            f"2026-12-18T10:00:{i % 60:02d}Z INFO req={i:08x} user={100 + i} ip=10.0.1.{i % 250} latency={10 + i % 15}ms ok"
        )
    log_lines.extend([
        "2026-12-18T10:09:01Z ERROR db connection refused host=10.0.2.5:5432 retry=1",
        "2026-12-18T10:09:02Z ERROR db connection refused host=10.0.2.5:5432 retry=2",
        "Traceback (most recent call last):",
        '  File "src/auth/login.py", line 5, in authenticate',
        "    return mgr.verify(user_id, token)",
        "ValueError: invalid secret length",
    ])
    log_text = "\n".join(log_lines) + "\n"
    (tmp_path / "worker.log").write_text(log_text, encoding="utf-8")
    with gzip.open(tmp_path / "worker.log.gz", "wt", encoding="utf-8") as fh:
        fh.write(log_text)

    # JSONL events file
    events = [
        {"id": i, "service": "auth" if i % 2 == 0 else "billing", "status": "fail" if i in (3, 7, 11) else "ok", "ms": 10 + i * 5}
        for i in range(1, 21)
    ]
    (tmp_path / "events.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    (tmp_path / "config_a.json").write_text(json.dumps({"port": 8080, "debug": False, "tags": ["v1"]}), encoding="utf-8")
    (tmp_path / "config_b.json").write_text(json.dumps({"port": 9090, "debug": False, "tags": ["v1", "v2"]}), encoding="utf-8")

    # SQLite DB
    conn = sqlite3.connect(tmp_path / "app.db")
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, role TEXT)")
    conn.executemany("INSERT INTO users VALUES (?, ?, ?)", [(1, "alice", "admin"), (2, "bob", "dev")])
    conn.commit()
    conn.close()

    # Initialize git repo
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=tmp_path, check=True)
    return tmp_path


# --- Core & Formatter Tests ---

def test_strip_ansi_and_cr():
    raw = "\x1b[32mDownloading 10%\rDownloading 50%\rDone!\x1b[0m\nLine 2\r\n"
    assert strip_ansi(raw) == "Done!\nLine 2\n"


def test_clip_line_preserves_head_and_tail():
    s = "A" * 100 + "MIDDLE" + "Z" * 100
    clipped = clip_line(s, 40)
    assert len(clipped) == 40
    assert clipped.startswith("AAA") and clipped.endswith("ZZZ") and "…" in clipped


def test_parse_range_spec():
    assert parse_range_spec("1-3,2-5,-2", 20) == [(1, 5), (19, 20)]


def test_toon_compactness():
    rows = [{"id": i, "name": f"user_{i}", "active": True} for i in range(10)]
    toon = to_toon({"users": rows})
    raw_json = json.dumps({"users": rows}, indent=2)
    assert "users[10]{id,name,active}:" in toon
    assert len(toon) < len(raw_json) * 0.45


def test_format_paths_brace_factoring():
    paths = [
        "src/auth/login.py",
        "src/auth/logout.py",
        "src/auth/session.py",
        "src/auth/tokens.py",
    ]
    compact = format_paths(paths)
    assert "src/auth/ {login,logout,session,tokens}.py" == compact


def test_fold_log_lines_templates_and_errors():
    lines = [f"2026-12-18T10:00:{i:02d}Z INFO req=abcdef{i:04x} latency={i}ms" for i in range(60)]
    lines.append("2026-12-18T10:01:00Z ERROR timeout contacting db 10.0.0.1:5432")
    folded, stats = fold_log_lines(lines)
    assert stats["total"] == 61
    assert stats["groups"] == 2
    assert stats["errors"] == 1
    assert "x60" in folded
    assert "ERROR timeout" in folded


def test_compact_unified_diff():
    raw = (
        "diff --git a/app.py b/app.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1,3 +1,3 @@\n"
        " x = 1\n"
        "-y = 2\n"
        "+y = 3\n"
    )
    c = compact_unified_diff(raw)
    assert "@app.py" in c
    assert "index " not in c
    assert "--- a/" not in c
    assert "+y = 3" in c


# --- CLI Integration Tests ---

def test_read_ranges_edges_symbol_and_fuzzy_hint(sample_repo: Path, tmp_path: Path):
    cache = {"ADEPT_CACHE_DIR": str(tmp_path / "cache")}
    r = run_ad("read", "src/auth/tokens.py:1-5,-2", cwd=sample_repo, env=cache)
    assert r.returncode == 0
    assert "1:\"\"\"JWT token helpers.\"\"\"" in r.stdout
    assert "16:def helper_sum" in r.stdout

    # Enclosing symbol expansion
    r_sym = run_ad("read", "-s", "src/auth/tokens.py:10", cwd=sample_repo, env=cache)
    assert r_sym.returncode == 0
    assert "def sign" in r_sym.stdout

    # Missing file gives fuzzy suggestion
    r_miss = run_ad("read", "tokens.py", cwd=sample_repo, env=cache)
    assert r_miss.returncode == 1
    assert "src/auth/tokens.py" in r_miss.stderr


def test_grep_grouped_context_symbol_and_terms(sample_repo: Path):
    r = run_ad("grep", "TokenManager", "src", cwd=sample_repo)
    assert r.returncode == 0
    assert "@src/auth/login.py" in r.stdout
    assert "@src/auth/tokens.py" in r.stdout

    r_sym = run_ad("grep", "-S", "verify", "src", cwd=sample_repo)
    assert r_sym.returncode == 0
    assert "authenticate" in r_sym.stdout

    r_terms = run_ad("grep", "--terms", "INFO,ERROR,ValueError", "worker.log", cwd=sample_repo)
    assert r_terms.returncode == 0
    assert "INFO (500)" in r_terms.stdout
    assert "ERROR (2)" in r_terms.stdout
    assert "ValueError (1)" in r_terms.stdout


def test_map_and_sym_multi_lang_and_fuzzy_hint(sample_repo: Path):
    r_map = run_ad("map", "src", cwd=sample_repo)
    assert r_map.returncode == 0
    assert "class TokenManager" in r_map.stdout
    assert "sign(user_id:int)->str" in r_map.stdout
    assert "ApiClient" in r_map.stdout
    assert "buildUrl" in r_map.stdout

    r_sym = run_ad("sym", "TokenManager.verify", "src", cwd=sample_repo)
    assert r_sym.returncode == 0
    assert "@src/auth/tokens.py:" in r_sym.stdout
    assert "refs(" in r_sym.stdout
    assert "login.py" in r_sym.stdout

    # Fuzzy suggestion on typoed symbol name
    r_typo = run_ad("sym", "TokenManagr", "src", cwd=sample_repo)
    assert r_typo.returncode == 1
    assert "similar:" in r_typo.stderr and "TokenManager" in r_typo.stderr


def test_find_tree_ls_stat_wc_hash_md_ctx(sample_repo: Path):
    r_find = run_ad("find", "-e", "py", cwd=sample_repo)
    assert r_find.returncode == 0
    assert "{login,logout,session,tokens}.py" in r_find.stdout

    r_tree = run_ad("tree", "--files", cwd=sample_repo)
    assert r_tree.returncode == 0
    assert "auth/" in r_tree.stdout

    r_md = run_ad("md", "docs/GUIDE.md", "Authentication", cwd=sample_repo)
    assert r_md.returncode == 0
    assert "TokenManager.sign()" in r_md.stdout
    assert "Rotate weekly." in r_md.stdout
    assert "docker compose" not in r_md.stdout

    r_ctx = run_ad("ctx", "TokenManager", cwd=sample_repo)
    assert r_ctx.returncode == 0
    assert "git:" in r_ctx.stdout
    assert "class TokenManager" in r_ctx.stdout


def test_git_status_diff_and_symbols(sample_repo: Path):
    # Edit a function and check `ad status -S` and `ad diff -S` / `-L`
    tok_file = sample_repo / "src" / "auth" / "tokens.py"
    tok_file.write_text(tok_file.read_text().replace("return a + b", "return a + b + 1"), encoding="utf-8")

    r_st = run_ad("status", "-S", cwd=sample_repo)
    assert r_st.returncode == 0
    assert "helper_sum" in r_st.stdout
    assert "+1/-1" in r_st.stdout

    r_dl = run_ad("diff", "-L", cwd=sample_repo)
    assert r_dl.returncode == 0
    assert "src/auth/tokens.py:" in r_dl.stdout

    r_ds = run_ad("diff", "-S", cwd=sample_repo)
    assert r_ds.returncode == 0
    assert "helper_sum" in r_ds.stdout


def test_log_clustering_gz_traceback_and_peek(sample_repo: Path, tmp_path: Path):
    env = {"ADEPT_CACHE_DIR": str(tmp_path / "cache")}
    r = run_ad("log", "worker.log.gz", cwd=sample_repo, env=env)
    assert r.returncode == 0
    assert "506L ->" in r.stdout
    assert "x500" in r.stdout
    assert "ValueError: invalid secret length" in r.stdout
    assert "[@" in r.stdout

    # Extract @handle and drill down losslessly with `ad peek`
    handle = r.stdout.split("[@")[1].split()[0]
    r_peek = run_ad("peek", f"@{handle}", "/ValueError/", cwd=sample_repo, env=env)
    assert r_peek.returncode == 0
    assert "ValueError: invalid secret length" in r_peek.stdout

    r_tb = run_ad("log", "--tb", "worker.log", cwd=sample_repo, env=env)
    assert r_tb.returncode == 0
    assert "src/auth/login.py:5" in r_tb.stdout
    assert "prev err" in r_tb.stdout
    assert "10.0.2.5:5432" in r_tb.stdout


def test_data_and_sql(sample_repo: Path):
    r_sh = run_ad("data", "shape", "events.jsonl", cwd=sample_repo)
    assert r_sh.returncode == 0
    assert "array: 20" in r_sh.stdout

    r_rows = run_ad("data", "rows", "events.jsonl", "id", "service", "ms", "-w", "status=fail", cwd=sample_repo)
    assert r_rows.returncode == 0
    assert "const: service=billing" in r_rows.stdout
    assert "3\t25" in r_rows.stdout

    r_tally = run_ad("data", "tally", "events.jsonl", "status", cwd=sample_repo)
    assert r_tally.returncode == 0
    assert "ok\t17" in r_tally.stdout
    assert "fail\t3" in r_tally.stdout

    # Fieldless `ad data tally` auto-tallies low-cardinality categorical fields
    r_tally_auto = run_ad("data", "tally", "events.jsonl", cwd=sample_repo)
    assert r_tally_auto.returncode == 0
    assert "rows=20" in r_tally_auto.stdout and "status: ok=17, fail=3" in r_tally_auto.stdout

    r_stats = run_ad("data", "stats", "events.jsonl", "ms", "-g", "service", cwd=sample_repo)
    assert r_stats.returncode == 0
    assert "auth" in r_stats.stdout and "billing" in r_stats.stdout

    # Columnless `ad data stats` auto-detects numeric columns
    r_stats_auto = run_ad("data", "stats", "events.jsonl", "-w", "status=fail", cwd=sample_repo)
    assert r_stats_auto.returncode == 0
    assert "ms" in r_stats_auto.stdout and "id" in r_stats_auto.stdout

    r_diff = run_ad("data", "diff", "config_a.json", "config_b.json", cwd=sample_repo)
    assert r_diff.returncode == 1
    assert "~ port: 8080 -> 9090" in r_diff.stdout

    r_sql_schema = run_ad("sql", "app.db", cwd=sample_repo)
    assert r_sql_schema.returncode == 0
    assert "users (2 rows)" in r_sql_schema.stdout

    r_sql_q = run_ad("sql", "app.db", "SELECT name, role FROM users ORDER BY id", cwd=sample_repo)
    assert r_sql_q.returncode == 0
    assert "alice\tadmin" in r_sql_q.stdout


def test_edit_syntax_guard_and_check(sample_repo: Path):
    # Syntax error aborts cleanly without corrupting the file
    bad = run_ad("edit", "src/auth/tokens.py", "-o", "return a + b", "-n", "return (a +", cwd=sample_repo)
    assert bad.returncode == 2
    assert "syntax error" in bad.stderr.lower()
    assert "return a + b" in (sample_repo / "src/auth/tokens.py").read_text()

    # Valid edit with inline --check
    ok = run_ad(
        "edit",
        "src/auth/tokens.py",
        "-o",
        "return a + b",
        "-n",
        "return a + b + 42",
        "--check",
        f"{sys.executable} -c 'from src.auth.tokens import helper_sum; assert helper_sum(1, 2) == 45; print(\"verified\")'",
        cwd=sample_repo,
    )
    assert ok.returncode == 0
    assert "edited src/auth/tokens.py" in ok.stdout
    assert "PASS" in ok.stdout


def test_test_failure_clustering_and_pytest_plugin(sample_repo: Path, tmp_path: Path):
    env = {"ADEPT_CACHE_DIR": str(tmp_path / "cache")}
    (sample_repo / "tests" / "test_sample.py").write_text(
        "import pytest\n\n"
        "def bad():\n"
        "    return 1 / 0\n\n"
        "@pytest.mark.parametrize('x', [1, 2, 3, 4, 5])\n"
        "def test_div_zero(x):\n"
        "    bad()\n\n"
        "def test_ok():\n"
        "    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )
    r = run_ad("test", "--runner", "pytest", "tests/test_sample.py", cwd=sample_repo, env=env)
    assert r.returncode == 1
    assert "5x " in r.stdout
    assert "ZeroDivisionError" in r.stdout
    assert "[@" in r.stdout

    # Also test the pytest plugin directly via --adept
    py_bin = str(Path(sys.executable).parent / "pytest")
    rp = subprocess.run([py_bin, "--adept", "tests/test_sample.py"], cwd=sample_repo, env={**os.environ, **env}, capture_output=True, text=True)
    assert rp.returncode == 1
    assert "[adept] FAIL: 5 failed, 1 passed (1 unique)" in rp.stdout
    assert "5x " in rp.stdout


def test_batch_and_auto_proxy_and_tokens(sample_repo: Path):
    r_batch = run_ad("batch", "map", "src/auth/login.py", "::", "wc", "src/auth/login.py", "::", "git", "branch", cwd=sample_repo)
    assert r_batch.returncode == 0
    assert "authenticate" in r_batch.stdout
    assert "$ wc" in r_batch.stdout

    # Quoted single-string batch items and accidental leading `ad`
    r_batch_q = run_ad("batch", "ad map src/auth/login.py", "::", "wc src/auth/login.py", cwd=sample_repo)
    assert r_batch_q.returncode == 0
    assert "authenticate" in r_batch_q.stdout

    # Multi-hunk edit (-o ... -n ... -o ... -n ...)
    r_multi = run_ad(
        "edit",
        "src/auth/logout.py",
        "-o",
        "uid: int",
        "-n",
        "user_id: int",
        "-o",
        "return True",
        "-n",
        "return user_id > 0",
        cwd=sample_repo,
    )
    assert r_multi.returncode == 0
    assert "return user_id > 0" in (sample_repo / "src/auth/logout.py").read_text()

    # Auto-proxy fallback for external command
    r_auto = run_ad("echo", "hello-proxy", cwd=sample_repo)
    assert r_auto.returncode == 0
    assert "hello-proxy" in r_auto.stdout

    # Token comparison on synthetic JSONL transcripts
    b_log = sample_repo / "before.jsonl"
    a_log = sample_repo / "after.jsonl"
    b_log.write_text(json.dumps({"usage": {"input_tokens": 10000, "cached_input_tokens": 4000, "output_tokens": 500}}) + "\n")
    a_log.write_text(json.dumps({"usage": {"input_tokens": 3000, "cached_input_tokens": 1000, "output_tokens": 300}}) + "\n")
    r_tok = run_ad("tokens", str(b_log), "::", str(a_log), cwd=sample_repo)
    assert r_tok.returncode == 0
    assert "-68.6%" in r_tok.stdout


def test_v3_power_commands_replace_trace_hist_deps_routes_check(sample_repo: Path):
    # 1. `ad trace` on file and symbol
    r_tf = run_ad("trace", "src/auth/tokens.py", cwd=sample_repo)
    assert r_tf.returncode == 0
    assert "imports(" in r_tf.stdout and "hashlib" in r_tf.stdout
    assert "login.py" in r_tf.stdout

    r_ts = run_ad("trace", "TokenManager.verify", cwd=sample_repo)
    assert r_ts.returncode == 0
    assert "calls -> sign" in r_ts.stdout
    assert "authenticate" in r_ts.stdout

    # 2. `ad replace` multi-file atomic refactor + syntax guard
    r_rep_bad = run_ad("replace", "def helper_sum", "def (broken", "src", cwd=sample_repo)
    assert r_rep_bad.returncode == 2
    assert "aborted" in r_rep_bad.stderr.lower()

    r_rep = run_ad("replace", "TokenManager", "JwtManager", "src", "-w", cwd=sample_repo)
    assert r_rep.returncode == 0
    assert "in 2 files" in r_rep.stdout
    assert "JwtManager" in (sample_repo / "src/auth/login.py").read_text()

    # 3. `ad hist` git archaeology (detects value modifications via -G by default!)
    subprocess.run(["git", "add", "-A"], cwd=sample_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "rename TokenManager to JwtManager"], cwd=sample_repo, check=True)
    # Modify a constant value (count stays 1 -> 1; -S would miss it, default -G catches it!)
    (sample_repo / "src" / "auth" / "logout.py").write_text("LIMIT = 10\ndef logout(uid: int) -> bool:\n    return uid > 0\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=sample_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add LIMIT=10"], cwd=sample_repo, check=True)
    (sample_repo / "src" / "auth" / "logout.py").write_text("LIMIT = 0\ndef logout(uid: int) -> bool:\n    return uid > 0\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=sample_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "break LIMIT=0"], cwd=sample_repo, check=True)
    r_hist = run_ad("hist", "LIMIT", "src/auth/logout.py", cwd=sample_repo)
    assert r_hist.returncode == 0
    assert "break LIMIT=0" in r_hist.stdout and "add LIMIT=10" in r_hist.stdout

    # 3a. `ad sym` also finds module-level constants alongside functions
    r_sym_const = run_ad("sym", "LIMIT,logout", "src/auth/logout.py", cwd=sample_repo)
    assert r_sym_const.returncode == 0
    assert "LIMIT = 0" in r_sym_const.stdout and "def logout" in r_sym_const.stdout

    # 3b. `ad sql` supports `.schema` & `ad data rows` factors constant cols + `^` ditto dedup
    r_sch = run_ad("sql", "app.db", ".schema", cwd=sample_repo)
    assert r_sch.returncode == 0 and "users (2 rows)" in r_sch.stdout
    long_err = "Traceback: " + ("x" * 70) + " KeyError: 'currency'"
    dup_j = sample_repo / "dup.jsonl"
    dup_j.write_text("\n".join(json.dumps({"id": i, "err": long_err}) for i in range(4)) + "\n", encoding="utf-8")
    r_dup = run_ad("data", "rows", "dup.jsonl", "id", "err", cwd=sample_repo)
    assert r_dup.returncode == 0 and "const: err=" in r_dup.stdout
    mix_j = sample_repo / "mix.jsonl"
    mix_j.write_text(
        "\n".join([
            json.dumps({"id": 1, "err": long_err}),
            json.dumps({"id": 2, "err": long_err}),
            json.dumps({"id": 3, "err": "other"}),
        ]) + "\n",
        encoding="utf-8",
    )
    r_mix = run_ad("data", "rows", "mix.jsonl", "id", "err", cwd=sample_repo)
    assert r_mix.returncode == 0 and "2\t^" in r_mix.stdout

    # 3c. `ad hook install-shims` creates working zero-primer shims (pytest, ruff, git)
    shim_dir = sample_repo / ".shims"
    r_shim = run_ad("hook", "install-shims", "--dir", str(shim_dir), cwd=sample_repo)
    assert r_shim.returncode == 0 and "installed " in r_shim.stdout
    assert (shim_dir / "git").is_file() and (shim_dir / "pytest").is_file() and (shim_dir / "ruff").is_file()
    r_shim_ruff = subprocess.run([str(shim_dir / "ruff"), "check", "src/auth/logout.py"], cwd=sample_repo, capture_output=True, text=True)
    assert r_shim_ruff.returncode == 0 and "OK (ruff)" in r_shim_ruff.stdout

    # 4. `ad deps` manifest inspection
    (sample_repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.2.0"\ndependencies = ["httpx>=0.27"]\n',
        encoding="utf-8",
    )
    r_deps = run_ad("deps", cwd=sample_repo)
    assert r_deps.returncode == 0
    assert "demo v0.2.0" in r_deps.stdout and "httpx" in r_deps.stdout

    # 5. `ad routes` endpoint extractor
    (sample_repo / "src" / "api.py").write_text(
        '@app.post("/api/v1/checkout")\n'
        "def checkout_handler():\n"
        "    return {'ok': True}\n",
        encoding="utf-8",
    )
    r_routes = run_ad("routes", "src", cwd=sample_repo)
    assert r_routes.returncode == 0
    assert "POST\t/api/v1/checkout" in r_routes.stdout
    assert "checkout_handler" in r_routes.stdout

    # 6. `ad log` auto-detects JSONL structured logs
    jlog = sample_repo / "structured.jsonl"
    lines = [json.dumps({"ts": f"2026-12-18T10:00:{i:02d}Z", "level": "info", "msg": "req ok", "ms": 10 + i}) for i in range(40)]
    lines.append(json.dumps({"ts": "2026-12-18T10:01:00Z", "level": "error", "msg": "redis timeout", "host": "10.0.0.9:6379"}))
    jlog.write_text("\n".join(lines) + "\n", encoding="utf-8")
    r_jlog = run_ad("log", "structured.jsonl", cwd=sample_repo)
    assert r_jlog.returncode == 0
    assert "x40" in r_jlog.stdout
    assert "redis timeout" in r_jlog.stdout

    # 7. `ad check` one-shot verification
    (sample_repo / "tests" / "test_pass.py").write_text("def test_ok():\n    assert 2 + 2 == 4\n", encoding="utf-8")
    r_chk = run_ad("check", "--no-lint", cwd=sample_repo)
    assert r_chk.returncode == 0
    assert "ALL OK" in r_chk.stdout


def test_hook_chained_rewriter_and_pretooluse_script(tmp_path: Path):
    from adept.cmds.hook import HOOK_SCRIPT, rewrite_shell_command

    # Chained && / ; commands with quoted operators & env prefix
    assert rewrite_shell_command("cd /tmp/repo && pytest -q tests/ && ruff check src tests", ad_bin="ad") == (
        "cd /tmp/repo && ad test --runner pytest -- -q tests/ && ad lint --tool ruff -- src tests"
    )
    assert rewrite_shell_command("git status && git diff -w src/ && git log -5", ad_bin="ad") == (
        "ad status && ad diff -w src/ && ad git log -5"
    )
    assert rewrite_shell_command('export FOO="a && b"; PYTHONPATH=src pytest -k "a;b" && echo ok', ad_bin="ad") == (
        "export FOO=\"a && b\"; PYTHONPATH=src ad test --runner pytest -- -k 'a;b' && echo ok"
    )

    # Safe bypasses: plumbing, machine JSON, pipes, redirects, control blocks, heredocs, bypass env
    for untouched in (
        "git status --porcelain",
        "git diff --name-only",
        "git log --oneline -n 5",
        "ruff format .",
        "ruff check --output-format=json src | jq .",
        "pytest -q > out.txt",
        "for f in *.py; do pytest \"$f\"; done",
        "ADEPT_BYPASS=1 pytest -q",
        "cat <<'EOF'\npytest\nEOF",
    ):
        assert rewrite_shell_command(untouched, ad_bin="ad") is None, f"should not rewrite: {untouched}"

    # CLI `ad hook test`
    r_cli = run_ad("hook", "test", "cd repo && pytest -q", cwd=tmp_path)
    assert r_cli.returncode == 0 and "ad test --runner pytest -- -q" in r_cli.stdout

    # Execute generated standalone HOOK_SCRIPT as Claude Code PreToolUse does
    hook_file = tmp_path / "claude-pretooluse.py"
    hook_file.write_text(HOOK_SCRIPT, encoding="utf-8")
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "cd repo && pytest -q && ruff check src"}})
    res = subprocess.run([sys.executable, str(hook_file)], input=payload, capture_output=True, text=True, check=True)
    parsed = json.loads(res.stdout)
    updated = parsed["hookSpecificOutput"]["updatedInput"]["command"]
    assert "test --runner pytest -- -q" in updated and "lint --tool ruff -- src" in updated


def test_multilang_parsers_and_monster_signature_compaction(tmp_path: Path):
    # TypeScript class + indented async methods + interface
    (tmp_path / "client.ts").write_text(
        "export interface Req { id: string; }\n"
        "export class ApiClient {\n"
        "  async getHealth(): Promise<Response> {\n"
        "    return fetch('/health');\n"
        "  }\n"
        "  async dispatchSettlement(req: Req): Promise<void> {\n"
        "    await fetch('/dispatch');\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    # Go struct + receiver method
    (tmp_path / "server.go").write_text(
        "package main\n"
        "type Server struct { Port int }\n"
        "func (s *Server) Handle(req string) error {\n"
        "    return nil\n"
        "}\n",
        encoding="utf-8",
    )
    # Rust struct + impl + async fn
    (tmp_path / "worker.rs").write_text(
        "pub struct Worker { id: u32 }\n"
        "impl Worker {\n"
        "    pub async fn run_job(&self, n: usize) -> bool {\n"
        "        n > 0\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    # Python 15-parameter __init__ monster signature
    params = ", ".join(f"param_{i}: str | None = None" for i in range(15))
    (tmp_path / "big.py").write_text(
        f"class BigCfg:\n    def __init__(self, {params}) -> None:\n        pass\n",
        encoding="utf-8",
    )

    r_ts = run_ad("map", "client.ts", cwd=tmp_path)
    assert r_ts.returncode == 0
    assert "ApiClient" in r_ts.stdout and "dispatchSettlement" in r_ts.stdout and "getHealth" in r_ts.stdout
    r_sym = run_ad("sym", "dispatchSettlement", "client.ts", cwd=tmp_path)
    assert r_sym.returncode == 0 and "dispatchSettlement" in r_sym.stdout

    r_go = run_ad("map", "server.go", cwd=tmp_path)
    assert r_go.returncode == 0 and "Server" in r_go.stdout and "Handle" in r_go.stdout

    r_rs = run_ad("map", "worker.rs", cwd=tmp_path)
    assert r_rs.returncode == 0 and "Worker" in r_rs.stdout and "run_job" in r_rs.stdout

    r_big = run_ad("map", "big.py", cwd=tmp_path)
    assert r_big.returncode == 0 and "...+" in r_big.stdout and "->None" in r_big.stdout


def test_pytest_collection_error_flag_passthrough_and_check_fix(sample_repo: Path, tmp_path: Path):
    env = {"ADEPT_CACHE_DIR": str(tmp_path / "cache")}
    # Collection error with chained exception must preserve project file:line and root exception
    (sample_repo / "tests" / "test_broken_collect.py").write_text(
        "import nonexistent_pkg_adept_xyz\n"
        "def test_never():\n"
        "    assert True\n",
        encoding="utf-8",
    )
    (sample_repo / "tests" / "test_good.py").write_text("def test_alpha():\n    x = 1\n    assert x == 1\n", encoding="utf-8")

    r_err = run_ad("test", "tests/test_broken_collect.py", cwd=sample_repo, env=env)
    assert r_err.returncode != 0
    assert "test_broken_collect.py:1" in r_err.stdout
    assert "ModuleNotFoundError" in r_err.stdout and "nonexistent_pkg_adept_xyz" in r_err.stdout

    # Leading flags without `--` work cleanly (`ad test --ignore=... -k ...`)
    r_pass = run_ad("test", "--ignore=tests/test_broken_collect.py", "-k", "test_alpha", "tests", cwd=sample_repo, env=env)
    assert r_pass.returncode == 0 and "PASS:" in r_pass.stdout

    # Clean up broken test file, introduce unused import, verify `ad lint --select F` and `ad check --fix`
    (sample_repo / "tests" / "test_broken_collect.py").unlink()
    dirty_py = sample_repo / "src" / "auth" / "dirty.py"
    dirty_py.write_text("import os\n\ndef ok() -> int:\n    return 1\n", encoding="utf-8")
    r_lint = run_ad("lint", "--select", "F", "src/auth/dirty.py", cwd=sample_repo, env=env)
    assert r_lint.returncode != 0 and "F401" in r_lint.stdout and "import os" in r_lint.stdout

    r_fix = run_ad("check", "--fix", cwd=sample_repo, env=env)
    assert r_fix.returncode == 0 and "ALL OK" in r_fix.stdout
    assert "import os" not in dirty_py.read_text()


def test_git_diff_and_log_passthrough_flags(sample_repo: Path):
    tok_file = sample_repo / "src" / "auth" / "tokens.py"
    tok_file.write_text(tok_file.read_text().replace("return a + b", "return a + b  "), encoding="utf-8")
    # `-w` ignores whitespace-only diff cleanly via parse_known_args
    r_dw = run_ad("diff", "-w", cwd=sample_repo)
    assert r_dw.returncode == 0 and "no changes" in r_dw.stdout
    # `ad git log -1` forwards `-1` without duplicating `-n15`
    r_gl = run_ad("git", "log", "-1", cwd=sample_repo)
    assert r_gl.returncode == 0 and len(r_gl.stdout.strip().splitlines()) == 1


