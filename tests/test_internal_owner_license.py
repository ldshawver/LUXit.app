"""Regression tests: permanent internal owner licensing + PWA entitlement repair.

All tenants here are synthetic. Owner tenants are bound by immutable company.id;
nothing in these tests (or the implementation) matches on company name/email.
"""
from datetime import datetime, timedelta

import pytest
from flask_login import FlaskLoginClient
from werkzeug.security import generate_password_hash

from app import create_app
from extensions import db
from models import (
    Company, InternalOwnerLicense, LicenseEventLog, SMSCampaign, TenantBillingAccount, TenantInvoice,
    TenantLicense, TenantSubscription, User, UserCompanyAccess,
)
from services import license_service
from services.license_service import (
    FEATURE_MODULE_SEEDS, INTERNAL_OWNER_STATUS, PHONE_PWA_FEATURE, auto_suspend_past_due,
    entitlements_snapshot, grant_internal_owner_license, has_feature, license_status_details,
    require_feature, revoke_internal_owner_license, seed_feature_modules, sync_license_from_stripe_event,
)
from services.sms_service import SMSService
from services.tenant_context import resolve_active_company

MOBILE = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Mobile"}
ALL_FEATURES = [key for key, *_ in FEATURE_MODULE_SEEDS]


@pytest.fixture
def owner_ctx(monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    app = create_app()
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False, SECRET_KEY="owner-license-test", SERVER_NAME="localhost")
    app.test_client_class = FlaskLoginClient
    with app.app_context():
        db.create_all()
        license_service._reset_internal_owner_table_cache()
        # Paying customer is created first so it gets id 1 and owners do NOT
        # benefit from the legacy "company 1 is auto-seeded" behaviour.
        paying = Company(name="Synthetic Paying Customer", stripe_customer_id="cus_paying")
        owner_a = Company(name="Synthetic Owner A", stripe_customer_id="cus_owner_a")
        owner_b = Company(name="Synthetic Owner B")
        unlicensed = Company(name="Synthetic Unlicensed Tenant")
        db.session.add_all([paying, owner_a, owner_b, unlicensed]); db.session.flush()

        platform_admin = User(username="platform-admin", email="platform-admin@example.test",
                              password_hash=generate_password_hash("pw"), is_admin=True, default_company_id=paying.id)
        # Business owner: deliberately NOT a platform admin, so owner access
        # cannot come from an admin bypass.
        owner_user = User(username="owner-user", email="owner-user@example.test",
                          password_hash=generate_password_hash("pw"), default_company_id=owner_a.id)
        customer_user = User(username="customer-user", email="customer-user@example.test",
                             password_hash=generate_password_hash("pw"), default_company_id=paying.id)
        outsider = User(username="outsider", email="outsider@example.test",
                        password_hash=generate_password_hash("pw"), default_company_id=unlicensed.id)
        db.session.add_all([platform_admin, owner_user, customer_user, outsider]); db.session.flush()

        pwa = dict(can_access_mobile_inbox=True, pwa_access_enabled=True)
        db.session.add_all([
            UserCompanyAccess(user_id=platform_admin.id, company_id=paying.id, role="owner", is_default=True, **pwa),
            UserCompanyAccess(user_id=owner_user.id, company_id=owner_a.id, role="owner", is_default=True, **pwa),
            UserCompanyAccess(user_id=owner_user.id, company_id=owner_b.id, role="owner", **pwa),
            UserCompanyAccess(user_id=owner_user.id, company_id=unlicensed.id, role="owner", **pwa),
            UserCompanyAccess(user_id=customer_user.id, company_id=paying.id, role="owner", is_default=True, **pwa),
            UserCompanyAccess(user_id=outsider.id, company_id=unlicensed.id, role="owner", is_default=True, **pwa),
        ])
        seed_feature_modules(commit=False)
        db.session.add_all([
            TenantLicense(company_id=paying.id, feature_key=PHONE_PWA_FEATURE, status="active", monthly_price=99,
                          renews_at=datetime.utcnow() + timedelta(days=30)),
            # Mirrors the suspected production state: the acceptance script left
            # a phone license suspended and never reactivated it.
            TenantLicense(company_id=owner_a.id, feature_key=PHONE_PWA_FEATURE, status="suspended",
                          suspended_at=datetime.utcnow(), suspension_reason="live_acceptance_test"),
            TenantBillingAccount(company_id=paying.id, stripe_customer_id="cus_paying", payment_status="active"),
        ])
        db.session.commit()
        ctx = {
            "app": app, "client": app.test_client(), "paying": paying, "owner_a": owner_a, "owner_b": owner_b,
            "unlicensed": unlicensed, "platform_admin": platform_admin, "owner_user": owner_user,
            "customer_user": customer_user, "outsider": outsider,
        }
        yield ctx
        db.session.remove(); db.drop_all()


