"""Phase 1 SaaS plans + billing: catalog, entitlements, checkout and webhook lifecycle.

MOCKED: every Stripe API call here goes to an in-process fake (``FakeStripe``),
and webhook events are built locally and signed with a test secret. These
tests prove the application logic only. They are NOT Stripe integration
acceptance; that runs against Stripe test mode on staging
(``scripts/acceptance/staging_billing_acceptance.py``). No OpenAI calls are
made: AI tests exercise the plan gate and usage allowance only.

All tenants are synthetic and disposable.
"""
import json
import time
import types
import uuid
from datetime import datetime, timedelta

import pytest
import stripe
from flask import g
from flask_login import FlaskLoginClient
from werkzeug.security import generate_password_hash

from app import create_app
from extensions import db
from models import (Company, CompanyPlanPolicy, Contact, SaasAutomationLog, SecurityAuditEvent, TenantUsageCounter,
                    User, UserCompanyAccess)
from services import entitlements, plans as catalog
from services.entitlements import PlanLimitReached

WEBHOOK_SECRET = "whsec_test_phase1_pytest_only"


# ── Fake Stripe (MOCKED) ─────────────────────────────────────────────────────

class FakeStripe:
    def __init__(self):
        self.sessions, self.modified, self.subscriptions = [], [], {}
        fake = self

        class Price:
            @staticmethod
            def list(lookup_keys, active=True, limit=1, expand=None):
                key = lookup_keys[0]
                return types.SimpleNamespace(data=[types.SimpleNamespace(id=f"price_{key}", lookup_key=key)])

        class _Session:
            @staticmethod
            def create(**kwargs):
                fake.sessions.append(kwargs)
                return types.SimpleNamespace(id=f"cs_test_{len(fake.sessions)}",
                                             url=f"https://checkout.stripe.com/c/pay/cs_test_{len(fake.sessions)}")

        class Subscription:
            @staticmethod
            def retrieve(sub_id, expand=None):
                return fake.subscriptions.get(sub_id) or {"id": sub_id, "items": {"data": []}}

            @staticmethod
            def modify(sub_id, **kwargs):
                fake.modified.append((sub_id, kwargs))
                return types.SimpleNamespace(id=sub_id, status="active")

        self.Price = Price
        self.Subscription = Subscription
        self.checkout = types.SimpleNamespace(Session=_Session)


@pytest.fixture
def fake_stripe(ctx):
    return ctx["stripe"]


@pytest.fixture
def ctx(monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_dummy")
    app = create_app()
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False, SECRET_KEY="phase1-test", SERVER_NAME="localhost")
    app.test_client_class = FlaskLoginClient
    fake = FakeStripe()   # MOCKED: no test in this module may reach api.stripe.com
    monkeypatch.setattr("services.stripe_billing.get_stripe", lambda: fake)
    with app.app_context():
        db.create_all()
        from services import license_service
        license_service._reset_internal_owner_table_cache()
        admin = User(username="padmin", email="padmin@example.test", password_hash=generate_password_hash("pw"),
                     is_admin=True)
        db.session.add(admin)
        db.session.commit()
        yield {"app": app, "client": app.test_client(), "admin": admin, "stripe": fake}
        db.session.remove()
        db.drop_all()


def make_tenant(name=None, *, customer=True, policy="self_serve"):
    """Disposable self-serve tenant with an owner, like a fresh signup."""
    tag = uuid.uuid4().hex[:8]
    company = Company(name=name or f"Synthetic {tag}", billing_status="none", subscription_tier="free",
                      billing_tier="free", max_team_members=1,
                      stripe_customer_id=f"cus_test_{tag}" if customer else None)
    db.session.add(company)
    db.session.flush()
    if policy:
        db.session.add(CompanyPlanPolicy(company_id=company.id, plan_source=policy))
    owner = User(username=f"owner-{tag}", email=f"owner-{tag}@example.test", password_hash=generate_password_hash("pw"),
                 default_company_id=company.id)
    db.session.add(owner)
    db.session.flush()
    db.session.add(UserCompanyAccess(user_id=owner.id, company_id=company.id, role="owner", is_default=True))
    db.session.commit()
    return company, owner


