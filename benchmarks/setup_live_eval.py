"""Generate identical isolated workspaces for paired live agent evals (Raw vs cops vs adept)."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from pathlib import Path

EVAL_ROOT = Path("/tmp/adept-live-eval")
ARMS = ["opus-raw", "opus-cops", "opus-adept", "gpt-raw", "gpt-cops", "gpt-adept"]

GROUND_TRUTH = {
    "crash_exception": "ZeroDivisionError",
    "crash_location": "src/orderflow/pricing/discounts.py:34",
    "gateway_host": "10.88.4.17:9443",
    "declined_count": 14,
    "declined_region": "eu-central-1",
    "declined_sum_cents": 68600,
    "db_bad_coupon": "WINTER_FREE",
    "changed_symbol": "apply_coupon_discount",
}


def populate_repo(root: Path) -> None:
    pkgs = ["orders", "pricing", "inventory", "shipping", "api"]
    (root / "src" / "orderflow").mkdir(parents=True)
    (root / "src" / "orderflow" / "__init__.py").write_text('"""Orderflow commerce engine."""\n', encoding="utf-8")

    for pkg in pkgs:
        d = root / "src" / "orderflow" / pkg
        d.mkdir(parents=True)
        (d / "__init__.py").write_text(f'"""Package {pkg}."""\n', encoding="utf-8")
        for mod in ["models", "handlers", "utils"]:
            body = [
                f'"""Module {pkg}.{mod}."""',
                "from __future__ import annotations",
                "",
                f"class {pkg.title()}{mod.title()}:",
                "    def __init__(self, env: str = 'prod') -> None:",
                "        self.env = env",
                "",
            ]
            for i in range(1, 5):
                body.extend([
                    f"    def step_{i}(self, ref: str, qty: int = 1) -> dict:",
                    "        if qty < 0:",
                    '            raise ValueError("qty must be non-negative")',
                    f'        return {{"pkg": "{pkg}", "mod": "{mod}", "step": {i}, "ref": ref, "qty": qty}}',
                    "",
                ])
            (d / f"{mod}.py").write_text("\n".join(body) + "\n", encoding="utf-8")

    # Buggy pricing/discounts.py (exact line 34 has the ZeroDivisionError bug!)
    discounts_clean = (
        '"""Discount and coupon calculation engine."""\n'
        "from __future__ import annotations\n"
        "from dataclasses import dataclass\n\n"
        "@dataclass(frozen=True)\n"
        "class Coupon:\n"
        "    code: str\n"
        "    percent_off: float\n"
        "    min_items: int\n"
        "    active: bool = True\n\n"
        "def normalize_subtotal(subtotal_cents: int) -> int:\n"
        '    """Ensure subtotal is never negative."""\n'
        "    return max(0, int(subtotal_cents))\n\n"
        "def calculate_bulk_tier(item_count: int) -> float:\n"
        '    """Return extra tier discount rate based on quantity."""\n'
        "    if item_count >= 20:\n"
        "        return 0.10\n"
        "    if item_count >= 10:\n"
        "        return 0.05\n"
        "    return 0.0\n\n"
        "def apply_coupon_discount(subtotal_cents: int, item_count: int, coupon: Coupon | None) -> int:\n"
        '    """Apply coupon percentage discount and return final total in cents.\n'
        "    Rules:\n"
        "    - If coupon is None or inactive, return normalized subtotal.\n"
        "    - If item_count <= 0 or item_count < coupon.min_items, return normalized subtotal.\n"
        "    - Otherwise apply percent_off clamped to [0, 100] and return max(0, base - round(base * pct / 100)).\n"
        '    """\n'
        "    base = normalize_subtotal(subtotal_cents)\n"
        "    if coupon is None or not coupon.active:\n"
        "        return base\n"
        "    per_item = base / item_count\n"  # Line 34!
        "    if item_count < coupon.min_items:\n"
        "        return base\n"
        "    pct = min(100.0, max(0.0, coupon.percent_off))\n"
        "    discount = int(round(base * (pct / 100.0)))\n"
        "    return max(0, base - discount) if per_item >= 0 else base\n"
    )
    (root / "src" / "orderflow" / "pricing" / "discounts.py").write_text(discounts_clean, encoding="utf-8")

    # Verify line 34
    lines = discounts_clean.splitlines()
    assert "base / item_count" in lines[33], f"Expected line 34, got: {lines[33]}"

    # Caller in orders/checkout.py
    (root / "src" / "orderflow" / "orders" / "checkout.py").write_text(
        "from orderflow.pricing.discounts import Coupon, apply_coupon_discount\n\n"
        "def price_cart(subtotal_cents: int, item_count: int, coupon: Coupon | None = None) -> int:\n"
        "    return apply_coupon_discount(subtotal_cents, item_count, coupon)\n",
        encoding="utf-8",
    )

    # Tests: 25 passing + 15 failing on item_count == 0
    (root / "tests").mkdir()
    (root / "tests" / "test_pricing.py").write_text(
        "import pytest\n"
        "from orderflow.pricing.discounts import Coupon, apply_coupon_discount, calculate_bulk_tier\n"
        "from orderflow.orders.checkout import price_cart\n\n"
        "@pytest.mark.parametrize('subtotal', [1000, 2000, 3000, 4000, 5000, 6000, 7000, 8000, 9000, 10000])\n"
        "def test_regular_coupon(subtotal):\n"
        "    c = Coupon(code='SAVE10', percent_off=10.0, min_items=1)\n"
        "    assert apply_coupon_discount(subtotal, 2, c) == int(round(subtotal * 0.9))\n\n"
        "@pytest.mark.parametrize('qty', [1, 2, 5, 9, 10, 15, 19, 20, 25, 50])\n"
        "def test_bulk_tier(qty):\n"
        "    expected = 0.10 if qty >= 20 else (0.05 if qty >= 10 else 0.0)\n"
        "    assert calculate_bulk_tier(qty) == expected\n\n"
        "def test_inactive_coupon():\n"
        "    c = Coupon(code='OLD', percent_off=50.0, min_items=1, active=False)\n"
        "    assert price_cart(5000, 2, c) == 5000\n\n"
        "def test_min_items_guard():\n"
        "    c = Coupon(code='BULK20', percent_off=20.0, min_items=5)\n"
        "    assert apply_coupon_discount(5000, 3, c) == 5000\n\n"
        "@pytest.mark.parametrize('subtotal', [0, 500, 1000, 1500, 2000, 2500, 3000, 3500, 4000, 4500, 5000, 5500, 6000, 6500, 7000])\n"
        "def test_zero_item_cart_with_coupon_does_not_crash(subtotal):\n"
        "    c = Coupon(code='WINTER_FREE', percent_off=100.0, min_items=0)\n"
        "    assert apply_coupon_discount(subtotal, 0, c) == subtotal\n",
        encoding="utf-8",
    )

    # Logs: 2,000-line noisy timestamped prod.log + buried ERROR + traceback
    (root / "logs").mkdir()
    log_lines = []
    for i in range(1985):
        log_lines.append(
            f"2026-12-18T08:{(i // 60) % 60:02d}:{i % 60:02d}.{i % 999:03d}Z INFO "
            f"req=fe90{i:04x} trace=991e8400-e29b-41d4-a716-{i:012d} "
            f"worker={i % 6} client=10.88.1.{i % 250}:49100 path=/api/v2/cart status=200 latency={8 + (i % 35)}ms"
        )
    log_lines.extend([
        "2026-12-18T08:34:01.001Z ERROR checkout_gateway upstream_failure host=10.88.4.17:9443 coupon=WINTER_FREE attempt=1",
        "2026-12-18T08:34:02.005Z ERROR checkout_gateway upstream_failure host=10.88.4.17:9443 coupon=WINTER_FREE attempt=2",
        "2026-12-18T08:34:03.009Z ERROR checkout_gateway upstream_failure host=10.88.4.17:9443 coupon=WINTER_FREE attempt=3",
        "Traceback (most recent call last):",
        '  File "src/orderflow/orders/checkout.py", line 4, in price_cart',
        "    return apply_coupon_discount(subtotal_cents, item_count, coupon)",
        '  File "src/orderflow/pricing/discounts.py", line 34, in apply_coupon_discount',
        "    per_item = base / item_count",
        "ZeroDivisionError: division by zero",
    ])
    for i in range(6):
        log_lines.append(f"2026-12-18T08:34:1{i}.000Z INFO healthcheck status=200 latency=2ms")
    (root / "logs" / "prod.log").write_text("\n".join(log_lines) + "\n", encoding="utf-8")

    # JSONL: 300 orders, exactly 14 declined, all in eu-central-1, sum_cents = 68600
    orders = []
    declined_amounts = [1200, 2400, 3600, 4800, 5000, 6000, 7000, 8000, 4200, 3800, 5600, 6400, 4600, 6000]
    assert len(declined_amounts) == 14 and sum(declined_amounts) == 68600
    d_idx = 0
    for i in range(1, 301):
        if i % 21 == 0 and d_idx < 14:
            amt = declined_amounts[d_idx]
            d_idx += 1
            orders.append({"order_id": f"ord_{i:04d}", "region": "eu-central-1", "status": "declined", "amount_cents": amt, "coupon": "WINTER_FREE"})
        else:
            reg = "us-east-1" if i % 3 == 0 else ("ap-south-1" if i % 3 == 1 else "eu-central-1")
            orders.append({"order_id": f"ord_{i:04d}", "region": reg, "status": "paid", "amount_cents": 1500 + (i * 100) % 9000, "coupon": "SAVE10"})
    assert d_idx == 14
    (root / "logs" / "orders.jsonl").write_text("\n".join(json.dumps(o) for o in orders) + "\n", encoding="utf-8")

    # SQLite DB with coupons table
    (root / "data").mkdir()
    conn = sqlite3.connect(root / "data" / "store.db")
    conn.execute("CREATE TABLE coupons (code TEXT PRIMARY KEY, percent_off REAL, min_items INTEGER, active INTEGER)")
    conn.executemany(
        "INSERT INTO coupons VALUES (?, ?, ?, ?)",
        [
            ("SAVE10", 10.0, 1, 1),
            ("BULK20", 20.0, 5, 1),
            ("VIP30", 30.0, 2, 1),
            ("WINTER_FREE", 100.0, 0, 1),
            ("EXPIRED50", 50.0, 1, 0),
        ],
    )
    conn.commit()
    conn.close()

    # pyproject.toml so pytest finds src/orderflow cleanly
    (root / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\npythonpath = ["src"]\ntestpaths = ["tests"]\n',
        encoding="utf-8",
    )

    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "eval@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Eval"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial orderflow fixture"], cwd=root, check=True)


def main() -> None:
    if EVAL_ROOT.exists():
        shutil.rmtree(EVAL_ROOT)
    EVAL_ROOT.mkdir(parents=True)
    for arm in ARMS:
        dest = EVAL_ROOT / arm
        populate_repo(dest)
    print(f"Created {len(ARMS)} isolated eval workspaces in {EVAL_ROOT}")
    print("Ground truth:", json.dumps(GROUND_TRUTH))


if __name__ == "__main__":
    main()