def login(client, user):
    from flask import g
    # The fixture keeps one app context open, so Flask-Login's per-request user
    # cache on ``g`` would otherwise leak between requests made as different users.
    g.pop("_login_user", None)
    with client.session_transaction() as sess:
        sess.clear()
        sess["_user_id"] = str(user.id)
        sess["_fresh"] = True


def grant_via_api(ctx, company, **extra):
    login(ctx["client"], ctx["platform_admin"])
    body = {"confirm_company_id": company.id, "reason": "Platform-owned company (synthetic test)",
            "expected_company_name": company.name, **extra}
    return ctx["client"].post(f"/api/global/tenants/{company.id}/internal-owner-license", json=body)


def grant_both(ctx):
    for co in (ctx["owner_a"], ctx["owner_b"]):
        grant_internal_owner_license(co.id, ctx["platform_admin"], "synthetic owner", expected_company_name=co.name)


# 1 & 2 ─ permanent owner entitlements for each owner tenant
@pytest.mark.parametrize("which", ["owner_a", "owner_b"])
def test_owner_tenant_receives_permanent_owner_entitlements(owner_ctx, which):
    company = owner_ctx[which]
    assert has_feature(company.id, PHONE_PWA_FEATURE) is False  # baseline: blocked
    resp = grant_via_api(owner_ctx, company)
    assert resp.status_code == 200, resp.get_json()
    payload = resp.get_json()
    assert payload["changed"] is True
    assert payload["grant"]["status"] == "active"
    assert payload["grant"]["expires_at"] is None
    snap = entitlements_snapshot(company.id)
    assert snap["internal_owner"] is True and snap["requires_subscription"] is False
    for key in ALL_FEATURES + ["some_future_premium_module"]:
        details = license_status_details(company.id, key)
        assert details["allowed"] is True and details["status"] == INTERNAL_OWNER_STATUS, key
        require_feature(company.id, key)  # must not raise
    # Lifetime is structural, not a far-future date: the grant has no expiry column at all.
    columns = {c.name for c in InternalOwnerLicense.__table__.columns}
    assert not any(word in col for col in columns for word in ("expire", "renew", "trial", "period_end"))
    event = LicenseEventLog.query.filter_by(company_id=company.id, event_type="internal_owner_license_granted").one()
    assert event.actor_user_id == owner_ctx["platform_admin"].id and event.actor_role == "platform_admin"
    from models import SecurityAuditEvent
    audit = SecurityAuditEvent.query.filter_by(action="internal_owner_license_granted", company_id=company.id).one()
    assert audit.actor_user_id == owner_ctx["platform_admin"].id and audit.outcome == "success"