def login(client, user):
    g.pop("_login_user", None)
    with client.session_transaction() as sess:
        sess.clear()
        sess["_user_id"] = str(user.id)
        sess["_fresh"] = True


_CREATED = [int(time.time())]


def event(ev_type, obj, ev_id=None):
    _CREATED[0] += 1  # strictly increasing, so the ordering guard accepts each one
    return {"id": ev_id or f"evt_{uuid.uuid4().hex[:12]}", "object": "event", "type": ev_type, "livemode": False,
            "created": _CREATED[0], "data": {"object": obj}}


def post_event(client, payload, secret=WEBHOOK_SECRET):
    body = json.dumps(payload)
    ts = int(time.time())
    sig = stripe.WebhookSignature._compute_signature(f"{ts}.{body}", secret)
    return client.post("/api/stripe/webhook", data=body, content_type="application/json",
                       headers={"Stripe-Signature": f"t={ts},v1={sig}"})


def sub_obj(sub_id, customer, items, status="active", period_end=None):
    """items: [(lookup_key, quantity)]"""
    now = int(time.time())
    return {"id": sub_id, "object": "subscription", "customer": customer, "status": status,
            "current_period_start": now, "current_period_end": period_end or now + 30 * 86400,
            "cancel_at_period_end": False,
            "items": {"data": [{"id": f"si_{lk}", "quantity": q, "price": {"id": f"price_{lk}", "lookup_key": lk}}
                               for lk, q in items]}}


def activate(client, company, lookup_key, extra_seats=0, sub_id=None):
    """Checkout completed + subscription.updated, as Stripe sends them (MOCKED)."""
    sub_id = sub_id or f"sub_{uuid.uuid4().hex[:10]}"
    ref = catalog.price_ref(lookup_key)
    session = {"id": f"cs_{uuid.uuid4().hex[:8]}", "object": "checkout.session", "customer": company.stripe_customer_id,
               "subscription": sub_id, "client_reference_id": str(company.id),
               "metadata": {"company_id": str(company.id), "lookup_key": lookup_key,
                            "extra_seats": str(extra_seats), "include_onboarding": "false"}}
    assert post_event(client, event("checkout.session.completed", session)).status_code == 200
    items = [(lookup_key, 1)] + ([(ref.plan.seat_lookup_key(ref.interval), extra_seats)] if extra_seats else [])
    assert post_event(client, event("customer.subscription.updated",
                                    sub_obj(sub_id, company.stripe_customer_id, items))).status_code == 200
    db.session.expire_all()
    return sub_id


# ── Catalog ─────────────────────────────────────────────────────────────────

APPROVED = {  # owner-approved development pricing, 2026-12-14
    "essentials":   (9_900, 99_000, 2, 2_500, 1, 2_500, 14_900),
    "professional": (19_900, 199_000, 5, 10_000, 1, 2_500, 29_900),
    "business":     (49_900, 499_000, 15, 50_000, 3, 2_000, 49_900),
    "agency":       (99_900, 999_000, 30, 100_000, 10, 2_000, 99_900),
}


@pytest.mark.parametrize("key", sorted(APPROVED))
def test_catalog_matches_approved_pricing(key):
    p = catalog.current_plan(key)
    monthly, annual, seats, contacts, workspaces, seat_monthly, onboarding = APPROVED[key]
    assert (p.monthly_cents, p.annual_cents, p.seats, p.contacts, p.workspaces) == (monthly, annual, seats, contacts, workspaces)
    assert p.extra_seat_monthly_cents == seat_monthly and p.onboarding_cents == onboarding
    assert p.lookup_key("month") == f"luxit_v2026_12_{key}_monthly"
    assert p.lookup_key("year") == f"luxit_v2026_12_{key}_annual"


