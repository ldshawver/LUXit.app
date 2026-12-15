#!/usr/bin/env python3
"""Create the LUXit plan catalog's products and prices in Stripe **test mode**.

Idempotent and dry-run by default. Reads every current-version price from
``services/plans.py`` (base monthly/annual, extra-seat monthly/annual, optional
onboarding) and makes sure Stripe has exactly one active price per lookup key
with the catalog's amount, currency and interval.

Safety:
  * Refuses any key that is not a TEST key (``sk_test_`` / ``rk_test_``). Live
    products and prices are created only after separate owner authorization,
    with a different, reviewed procedure. There is no flag to override this.
  * The key is read from the environment (``STRIPE_SECRET_KEY``) or a file
    given with ``--key-file``; it is never printed or logged.
  * Never edits or archives an existing price (Stripe prices are immutable and
    may back live subscriptions). A price with the right lookup key but a
    different amount is reported as a conflict and left alone.

Usage (staging host, test key in the environment):
    python scripts/stripe_bootstrap_catalog.py            # report only
    python scripts/stripe_bootstrap_catalog.py --apply    # create what's missing

Exit codes: 0 ok, 1 conflicts found, 2 refused (bad/missing/live key).
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from services import plans as catalog  # noqa: E402

CURRENCY = "usd"
PRODUCT_META_KEY = "luxit_catalog_product"


def is_test_key(key: str) -> bool:
    return key.startswith(("sk_test_", "rk_test_"))


def load_key(args) -> str | None:
    if args.key_file:
        with open(args.key_file, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("STRIPE_SECRET_KEY="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
                if line.startswith(("sk_", "rk_")):
                    return line
        return None
    return os.environ.get("STRIPE_SECRET_KEY")


def _get(obj, key, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def wanted_prices():
    """(lookup_key, product_ref, product_name, amount_cents, interval_or_None) for the current version."""
    out = []
    for key, ref in sorted(catalog.PRICE_INDEX.items()):
        if ref.plan.version != catalog.CURRENT_VERSION:
            continue
        if ref.kind == "base":
            product_ref = f"{ref.plan.version}:{ref.plan.key}"
            product_name = f"LUXit {ref.plan.name}"
        elif ref.kind == "seat":
            product_ref = f"{ref.plan.version}:{ref.plan.key}:seat"
            product_name = f"LUXit {ref.plan.name} — additional seat"
        else:
            product_ref = f"{ref.plan.version}:{ref.plan.key}:onboarding"
            product_name = f"LUXit {ref.plan.name} — assisted onboarding (optional)"
        out.append((key, product_ref, product_name, ref.amount_cents, ref.interval))
    return out


def find_product(stripe, product_ref):
    for product in stripe.Product.list(active=True, limit=100).auto_paging_iter():
        if (_get(product, "metadata") or {}).get(PRODUCT_META_KEY) == product_ref:
            return product
    return None


def run(stripe, apply: bool) -> dict:
    report = {"mode": "apply" if apply else "dry_run", "created_products": [], "created_prices": [],
              "ok": [], "conflicts": [], "would_create": []}
    products = {}
    for lookup_key, product_ref, product_name, amount, interval in wanted_prices():
        existing = list(stripe.Price.list(lookup_keys=[lookup_key], active=True, limit=3).data)
        if existing:
            price = existing[0]
            recurring = _get(price, "recurring")
            got_interval = _get(recurring, "interval") if recurring else None
            problems = []
            if len(existing) > 1:
                problems.append(f"{len(existing)} active prices")
            if _get(price, "unit_amount") != amount:
                problems.append(f"amount {_get(price, 'unit_amount')} != catalog {amount}")
            if (_get(price, "currency") or "").lower() != CURRENCY:
                problems.append(f"currency {_get(price, 'currency')} != {CURRENCY}")
            if got_interval != interval:
                problems.append(f"interval {got_interval} != {interval}")
            entry = {"lookup_key": lookup_key, "price": _get(price, "id")}
            (report["conflicts"] if problems else report["ok"]).append({**entry, "problems": problems} if problems else entry)
            continue
        if not apply:
            report["would_create"].append({"lookup_key": lookup_key, "amount": amount, "interval": interval})
            continue
        product = products.get(product_ref) or find_product(stripe, product_ref)
        if product is None:
            product = stripe.Product.create(name=product_name,
                                            metadata={PRODUCT_META_KEY: product_ref, "app": "luxit"})
            report["created_products"].append({"product": _get(product, "id"), "ref": product_ref})
        products[product_ref] = product
        params = {"product": _get(product, "id"), "currency": CURRENCY, "unit_amount": amount,
                  "lookup_key": lookup_key,
                  "metadata": {"app": "luxit", "pricing_version": catalog.CURRENT_VERSION}}
        if interval:
            params["recurring"] = {"interval": interval, "usage_type": "licensed"}
        price = stripe.Price.create(**params)
        report["created_prices"].append({"lookup_key": lookup_key, "price": _get(price, "id")})
    return report


def main(argv=None, stripe_module=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="create missing products/prices (test mode only)")
    parser.add_argument("--key-file", help="env-style file containing STRIPE_SECRET_KEY (not printed)")
    args = parser.parse_args(argv)
    key = load_key(args)
    if not key:
        print(json.dumps({"error": "no Stripe key: set STRIPE_SECRET_KEY or pass --key-file"}), file=sys.stderr)
        return 2
    if not is_test_key(key):
        print(json.dumps({"error": "refusing: this tool only runs with a Stripe TEST key (sk_test_/rk_test_)"}),
              file=sys.stderr)
        return 2
    if stripe_module is None:
        import stripe as stripe_module
    stripe_module.api_key = key
    report = run(stripe_module, args.apply)
    print(json.dumps(report, indent=2))
    return 1 if report["conflicts"] else 0


if __name__ == "__main__":
    sys.exit(main())