# 3 & 4 ─ no Stripe subscription, no payment method
def test_owner_tenants_need_no_stripe_subscription_or_payment_method(owner_ctx):
    grant_both(owner_ctx)
    for co in (owner_ctx["owner_a"], owner_ctx["owner_b"]):
        assert TenantSubscription.query.filter_by(company_id=co.id).count() == 0
        assert co.stripe_subscription_id is None
        acct = TenantBillingAccount.query.filter_by(company_id=co.id).first()
        assert acct is None or acct.default_payment_method_id is None
        assert all(f["allowed"] for f in entitlements_snapshot(co.id)["features"].values())


# 5 ─ trial expiration does not suspend owners
def test_trial_expiration_does_not_suspend_owner(owner_ctx):
    grant_both(owner_ctx)
    co = owner_ctx["owner_b"]
    db.session.add(TenantLicense(company_id=co.id, feature_key=PHONE_PWA_FEATURE, status="expired",
                                 trial_ends_at=datetime.utcnow() - timedelta(days=30)))
    db.session.commit()
    assert has_feature(co.id, PHONE_PWA_FEATURE) is True
    assert license_status_details(co.id, PHONE_PWA_FEATURE)["status"] == INTERNAL_OWNER_STATUS


# 6 ─ billing reconciliation does not revoke owner entitlements
def test_billing_reconciliation_does_not_revoke_owner(owner_ctx):
    grant_both(owner_ctx)
    co = owner_ctx["owner_a"]
    lic = TenantLicense.query.filter_by(company_id=co.id, feature_key=PHONE_PWA_FEATURE).one()
    lic.status, lic.renews_at, lic.auto_disable_enabled = "past_due", datetime.utcnow() - timedelta(days=60), True
    db.session.commit()
    changed = auto_suspend_past_due(now=datetime.utcnow())
    assert lic.id not in changed
    assert lic.status == "past_due"  # untouched record, preserved as-is
    assert has_feature(co.id, PHONE_PWA_FEATURE) is True
    deleted = {"id": "evt_owner_sub_deleted", "type": "customer.subscription.deleted",
               "data": {"object": {"id": "sub_owner_a", "customer": "cus_owner_a", "status": "canceled"}}}
    assert sync_license_from_stripe_event(deleted)["status"] == INTERNAL_OWNER_STATUS
    assert has_feature(co.id, PHONE_PWA_FEATURE) is True
    assert TenantSubscription.query.filter_by(stripe_subscription_id="sub_owner_a").one().status == "canceled"


# 7 ─ payment-failure events do not suspend owner licenses
def test_payment_failure_does_not_suspend_owner(owner_ctx):
    grant_both(owner_ctx)
    co = owner_ctx["owner_a"]
    failed = {"id": "evt_owner_fail", "type": "invoice.payment_failed",
              "data": {"object": {"id": "in_owner_fail", "customer": "cus_owner_a", "status": "open", "amount_due": 500}}}
    result = sync_license_from_stripe_event(failed)
    assert result["success"] is True and result["status"] == INTERNAL_OWNER_STATUS
    assert has_feature(co.id, PHONE_PWA_FEATURE) is True
    assert TenantInvoice.query.filter_by(stripe_invoice_id="in_owner_fail").one().amount_due == 500  # record kept
    assert LicenseEventLog.query.filter_by(company_id=co.id, event_type="stripe_license_change_ignored_internal_owner").count() == 1
    assert LicenseEventLog.query.filter(LicenseEventLog.company_id == co.id,
                                        LicenseEventLog.event_type.like("billing_automation:%")).count() == 0


# 8 ─ PWA access succeeds (even with the stale suspended row still present)
def test_owner_pwa_access_succeeds(owner_ctx):
    client = owner_ctx["client"]
    login(client, owner_ctx["owner_user"])
    assert client.get("/app/inbox", headers=MOBILE).status_code == 402  # reproduces the incident
    grant_both(owner_ctx)
    assert client.get("/app/inbox", headers=MOBILE).status_code == 200  # no reinstall/re-login needed
    assert client.get("/api/inbox/unread-count", headers=MOBILE).status_code != 402