def test_legacy_versions_are_frozen_and_not_sold():
    starter = catalog.get_plan("v2026_11:starter")
    pro = catalog.get_plan("v2026_11:professional")
    assert (starter.monthly_cents, starter.seats, starter.contacts, starter.contact_overage) == (19_900, 5, 2_500, True)
    assert (pro.monthly_cents, pro.seats, pro.contacts, pro.contact_overage) == (49_900, None, 50_000, True)
    assert starter.lookup_key("month") == "luxit_starter_monthly"
    assert pro.lookup_key("month") == "luxit_professional_monthly"
    assert all(p.version == catalog.CURRENT_VERSION for p in catalog.sellable_plans())
    assert "ai" in starter.features and "ai" in pro.features     # terms as enforced before 2026-12


def test_lookup_keys_unique_and_no_setup_fee():
    keys = list(catalog.PRICE_INDEX)
    assert len(keys) == len(set(keys))
    cat = catalog.public_catalog()
    assert cat["setup_fee_required"] is False
    assert [p["key"] for p in cat["plans"]] == ["free", "essentials", "professional", "business", "agency", "enterprise"]


def test_only_accepted_features_are_advertised(monkeypatch):
    cat = catalog.public_catalog()
    advertised = {f for p in cat["plans"] for f in p["features"]}
    accepted = {f.label for f in catalog.FEATURES.values() if f.accepted}
    assert advertised <= accepted
    assert "Ask LUXit and AI content" not in advertised  # AI hasn't passed acceptance


def test_every_surface_reads_the_catalog(ctx):
    client = ctx["client"]
    api = client.get("/api/plans").get_json()["catalog"]
    assert api == catalog.public_catalog()
    for path in ("/pricing", "/m/pricing"):
        resp = client.get(path)
        if resp.status_code == 404:
            continue
        html = resp.get_data(as_text=True)
        assert "$99" in html and "$199" in html and "$499" in html and "$999" in html, path
        assert "$990/year" in html and "luxit_starter_monthly" not in html
        assert f'data-pricing-version="{catalog.CURRENT_VERSION}"' in html


# ── Checkout (5, 6) ─────────────────────────────────────────────────────────

def test_monthly_checkout_with_seats_and_optional_onboarding(ctx, fake_stripe):
    company, owner = make_tenant()
    login(ctx["client"], owner)
    r = ctx["client"].post("/api/stripe/create-checkout-session",
                           json={"plan": "professional", "interval": "month", "extra_seats": 2,
                                 "include_onboarding": True})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["url"].startswith("https://checkout.stripe.com/")
    s = fake_stripe.sessions[-1]
    assert [i["price"] for i in s["line_items"]] == ["price_luxit_v2026_12_professional_monthly",
                                                     "price_luxit_v2026_12_professional_seat_monthly",
                                                     "price_luxit_v2026_12_professional_onboarding"]
    assert s["line_items"][1]["quantity"] == 2
    assert s["metadata"]["pricing_version"] == "v2026_12" and s["metadata"]["include_onboarding"] == "true"
    assert s["client_reference_id"] == str(company.id)


def test_annual_checkout_uses_annual_seat_price(ctx, fake_stripe):
    _, owner = make_tenant()
    login(ctx["client"], owner)
    r = ctx["client"].post("/api/stripe/create-checkout-session",
                           json={"plan": "business", "interval": "year", "extra_seats": 1})
    assert r.status_code == 200
    prices = [i["price"] for i in fake_stripe.sessions[-1]["line_items"]]
    assert prices == ["price_luxit_v2026_12_business_annual", "price_luxit_v2026_12_business_seat_annual"]
    assert fake_stripe.sessions[-1]["metadata"]["include_onboarding"] == "false"   # never mandatory


