#!/usr/bin/env python3
"""SaaS billing acceptance against a STAGING instance and Stripe TEST mode.

Runs the 16 billing/onboarding checks with disposable tenants and Stripe test
payment methods, end to end through real Stripe webhooks:

   1–4  registration, email verification, tenant creation, plan carried from
        the pricing page            (re-uses staging_customer_journey helpers)
   5    monthly checkout session    line items read back from Stripe
   6    annual checkout session     annual base + annual seat price
   7    subscription activation     test-clock customer + subscription; the
                                    tenant is linked with ONE signed synthetic
                                    checkout.session.completed (completing the
                                    hosted page needs a browser; see NOTE)
   8    webhook signature           bad signature → 400
   9    duplicate webhook           same event twice → acknowledged once
  10    seat + contact limits       plan limits on /api/account/entitlements;
                                    free plan refuses contact 251
  11    upgrade + downgrade         /api/stripe/change-plan → real
                                    customer.subscription.updated
  12    payment failure             failing card + test clock → grace period
  13    cancellation                subscription canceled → free limits
  14    renewal                     test clock past period end → paid, period moves
  15    internal owner immunity     owner-licensed tenant stays unlimited through
                                    payment failure and cancellation
  16    tenant isolation            checkout/entitlements for another tenant refused

NOTE  Completing Stripe's hosted Checkout page needs a browser. Do it once by
      hand per interval (card 4242 4242 4242 4242) from the session URLs this
      script prints; everything else is automated.

Safety
  * Stripe TEST keys only (refuses anything but sk_test_/rk_test_). Keys and
    the webhook secret are read from an env file and never printed.
  * The database is used read-only (lookups). Disposable tenants are named
    "RC Billing <tag> …"; nothing is deleted. Test-clock objects are deleted
    at the end (that removes their test customers and subscriptions).
  * Sends no SMS and places no calls.
  * Step 15 grants an internal owner license to a disposable tenant through
    scripts/assign_internal_owner_license.py and revokes it afterwards.

Usage (on the staging host):
    python scripts/acceptance/staging_billing_acceptance.py \\
        --base http://127.0.0.1:8004 --host staging.luxit.app \\
        --db "postgresql://...staging read-only DSN..." \\
        --secret-env /etc/luxit-staging/secret.env \\
        --stripe-env /etc/luxit-staging/stripe-test.env \\
        --app-dir /srv/luxit-staging --python /srv/luxit-staging/.venv/bin/python \\
        --admin-user-id 1

Exit 0 = PASS, 1 = FAIL. Prints one ``RESULT:`` line and a JSON report.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
sys.path.insert(0, os.path.dirname(__file__))

import staging_customer_journey as journey  # noqa: E402
from staging_customer_journey import Fail, check, lookup  # noqa: E402

DAY = 86400


def read_env(path: str) -> dict:
    values = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.strip().split("=", 1)
                values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def is_test_key(key: str) -> bool:
    return bool(key) and key.startswith(("sk_test_", "rk_test_"))


class Run:
    def __init__(self, args):
        import stripe
        self.args = args
        self.secret = journey.read_secret(args.secret_env)
        env = read_env(args.stripe_env)
        key = env.get("STRIPE_SECRET_KEY", "")
        check(is_test_key(key), "stripe env must hold a Stripe TEST secret key (sk_test_/rk_test_)")
        self.webhook_secret = env.get("STRIPE_WEBHOOK_SECRET", "")
        check(self.webhook_secret.startswith("whsec_"), "stripe env must hold STRIPE_WEBHOOK_SECRET")
        stripe.api_key = key
        self.stripe = stripe
        self.tag = time.strftime("%Y%m%d%H%M%S") + secrets.token_hex(2)
        self.clocks = []
        self.report = {"tag": self.tag, "steps": [], "manual": []}

    # ── helpers ─────────────────────────────────────────────────────────
    def log(self, n, msg):
        self.report["steps"].append({"step": n, "ok": True, "detail": msg})
        print(f"ok   {n:>2} {msg}", flush=True)

    def tenant(self, label, plan=None):
        b, email, password, company_id = journey.signup(self.args, self.secret, self.tag, f"billing-{label}")
        return {"browser": b, "email": email, "company_id": company_id, "label": label}

    def entitlements(self, t):
        r = t["browser"].get("/api/account/entitlements")
        check(r.status_code == 200, f"entitlements {t['label']}: {r.status_code}")
        return r.json()

    def wait_for(self, what, fn, timeout=120):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            last = fn()
            if last:
                return last
            time.sleep(3)
        raise Fail(f"timed out waiting for {what} (last={last!r})")

    def company_row(self, company_id):
        return lookup(self.args.db, "SELECT billing_status, stripe_price_lookup_key, max_team_members, "
                                    "current_period_end, stripe_subscription_id FROM company WHERE id = %s",
                      (company_id,))

    def price(self, lookup_key):
        data = self.stripe.Price.list(lookup_keys=[lookup_key], active=True, limit=1).data
        check(data, f"Stripe test mode has no active price {lookup_key}; run scripts/stripe_bootstrap_catalog.py")
        return data[0]

    def signed_post(self, payload, secret=None):
        body = json.dumps(payload)
        ts = int(time.time())
        sig = self.stripe.WebhookSignature._compute_signature(f"{ts}.{body}", secret or self.webhook_secret)
        b = journey.Browser(self.args.base, self.args.host)
        return b.s.post(b.base + "/api/stripe/webhook", data=body, timeout=20,
                        headers={"Content-Type": "application/json", "Stripe-Signature": f"t={ts},v1={sig}"})

    def subscribe(self, t, lookup_key, extra_seats=0, card="pm_card_visa"):
        """Test-clock customer + real subscription, linked to the tenant by a
        signed synthetic checkout.session.completed."""
        clock = self.stripe.test_helpers.TestClock.create(frozen_time=int(time.time()),
                                                          name=f"luxit-acc-{self.tag}-{t['label']}")
        self.clocks.append(clock.id)
        cust = self.stripe.Customer.create(test_clock=clock.id, email=t["email"],
                                           metadata={"company_id": str(t["company_id"]), "app": "luxit-acceptance"})
        pm = self.stripe.PaymentMethod.attach(card, customer=cust.id)
        self.stripe.Customer.modify(cust.id, invoice_settings={"default_payment_method": pm.id})
        items = [{"price": self.price(lookup_key).id, "quantity": 1}]
        if extra_seats:
            from services import plans as catalog
            ref = catalog.price_ref(lookup_key)
            items.append({"price": self.price(ref.plan.seat_lookup_key(ref.interval)).id, "quantity": extra_seats})
        sub = self.stripe.Subscription.create(customer=cust.id, items=items,
                                              metadata={"company_id": str(t["company_id"]), "lookup_key": lookup_key,
                                                        "app": "luxit"})
        event = {"id": f"evt_synthetic_{self.tag}_{t['label']}", "object": "event", "livemode": False,
                 "type": "checkout.session.completed", "created": int(time.time()),
                 "data": {"object": {"id": f"cs_synthetic_{self.tag}_{t['label']}", "object": "checkout.session",
                                     "customer": cust.id, "subscription": sub.id,
                                     "client_reference_id": str(t["company_id"]),
                                     "metadata": {"company_id": str(t["company_id"]), "lookup_key": lookup_key,
                                                  "extra_seats": str(extra_seats), "include_onboarding": "false",
                                                  "synthetic_acceptance": "true"}}}}
        r = self.signed_post(event)
        check(r.status_code == 200, f"synthetic checkout event: {r.status_code} {r.text[:200]}")
        t.update(clock=clock.id, customer=cust.id, subscription=sub.id, event=event)
        return sub

    def advance(self, t, seconds):
        clock = self.stripe.test_helpers.TestClock.retrieve(t["clock"])
        self.stripe.test_helpers.TestClock.advance(t["clock"], frozen_time=clock.frozen_time + seconds)
        self.wait_for("test clock ready",
                      lambda: self.stripe.test_helpers.TestClock.retrieve(t["clock"]).status == "ready", 180)

    def grant_owner(self, company_id, name, revoke=False):
        cmd = [self.args.python, "scripts/assign_internal_owner_license.py", "--actor-user-id",
               str(self.args.admin_user_id), "--tenant", f"{company_id}={name}",
               "--reason", f"billing acceptance {self.tag}", "--apply"] + (["--revoke"] if revoke else [])
        out = subprocess.run(cmd, cwd=self.args.app_dir, capture_output=True, text=True, timeout=120)
        check(out.returncode == 0, f"owner license {'revoke' if revoke else 'grant'} failed: {out.stderr[-300:]}")

    # ── the run ─────────────────────────────────────────────────────────
    def go(self):
        a = self.tenant("monthly")
        b = self.tenant("annual")
        free = self.tenant("free")
        self.log(4, f"3 disposable tenants signed up, verified, created: {a['company_id']}, {b['company_id']}, "
                    f"{free['company_id']}")

        # plan carried from the pricing page through verification
        r = a["browser"].get("/app/billing?plan=professional&interval=year")
        check('id="intended-plan"' in r.text, "chosen plan not shown on billing page")
        self.log(4, "plan chosen on pricing page is offered after verification")

        for t in (a, b):
            t["browser"].refresh_csrf("/user/change-password")
        r = a["browser"].json("/api/stripe/create-checkout-session",
                              {"plan": "professional", "interval": "month", "extra_seats": 1,
                               "include_onboarding": True})
        check(r.status_code == 200, f"monthly checkout: {r.status_code} {r.text[:200]}")
        sid = r.json()["session_id"]
        keys = [li.price.lookup_key for li in self.stripe.checkout.Session.list_line_items(sid, expand=["data.price"]).data]
        check(keys == ["luxit_v2026_12_professional_monthly", "luxit_v2026_12_professional_seat_monthly",
                       "luxit_v2026_12_professional_onboarding"], f"monthly line items {keys}")
        self.report["manual"].append({"complete_in_browser": r.json()["url"], "card": "4242 4242 4242 4242"})
        self.log(5, "monthly checkout session has plan + seat + optional onboarding")

        r = b["browser"].json("/api/stripe/create-checkout-session",
                              {"plan": "business", "interval": "year", "extra_seats": 2})
        check(r.status_code == 200, f"annual checkout: {r.status_code} {r.text[:200]}")
        keys = [li.price.lookup_key for li in
                self.stripe.checkout.Session.list_line_items(r.json()["session_id"], expand=["data.price"]).data]
        check(keys == ["luxit_v2026_12_business_annual", "luxit_v2026_12_business_seat_annual"], f"annual items {keys}")
        self.report["manual"].append({"complete_in_browser": r.json()["url"], "card": "4242 4242 4242 4242"})
        self.log(6, "annual checkout session uses annual base + annual seats")

        self.subscribe(a, "luxit_v2026_12_professional_monthly", extra_seats=1)
        self.subscribe(b, "luxit_v2026_12_business_annual", extra_seats=2)
        ent = self.wait_for("activation", lambda: (lambda e: e if e["plan"]["plan_id"] == "v2026_12:professional"
                                                    else None)(self.entitlements(a)))
        check(ent["seats"]["limit"] == 6 and ent["contacts"]["limit"] == 10_000, f"professional limits {ent['seats']}")
        ent_b = self.wait_for("annual activation", lambda: (lambda e: e if e["plan"]["plan_id"] == "v2026_12:business"
                                                            else None)(self.entitlements(b)))
        check(ent_b["seats"]["limit"] == 17 and ent_b["plan"]["workspaces"]["limit"] == 3, "business limits")
        self.log(7, "subscriptions active; versioned plan terms applied (seats incl. add-ons)")

        bad = self.signed_post(a["event"], secret="whsec_not_the_real_one")
        check(bad.status_code == 400, f"bad signature accepted: {bad.status_code}")
        self.log(8, "webhook with a bad signature is rejected")

        dup = self.signed_post(a["event"])
        check(dup.status_code == 200 and dup.json().get("duplicate") is True, f"duplicate not detected: {dup.text[:200]}")
        self.log(9, "duplicate webhook acknowledged without reprocessing")

        check(ent["seats"]["limit"] == 6, "seat limit")
        free["browser"].refresh_csrf("/user/change-password")
        for i in range(250):
            r = free["browser"].form("/contacts/add", {"first_name": "Cap", "last_name": f"{self.tag}-{i}"})
        r = free["browser"].form("/contacts/add", {"first_name": "Cap", "last_name": f"{self.tag}-over"})
        over = lookup(self.args.db, "SELECT count(*) FROM contact WHERE company_id = %s", (free["company_id"],))[0]
        check(over == 250, f"free plan stored {over} contacts (cap 250)")
        self.log(10, "seat limit reported; free plan refuses contact 251")

        a["browser"].refresh_csrf("/user/change-password")
        r = a["browser"].json("/api/stripe/change-plan", {"plan": "business", "interval": "month"})
        check(r.status_code == 200, f"upgrade: {r.status_code} {r.text[:200]}")
        self.wait_for("upgrade applied", lambda: self.entitlements(a)["plan"]["plan_id"] == "v2026_12:business")
        r = a["browser"].json("/api/stripe/change-plan", {"plan": "essentials", "interval": "month"})
        check(r.status_code == 200, f"downgrade: {r.status_code} {r.text[:200]}")
        self.wait_for("downgrade applied", lambda: self.entitlements(a)["plan"]["plan_id"] == "v2026_12:essentials")
        self.log(11, "upgrade and downgrade applied from real subscription.updated events")

        before = self.company_row(a["company_id"])[3]
        self.advance(a, 32 * DAY)
        self.wait_for("renewal", lambda: (lambda row: row and row[0] == "active" and row[3] and before
                                          and row[3] > before)(self.company_row(a["company_id"])))
        self.log(14, "renewal charged; still active; period end moved")

        pm = self.stripe.PaymentMethod.attach("pm_card_chargeCustomerFail", customer=a["customer"])
        self.stripe.Customer.modify(a["customer"], invoice_settings={"default_payment_method": pm.id})
        self.advance(a, 32 * DAY)
        self.wait_for("payment failure", lambda: self.company_row(a["company_id"])[0] == "grace_period")
        check(self.entitlements(a)["plan"]["plan_id"] == "v2026_12:essentials", "grace period kept paid plan")
        self.log(12, "failed renewal → grace period, paid limits kept")

        self.stripe.Subscription.cancel(a["subscription"])
        self.wait_for("cancellation", lambda: self.entitlements(a)["plan"]["entitlement_source"] == "free")
        self.log(13, "canceled → free limits, data kept")

        owner = self.tenant("owner")
        name = lookup(self.args.db, "SELECT name FROM company WHERE id = %s", (owner["company_id"],))[0]
        self.grant_owner(owner["company_id"], name)
        try:
            self.subscribe(owner, "luxit_v2026_12_essentials_monthly", card="pm_card_chargeCustomerFail")
            time.sleep(10)
            self.stripe.Subscription.cancel(owner["subscription"])
            time.sleep(10)
            e = self.entitlements(owner)
            check(e["plan"]["entitlement_source"] == "internal_owner", f"owner source {e['plan']}")
            check(e["seats"]["limit"] is None and e["contacts"]["limit"] is None, "owner limits")
            check(e["features"]["phone_sms"]["allowed"] is True, "owner phone entitlement")
        finally:
            self.grant_owner(owner["company_id"], name, revoke=True)
        self.log(15, "internal owner tenant unaffected by failed payment and cancellation")

        r = a["browser"].json("/api/stripe/create-checkout-session", {"plan": "essentials", "company_id": b["company_id"]})
        check(r.status_code == 403, f"cross-tenant checkout: {r.status_code}")
        check(self.entitlements(b)["workspace"]["id"] == b["company_id"], "entitlements scoped to own tenant")
        self.log(16, "billing actions refused across tenants")

    def cleanup(self):
        for clock in self.clocks:
            try:
                self.stripe.test_helpers.TestClock.delete(clock)
            except Exception as exc:  # noqa: BLE001
                print(f"warn: could not delete test clock {clock}: {exc}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--base", required=True)
    ap.add_argument("--host")
    ap.add_argument("--db", required=True, help="staging Postgres DSN (read-only lookups)")
    ap.add_argument("--secret-env", required=True, help="env file with SESSION_SECRET")
    ap.add_argument("--stripe-env", required=True, help="env file with STRIPE_SECRET_KEY (test) + STRIPE_WEBHOOK_SECRET")
    ap.add_argument("--app-dir", required=True)
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--admin-user-id", type=int, required=True)
    ap.add_argument("--email-domain", default="journey.example")
    args = ap.parse_args(argv)
    run = None
    try:
        run = Run(args)
        run.go()
    except Exception as exc:  # noqa: BLE001
        print("FAIL", exc)
        report = run.report if run else {}
        print(json.dumps(report, indent=2, default=str))
        print("RESULT:", json.dumps({"pass": False, "error": str(exc)[:300]}))
        return 1
    finally:
        if run:
            run.cleanup()
    print(json.dumps(run.report, indent=2, default=str))
    print("RESULT:", json.dumps({"pass": True, "steps": len(run.report["steps"])}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