# 9 ─ native LUXit Phone licensing checks (same server APIs + worker paths)
def test_native_app_licensing_checks_succeed(owner_ctx):
    grant_both(owner_ctx)
    client = owner_ctx["client"]
    login(client, owner_ctx["owner_user"])
    for path in ("/api/phone/numbers", "/api/calls/recent", "/api/calls/voicemails", "/api/phone/settings"):
        assert client.get(path, headers=MOBILE).status_code != 402, path
    ent = client.get("/api/entitlements").get_json()["entitlements"]
    assert ent["company_id"] == owner_ctx["owner_a"].id and ent["internal_owner"] is True
    camp = SMSCampaign(company_id=owner_ctx["owner_a"].id, name="Owner", message="Hi", status="draft")
    db.session.add(camp); db.session.commit()
    _, result = SMSService.begin_send(camp.id)
    assert result.get("status_code") != 402 and not result.get("license_blocked")


# 10 ─ tenant switching loads the correct entitlements (PWA follows desktop switch)
def test_tenant_switching_preserves_correct_entitlements(owner_ctx):
    grant_both(owner_ctx)
    client = owner_ctx["client"]
    login(client, owner_ctx["owner_user"])

    def active():
        return client.get("/api/entitlements").get_json()["entitlements"]

    assert active()["company_id"] == owner_ctx["owner_a"].id
    assert client.post(f"/companies/switch/{owner_ctx['owner_b'].id}").status_code == 200
    assert active()["company_id"] == owner_ctx["owner_b"].id  # old resolver stayed on owner_a (is_default row)
    assert active()["internal_owner"] is True
    assert client.get("/app/inbox", headers=MOBILE).status_code == 200

    assert client.post(f"/companies/switch/{owner_ctx['unlicensed'].id}").status_code == 200
    assert active()["internal_owner"] is False
    blocked = client.get("/app/inbox", headers=MOBILE)
    assert blocked.status_code == 402
    assert b"Synthetic Unlicensed Tenant" in blocked.data  # accurate, tenant-specific error
    api_blocked = client.get("/api/inbox/unread-count", headers=MOBILE)
    assert api_blocked.status_code == 402
    assert api_blocked.get_json()["company_id"] == owner_ctx["unlicensed"].id

    assert client.post(f"/companies/switch/{owner_ctx['owner_a'].id}").status_code == 200
    assert client.get("/app/inbox", headers=MOBILE).status_code == 200


# 11 ─ ordinary paying customers remain subject to subscription requirements
def test_paying_customer_still_subject_to_subscription(owner_ctx):
    grant_both(owner_ctx)
    paying = owner_ctx["paying"]
    client = owner_ctx["client"]
    login(client, owner_ctx["customer_user"])
    assert client.get("/app/inbox", headers=MOBILE).status_code == 200
    failed = {"id": "evt_pay_fail", "type": "invoice.payment_failed",
              "data": {"object": {"id": "in_pay_fail", "customer": "cus_paying", "status": "open"}}}
    assert sync_license_from_stripe_event(failed)["status"] == "past_due"
    lic = TenantLicense.query.filter_by(company_id=paying.id, feature_key=PHONE_PWA_FEATURE).one()
    lic.renews_at = datetime.utcnow() - timedelta(days=30)
    db.session.commit()
    assert lic.id in auto_suspend_past_due(now=datetime.utcnow())
    assert client.get("/app/inbox", headers=MOBILE).status_code == 402
    assert entitlements_snapshot(paying.id)["internal_owner"] is False