@pytest.mark.parametrize("body", [
    {"lookup_key": "luxit_starter_monthly"},                 # grandfathered price
    {"lookup_key": "luxit_v2026_12_essentials_seat_monthly"},  # add-on can't start a subscription
    {"plan": "essentials", "price_id": "price_123"},          # client-supplied price
    {"plan": "gold"},
    {"plan": "essentials", "interval": "week"},
])
def test_checkout_rejects_bad_requests(ctx, fake_stripe, body):
    _, owner = make_tenant()
    login(ctx["client"], owner)
    assert ctx["client"].post("/api/stripe/create-checkout-session", json=body).status_code == 400
    assert fake_stripe.sessions == []


def test_second_checkout_refused_when_already_subscribed(ctx, fake_stripe):
    company, owner = make_tenant()
    activate(ctx["client"], company, "luxit_v2026_12_essentials_monthly")
    login(ctx["client"], owner)
    r = ctx["client"].post("/api/stripe/create-checkout-session", json={"plan": "business"})
    assert r.status_code == 409 and r.get_json()["code"] == "ALREADY_SUBSCRIBED"


# ── Activation (7), signature (8), duplicates (9) ───────────────────────────

def test_activation_applies_versioned_terms(ctx):
    company, _ = make_tenant()
    activate(ctx["client"], company, "luxit_v2026_12_professional_monthly", extra_seats=3)
    r = entitlements.resolve(company.id)
    assert r.source == "plan" and r.plan_id == "v2026_12:professional"
    assert (r.seats, r.contacts, r.workspaces) == (8, 10_000, 1)
    assert r.has("ai") and r.has("phone_pwa") and not r.has("multi_workspace")
    assert company.billing_status == "active" and company.stripe_price_lookup_key == "luxit_v2026_12_professional_monthly"


def test_webhook_signature_is_verified(ctx):
    company, _ = make_tenant()
    bad = post_event(ctx["client"], event("invoice.payment_failed", {"customer": company.stripe_customer_id}),
                     secret="whsec_wrong")
    assert bad.status_code == 400
    unsigned = ctx["client"].post("/api/stripe/webhook", data="{}", content_type="application/json")
    assert unsigned.status_code == 400
    db.session.expire_all()
    assert company.billing_status == "none"


def test_duplicate_webhook_is_processed_once(ctx):
    company, _ = make_tenant()
    ev = event("invoice.payment_failed", {"id": "in_dup", "customer": company.stripe_customer_id,
                                          "subscription": None, "attempt_count": 1}, ev_id="evt_dup_1")
    first = post_event(ctx["client"], ev)
    db.session.expire_all()
    grace_end = company.grace_period_ends_at
    second = post_event(ctx["client"], ev)
    assert first.status_code == second.status_code == 200
    assert second.get_json().get("duplicate") is True
    db.session.expire_all()
    assert company.grace_period_ends_at == grace_end
    assert SaasAutomationLog.query.filter_by(stripe_event_id="evt_dup_1").count() == 1


# ── Entitlement enforcement (10) ────────────────────────────────────────────

def test_seat_limit_enforced_with_extra_seats(ctx):
    company, owner = make_tenant()
    activate(ctx["client"], company, "luxit_v2026_12_essentials_monthly", extra_seats=1)   # 2 + 1 seats
    assert entitlements.seat_limit(company.id) == 3
    for i in range(2):
        u = User(username=f"m{i}-{company.id}", email=f"m{i}-{company.id}@example.test", password_hash="x",
                 default_company_id=company.id)
        db.session.add(u)
    db.session.commit()
    assert entitlements.seats_used(company.id) == 3
    assert company.can_add_team_member() is False
    with pytest.raises(PlanLimitReached):
        entitlements.check_seat_capacity(company.id)


def test_contact_limit_enforced_for_new_plans_but_legacy_meters_overage(ctx):
    new_co, _ = make_tenant()
    legacy_co, _ = make_tenant()
    activate(ctx["client"], new_co, "luxit_v2026_12_essentials_monthly")
    activate(ctx["client"], legacy_co, "luxit_starter_monthly")
    for co in (new_co, legacy_co):
        db.session.bulk_save_objects([Contact(company_id=co.id, phone=f"+1555{co.id:03d}{i:04d}", is_active=True)
                                      for i in range(2_500)])
    db.session.commit()
    with pytest.raises(PlanLimitReached) as exc:
        entitlements.check_contact_capacity(new_co.id)
    assert "2,500" in str(exc.value)
    entitlements.check_contact_capacity(legacy_co.id)   # legacy: overage is metered, not blocked


