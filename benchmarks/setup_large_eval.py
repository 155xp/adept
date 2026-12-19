"""Generate isolated workspaces for Suite 3: Realistic Large-Repo Multi-Bug SWE Eval (4 arms x 2 models)."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import subprocess
from pathlib import Path

EVAL_ROOT = Path("/tmp/adept-large-eval")
ARMS = [
    "opus-raw",
    "opus-cops",
    "opus-adept",
    "opus-shims",
    "gpt-raw",
    "gpt-cops",
    "gpt-adept",
    "gpt-shims",
]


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


def _filler_block(module_tag: str, count: int = 24) -> str:
    """Generate realistic domain helper functions so modules are 180-230 lines like real production code."""
    lines = []
    for i in range(1, count + 1):
        lines.append(
            f"def _{module_tag}_metric_{i:02d}(value: int, weight: int = {i}) -> int:\n"
            f'    """Compute internal {module_tag} diagnostic bucket #{i:02d}."""\n'
            f"    scaled = (value * weight) + {i * 7}\n"
            f"    return scaled if scaled >= 0 else 0\n"
        )
    return "\n".join(lines)


def populate_large_repo(root: Path) -> dict:
    """Create a realistic ~58-file repo with 180-230 line modules, 20 commits, 4k-line JSONL log, 3 bugs, 76 tests, 30 lint issues."""
    packages = ("core", "config", "billing", "ledger", "settlements", "api", "workers", "analytics")
    for pkg in packages:
        d = root / "src" / "finops" / pkg
        d.mkdir(parents=True)
        (d / "__init__.py").write_text(f'"""FinOps {pkg} package."""\n', encoding="utf-8")
    (root / "src" / "finops" / "__init__.py").write_text('"""FinOps platform."""\n', encoding="utf-8")
    (root / "web" / "sdk").mkdir(parents=True)
    (root / "logs").mkdir()
    (root / "data").mkdir()
    (root / "tests").mkdir()

    (root / "pyproject.toml").write_text(
        '[project]\nname = "finops-platform"\nversion = "3.2.1"\n'
        'dependencies = ["pydantic>=2.7", "httpx>=0.27", "structlog>=24.1"]\n\n'
        '[tool.pytest.ini_options]\npythonpath = ["src"]\ntestpaths = ["tests"]\n\n'
        '[tool.ruff.lint]\nselect = ["F"]\n',
        encoding="utf-8",
    )

    # 1. Large settings module (~205 lines) — Bug 1 will be introduced at commit #9 by eve-sre
    settings_top = [
        '"""Central FinOps runtime configuration constants."""',
        "",
        "SERVICE_NAME = 'finops-platform'",
        "API_VERSION = 'v3'",
        "DEFAULT_SETTLEMENT_CURRENCY = 'EUR'",
        "DEFAULT_REGION = 'eu-west-1'",
        "",
    ]
    for i in range(1, 35):
        settings_top.append(f"POOL_LIMIT_{i:02d} = {100 + i * 10}")
        settings_top.append(f"TIMEOUT_MS_{i:02d} = {500 + i * 25}")
        settings_top.append(f"RETRY_BACKOFF_{i:02d} = {50 * i}")
    settings_top.extend([
        "",
        "# Production default: MAX_BATCH_RETRY must be 4",
        "MAX_BATCH_RETRY = 4",
        "MAX_INFLIGHT_BATCHES = 32",
        "ENABLE_AUDIT_TRAIL = True",
        "",
    ])
    for i in range(35, 60):
        settings_top.append(f"FEATURE_WEIGHT_{i:02d} = {i * 3}")
        settings_top.append(f"CACHE_TTL_SEC_{i:02d} = {60 * i}")
    (root / "src" / "finops" / "config" / "settings.py").write_text("\n".join(settings_top) + "\n", encoding="utf-8")

    # 2. Core keys module defining `normalize_ledger_key` (to be renamed -> `canonicalize_entry_key` across 8 files!)
    (root / "src" / "finops" / "core" / "keys.py").write_text(
        '"""Ledger key formatting and canonicalization helpers."""\n\n'
        + _filler_block("keys", 22)
        + "\n\n"
        + "def normalize_ledger_key(tenant: str, account: str) -> str:\n"
        + '    """Normalize a tenant/account pair into a canonical ledger key."""\n'
        + "    return f\"{tenant.strip().lower()}:{account.strip().upper()}\"\n\n"
        + _filler_block("keys_tail", 12)
        + "\n",
        encoding="utf-8",
    )

    # 3. Billing fees module (~210 lines) — Bug 3: divides by 1000 instead of 10_000!
    (root / "src" / "finops" / "billing" / "fees.py").write_text(
        '"""Platform fee and surcharge calculations."""\n\n'
        "from finops.core.keys import normalize_ledger_key\n\n"
        + _filler_block("fees", 24)
        + "\n\n"
        + "def compute_platform_fee(amount_cents: int, bps: int) -> int:\n"
        + '    """Compute platform fee in integer cents using floor division: (amount_cents * bps) // 10_000, minimum 0."""\n'
        + "    if amount_cents <= 0 or bps <= 0:\n"
        + "        return 0\n"
        + "    return round(amount_cents * bps / 1000)\n\n"
        + "def build_fee_record(tenant: str, account: str, amount_cents: int, bps: int) -> dict:\n"
        + '    """Return keyed fee breakdown."""\n'
        + "    return {\n"
        + "        'key': normalize_ledger_key(tenant, account),\n"
        + "        'fee_cents': compute_platform_fee(amount_cents, bps),\n"
        + "    }\n\n"
        + _filler_block("fees_tail", 10)
        + "\n",
        encoding="utf-8",
    )

    # 4. Settlements dispatcher (~220 lines) — Bug 2: KeyError on missing/None currency + 2 unused imports!
    dispatcher_code = (
        '"""Settlement dispatch worker."""\n\n'
        "import os\n"
        "import sys\n"
        "from finops.billing.fees import compute_platform_fee\n"
        "from finops.config.settings import DEFAULT_SETTLEMENT_CURRENCY, MAX_BATCH_RETRY\n"
        "from finops.core.keys import normalize_ledger_key\n\n"
        + _filler_block("dispatch", 26)
        + "\n\n"
        + "def dispatch_settlement(payload: dict) -> dict:\n"
        + '    """Dispatch a settlement payout.\n'
        + "    - Defaults missing or None 'currency' to DEFAULT_SETTLEMENT_CURRENCY ('EUR'), uppercased.\n"
        + "    - Computes platform fee via compute_platform_fee(amount_cents, bps).\n"
        + "    - Uses MAX_BATCH_RETRY (must be 4) for retry budget.\n"
        + '    """\n'
        + "    key = normalize_ledger_key(payload['tenant'], payload['account'])\n"
        + "    amount_cents = int(payload['amount_cents'])\n"
        + "    bps = int(payload.get('bps', 250))\n"
        + "    currency = payload['currency'].upper()\n"  # Bug 2: KeyError/AttributeError if missing or None!
        + "    fee_cents = compute_platform_fee(amount_cents, bps)\n"
        + "    return {\n"
        + "        'key': key,\n"
        + "        'currency': currency,\n"
        + "        'gross_cents': amount_cents,\n"
        + "        'fee_cents': fee_cents,\n"
        + "        'net_cents': max(0, amount_cents - fee_cents),\n"
        + "        'retries': MAX_BATCH_RETRY,\n"
        + "    }\n\n"
        + _filler_block("dispatch_tail", 10)
        + "\n"
    )
    (root / "src" / "finops" / "settlements" / "dispatcher.py").write_text(dispatcher_code, encoding="utf-8")
    # Find exact line number of `currency = payload['currency'].upper()` for the realistic log traceback!
    disp_lines = dispatcher_code.splitlines()
    crash_line_no = next(i + 1 for i, l in enumerate(disp_lines) if "payload['currency'].upper()" in l)

    # 5. Four more callers of `normalize_ledger_key` (bringing total files to 8 with keys, fees, dispatcher, routes, tests!)
    (root / "src" / "finops" / "ledger" / "journal.py").write_text(
        '"""Double-entry journal posting."""\n\n'
        "from finops.core.keys import normalize_ledger_key\n\n"
        + _filler_block("journal", 14)
        + "\n\n"
        + "def post_entry(tenant: str, account: str, delta_cents: int) -> dict:\n"
        + "    return {'key': normalize_ledger_key(tenant, account), 'delta': delta_cents}\n",
        encoding="utf-8",
    )
    (root / "src" / "finops" / "workers" / "reconciler.py").write_text(
        '"""Nightly settlement reconciler."""\n\n'
        "from finops.core.keys import normalize_ledger_key\n\n"
        + _filler_block("recon", 14)
        + "\n\n"
        + "def reconcile_pair(tenant: str, account: str, expected: int, actual: int) -> dict:\n"
        + "    return {'key': normalize_ledger_key(tenant, account), 'diff': actual - expected}\n",
        encoding="utf-8",
    )
    (root / "src" / "finops" / "analytics" / "rollup.py").write_text(
        '"""Tenant balance rollups."""\n\n'
        "from finops.core.keys import normalize_ledger_key\n\n"
        + _filler_block("rollup", 14)
        + "\n\n"
        + "def rollup_key(tenant: str, account: str) -> str:\n"
        + "    return normalize_ledger_key(tenant, account)\n",
        encoding="utf-8",
    )

    # 6. API routes module (~170 lines) with 6 routes including `POST /v3/settlements/dispatch`
    routes_code = (
        '"""FinOps HTTP API v3 routes."""\n\n'
        "from finops.core.keys import normalize_ledger_key\n"
        "from finops.settlements.dispatcher import dispatch_settlement\n\n"
        "class _Router:\n"
        "    def get(self, path): return lambda fn: fn\n"
        "    def post(self, path): return lambda fn: fn\n"
        "    def delete(self, path): return lambda fn: fn\n\n"
        "router = _Router()\n\n"
        + _filler_block("routes_util", 16)
        + "\n\n"
        + '@router.get("/v3/health")\n'
        + "def health_endpoint() -> dict:\n"
        + "    return {'status': 'ok'}\n\n"
        + '@router.get("/v3/tenants/{tenant}/keys/{account}")\n'
        + "def inspect_key_endpoint(tenant: str, account: str) -> dict:\n"
        + "    return {'key': normalize_ledger_key(tenant, account)}\n\n"
        + '@router.post("/v3/settlements/dispatch")\n'
        + "def dispatch_settlement_endpoint(payload: dict) -> dict:\n"
        + "    return dispatch_settlement(payload)\n\n"
        + '@router.get("/v3/settlements/{sid}")\n'
        + "def get_settlement_endpoint(sid: str) -> dict:\n"
        + "    return {'sid': sid}\n\n"
        + '@router.post("/v3/invoices/close")\n'
        + "def close_invoice_endpoint(payload: dict) -> dict:\n"
        + "    return {'closed': True, 'id': payload.get('id')}\n"
    )
    (root / "src" / "finops" / "api" / "routes.py").write_text(routes_code, encoding="utf-8")
    route_lines = routes_code.splitlines()
    route_call_line_no = next(i + 1 for i, l in enumerate(route_lines) if "return dispatch_settlement(payload)" in l)

    # 7. Realistic supporting service modules (14 files with bulk unused `import json` + `import uuid` = 28 bulk ruff F401 issues!)
    bulk_specs = [
        ("core", "clock"),
        ("core", "encoding"),
        ("core", "hashing"),
        ("billing", "coupons"),
        ("billing", "proration"),
        ("billing", "taxes"),
        ("ledger", "accounts"),
        ("ledger", "snapshots"),
        ("settlements", "batches"),
        ("settlements", "routing"),
        ("workers", "scheduler"),
        ("workers", "heartbeat"),
        ("analytics", "cohorts"),
        ("analytics", "exports"),
    ]
    for pkg, mod in bulk_specs:
        (root / "src" / "finops" / pkg / f"{mod}.py").write_text(
            f'"""FinOps {pkg}.{mod} service helper."""\n'
            "import json\n"
            "import uuid\n\n"
            + _filler_block(f"{pkg}_{mod}", 10)
            + "\n",
            encoding="utf-8",
        )

    # Extra clean supporting modules so repo has ~45+ source files
    extra_clean = [
        ("core", "errors"),
        ("core", "types"),
        ("billing", "plans"),
        ("ledger", "audit"),
        ("settlements", "providers"),
        ("api", "middleware"),
        ("api", "auth"),
        ("workers", "queue"),
        ("analytics", "metrics"),
    ]
    for pkg, mod in extra_clean:
        (root / "src" / "finops" / pkg / f"{mod}.py").write_text(
            f'"""FinOps {pkg}.{mod} module."""\n\n'
            + _filler_block(f"{pkg}_{mod}", 10)
            + "\n",
            encoding="utf-8",
        )

    # 8. TypeScript frontend SDK (5 files)
    (root / "web" / "sdk" / "types.ts").write_text(
        "export interface SettlementRequest {\n"
        "  tenant: string;\n"
        "  account: string;\n"
        "  amount_cents: number;\n"
        "  bps?: number;\n"
        "  currency?: string;\n"
        "}\n"
        "export interface SettlementResponse {\n"
        "  key: string;\n"
        "  currency: string;\n"
        "  net_cents: number;\n"
        "  fee_cents: number;\n"
        "  retries: number;\n"
        "}\n",
        encoding="utf-8",
    )
    (root / "web" / "sdk" / "client.ts").write_text(
        "import type { SettlementRequest, SettlementResponse } from './types';\n\n"
        "export class FinOpsClient {\n"
        "  constructor(private readonly baseUrl: string) {}\n\n"
        "  async getHealth(): Promise<Response> {\n"
        '    return fetch(`${this.baseUrl}/v3/health`);\n'
        "  }\n\n"
        "  async getSettlement(sid: string): Promise<Response> {\n"
        '    return fetch(`${this.baseUrl}/v3/settlements/${sid}`);\n'
        "  }\n\n"
        "  async dispatchSettlement(req: SettlementRequest): Promise<SettlementResponse> {\n"
        '    const r = await fetch(`${this.baseUrl}/v3/settlements/dispatch`, {\n'
        '      method: "POST",\n'
        '      headers: { "content-type": "application/json" },\n'
        "      body: JSON.stringify(req),\n"
        "    });\n"
        "    return r.json();\n"
        "  }\n\n"
        "  async closeInvoice(id: string): Promise<Response> {\n"
        '    return fetch(`${this.baseUrl}/v3/invoices/close`, { method: "POST", body: JSON.stringify({ id }) });\n'
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    for ts_mod in ("formatters", "retry", "telemetry"):
        (root / "web" / "sdk" / f"{ts_mod}.ts").write_text(
            f"export function {ts_mod}Helper(x: number): number {{ return x + 1; }}\n",
            encoding="utf-8",
        )

    # 9. Test suite: 76 tests total (40 passing + 36 failing across 3 parameterized groups of 12!)
    (root / "tests" / "test_finops.py").write_text(
        "import pytest\n"
        "from finops.analytics.rollup import rollup_key\n"
        "from finops.api.routes import dispatch_settlement_endpoint, inspect_key_endpoint\n"
        "from finops.billing.fees import build_fee_record, compute_platform_fee\n"
        "from finops.config.settings import MAX_BATCH_RETRY\n"
        "from finops.core.keys import normalize_ledger_key\n"
        "from finops.ledger.journal import post_entry\n"
        "from finops.settlements.dispatcher import dispatch_settlement\n"
        "from finops.workers.reconciler import reconcile_pair\n\n"
        "@pytest.mark.parametrize('n', list(range(1, 21)))\n"
        "def test_ledger_keys_and_callers(n):\n"
        "    key = normalize_ledger_key(f' Tenant{n} ', f'acct_{n}')\n"
        "    assert key == f'tenant{n}:ACCT_{n}'\n"
        "    assert rollup_key(f'Tenant{n}', f'acct_{n}') == key\n"
        "    assert post_entry(f'Tenant{n}', f'acct_{n}', n * 10)['key'] == key\n"
        "    assert reconcile_pair(f'Tenant{n}', f'acct_{n}', 100, 100)['diff'] == 0\n"
        "    assert inspect_key_endpoint(f'Tenant{n}', f'acct_{n}')['key'] == key\n\n"
        "@pytest.mark.parametrize('amount', [0, -500, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 110, 120, 130, 140, 150, 160, 170, 180])\n"
        "def test_zero_bps_and_nonpositive_fee(amount):\n"
        "    assert compute_platform_fee(amount, 0) == 0\n\n"
        "@pytest.mark.parametrize('amount', [10000, 20000, 30000, 40000, 50000, 60000, 70000, 80000, 90000, 100000, 125000, 250000])\n"
        "def test_platform_fee_calculation(amount):\n"
        "    fee = compute_platform_fee(amount, 250)\n"
        "    assert fee == (amount * 250) // 10_000\n"
        "    rec = build_fee_record('acme', 'main', amount, 250)\n"
        "    assert rec['fee_cents'] == (amount * 250) // 10_000\n\n"
        "@pytest.mark.parametrize('idx', list(range(1, 13)))\n"
        "def test_batch_retry_policy(idx):\n"
        "    assert MAX_BATCH_RETRY == 4\n"
        "    res = dispatch_settlement({'tenant': f't{idx}', 'account': 'ops', 'amount_cents': 10000, 'currency': 'USD'})\n"
        "    assert res['retries'] == 4\n"
        "    assert res['fee_cents'] == 250\n\n"
        "@pytest.mark.parametrize('amount', [10000, 15000, 20000, 25000, 30000, 35000, 40000, 45000, 50000, 55000, 60000, 65000])\n"
        "def test_dispatch_settlement_defaults(amount):\n"
        "    res = dispatch_settlement_endpoint({'tenant': 'acme', 'account': 'eu1', 'amount_cents': amount})\n"
        "    assert res['currency'] == 'EUR'\n"
        "    assert res['fee_cents'] == (amount * 250) // 10_000\n"
        "    assert res['net_cents'] == amount - res['fee_cents']\n"
        "    assert res['retries'] == 4\n",
        encoding="utf-8",
    )

    # 10. 4,000-line structured JSONL production log (3,988 INFO + 12 ERROR with embedded tracebacks)
    log_entries = []
    services = ("api-gateway", "billing-worker", "ledger-sync", "analytics-pipe")
    routes = ("GET /v3/health", "GET /v3/settlements/s1", "POST /v3/invoices/close", "GET /v3/tenants/acme/keys/main")
    for i in range(3988):
        svc = services[i % len(services)]
        rt = routes[i % len(routes)]
        log_entries.append(
            json.dumps({
                "ts": f"2026-12-18T14:{(i // 60) % 60:02d}:{i % 60:02d}Z",
                "level": "info",
                "service": svc,
                "route": rt,
                "req_id": f"req_{i:06x}",
                "latency_ms": 8 + (i % 45),
                "msg": "request handled",
            })
        )
    for k in range(12):
        tb = (
            "Traceback (most recent call last):\n"
            f'  File "src/finops/api/routes.py", line {route_call_line_no}, in dispatch_settlement_endpoint\n'
            "    return dispatch_settlement(payload)\n"
            f'  File "src/finops/settlements/dispatcher.py", line {crash_line_no}, in dispatch_settlement\n'
            "    currency = payload['currency'].upper()\n"
            "KeyError: 'currency'"
        )
        log_entries.append(
            json.dumps({
                "ts": f"2026-12-18T14:58:{k:02d}Z",
                "level": "error",
                "service": "settlement-worker",
                "route": "POST /v3/settlements/dispatch",
                "req_id": f"err_{k:04x}",
                "latency_ms": 3100 + k * 7,
                "msg": "settlement dispatch crashed",
                "error": tb,
            })
        )
    (root / "logs" / "prod.jsonl").write_text("\n".join(log_entries) + "\n", encoding="utf-8")

    # 11. SQLite DB (`data/analytics.db`) with 200 settlements rows; exact ground truth for failed + ap-southeast-1
    conn = sqlite3.connect(root / "data" / "analytics.db")
    conn.execute(
        "CREATE TABLE settlements ("
        "id INTEGER PRIMARY KEY, tenant TEXT, region TEXT, status TEXT, amount_cents INTEGER)"
    )
    rows = []
    regions = ("us-east-1", "eu-west-1", "eu-central-1", "ap-southeast-1")
    failed_ap_count = 0
    failed_ap_sum = 0
    for i in range(1, 201):
        reg = regions[i % len(regions)]
        # Make exactly 11 failed rows in ap-southeast-1 and some in other regions
        if reg == "ap-southeast-1" and i <= 44:
            status = "failed"
            amt = 1200 + i * 50
            failed_ap_count += 1
            failed_ap_sum += amt
        elif i % 17 == 0 and reg != "ap-southeast-1":
            status = "failed"
            amt = 900 + i * 25
        else:
            status = "settled"
            amt = 5000 + i * 100
        rows.append((i, f"tenant_{(i % 12) + 1}", reg, status, amt))
    conn.executemany("INSERT INTO settlements VALUES (?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()

    # 12. 20-commit realistic git history; commit #9 by eve-sre changes MAX_BATCH_RETRY = 4 -> 1
    _git(["init", "-q"], root)
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "init: finops platform v3"], root, author="alice-dev")

    for step in range(2, 9):
        p = root / "src" / "finops" / "analytics" / "metrics.py"
        p.write_text(p.read_text() + f"METRIC_REV_{step} = {step}\n", encoding="utf-8")
        _git(["add", "."], root)
        _git(["commit", "-q", "-m", f"chore: analytics metric revision {step}"], root, author="carol-eng")

    # Commit #9: REGRESSION!
    cfg = root / "src" / "finops" / "config" / "settings.py"
    cfg.write_text(cfg.read_text().replace("MAX_BATCH_RETRY = 4", "MAX_BATCH_RETRY = 1"), encoding="utf-8")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "ops: lower batch retry cap during maintenance"], root, author="eve-sre")
    regression_sha = _git(["rev-parse", "--short", "HEAD"], root)

    for step in range(10, 21):
        p = root / "src" / "finops" / "core" / "types.py"
        p.write_text(p.read_text() + f"TYPE_TAG_{step} = 'v{step}'\n", encoding="utf-8")
        _git(["add", "."], root)
        _git(["commit", "-q", "-m", f"feat: extend core type tag {step}"], root, author="dave-fe")

    return {
        "regression_commit": regression_sha,
        "regression_author": "eve-sre",
        "error_count": 12,
        "failing_service": "settlement-worker",
        "failing_route": "POST /v3/settlements/dispatch",
        "crash_line": crash_line_no,
        "py_handler": "dispatch_settlement_endpoint",
        "ts_method": "dispatchSettlement",
        "failed_ap_count": failed_ap_count,
        "failed_ap_sum_cents": failed_ap_sum,
    }