# 12 ─ unauthorized users cannot assign themselves complimentary licenses
def test_unauthorized_users_cannot_self_assign(owner_ctx):
    client = owner_ctx["client"]
    paying, owner_a = owner_ctx["paying"], owner_ctx["owner_a"]
    for user, target in ((owner_ctx["customer_user"], paying), (owner_ctx["owner_user"], owner_ctx["unlicensed"])):
        login(client, user)  # tenant "owner" role, but not a platform admin
        resp = client.post(f"/api/global/tenants/{target.id}/internal-owner-license",
                           json={"confirm_company_id": target.id, "reason": "please"})
        assert resp.status_code == 403
        assert client.post("/api/global/licenses/grant",
                           json={"company_id": target.id, "status": "active"}).status_code == 403
        with pytest.raises(PermissionError):
            grant_internal_owner_license(target.id, user, "self-service")
    assert InternalOwnerLicense.query.count() == 0
    # Platform admin safety rails: confirmation id and name guard must match.
    login(client, owner_ctx["platform_admin"])
    bad_confirm = client.post(f"/api/global/tenants/{owner_a.id}/internal-owner-license",
                              json={"confirm_company_id": paying.id, "reason": "x"})
    assert bad_confirm.status_code == 400
    bad_name = client.post(f"/api/global/tenants/{owner_a.id}/internal-owner-license",
                           json={"confirm_company_id": owner_a.id, "reason": "x", "expected_company_name": "Wrong Co"})
    assert bad_name.status_code == 400
    no_reason = client.post(f"/api/global/tenants/{owner_a.id}/internal-owner-license",
                            json={"confirm_company_id": owner_a.id})
    assert no_reason.status_code == 400
    assert InternalOwnerLicense.query.count() == 0


# 13 ─ tenant isolation remains enforced
def test_tenant_isolation_enforced(owner_ctx):
    grant_both(owner_ctx)
    outsider, owner_a, unlicensed = owner_ctx["outsider"], owner_ctx["owner_a"], owner_ctx["unlicensed"]
    assert has_feature(unlicensed.id, PHONE_PWA_FEATURE) is False
    # A stale/forged pointer to an owner tenant the user has no access to is ignored.
    outsider.default_company_id = owner_a.id
    db.session.commit()
    assert resolve_active_company(outsider).id == unlicensed.id
    client = owner_ctx["client"]
    login(client, outsider)
    ent = client.get("/api/entitlements?company_id=%d" % owner_a.id).get_json()["entitlements"]
    assert ent["company_id"] == unlicensed.id and ent["internal_owner"] is False
    assert client.get("/api/inbox/unread-count", headers=MOBILE).status_code == 402
    assert client.get("/app/inbox", headers=MOBILE).status_code == 402
    # Deactivated membership no longer resolves the tenant.
    acc = UserCompanyAccess.query.filter_by(user_id=owner_ctx["owner_user"].id, company_id=owner_a.id).one()
    acc.is_active = False
    db.session.commit()
    assert resolve_active_company(owner_ctx["owner_user"]).id != owner_a.id


# ── Additional guarantees ───────────────────────────────────────────────────

def test_grant_is_idempotent_and_revoke_restores_standard_licensing(owner_ctx):
    admin, owner_a = owner_ctx["platform_admin"], owner_ctx["owner_a"]
    _, changed = grant_internal_owner_license(owner_a.id, admin, "first")
    _, changed_again = grant_internal_owner_license(owner_a.id, admin, "second")
    assert (changed, changed_again) == (True, False)
    assert LicenseEventLog.query.filter(LicenseEventLog.company_id == owner_a.id,
                                        LicenseEventLog.event_type.like("internal_owner_license_%")).count() == 1
    _, revoked = revoke_internal_owner_license(owner_a.id, admin, "rollback test")
    assert revoked is True
    # Back to the preserved underlying record (suspended) — records were never altered.
    assert license_status_details(owner_a.id, PHONE_PWA_FEATURE)["status"] == "suspended"
    assert InternalOwnerLicense.query.filter_by(company_id=owner_a.id).one().status == "revoked"
    _, regranted = grant_internal_owner_license(owner_a.id, admin, "re-grant")
    assert regranted is True and has_feature(owner_a.id, PHONE_PWA_FEATURE) is True