def test_ai_gate_and_monthly_allowance(ctx, monkeypatch):
    """MOCKED: no OpenAI call; only the plan gate and allowance counter run."""
    ess, _ = make_tenant()
    pro, _ = make_tenant()
    activate(ctx["client"], ess, "luxit_v2026_12_essentials_monthly")
    activate(ctx["client"], pro, "luxit_v2026_12_professional_monthly")
    with pytest.raises(PlanLimitReached):
        entitlements.require_ai_entitlement(ess.id)
    monkeypatch.setenv("LUXIT_ALLOWANCE__PROFESSIONAL__AI_REQUESTS", "2")
    entitlements.require_ai_entitlement(pro.id)
    entitlements.require_ai_entitlement(pro.id)
    with pytest.raises(PlanLimitReached) as exc:
        entitlements.require_ai_entitlement(pro.id)
    assert exc.value.feature == "usage:ai_requests"
    row = TenantUsageCounter.query.filter_by(company_id=pro.id, metric="ai_requests").one()
    assert row.quantity == 2 and row.blocked_count == 1


def test_phone_license_requires_a_plan_with_phone(ctx):
    from services.license_service import PHONE_PWA_FEATURE, license_status_details
    from models import TenantLicense
    ess, _ = make_tenant()
    activate(ctx["client"], ess, "luxit_v2026_12_essentials_monthly")
    lic = TenantLicense.query.filter_by(company_id=ess.id, feature_key=PHONE_PWA_FEATURE).first()
    if lic is None:
        lic = TenantLicense(company_id=ess.id, feature_key=PHONE_PWA_FEATURE)
        db.session.add(lic)
    lic.status = "active"
    db.session.commit()
    details = license_status_details(ess.id, PHONE_PWA_FEATURE)
    assert details["allowed"] is False and details["status"] == "plan_excludes"


def test_linked_workspaces_share_account_limits(ctx):
    company, owner = make_tenant()
    activate(ctx["client"], company, "luxit_v2026_12_business_monthly")
    login(ctx["client"], owner)
    for i in range(3):
        ctx["client"].post("/companies/add", data={"name": f"Client {i} {company.id}"})
    policies = CompanyPlanPolicy.query.filter_by(billing_parent_company_id=company.id).all()
    assert len(policies) == 2                       # Business = 3 workspaces in total
    linked = entitlements.resolve(policies[0].company_id)
    assert linked.source == "linked" and linked.plan_id == "v2026_12:business"
    third = Company.query.filter_by(name=f"Client 2 {company.id}").one()
    assert entitlements.resolve(third.id).source == "free"   # over capacity → its own free plan
    assert entitlements.seats_used(policies[0].company_id) == entitlements.seats_used(company.id)


# ── Upgrade / downgrade (11) ────────────────────────────────────────────────

def test_upgrade_and_downgrade(ctx, fake_stripe):
    company, owner = make_tenant()
    sub_id = activate(ctx["client"], company, "luxit_v2026_12_essentials_monthly")
    login(ctx["client"], owner)
    r = ctx["client"].post("/api/stripe/change-plan", json={"plan": "business", "interval": "year"})
    assert r.status_code == 200, r.get_json()
    _, kwargs = fake_stripe.modified[-1]
    assert kwargs["proration_behavior"] == "create_prorations"
    assert {"price": "price_luxit_v2026_12_business_annual", "quantity": 1} in kwargs["items"]
    # Stripe then sends subscription.updated with the new price.
    post_event(ctx["client"], event("customer.subscription.updated",
                                    sub_obj(sub_id, company.stripe_customer_id, [("luxit_v2026_12_business_annual", 1)])))
    db.session.expire_all()
    assert entitlements.resolve(company.id).plan_id == "v2026_12:business"
    # Downgrade below current usage is refused, nothing deleted.
    for i in range(5):
        db.session.add(User(username=f"d{i}-{company.id}", email=f"d{i}-{company.id}@example.test",
                            password_hash="x", default_company_id=company.id))
    db.session.commit()
    login(ctx["client"], owner)
    r = ctx["client"].post("/api/stripe/change-plan", json={"plan": "essentials"})
    assert r.status_code == 409 and r.get_json()["code"] == "DOWNGRADE_SEATS"
    assert ctx["client"].post("/api/stripe/change-plan",
                              json={"plan": "essentials", "lookup_key": "x"}).status_code == 400


