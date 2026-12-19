"""Generate isolated workspaces for the harder 6-part SWE-style live agent eval (Raw vs cops vs adept v3)."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

EVAL_ROOT = Path("/tmp/adept-hard-eval")
ARMS = ["opus-raw", "opus-cops", "opus-adept", "gpt-raw", "gpt-cops", "gpt-adept"]


def _git(cmd: list[str], cwd: Path, author: str = "alice-dev") -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": author,
        "GIT_AUTHOR_EMAIL": f"{author}@example.com",
        "GIT_COMMITTER_NAME": author,
        "GIT_COMMITTER_EMAIL": f"{author}@example.com",
    }
    res = subprocess.run(["git", *cmd], cwd=cwd, env=env, capture_output=True, text=True, check=True)
    return res.stdout.strip()


def populate_hard_repo(root: Path) -> str:
    """Create a realistic Python+TS+SQLite+JSONL repo with 10-commit history, 2 bugs, lint issue, and 6-file rename."""
    for sub in ("core", "api", "billing", "payouts", "reports"):
        d = root / "src" / "ledger" / sub
        d.mkdir(parents=True)
        (d / "__init__.py").write_text(f'"""Ledger {sub} package."""\n', encoding="utf-8")
    (root / "src" / "ledger" / "__init__.py").write_text('"""Ledger service."""\n', encoding="utf-8")
    (root / "web").mkdir()
    (root / "logs").mkdir()
    (root / "data").mkdir()
    (root / "tests").mkdir()

    (root / "pyproject.toml").write_text(
        '[project]\nname = "ledger"\nversion = "1.4.0"\ndependencies = ["pydantic>=2.0"]\n\n'
        '[tool.pytest.ini_options]\npythonpath = ["src"]\ntestpaths = ["tests"]\n\n'
        '[tool.ruff.lint]\nselect = ["F", "E"]\n',
        encoding="utf-8",
    )

    # Initial config.py (MAX_RETRY_ATTEMPTS = 3)
    (root / "src" / "ledger" / "config.py").write_text(
        '"""Runtime configuration constants."""\n'
        "# Default max retry attempts must be 3.\n"
        "MAX_RETRY_ATTEMPTS = 3\n"
        "DEFAULT_CURRENCY = 'USD'\n"
        "BATCH_SIZE = 100\n",
        encoding="utf-8",
    )

    # Core math with `calc_net_amount` (to be renamed to `compute_net_cents` across 6 files!)
    (root / "src" / "ledger" / "core" / "math.py").write_text(
        '"""Monetary math utilities."""\n\n'
        "def calc_net_amount(gross_cents: int, fee_cents: int) -> int:\n"
        '    """Return non-negative net amount in cents."""\n'
        "    return max(0, gross_cents - fee_cents)\n",
        encoding="utf-8",
    )

    # 4 callers across api, billing, payouts, reports
    (root / "src" / "ledger" / "billing" / "invoice.py").write_text(
        "from ledger.core.math import calc_net_amount\n\n"
        "def finalize_invoice(gross: int, fee: int) -> int:\n"
        "    return calc_net_amount(gross, fee)\n",
        encoding="utf-8",
    )
    (root / "src" / "ledger" / "reports" / "summary.py").write_text(
        "from ledger.core.math import calc_net_amount\n\n"
        "def daily_net(rows: list[tuple[int, int]]) -> int:\n"
        "    return sum(calc_net_amount(g, f) for g, f in rows)\n",
        encoding="utf-8",
    )
    (root / "src" / "ledger" / "api" / "routes.py").write_text(
        '"""HTTP API route declarations."""\n'
        "from ledger.core.math import calc_net_amount\n"
        "from ledger.payouts.runner import execute_payout\n\n"
        "class _Router:\n"
        "    def get(self, path): return lambda fn: fn\n"
        "    def post(self, path): return lambda fn: fn\n\n"
        "router = _Router()\n\n"
        '@router.get("/v2/health")\n'
        "def health_check() -> dict:\n"
        '    return {"status": "ok"}\n\n'
        '@router.post("/v2/payouts/settle")\n'
        "def settle_payout_endpoint(payload: dict) -> dict:\n"
        "    net = calc_net_amount(payload['gross'], payload.get('fee', 0))\n"
        "    return execute_payout({**payload, 'net': net})\n",
        encoding="utf-8",
    )

    # Buggy payouts/runner.py (missing currency default + unused imports for ruff!)
    (root / "src" / "ledger" / "payouts" / "runner.py").write_text(
        '"""Payout execution worker."""\n'
        "import os\n"
        "import sys\n"
        "from ledger.config import DEFAULT_CURRENCY, MAX_RETRY_ATTEMPTS\n"
        "from ledger.core.math import calc_net_amount\n\n"
        "def execute_payout(record: dict) -> dict:\n"
        '    """Execute a payout.\n'
        "    - Defaults missing 'currency' key to DEFAULT_CURRENCY ('USD').\n"
        "    - Retries up to MAX_RETRY_ATTEMPTS (must be >= 3).\n"
        '    """\n'
        "    net = record.get('net', calc_net_amount(record['gross'], record.get('fee', 0)))\n"
        "    currency = record['currency']\n"  # Bug 2: KeyError when 'currency' absent!
        "    return {'net': net, 'currency': currency, 'retries': MAX_RETRY_ATTEMPTS}\n",
        encoding="utf-8",
    )

    # TypeScript frontend client
    (root / "web" / "client.ts").write_text(
        "export interface PayoutReq { gross: number; fee?: number; currency?: string; }\n"
        "export class LedgerClient {\n"
        "  async getHealth() {\n"
        '    return fetch("/v2/health");\n'
        "  }\n"
        "  async settlePayout(req: PayoutReq) {\n"
        '    return fetch("/v2/payouts/settle", { method: "POST", body: JSON.stringify(req) });\n'
        "  }\n"
        "}\n",
        encoding="utf-8",
    )

    # Tests (50 tests total: 30 passing + 20 failing due to the 2 bugs)
    (root / "tests" / "test_ledger.py").write_text(
        "import pytest\n"
        "from ledger.api.routes import settle_payout_endpoint\n"
        "from ledger.billing.invoice import finalize_invoice\n"
        "from ledger.config import MAX_RETRY_ATTEMPTS\n"
        "from ledger.core.math import calc_net_amount\n"
        "from ledger.payouts.runner import execute_payout\n"
        "from ledger.reports.summary import daily_net\n\n"
        "@pytest.mark.parametrize('gross', [100, 200, 300, 400, 500, 600, 700, 800, 900, 1000])\n"
        "def test_math_and_invoice(gross):\n"
        "    assert calc_net_amount(gross, 50) == gross - 50\n"
        "    assert finalize_invoice(gross, 25) == gross - 25\n\n"
        "@pytest.mark.parametrize('n', list(range(1, 21)))\n"
        "def test_daily_net(n):\n"
        "    assert daily_net([(100, 10)] * n) == 90 * n\n\n"
        "@pytest.mark.parametrize('gross', [500, 1000, 1500, 2000, 2500, 3000, 3500, 4000, 4500, 5000])\n"
        "def test_payout_defaults_currency_and_retries(gross):\n"
        "    res = execute_payout({'gross': gross, 'fee': 100})\n"
        "    assert res['currency'] == 'USD'\n"
        "    assert res['net'] == gross - 100\n"
        "    assert res['retries'] == 3\n\n"
        "@pytest.mark.parametrize('gross', [100, 200, 300, 400, 500, 600, 700, 800, 900, 1000])\n"
        "def test_route_settle_payout(gross):\n"
        "    res = settle_payout_endpoint({'gross': gross, 'fee': 10})\n"
        "    assert res['currency'] == 'USD'\n"
        "    assert res['retries'] == 3\n"
        "    assert MAX_RETRY_ATTEMPTS == 3\n",
        encoding="utf-8",
    )

    # 3,000-line JSONL structured production log with 2,992 INFO + 8 ERROR events
    log_entries = []
    for i in range(2992):
        log_entries.append(
            json.dumps({
                "ts": f"2026-12-18T11:{(i // 60) % 60:02d}:{i % 60:02d}Z",
                "level": "info",
                "service": "api-gateway",
                "route": "GET /v2/health",
                "req_id": f"req_{i:06x}",
                "latency_ms": 10 + (i % 40),
                "msg": "request completed",
            })
        )
    for k in range(8):
        tb = (
            "Traceback (most recent call last):\n"
            '  File "src/ledger/api/routes.py", line 17, in settle_payout_endpoint\n'
            "    return execute_payout({**payload, 'net': net})\n"
            '  File "src/ledger/payouts/runner.py", line 13, in execute_payout\n'
            "    currency = record['currency']\n"
            "KeyError: 'currency'"
        )
        log_entries.append(
            json.dumps({
                "ts": f"2026-12-18T11:55:0{k}Z",
                "level": "error",
                "service": "payout-worker",
                "route": "POST /v2/payouts/settle",
                "req_id": f"err_{k:04x}",
                "latency_ms": 4800 + k * 5,
                "msg": "unhandled payout exception",
                "error": tb,
            })
        )
    (root / "logs" / "service.jsonl").write_text("\n".join(log_entries) + "\n", encoding="utf-8")

    # SQLite DB with accounts (5) and payouts (12, of which 3 are orphaned!)
    conn = sqlite3.connect(root / "data" / "ledger.db")
    conn.execute("CREATE TABLE accounts (id INTEGER PRIMARY KEY, owner TEXT)")
    conn.execute("CREATE TABLE payouts (id INTEGER PRIMARY KEY, account_id INTEGER, amount_cents INTEGER)")
    conn.executemany("INSERT INTO accounts VALUES (?, ?)", [(1, "acme"), (2, "beta"), (3, "gamma"), (4, "delta"), (5, "eps")])
    conn.executemany(
        "INSERT INTO payouts VALUES (?, ?, ?)",
        [(i, (i % 5) + 1, i * 1000) for i in range(1, 10)]
        + [(10, 99, 5000), (11, 100, 7500), (12, 101, 2500)],  # 3 orphans!
    )
    conn.commit()
    conn.close()

    # Build a realistic 10-commit git history where commit #5 silently breaks MAX_RETRY_ATTEMPTS
    _git(["init", "-q"], root)
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "initial ledger service"], root, author="alice-dev")

    for step in range(2, 5):
        (root / "src" / "ledger" / "core" / f"notes_{step}.py").write_text(f"STEP = {step}\n", encoding="utf-8")
        _git(["add", "."], root)
        _git(["commit", "-q", "-m", f"chore: add step {step} helper"], root, author="carol-eng")

    # Commit #5: THE REGRESSION COMMIT!
    cfg = root / "src" / "ledger" / "config.py"
    cfg.write_text(cfg.read_text().replace("MAX_RETRY_ATTEMPTS = 3", "MAX_RETRY_ATTEMPTS = 0"), encoding="utf-8")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "ops: tune retry config for load test"], root, author="bob-ops")
    regression_sha = _git(["rev-parse", "--short", "HEAD"], root)

    for step in range(6, 11):
        (root / "src" / "ledger" / "core" / f"notes_{step}.py").write_text(f"STEP = {step}\n", encoding="utf-8")
        _git(["add", "."], root)
        _git(["commit", "-q", "-m", f"feat: metadata update {step}"], root, author="dave-fe")

    return regression_sha


def main() -> None:
    if EVAL_ROOT.exists():
        shutil.rmtree(EVAL_ROOT)
    EVAL_ROOT.mkdir(parents=True)
    shas = {}
    for arm in ARMS:
        shas[arm] = populate_hard_repo(EVAL_ROOT / arm)
    (EVAL_ROOT / "ground_truth_shas.json").write_text(json.dumps(shas, indent=2) + "\n", encoding="utf-8")
    print(f"Created {len(ARMS)} hard eval workspaces in {EVAL_ROOT}")
    print("Regression SHAs:", json.dumps(shas))


if __name__ == "__main__":
    main()
