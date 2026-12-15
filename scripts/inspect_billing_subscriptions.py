#!/usr/bin/env python3
"""READ-ONLY inventory of existing subscriptions before any pricing migration.

Answers: who is paying today, on which prices, and what must be grandfathered.
It performs **no writes** — database access is wrapped in a READ ONLY
transaction, and Stripe access uses only ``list``/``retrieve`` calls. Run it
on the server, with authorization, before deciding any migration.

Sections:
  * database: workspaces with Stripe customers/subscriptions, grouped by
    billing status and lookup key; legacy ($199/$499) vs current-catalog vs
    unknown keys; internal owner grants; complimentary feature licenses;
    workspaces without a plan policy (managed).
  * stripe (optional, ``--stripe``): every subscription (all statuses) with
    its price lookup keys and IDs, classified as legacy / current catalog /
    unknown, and flagged trialing, canceled, past_due, $0 / 100% discounted.

Output is JSON with workspace ids, Stripe object ids, statuses and amounts —
no names, emails or card data.

Usage (on the server, app env loaded):
    python scripts/inspect_billing_subscriptions.py > /root/billing-inventory.json
    # with Stripe: a RESTRICTED READ-ONLY key provided by the owner via env;
    # this tool never asks for, stores or prints keys.
    STRIPE_INSPECT_KEY=rk_... python scripts/inspect_billing_subscriptions.py --stripe
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def classify_lookup_key(lookup_key):
    from services import plans as catalog
    from services.stripe_billing import (ADDITIONAL_ACCOUNT_LOOKUP_KEY, CONTACTS_USAGE_LOOKUP_KEY,
                                         SETUP_FEE_LOOKUP_KEY)
    if not lookup_key:
        return "no_lookup_key"
    ref = catalog.price_ref(lookup_key)
    if ref is not None:
        return f"{'legacy' if ref.plan.version == catalog.LEGACY_VERSION else 'current'}_{ref.kind}"
    if lookup_key in (ADDITIONAL_ACCOUNT_LOOKUP_KEY, CONTACTS_USAGE_LOOKUP_KEY, SETUP_FEE_LOOKUP_KEY):
        return "legacy_addon"
    return "unknown"


def database_inventory(app) -> dict:
    from sqlalchemy import text
    from extensions import db
    out = {}
    with app.app_context():
        conn = db.engine.connect()
        trans = conn.begin()
        try:
            if conn.dialect.name == "postgresql":
                conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = conn.execute(text(
                "SELECT id, billing_status, stripe_subscription_status, stripe_price_lookup_key, billing_tier, "
                "stripe_customer_id IS NOT NULL AS has_customer, stripe_subscription_id IS NOT NULL AS has_sub, "
                "max_team_members, included_contacts, is_active FROM company ORDER BY id")).mappings().all()
            policies = {r["company_id"]: r["plan_source"] for r in conn.execute(
                text("SELECT company_id, plan_source FROM company_plan_policy")).mappings().all()}
            owner = set()
            if conn.dialect.name != "postgresql" or conn.execute(
                    text("SELECT to_regclass('public.internal_owner_license') IS NOT NULL")).scalar():
                owner = {r[0] for r in conn.execute(
                    text("SELECT company_id FROM internal_owner_license WHERE status='active'")).all()}
            comps = [dict(r) for r in conn.execute(text(
                "SELECT company_id, feature_key FROM tenant_license WHERE status='complimentary' "
                "ORDER BY company_id, feature_key")).mappings().all()]
        finally:
            trans.rollback()
            conn.close()
    paying = [r for r in rows if r["has_sub"]]
    out["workspaces_total"] = len(rows)
    out["workspaces_with_subscription"] = len(paying)
    out["by_billing_status"] = dict(Counter((r["billing_status"] or "none") for r in paying))
    out["by_lookup_key"] = dict(Counter((r["stripe_price_lookup_key"] or "none") for r in paying))
    out["by_key_class"] = dict(Counter(classify_lookup_key(r["stripe_price_lookup_key"]) for r in paying))
    out["legacy_subscribers"] = [
        {"company_id": r["id"], "lookup_key": r["stripe_price_lookup_key"], "billing_status": r["billing_status"],
         "seats": r["max_team_members"], "included_contacts": r["included_contacts"]}
        for r in paying if classify_lookup_key(r["stripe_price_lookup_key"]) == "legacy_base"]
    out["unknown_key_subscribers"] = [
        {"company_id": r["id"], "lookup_key": r["stripe_price_lookup_key"], "billing_status": r["billing_status"]}
        for r in paying if classify_lookup_key(r["stripe_price_lookup_key"]) in ("unknown", "no_lookup_key")]
    out["internal_owner_company_ids"] = sorted(owner)
    out["complimentary_feature_licenses"] = comps
    out["plan_policy_counts"] = dict(Counter(policies.get(r["id"], "managed") for r in rows))
    return out


def stripe_inventory(stripe) -> dict:
    subs = []
    for sub in stripe.Subscription.list(status="all", limit=100,
                                        expand=["data.items.data.price", "data.discount"]).auto_paging_iter():
        items = []
        for item in sub["items"]["data"]:
            price = item.get("price") or {}
            recurring = price.get("recurring") or {}
            items.append({"price": price.get("id"), "lookup_key": price.get("lookup_key"),
                          "class": classify_lookup_key(price.get("lookup_key")),
                          "unit_amount": price.get("unit_amount"), "currency": price.get("currency"),
                          "interval": recurring.get("interval"), "quantity": item.get("quantity")})
        discount = sub.get("discount") or {}
        coupon = (discount.get("coupon") or {}) if isinstance(discount, dict) else {}
        meta = sub.get("metadata") or {}
        subs.append({
            "subscription": sub.get("id"), "customer": sub.get("customer"), "status": sub.get("status"),
            "company_id": meta.get("company_id"), "metadata_lookup_key": meta.get("lookup_key"),
            "pricing_version": meta.get("pricing_version"),
            "trialing": sub.get("status") == "trialing", "trial_end": sub.get("trial_end"),
            "cancel_at_period_end": sub.get("cancel_at_period_end"),
            "complimentary": coupon.get("percent_off") == 100 or all((i["unit_amount"] or 0) == 0 for i in items),
            "items": items,
        })
    return {
        "subscriptions_total": len(subs),
        "by_status": dict(Counter(s["status"] for s in subs)),
        "active_paying": [s for s in subs if s["status"] in ("active", "past_due") and not s["complimentary"]],
        "legacy_price_subscriptions": [s for s in subs if any(i["class"] == "legacy_base" for i in s["items"])],
        "unknown_price_subscriptions": [s for s in subs if any(i["class"] == "unknown" for i in s["items"])],
        "trialing": [s for s in subs if s["trialing"]],
        "complimentary": [s for s in subs if s["complimentary"]],
        "canceled": [s["subscription"] for s in subs if s["status"] == "canceled"],
        "legacy_price_ids": sorted({i["price"] for s in subs for i in s["items"] if i["class"].startswith("legacy")}),
    }


def main(argv=None, app=None, stripe_module=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stripe", action="store_true", help="also list Stripe subscriptions (read-only calls)")
    parser.add_argument("--no-db", action="store_true", help="skip the database section")
    args = parser.parse_args(argv)
    report = {"read_only": True}
    if not args.no_db:
        if app is None:
            from app import app as _app
            app = _app
        report["database"] = database_inventory(app)
    if args.stripe:
        key = os.environ.get("STRIPE_INSPECT_KEY") or os.environ.get("STRIPE_SECRET_KEY")
        if not key:
            print(json.dumps({"error": "set STRIPE_INSPECT_KEY (restricted read-only key) to inspect Stripe"}),
                  file=sys.stderr)
            return 2
        if stripe_module is None:
            import stripe as stripe_module
        stripe_module.api_key = key
        report["stripe_mode"] = "test" if key.startswith(("sk_test_", "rk_test_")) else "live"
        report["stripe"] = stripe_inventory(stripe_module)
    print(json.dumps(report, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