# ── Payment failure (12), cancellation (13), renewal (14) ───────────────────

def test_payment_failure_grace_then_free(ctx):
    company, _ = make_tenant()
    sub_id = activate(ctx["client"], company, "luxit_v2026_12_professional_monthly")
    post_event(ctx["client"], event("invoice.payment_failed", {"id": "in_f1", "customer": company.stripe_customer_id,
                                                               "subscription": sub_id, "attempt_count": 1}))
    db.session.expire_all()
    assert company.billing_status == "grace_period"
    assert entitlements.resolve(company.id).plan_id == "v2026_12:professional"   # paid limits kept in grace
    company.grace_period_ends_at = datetime.utcnow() - timedelta(minutes=1)
    db.session.commit()
    assert entitlements.resolve(company.id).source == "free"


def test_cancellation_drops_to_free_and_keeps_data(ctx):
    company, _ = make_tenant()
    sub_id = activate(ctx["client"], company, "luxit_v2026_12_business_monthly")
    db.session.add(Contact(company_id=company.id, phone="+15550001111", is_active=True))
    db.session.commit()
    post_event(ctx["client"], event("customer.subscription.deleted",
                                    sub_obj(sub_id, company.stripe_customer_id, [], status="canceled")))
    db.session.expire_all()
    assert company.billing_status == "suspended"
    assert entitlements.resolve(company.id).source == "free"
    assert Contact.query.filter_by(company_id=company.id).count() == 1


def test_renewal_keeps_plan_and_moves_period(ctx):
    company, _ = make_tenant()
    sub_id = activate(ctx["client"], company, "luxit_v2026_12_essentials_annual")
    next_end = int(time.time()) + 730 * 86400
    post_event(ctx["client"], event("invoice.payment_succeeded", {"id": "in_r1", "customer": company.stripe_customer_id,
                                                                  "subscription": sub_id, "amount_paid": 99_000}))
    post_event(ctx["client"], event("customer.subscription.updated",
                                    sub_obj(sub_id, company.stripe_customer_id,
                                            [("luxit_v2026_12_essentials_annual", 1)], period_end=next_end)))
    db.session.expire_all()
    assert company.billing_status == "active" and company.grace_period_ends_at is None
    assert company.current_period_end == datetime.utcfromtimestamp(next_end)
    assert entitlements.resolve(company.id).plan_id == "v2026_12:essentials"


# ── Grandfathering ──────────────────────────────────────────────────────────

def test_legacy_subscribers_keep_their_terms(ctx):
    starter, _ = make_tenant()
    legacy_pro, _ = make_tenant()
    activate(ctx["client"], starter, "luxit_starter_monthly")
    activate(ctx["client"], legacy_pro, "luxit_professional_monthly")
    s, p = entitlements.resolve(starter.id), entitlements.resolve(legacy_pro.id)
    assert (s.plan_id, s.seats, s.contacts, s.contact_overage) == ("v2026_11:starter", 5, 2_500, True)
    assert (p.plan_id, p.seats, p.contacts) == ("v2026_11:professional", None, 50_000)
    assert s.has("ai") and p.has("ai")
    # Same tier label as the new $199 Professional, different terms: keyed by lookup key, not tier.
    assert legacy_pro.billing_tier == "professional" and p.seats is None