def test_global_admin_cannot_silently_suspend_owner_feature(owner_ctx):
    grant_both(owner_ctx)
    owner_a = owner_ctx["owner_a"]
    lic = TenantLicense.query.filter_by(company_id=owner_a.id, feature_key=PHONE_PWA_FEATURE).one()
    client = owner_ctx["client"]
    login(client, owner_ctx["platform_admin"])
    resp = client.post(f"/api/global/licenses/{lic.id}/suspend", json={"reason": "oops"})
    assert resp.status_code == 409
    assert client.post(f"/api/global/licenses/{lic.id}/cancel").status_code == 409
    # Automated/system callers get a logged no-op instead of an error.
    license_service.suspend_license(owner_a.id, PHONE_PWA_FEATURE, "job", actor_role="system")
    assert has_feature(owner_a.id, PHONE_PWA_FEATURE) is True
    assert LicenseEventLog.query.filter_by(company_id=owner_a.id,
                                           event_type="license_change_blocked_internal_owner").count() >= 3


def test_license_settings_page_and_blocked_page_show_accurate_information(owner_ctx):
    grant_both(owner_ctx)
    client = owner_ctx["client"]
    login(client, owner_ctx["owner_user"])
    page = client.get("/settings/licenses")
    assert page.status_code == 200 and b"permanent internal owner license" in page.data


def test_owner_lookup_degrades_safely_when_table_missing(owner_ctx, monkeypatch):
    grant_both(owner_ctx)
    monkeypatch.setattr(license_service, "_internal_owner_table_ready", lambda: False)
    # Falls back to ordinary licensing instead of erroring the request.
    assert license_status_details(owner_ctx["owner_a"].id, PHONE_PWA_FEATURE)["status"] == "suspended"


def test_assign_script_dry_run_writes_nothing_and_apply_is_idempotent(owner_ctx, capsys):
    import importlib.util, os
    path = os.path.join(os.path.dirname(__file__), "..", "scripts", "assign_internal_owner_license.py")
    spec = importlib.util.spec_from_file_location("assign_internal_owner_license", path)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    app, admin, a, b = owner_ctx["app"], owner_ctx["platform_admin"], owner_ctx["owner_a"], owner_ctx["owner_b"]
    base = ["--actor-user-id", str(admin.id), "--tenant", f"{a.id}={a.name}", "--tenant", f"{b.id}={b.name}",
            "--reason", "synthetic"]
    licenses_before = TenantLicense.query.count()
    assert mod.run(mod.parse_args(base), app=app) == 0
    assert InternalOwnerLicense.query.count() == 0 and TenantLicense.query.count() == licenses_before
    assert mod.run(mod.parse_args(base + ["--apply"]), app=app) == 0
    assert InternalOwnerLicense.query.filter_by(status="active").count() == 2
    assert mod.run(mod.parse_args(base + ["--apply"]), app=app) == 0  # idempotent re-run
    assert InternalOwnerLicense.query.count() == 2
    wrong = ["--actor-user-id", str(admin.id), "--tenant", f"{a.id}=Not The Name", "--reason", "x", "--apply"]
    assert mod.run(mod.parse_args(wrong), app=app) == 2
    non_admin = ["--actor-user-id", str(owner_ctx["owner_user"].id), "--tenant", f"{a.id}={a.name}", "--reason", "x"]
    assert mod.run(mod.parse_args(non_admin), app=app) == 2


def test_owner_migration_is_additive_idempotent_and_has_no_expiry():
    sql = open("migrations/20261204_internal_owner_license.sql", encoding="utf-8").read()
    assert "CREATE TABLE IF NOT EXISTS internal_owner_license" in sql
    assert "CREATE INDEX IF NOT EXISTS" in sql
    lowered = sql.lower()
    for forbidden in ("drop ", "delete ", "update ", "insert ", "expires", "trial_ends", "renews_at"):
        assert forbidden not in lowered, forbidden
