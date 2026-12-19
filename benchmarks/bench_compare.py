"""Deterministic benchmark comparing Raw Shell vs cops vs adept on tokens (o200k & cl100k), accuracy, and latency."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path

import tiktoken

ENC_O200K = tiktoken.get_encoding("o200k_base")
ENC_CL100K = tiktoken.get_encoding("cl100k_base")

ADEPT_BIN = str(Path(__file__).resolve().parents[1] / ".venv" / "bin" / "ad")
PYTEST_BIN = str(Path(__file__).resolve().parents[1] / ".venv" / "bin" / "pytest")
RUFF_BIN = str(Path(__file__).resolve().parents[1] / ".venv" / "bin" / "ruff")
COPS_PY = os.environ.get("COPS_PY", "cops.py")


def tok_o200k(text: str) -> int:
    return len(ENC_O200K.encode(text, disallowed_special=()))


def tok_cl100k(text: str) -> int:
    return len(ENC_CL100K.encode(text, disallowed_special=()))


def build_fixture(root: Path) -> None:
    """Create a realistic mid-sized multi-module Python/TS repo + noisy logs + JSONL + tests + git diff."""
    pkgs = ["auth", "billing", "orders", "inventory", "notifications"]
    for pkg in pkgs:
        d = root / "src" / "app" / pkg
        d.mkdir(parents=True)
        (d / "__init__.py").write_text(f'"""Package {pkg}."""\n', encoding="utf-8")
        for mod in ["models", "service", "handlers", "validators", "utils"]:
            lines = [f'"""Module {pkg}.{mod}."""', "from __future__ import annotations", "import logging", ""]
            lines.append(f"class {pkg.title()}{mod.title()}:")
            lines.append(f'    """Handles {pkg} {mod} operations."""')
            lines.append("    def __init__(self, config: dict) -> None:")
            lines.append("        self.config = config")
            lines.append("")
            for k in range(1, 6):
                lines.append(f"    def process_{mod}_{k}(self, item_id: int, amount: float = 0.0) -> dict:")
                lines.append(f'        """Process step {k} for {pkg}."""')
                lines.append("        if amount < 0:")
                lines.append('            raise ValueError("negative amount")')
                lines.append(f'        return {{"pkg": "{pkg}", "id": item_id, "step": {k}, "amount": amount}}')
                lines.append("")
            if pkg == "billing" and mod == "service":
                lines.append("def compute_invoice_total(subtotal: float, tax_rate: float, discount: float = 0.0) -> float:")
                lines.append('    """Compute final invoice total after discount and tax."""')
                lines.append("    net = max(0.0, subtotal - discount)")
                lines.append("    return round(net * (1.0 + tax_rate), 2)")
                lines.append("")
            if pkg == "orders" and mod == "handlers":
                lines.append("from src.app.billing.service import compute_invoice_total")
                lines.append("")
                lines.append("def checkout_order(subtotal: float) -> float:")
                lines.append("    return compute_invoice_total(subtotal, tax_rate=0.08, discount=5.0)")
                lines.append("")
            (d / f"{mod}.py").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Tests with 12 parameterized failures sharing 1 root cause + 20 passing tests
    (root / "tests").mkdir()
    (root / "tests" / "test_billing.py").write_text(
        "import pytest\n"
        "from src.app.billing.service import compute_invoice_total\n\n"
        "@pytest.mark.parametrize('x', list(range(20)))\n"
        "def test_passing_cases(x):\n"
        "    assert compute_invoice_total(100.0 + x, 0.1) > 100.0\n\n"
        "@pytest.mark.parametrize('subtotal', [10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0, 90.0, 100.0, 110.0, 120.0])\n"
        "def test_zero_tax_bug(subtotal):\n"
        "    # Deliberately fails all 12 with same root assertion\n"
        "    got = compute_invoice_total(subtotal, 0.0, discount=0.0)\n"
        "    assert got == subtotal + 1.0, f'expected offset mismatch'\n",
        encoding="utf-8",
    )

    # Real-world noisy timestamped production log (1,500 INFO lines with varying TS/UUID/IP/ms + 3 ERRORs + Python traceback)
    log_lines = []
    for i in range(1500):
        log_lines.append(
            f"2026-12-18T12:{(i // 60) % 60:02d}:{i % 60:02d}.{i % 999:03d}Z INFO "
            f"req=a1b2{i:04x} trace=550e8400-e29b-41d4-a716-{i:012d} "
            f"worker={i % 8} client=10.42.{i % 20}.{i % 250}:51234 path=/api/v1/orders status=200 latency={12 + (i % 45)}ms"
        )
    log_lines.extend([
        "2026-12-18T12:25:01.102Z ERROR payment_gateway timeout host=10.42.9.9:8443 order_id=99412 retry=1",
        "2026-12-18T12:25:02.104Z ERROR payment_gateway timeout host=10.42.9.9:8443 order_id=99412 retry=2",
        "2026-12-18T12:25:03.109Z ERROR payment_gateway timeout host=10.42.9.9:8443 order_id=99412 retry=3",
        "Traceback (most recent call last):",
        '  File "src/app/orders/handlers.py", line 18, in checkout_order',
        "    return compute_invoice_total(subtotal, tax_rate=0.08, discount=5.0)",
        '  File "src/app/billing/service.py", line 22, in compute_invoice_total',
        "    return round(net * (1.0 + tax_rate), 2)",
        "TimeoutError: gateway 10.42.9.9:8443 exceeded 5000ms deadline",
    ])
    (root / "production.log").write_text("\n".join(log_lines) + "\n", encoding="utf-8")

    # JSONL telemetry file (200 events)
    ev = [
        {
            "event_id": f"ev_{i:04d}",
            "service": pkgs[i % len(pkgs)],
            "region": "us-east-1" if i % 2 == 0 else "eu-west-1",
            "status": "error" if i % 19 == 0 else "ok",
            "latency_ms": 20 + (i * 7) % 300,
            "retries": 3 if i % 19 == 0 else 0,
            "user_agent": "adept-bench-client/1.0",
        }
        for i in range(1, 201)
    ]
    (root / "telemetry.jsonl").write_text("\n".join(json.dumps(x) for x in ev) + "\n", encoding="utf-8")

    # SQLite DB
    conn = sqlite3.connect(root / "metrics.db")
    conn.execute("CREATE TABLE jobs (id INTEGER PRIMARY KEY, name TEXT, status TEXT, duration_ms INTEGER)")
    conn.executemany(
        "INSERT INTO jobs VALUES (?, ?, ?, ?)",
        [(i, f"job_{i % 5}", "failed" if i % 13 == 0 else "done", 100 + i * 3) for i in range(1, 51)],
    )
    conn.commit()
    conn.close()

    # Git init + commit + realistic dirty changes across 3 files
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "bench@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Bench"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial fixture"], cwd=root, check=True)

    # Make edits so git status / diff / review have real changes
    svc = root / "src/app/billing/service.py"
    svc.write_text(svc.read_text().replace("discount: float = 0.0", "discount: float = 0.0, fee: float = 0.0"), encoding="utf-8")
    hdl = root / "src/app/orders/handlers.py"
    hdl.write_text(hdl.read_text().replace("discount=5.0", "discount=7.5"), encoding="utf-8")
    (root / "src/app/billing/unused_lint.py").write_text("import os\nimport sys\nimport json\nx = 1\n", encoding="utf-8")


def run_arm(cmd_str: str, cwd: Path, env: dict[str, str]) -> tuple[str, int, float]:
    t0 = time.perf_counter()
    res = subprocess.run(cmd_str, shell=True, cwd=cwd, env=env, capture_output=True, text=True, timeout=60)
    ms = (time.perf_counter() - t0) * 1000.0
    combined = (res.stdout + ("\n" + res.stderr if res.stderr else "")).strip()
    return combined, res.returncode, ms


def main() -> None:
    has_cops = Path(COPS_PY).is_file()
    with tempfile.TemporaryDirectory(prefix="adept-bench-") as td:
        root = Path(td)
        cache_dir = root / ".cache"
        build_fixture(root)
        venv_bin = str(Path(ADEPT_BIN).parent)
        env = {
            **os.environ,
            "PATH": f"{venv_bin}:{os.environ.get('PATH', '')}",
            "ADEPT_CACHE_DIR": str(cache_dir),
            "PYTHONPATH": str(root),
            "NO_COLOR": "1",
        }
        cops = f"python3 {COPS_PY}"

        tasks = [
            {
                "name": "1. List all repo Python files",
                "raw": "rg --files -g '*.py'",
                "raw_disp": "rg --files -g '*.py'",
                "cops": f"{cops} 21 '[.]py$'",
                "cops_disp": "21 '[.]py$'",
                "adept": "ad find -e py",
                "check": lambda out: "service" in out and "validators" in out and "billing" in out,
            },
            {
                "name": "2. Codebase AST/outline map (billing)",
                "raw": "cat src/app/billing/*.py",
                "raw_disp": "cat src/app/billing/*.py",
                "cops": f"{cops} 28 src/app/billing",
                "cops_disp": "28 src/app/billing",
                "adept": "ad map src/app/billing",
                "check": lambda out: "compute_invoice_total" in out and "BillingService" in out,
            },
            {
                "name": "3. Symbol def + all call sites",
                "raw": "rg -n compute_invoice_total src && sed -n '39,45p' src/app/billing/service.py",
                "raw_disp": "rg -n compute_invoice_total src && sed -n '39,45p' src/app/billing/service.py",
                "cops": f"{cops} 29 compute_invoice_total src",
                "cops_disp": "29 compute_invoice_total src",
                "adept": "ad sym compute_invoice_total src",
                "check": lambda out: "compute_invoice_total" in out and "checkout_order" in out and "handlers.py" in out,
            },
            {
                "name": "4. Grep across repo (path-grouped)",
                "raw": "rg -n 'ValueError' src",
                "raw_disp": "rg -n 'ValueError' src",
                "cops": f"{cops} 10 ValueError src",
                "cops_disp": "10 ValueError src",
                "adept": "ad grep ValueError src",
                "check": lambda out: "negative amount" in out and "billing" in out and "service" in out,
            },
            {
                "name": "5. Multi-range file read (2 files)",
                "raw": "sed -n '1,6p;40,44p' src/app/billing/service.py && sed -n '40,44p' src/app/orders/handlers.py",
                "raw_disp": "sed -n '1,6p;40,44p' src/app/billing/service.py && sed -n '40,44p' src/app/orders/handlers.py",
                "cops": f"{cops} 114 -b src/app/billing/service.py:1-6,40-44 src/app/orders/handlers.py:40-44",
                "cops_disp": "114 -b src/app/billing/service.py:1-6,40-44 src/app/orders/handlers.py:40-44",
                "adept": "ad read -b src/app/billing/service.py:1-6,40-44 src/app/orders/handlers.py:40-44",
                "check": lambda out: "compute_invoice_total" in out and "checkout_order" in out,
            },
            {
                "name": "6. Git status + diffstat + changed symbols + log",
                "raw": "git status && git diff --stat && git log -n3 --oneline",
                "raw_disp": "git status && git diff --stat && git log -n3 --oneline",
                "cops": f"{cops} 51 -S -l3",
                "cops_disp": "51 -S -l3",
                "adept": "ad status -S -l3",
                "check": lambda out: "billing/service.py" in out and "orders/handlers.py" in out,
            },
            {
                "name": "7. Compact Git diff",
                "raw": "git diff",
                "raw_disp": "git diff",
                "cops": f"{cops} 51 -p",
                "cops_disp": "51 -p",
                "adept": "ad diff",
                "check": lambda out: "fee: float = 0.0" in out and "discount=7.5" in out,
            },
            {
                "name": "8. Noisy 1,500-line production log diagnosis",
                "raw": "cat production.log",
                "raw_disp": "cat production.log",
                "cops": f"{cops} 24 production.log",
                "cops_disp": "24 production.log",
                "adept": "ad log production.log",
                "check": lambda out: "TimeoutError" in out and "payment_gateway" in out,
            },
            {
                "name": "9. Pytest with 12 identical failures + 20 passes",
                "raw": "pytest tests/test_billing.py",
                "raw_disp": "pytest tests/test_billing.py",
                "cops": f"{cops} 26 tests/test_billing.py",
                "cops_disp": "26 tests/test_billing.py",
                "adept": "ad test tests/test_billing.py",
                "check": lambda out: "12" in out and "expected offset mismatch" in out,
            },
            {
                "name": "10. JSONL filter & projection (200 events)",
                "raw": "jq -c 'select(.status==\"error\") | {event_id,service,latency_ms}' telemetry.jsonl",
                "raw_disp": "jq -c 'select(.status==\"error\") | {event_id,service,latency_ms}' telemetry.jsonl",
                "cops": f"{cops} 116 -wstatus=error telemetry.jsonl event_id service latency_ms",
                "cops_disp": "116 -wstatus=error telemetry.jsonl event_id service latency_ms",
                "adept": "ad data rows -w status=error telemetry.jsonl event_id service latency_ms",
                "check": lambda out: "ev_0019" in out and "ev_0038" in out,
            },
            {
                "name": "11. Ruff lint diagnostics across repo",
                "raw": "ruff check src",
                "raw_disp": "ruff check src",
                "cops": f"{cops} 53 ruff check src",
                "cops_disp": "53 ruff check src",
                "adept": "ad lint src",
                "check": lambda out: "unused_lint.py" in out and "F401" in out,
            },
            {
                "name": "12. SQLite schema + failing jobs query",
                "raw": "python3 -c \"import sqlite3; c=sqlite3.connect('metrics.db'); print(c.execute(\\\"SELECT sql FROM sqlite_master WHERE type='table'\\\").fetchall()); print(c.execute(\\\"SELECT * FROM jobs WHERE status='failed'\\\").fetchall())\"",
                "raw_disp": "python3 -c \"import sqlite3; ...\"",
                "cops": None,  # cops has no SQLite command!
                "cops_disp": None,
                "adept": "ad batch sql metrics.db :: sql metrics.db \"SELECT * FROM jobs WHERE status='failed'\"",
                "check": lambda out: "jobs" in out and "failed" in out and "13" in out,
            },
        ]

        results = []
        tot_raw = tot_adept = 0
        tot_raw_shared = tot_cops_shared = tot_adept_shared = 0
        pass_raw = pass_cops = pass_adept = 0

        print(f"{'Task':<46} | {'Raw':>7} | {'cops':>7} | {'adept':>7} | {'vs Raw':>7} | {'vs cops':>8} | {'Acc'}")
        print("-" * 108)

        for t in tasks:
            r_out, _, r_ms = run_arm(t["raw"], root, env)
            r_tok = tok_o200k(t["raw_disp"] + "\n" + r_out)
            r_ok = bool(t["check"](r_out))

            a_out, _, a_ms = run_arm(t["adept"], root, env)
            a_tok = tok_o200k(t["adept"] + "\n" + a_out)
            a_ok = bool(t["check"](a_out))

            c_tok = None
            c_ok = None
            c_ms = 0.0
            if has_cops and t["cops"]:
                c_out, _, c_ms = run_arm(t["cops"], root, env)
                c_tok = tok_o200k(t["cops_disp"] + "\n" + c_out)
                c_ok = bool(t["check"](c_out))

            tot_raw += r_tok
            tot_adept += a_tok
            pass_raw += int(r_ok)
            pass_adept += int(a_ok)
            if c_tok is not None:
                tot_raw_shared += r_tok
                tot_cops_shared += c_tok
                tot_adept_shared += a_tok
                pass_cops += int(bool(c_ok))

            vs_raw = f"{(a_tok - r_tok) / r_tok * 100:+.1f}%"
            vs_cops = f"{(a_tok - c_tok) / c_tok * 100:+.1f}%" if c_tok else "N/A*"
            c_str = f"{c_tok:,}" if c_tok is not None else "N/A*"
            acc_str = f"{'✓' if r_ok else '✗'}/{'✓' if c_ok else ('-' if c_ok is None else '✗')}/{'✓' if a_ok else '✗'}"
            print(f"{t['name']:<46} | {r_tok:>7,} | {c_str:>7} | {a_tok:>7,} | {vs_raw:>7} | {vs_cops:>8} | {acc_str}")

            results.append({
                "task": t["name"],
                "raw_o200k": r_tok,
                "cops_o200k": c_tok,
                "adept_o200k": a_tok,
                "raw_cl100k": tok_cl100k(t["raw"] + "\n" + r_out),
                "adept_cl100k": tok_cl100k(t["adept"] + "\n" + a_out),
                "raw_ms": round(r_ms, 1),
                "cops_ms": round(c_ms, 1) if c_tok is not None else None,
                "adept_ms": round(a_ms, 1),
                "acc": {"raw": r_ok, "cops": c_ok, "adept": a_ok},
            })

        print("-" * 108)
        pct_raw = (tot_adept - tot_raw) / tot_raw * 100
        pct_cops = (tot_adept_shared - tot_cops_shared) / tot_cops_shared * 100 if tot_cops_shared else 0.0
        print(f"{'TOTAL (all 12 tasks)':<46} | {tot_raw:>7,} | {'-':>7} | {tot_adept:>7,} | {pct_raw:>+6.1f}% | {'-':>8} | {pass_raw}/12 / - / {pass_adept}/12")
        if tot_cops_shared:
            print(f"{'TOTAL (11 tasks supported by cops)':<46} | {tot_raw_shared:>7,} | {tot_cops_shared:>7,} | {tot_adept_shared:>7,} | {(tot_adept_shared - tot_raw_shared) / tot_raw_shared * 100:>+6.1f}% | {pct_cops:>+7.1f}% | {pass_cops}/11 vs {pass_adept}/12")

        out_json = Path(__file__).resolve().parent / "deterministic_results.json"
        out_json.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
        print(f"\nSaved detailed results to {out_json}")


if __name__ == "__main__":
    main()