# ── Internal owner immunity (15) ────────────────────────────────────────────

def test_internal_owner_is_immune_to_billing_events(ctx):
    from services.license_service import PHONE_PWA_FEATURE, grant_internal_owner_license, has_feature
    company, _ = make_tenant()
    grant_internal_owner_license(company.id, ctx["admin"], "synthetic owner tenant")
    company.max_team_members = 1
    db.session.commit()
    for ev_type, obj in (
        ("invoice.payment_failed", {"id": "in_o1", "customer": company.stripe_customer_id, "attempt_count": 1}),
        ("customer.subscription.deleted", sub_obj("sub_o1", company.stripe_customer_id, [], status="canceled")),
    ):
        assert post_event(ctx["client"], event(ev_type, obj)).status_code == 200
    db.session.expire_all()
    r = entitlements.resolve(company.id)
    assert r.source == "internal_owner" and r.seats is None and r.contacts is None and r.workspaces is None
    assert r.features == catalog.ALL_FEATURES and has_feature(company.id, PHONE_PWA_FEATURE)
    entitlements.require_ai_entitlement(company.id)          # never capped …
    assert entitlements.usage_this_period(company.id, "ai_requests") == 1   # … but tracked


def test_internal_owner_cannot_start_checkout(ctx, fake_stripe):
    from services.license_service import grant_internal_owner_license
    company, owner = make_tenant()
    grant_internal_owner_license(company.id, ctx["admin"], "synthetic owner tenant")
    login(ctx["client"], owner)
    r = ctx["client"].post("/api/stripe/create-checkout-session", json={"plan": "business"})
    assert r.status_code == 409 and r.get_json()["code"] == "INTERNAL_OWNER"
    assert fake_stripe.sessions == []


# ── Tenant isolation (16) ───────────────────────────────────────────────────

def test_billing_is_tenant_isolated(ctx, fake_stripe):
    a, owner_a = make_tenant()
    b, _ = make_tenant()
    activate(ctx["client"], a, "luxit_v2026_12_agency_monthly")
    assert entitlements.resolve(b.id).source == "free"         # A's events never touch B
    login(ctx["client"], owner_a)
    r = ctx["client"].post("/api/stripe/create-checkout-session", json={"plan": "essentials", "company_id": b.id})
    assert r.status_code == 403 and fake_stripe.sessions == []
    db.session.add(Contact(company_id=b.id, phone="+15550002222", is_active=True))
    db.session.commit()
    assert entitlements.contacts_used(a.id) == 0


# ── Registration → plan carry-through (1–4) ─────────────────────────────────

def test_plan_chosen_on_pricing_page_survives_signup(ctx, monkeypatch):
    from flask import url_for
    monkeypatch.setenv("SELF_SERVE_SIGNUP_ENABLED", "1")
    import auth
    assert auth._intended_plan({"plan": "Business", "interval": "year"}) == {"plan": "business", "interval": "year"}
    assert auth._intended_plan({"plan": "starter"}) == {}           # legacy never offered
    assert auth._intended_plan({"plan": "agency", "interval": "x"}) == {}
    company, owner = make_tenant()
    login(ctx["client"], owner)
    html = ctx["client"].get("/app/billing?plan=agency&interval=year").get_data(as_text=True)
    assert 'id="intended-plan"' in html and 'data-plan="agency"' in html and 'data-interval="year"' in html
    html = ctx["client"].get("/app/billing?plan=<script>").get_data(as_text=True)
    assert 'id="intended-plan"' not in html


def test_billing_page_shows_resolved_plan(ctx):
    company, owner = make_tenant()
    activate(ctx["client"], company, "luxit_starter_monthly")
    login(ctx["client"], owner)
    html = ctx["client"].get("/app/billing").get_data(as_text=True)
    assert "Starter (legacy)" in html and "grandfathered pricing" in html
    assert 'data-action="change-plan"' in html and "$199" in html