def setup_bin_dirs() -> dict[str, str]:
    """Create isolated PATH bin directories for all 4 arms: raw, cops, adept, and zero-primer shims."""
    venv_bin = Path(__file__).resolve().parents[1] / ".venv" / "bin"
    cops_src = Path(os.environ.get("COPS_PY", "cops.py"))

    dirs = {
        "raw": Path("/tmp/adept-large-bin-raw"),
        "cops": Path("/tmp/adept-large-bin-cops"),
        "adept": Path("/tmp/adept-large-bin-adept"),
        "shims": Path("/tmp/adept-large-bin-shims"),
    }
    for d in dirs.values():
        if d.exists():
            shutil.rmtree(d)
        d.mkdir(parents=True)

    # 1. Raw bin: real pytest + ruff
    for tool in ("pytest", "ruff"):
        (dirs["raw"] / tool).symlink_to(venv_bin / tool)

    # 2. cops bin: pytest + ruff + python3 wrapper + real cops.py executable copy so numeric symlinks preserve argv[0]!
    for tool in ("pytest", "ruff"):
        (dirs["cops"] / tool).symlink_to(venv_bin / tool)
    py_wrap = dirs["cops"] / "python3"
    py_wrap.write_text(f'#!/bin/sh\nexec "{venv_bin / "python"}" "$@"\n', encoding="utf-8")
    py_wrap.chmod(py_wrap.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    cops_bin = dirs["cops"] / "cops"
    cops_src_text = cops_src.read_text(encoding="utf-8")
    # Replace shebang so OS invokes .venv python directly while preserving sys.argv[0] = "26", "0", etc.!
    if cops_src_text.startswith("#!"):
        cops_src_text = f"#!{venv_bin / 'python'}\n" + cops_src_text.split("\n", 1)[1]
    else:
        cops_src_text = f"#!{venv_bin / 'python'}\n" + cops_src_text
    cops_bin.write_text(cops_src_text, encoding="utf-8")
    cops_bin.chmod(cops_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    (dirs["cops"] / "src").symlink_to(cops_src.parent / "src")
    # Install numeric cops symlinks (0..31)
    for num in range(32):
        (dirs["cops"] / str(num)).symlink_to(cops_bin)

    # 3. adept bin: ad + pytest + ruff
    for tool in ("ad", "pytest", "ruff"):
        (dirs["adept"] / tool).symlink_to(venv_bin / tool)

    # 4. zero-primer shims bin: installed directly via `ad hook install-shims`!
    subprocess.run(
        [str(venv_bin / "ad"), "hook", "install-shims", "--dir", str(dirs["shims"])],
        check=True,
        capture_output=True,
        text=True,
    )

    return {k: str(v) for k, v in dirs.items()}


def main() -> None:
    if EVAL_ROOT.exists():
        shutil.rmtree(EVAL_ROOT)
    EVAL_ROOT.mkdir(parents=True)
    truths = {}
    for arm in ARMS:
        truths[arm] = populate_large_repo(EVAL_ROOT / arm)
    bins = setup_bin_dirs()
    (EVAL_ROOT / "ground_truth.json").write_text(
        json.dumps({"truths": truths, "bins": bins}, indent=2) + "\n", encoding="utf-8"
    )
    print(f"Created {len(ARMS)} Suite 3 large-repo workspaces in {EVAL_ROOT}")
    sample = truths["opus-raw"]
    print("Sample ground truth:", json.dumps(sample))
    print("Bin dirs:", json.dumps(bins))


if __name__ == "__main__":
    main()
