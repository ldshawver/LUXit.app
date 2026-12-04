#!/usr/bin/env python3
"""Idempotently assign (or revoke) permanent internal owner licenses.

Dry-run by default. Bound to verified, immutable company ids; the expected
company name is a typo guard only and is never used to find a tenant.

Examples (run from the app directory with the production env loaded):

  # 1. Dry run — prints before/after entitlements, writes nothing
  python scripts/assign_internal_owner_license.py \\
      --actor-user-id 1 \\
      --tenant 7="Lucifer Cruz" --tenant 12="Adiken Inc." \\
      --reason "Platform-owned company; complimentary owner license (P0 PWA access)"

  # 2. Apply (same command + --apply). Re-running is a no-op.
  python scripts/assign_internal_owner_license.py ... --apply

  # Rollback for one tenant
  python scripts/assign_internal_owner_license.py --actor-user-id 1 \\
      --tenant 7="Lucifer Cruz" --reason "rollback" --revoke --apply

Exit codes: 0 ok, 2 validation failure (nothing written), 3 post-check failed.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _parse_tenant(value: str):
    if "=" not in value:
        raise argparse.ArgumentTypeError('use --tenant ID="Exact Company Name"')
    raw_id, name = value.split("=", 1)
    try:
        cid = int(raw_id.strip())
    except ValueError:
        raise argparse.ArgumentTypeError(f"company id must be an integer: {raw_id!r}")
    name = name.strip().strip('"').strip("'")
    if cid <= 0 or not name:
        raise argparse.ArgumentTypeError("company id must be positive and name non-empty")
    return cid, name


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--actor-user-id", type=int, required=True, help="Platform admin (user.is_admin) performing the change")
    p.add_argument("--tenant", type=_parse_tenant, action="append", required=True, metavar='ID="Name"')
    p.add_argument("--reason", required=True)
    p.add_argument("--classification", default="internal_owner", choices=["internal_owner", "complimentary_lifetime"])
    p.add_argument("--revoke", action="store_true", help="Revoke instead of grant")
    p.add_argument("--apply", action="store_true", help="Write changes (default is dry run)")
    return p.parse_args(argv)


def run(args, app=None) -> int:
    if app is None:
        from app import app as _app
        app = _app
    from extensions import db
    from models import Company, User
    from services.license_service import (
        PHONE_PWA_FEATURE, InternalOwnerLicenseError, entitlements_snapshot, get_internal_owner_grant,
        grant_internal_owner_license, revoke_internal_owner_license,
    )

    report = {"mode": "apply" if args.apply else "dry_run", "action": "revoke" if args.revoke else "grant", "tenants": []}
    with app.app_context():
        actor = db.session.get(User, args.actor_user_id)
        if actor is None or not actor.is_admin or getattr(actor, "active", True) is False:
            print(json.dumps({"error": f"user {args.actor_user_id} is not an active platform admin"}), file=sys.stderr)
            return 2

        # Validate every tenant before writing anything.
        for cid, expected in args.tenant:
            company = db.session.get(Company, cid)
            if company is None:
                print(json.dumps({"error": f"company {cid} does not exist"}), file=sys.stderr)
                return 2
            if (company.name or "").strip() != expected:
                print(json.dumps({"error": f"company {cid} is named {company.name!r}, expected {expected!r}"}), file=sys.stderr)
                return 2

        failed = False
        for cid, expected in args.tenant:
            before = entitlements_snapshot(cid, seed_defaults=False)
            entry = {"company_id": cid, "company_name": expected, "before": before}
            if args.apply:
                try:
                    if args.revoke:
                        _grant, changed = revoke_internal_owner_license(cid, actor, args.reason)
                    else:
                        _grant, changed = grant_internal_owner_license(
                            cid, actor, args.reason, classification=args.classification, expected_company_name=expected)
                except InternalOwnerLicenseError as exc:
                    print(json.dumps({"error": str(exc), "company_id": cid}), file=sys.stderr)
                    return 2
                entry["changed"] = changed
                after = entitlements_snapshot(cid, seed_defaults=False)
                entry["after"] = after
                expected_owner = not args.revoke
                ok = after["internal_owner"] is expected_owner
                if expected_owner:
                    ok = ok and all(f["allowed"] for f in after["features"].values())
                entry["post_check"] = "PASS" if ok else "FAIL"
                failed = failed or not ok
            else:
                already = get_internal_owner_grant(cid) is not None
                entry["would_change"] = (not already) if not args.revoke else already
                entry["pwa_currently_allowed"] = before["features"][PHONE_PWA_FEATURE]["allowed"]
            report["tenants"].append(entry)

    print(json.dumps(report, indent=2, default=str))
    return 3 if failed else 0


if __name__ == "__main__":
    sys.exit(run(parse_args()))
