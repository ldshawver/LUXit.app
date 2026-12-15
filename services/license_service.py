"""Tenant license and feature-gating service."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from decimal import Decimal

from extensions import db

logger = logging.getLogger(__name__)
security_audit_logger = logging.getLogger("luxit.security_audit")

PHONE_PWA_FEATURE = "phone_pwa_communications"
COMPLIMENTARY_STATUS = "complimentary"
# "complimentary" = platform-owner / internal tenant license: always allowed,
# never expires, never billed, and never changed by Stripe sync or auto-suspend.
ACTIVE_STATUSES = {"active", "trialing", COMPLIMENTARY_STATUS}
BLOCKED_STATUSES = {"suspended", "expired"}

# Internal owner (complimentary, non-expiring, tenant-wide) licensing classification.
# Distinct from the per-feature COMPLIMENTARY_STATUS above: an internal owner
# grant covers every feature (current and future) for the tenant.
INTERNAL_OWNER_STATUS = "internal_owner"
INTERNAL_OWNER_CLASSIFICATIONS = {"internal_owner", "complimentary_lifetime"}
STANDARD_CLASSIFICATION = "standard"

# Feature licenses that also require the workspace's plan to include the
# feature (services/plans.py). Managed, custom and internal-owner workspaces
# include every feature, so only self-serve plans are affected.
PLAN_FEATURE_FOR_LICENSE = {
    "phone_pwa_communications": "phone_pwa",
    "sms_campaigns": "sms_campaigns",
}


def _license_row_or_none(company_id, feature_key):
    from models import TenantLicense
    return TenantLicense.query.filter_by(company_id=int(company_id), feature_key=feature_key).first()


FEATURE_MODULE_SEEDS = [
    ("phone_pwa_communications", "Phone/PWA Communications", "communications", Decimal("99.00")),
    ("sms_campaigns", "SMS Campaigns", "marketing", Decimal("49.00")),
    ("crm_contacts", "CRM Contacts", "crm", Decimal("29.00")),
    ("ai_agents", "AI Agents", "ai", Decimal("79.00")),
    ("marketing_calendar", "Marketing Calendar", "marketing", Decimal("19.00")),
    ("analytics_reports", "Analytics & Reports", "analytics", Decimal("39.00")),
    ("pos_myorder", "POS / MyOrder", "pos", Decimal("99.00")),
    ("document_hub", "Document Hub", "operations", Decimal("29.00")),
    ("contractor_hub", "Contractor Hub", "operations", Decimal("39.00")),
]


def platform_sender_company_ids():
    """Workspaces allowed to send through the platform's own Twilio account.

    Every other tenant must bring its own sender (T-16). Override with a
    comma-separated ``LUXIT_PLATFORM_SENDER_COMPANY_IDS``; default is company 1.
    """
    import os
    raw = os.environ.get("LUXIT_PLATFORM_SENDER_COMPANY_IDS", "1")
    return {int(part) for part in raw.split(",") if part.strip().isdigit()}


def uses_platform_sender(company_id):
    return bool(company_id) and int(company_id) in platform_sender_company_ids()


class LicenseAccessError(PermissionError):
    def __init__(self, feature_key: str, status: str = "missing", message: str | None = None):
        self.feature_key = feature_key
        self.status = status
        super().__init__(message or f"Feature {feature_key} is not licensed ({status}).")


class InternalOwnerLicenseError(ValueError):
    """Invalid internal-owner grant/revoke request (bad tenant, reason, or classification)."""


class InternalOwnerLicenseProtected(PermissionError):
    """A suspend/cancel was attempted against a tenant holding an internal owner license."""


# ── Internal owner license lookup ────────────────────────────────────────────
# The table is created by migrations/20261204_internal_owner_license.sql. Code
# can reach a host before that migration (e.g. a manual `deploy.sh` that does
# not run migrations). Querying a missing table would abort the surrounding
# PostgreSQL transaction, so check for the table first and cache the answer.
_OWNER_TABLE_READY = False
_OWNER_TABLE_CHECKED_AT = 0.0
_OWNER_TABLE_RECHECK_SECONDS = 60.0


def _internal_owner_table_ready() -> bool:
    global _OWNER_TABLE_READY, _OWNER_TABLE_CHECKED_AT
    if _OWNER_TABLE_READY:
        return True
    now = time.monotonic()
    if _OWNER_TABLE_CHECKED_AT and now - _OWNER_TABLE_CHECKED_AT < _OWNER_TABLE_RECHECK_SECONDS:
        return False
    _OWNER_TABLE_CHECKED_AT = now
    try:
        from sqlalchemy import inspect as sa_inspect
        _OWNER_TABLE_READY = bool(sa_inspect(db.session.get_bind()).has_table("internal_owner_license"))
    except Exception:
        logger.exception("Unable to check for internal_owner_license table")
        _OWNER_TABLE_READY = False
    if not _OWNER_TABLE_READY:
        logger.warning("internal_owner_license table missing; owner licensing inactive until migration 20261204 runs")
    return _OWNER_TABLE_READY


def _reset_internal_owner_table_cache():
    """Test hook: forget the cached table-existence answer."""
    global _OWNER_TABLE_READY, _OWNER_TABLE_CHECKED_AT
    _OWNER_TABLE_READY = False
    _OWNER_TABLE_CHECKED_AT = 0.0


def get_internal_owner_grant(company_id):
    """Return the ACTIVE internal owner grant for ``company_id`` or None.

    Matching is by immutable company.id only — never by name or email.
    """
    try:
        cid = int(company_id)
    except (TypeError, ValueError):
        return None
    if cid <= 0 or not _internal_owner_table_ready():
        return None
    from models import InternalOwnerLicense
    return InternalOwnerLicense.query.filter_by(company_id=cid, status="active").first()


def is_internal_owner(company_id) -> bool:
    return get_internal_owner_grant(company_id) is not None


def seed_feature_modules(commit: bool = True):
    from models import FeatureModule
    changed = False
    for key, name, category, price in FEATURE_MODULE_SEEDS:
        module = FeatureModule.query.filter_by(key=key).first()
        if not module:
            module = FeatureModule(key=key)
            db.session.add(module)
            changed = True
        module.name = name
        module.category = category
        module.description = module.description or f"Licensable LUXit module: {name}."
        module.default_monthly_price = price
        module.is_active = True
    if commit and changed:
        db.session.commit()
    return True


def ensure_company_default_license(company_id: int):
    """Preserve existing deployment access by seeding phone/PWA active during rollout.

    Production migration explicitly seeds company 1. Test/fresh deployments may
    create a first tenant with a different id after startup self-heal, so if no
    phone/PWA license exists anywhere yet we seed the requesting tenant too.
    """
    from models import TenantLicense
    any_phone_license = TenantLicense.query.filter_by(feature_key=PHONE_PWA_FEATURE).first()
    if int(company_id or 0) != 1 and any_phone_license:
        return None
    license_row = TenantLicense.query.filter_by(company_id=company_id, feature_key=PHONE_PWA_FEATURE).first()
    if license_row:
        return license_row
    seed_feature_modules(commit=False)
    license_row = TenantLicense(
        company_id=company_id,
        feature_key=PHONE_PWA_FEATURE,
        status="active",
        seats_included=999,
        seats_used=0,
        monthly_price=0,
        billing_cycle="monthly",
        starts_at=datetime.utcnow(),
        auto_disable_enabled=True,
        grace_period_days=7,
    )
    db.session.add(license_row)
    db.session.commit()
    log_license_event(company_id, license_row, "license_seeded", None, "active", {"reason": "existing deployment default"})
    return license_row


def grant_complimentary_license(company_id, feature_key=PHONE_PWA_FEATURE, actor_user_id=None, actor_role="system", reason="manual_grant"):
    """Create or convert a license to a non-expiring, never-billed complimentary license."""
    from models import TenantLicense
    license_row = TenantLicense.query.filter_by(company_id=company_id, feature_key=feature_key).first()
    if license_row and license_row.status == COMPLIMENTARY_STATUS:
        return license_row
    if not license_row:
        seed_feature_modules(commit=False)
        license_row = TenantLicense(company_id=company_id, feature_key=feature_key, starts_at=datetime.utcnow())
        db.session.add(license_row)
        db.session.flush()
    old = license_row.status
    license_row.status = COMPLIMENTARY_STATUS
    license_row.monthly_price = 0
    license_row.seats_included = max(license_row.seats_included or 0, 999)
    license_row.renews_at = None
    license_row.trial_ends_at = None
    license_row.canceled_at = None
    license_row.suspended_at = None
    license_row.suspension_reason = None
    license_row.auto_disable_enabled = False
    log_license_event(company_id, license_row, "license_complimentary_granted", old, COMPLIMENTARY_STATUS, {"reason": reason}, actor_user_id, actor_role)
    db.session.commit()
    return license_row


def get_company_license(company_id, feature_key, seed_defaults=True):
    from models import TenantLicense
    if not company_id or not feature_key:
        return None
    license_row = TenantLicense.query.filter_by(company_id=company_id, feature_key=feature_key).first()
    if not license_row and feature_key == PHONE_PWA_FEATURE and seed_defaults:
        license_row = ensure_company_default_license(int(company_id))
    return license_row


def _past_due_allowed(license_row, now=None):
    now = now or datetime.utcnow()
    grace_days = license_row.grace_period_days if license_row.grace_period_days is not None else 7
    base = license_row.renews_at or license_row.updated_at or license_row.created_at or now
    return now <= base + timedelta(days=grace_days)


def license_status_details(company_id, feature_key, now=None, seed_defaults=True):
    """Authoritative entitlement resolver used by every surface.

    Web/PWA route gates, the REST API, outbound SMS, campaign workers and the
    license APIs all call this (directly or via has_feature/require_feature).
    An active internal owner grant short-circuits to allowed for every feature,
    independent of Stripe, trials, payment methods, or per-feature license rows.
    """
    grant = get_internal_owner_grant(company_id) if feature_key else None
    if grant is not None:
        from models import TenantLicense
        # Informational only; never seeded or mutated for owner tenants.
        row = TenantLicense.query.filter_by(company_id=int(company_id), feature_key=feature_key).first()
        return {
            "allowed": True,
            "status": INTERNAL_OWNER_STATUS,
            "license": row,
            "warning": None,
            "classification": grant.classification,
        }
    plan_feature = PLAN_FEATURE_FOR_LICENSE.get(feature_key)
    if plan_feature:
        from services import entitlements
        if not entitlements.has_plan_feature(company_id, plan_feature):
            row = _license_row_or_none(company_id, feature_key)
            return {"allowed": False, "status": "plan_excludes", "license": row, "warning": None,
                    "classification": STANDARD_CLASSIFICATION}
    license_row = get_company_license(company_id, feature_key, seed_defaults=seed_defaults)
    if not license_row:
        return {"allowed": False, "status": "missing", "license": None, "warning": None, "classification": STANDARD_CLASSIFICATION}
    status = license_row.status or "missing"
    allowed = False
    warning = None
    if status in ACTIVE_STATUSES:
        allowed = True
    elif status == "past_due":
        allowed = _past_due_allowed(license_row, now=now)
        warning = "Payment is past due. Update billing before the grace period ends." if allowed else None
    elif status == "canceled":
        allowed = bool(license_row.renews_at and (now or datetime.utcnow()) < license_row.renews_at)
        warning = "License is canceled and will disable at period end." if allowed else None
    elif status in BLOCKED_STATUSES:
        allowed = False
    return {"allowed": allowed, "status": status, "license": license_row, "warning": warning, "classification": STANDARD_CLASSIFICATION}


def license_block_message(details, company, feature_label):
    """Accurate, tenant-specific explanation for a denied license check."""
    name = getattr(company, "name", None) or f"company #{getattr(company, 'id', '?')}"
    status = details.get("status") or "missing"
    row = details.get("license")
    if status == "missing":
        return f"{feature_label} is not licensed for {name}. No license has been assigned to this workspace."
    if status == "plan_excludes":
        return f"{feature_label} is not included in the current plan for {name}. Upgrade to Professional or higher."
    if status == "suspended":
        reason = getattr(row, "suspension_reason", None)
        suffix = f" (reason: {reason})" if reason else ""
        return f"{feature_label} is suspended for {name}{suffix}."
    if status == "past_due":
        return f"{feature_label} for {name} is past due and the grace period has ended."
    if status == "canceled":
        return f"{feature_label} for {name} was canceled and the paid period has ended."
    if status == "expired":
        return f"{feature_label} for {name} has expired."
    return f"{feature_label} is not active for {name} (status: {status})."


def entitlements_snapshot(company_id, seed_defaults=True):
    """Per-feature entitlement view for one tenant (used by /api/entitlements and ops scripts).

    ``seed_defaults=False`` guarantees the snapshot performs no writes.
    """
    grant = get_internal_owner_grant(company_id)
    features = {}
    for key, _name, _category, _price in FEATURE_MODULE_SEEDS:
        details = license_status_details(company_id, key, seed_defaults=seed_defaults)
        features[key] = {"allowed": bool(details["allowed"]), "status": details["status"], "warning": details.get("warning")}
    return {
        "company_id": int(company_id) if company_id else None,
        "classification": grant.classification if grant else STANDARD_CLASSIFICATION,
        "internal_owner": grant is not None,
        "requires_subscription": grant is None,
        "features": features,
    }


def has_feature(company_id, feature_key):
    return license_status_details(company_id, feature_key).get("allowed", False)


def require_feature(company_id, feature_key):
    details = license_status_details(company_id, feature_key)
    if not details["allowed"]:
        raise LicenseAccessError(feature_key, details["status"])
    return details["license"]


def can_user_access_feature(user, company, feature_key):
    if not user or not company:
        return False
    return has_feature(company.id, feature_key)


def log_license_event(company_id, license_row, event_type, old_status, new_status, details=None, actor_user_id=None, actor_role=None):
    from models import LicenseEventLog
    entry = LicenseEventLog(
        company_id=company_id,
        license_id=getattr(license_row, "id", None),
        actor_user_id=actor_user_id,
        actor_role=actor_role,
        event_type=event_type,
        old_status=old_status,
        new_status=new_status,
        details_json=details or {},
    )
    db.session.add(entry)
    return entry


def _guard_internal_owner_change(company_id, feature_key, action, reason, actor_user_id, actor_role):
    """Stop suspend/cancel paths from touching an internal owner tenant.

    Automated/system actors get a logged no-op (returns True = skip). A global
    admin gets an explicit error: the correct action is to revoke the owner
    license first, so the change is deliberate and audited.
    """
    if not is_internal_owner(company_id):
        return False
    details = {"feature_key": feature_key, "attempted_action": action, "reason": reason}
    log_license_event(company_id, None, "license_change_blocked_internal_owner", INTERNAL_OWNER_STATUS,
                      INTERNAL_OWNER_STATUS, details, actor_user_id, actor_role)
    db.session.commit()
    security_audit_logger.warning("license %s blocked for internal owner company_id=%s feature=%s actor_role=%s",
                                  action, company_id, feature_key, actor_role)
    if actor_role == "global_admin":
        raise InternalOwnerLicenseProtected(
            f"Company {company_id} holds an internal owner license; revoke it before {action}ing feature licenses."
        )
    return True


def suspend_license(company_id, feature_key, reason, actor_user_id=None, actor_role="system"):
    if _guard_internal_owner_change(company_id, feature_key, "suspend", reason, actor_user_id, actor_role):
        return get_company_license(company_id, feature_key)
    license_row = get_company_license(company_id, feature_key)
    if not license_row:
        from models import TenantLicense
        license_row = TenantLicense(company_id=company_id, feature_key=feature_key, status="suspended")
        db.session.add(license_row)
        db.session.flush()
    old = license_row.status
    license_row.status = "suspended"
    license_row.suspended_at = datetime.utcnow()
    license_row.suspension_reason = reason
    log_license_event(company_id, license_row, "license_suspended", old, "suspended", {"reason": reason}, actor_user_id, actor_role)
    db.session.commit()
    return license_row


def reactivate_license(company_id, feature_key, actor_user_id=None, actor_role="system"):
    license_row = get_company_license(company_id, feature_key)
    if not license_row:
        from models import TenantLicense
        license_row = TenantLicense(company_id=company_id, feature_key=feature_key)
        db.session.add(license_row)
        db.session.flush()
    old = license_row.status
    license_row.status = "active"
    license_row.suspended_at = None
    license_row.suspension_reason = None
    log_license_event(company_id, license_row, "license_reactivated", old, "active", {}, actor_user_id, actor_role)
    db.session.commit()
    return license_row


def cancel_license(company_id, feature_key, actor_user_id=None, actor_role="system"):
    if _guard_internal_owner_change(company_id, feature_key, "cancel", None, actor_user_id, actor_role):
        return get_company_license(company_id, feature_key)
    license_row = get_company_license(company_id, feature_key)
    if not license_row:
        return None
    old = license_row.status
    license_row.status = "canceled"
    license_row.canceled_at = datetime.utcnow()
    log_license_event(company_id, license_row, "license_canceled", old, "canceled", {}, actor_user_id, actor_role)
    db.session.commit()
    return license_row


def auto_suspend_past_due(now=None):
    from models import TenantLicense
    now = now or datetime.utcnow()
    changed = []
    for lic in TenantLicense.query.filter_by(status="past_due", auto_disable_enabled=True).all():
        if is_internal_owner(lic.company_id):
            # Billing reconciliation must never suspend an internal owner tenant.
            continue
        if not _past_due_allowed(lic, now=now):
            old = lic.status
            lic.status = "suspended"
            lic.suspended_at = now
            lic.suspension_reason = "past_due_grace_period_expired"
            log_license_event(lic.company_id, lic, "license_auto_suspended", old, "suspended", {"reason": lic.suspension_reason})
            changed.append(lic.id)
    db.session.commit()
    return changed


def _stripe_ts(value):
    if not value:
        return None
    try:
        return datetime.utcfromtimestamp(int(value))
    except Exception:
        return None


def _company_for_stripe(customer_id=None, subscription_id=None):
    from models import Company, TenantBillingAccount, TenantSubscription
    if customer_id:
        acct = TenantBillingAccount.query.filter_by(stripe_customer_id=customer_id).first()
        if acct:
            return acct.company
        company = Company.query.filter_by(stripe_customer_id=customer_id).first()
        if company:
            return company
    if subscription_id:
        sub = TenantSubscription.query.filter_by(stripe_subscription_id=subscription_id).first()
        if sub:
            return sub.company
        company = Company.query.filter_by(stripe_subscription_id=subscription_id).first()
        if company:
            return company
    return None


def _ensure_billing_account(company):
    from models import TenantBillingAccount
    acct = TenantBillingAccount.query.filter_by(company_id=company.id).first()
    if not acct:
        acct = TenantBillingAccount(company_id=company.id, billing_email=getattr(company, "email", None), payment_status="none")
        db.session.add(acct)
    return acct


def _ensure_license(company_id, feature_key=PHONE_PWA_FEATURE):
    from models import TenantLicense
    lic = get_company_license(company_id, feature_key)
    if not lic:
        lic = TenantLicense(company_id=company_id, feature_key=feature_key, status="active", starts_at=datetime.utcnow())
        db.session.add(lic)
    return lic


def _invoice_upsert(company, obj):
    from models import TenantInvoice
    inv_id = obj.get("id")
    invoice = TenantInvoice.query.filter_by(stripe_invoice_id=inv_id).first() if inv_id else None
    if not invoice:
        invoice = TenantInvoice(company_id=company.id, stripe_invoice_id=inv_id)
        db.session.add(invoice)
    invoice.invoice_number = obj.get("number") or obj.get("invoice_number")
    invoice.status = obj.get("status")
    invoice.amount_due = obj.get("amount_due") or 0
    invoice.amount_paid = obj.get("amount_paid") or 0
    invoice.currency = obj.get("currency") or "usd"
    invoice.hosted_invoice_url = obj.get("hosted_invoice_url")
    invoice.invoice_pdf = obj.get("invoice_pdf")
    invoice.due_date = _stripe_ts(obj.get("due_date"))
    invoice.paid_at = _stripe_ts(obj.get("status_transitions", {}).get("paid_at"))
    return invoice


def _subscription_upsert(company, obj):
    from models import TenantSubscription
    sub_id = obj.get("id") or obj.get("subscription")
    sub = TenantSubscription.query.filter_by(stripe_subscription_id=sub_id).first() if sub_id else None
    if not sub:
        sub = TenantSubscription(company_id=company.id, stripe_subscription_id=sub_id)
        db.session.add(sub)
    sub.status = obj.get("status") or sub.status
    sub.current_period_start = _stripe_ts(obj.get("current_period_start")) or sub.current_period_start
    sub.current_period_end = _stripe_ts(obj.get("current_period_end")) or sub.current_period_end
    sub.cancel_at_period_end = bool(obj.get("cancel_at_period_end", sub.cancel_at_period_end))
    sub.amount_due = obj.get("amount_due") or sub.amount_due or 0
    sub.currency = obj.get("currency") or sub.currency or "usd"
    return sub


def create_billing_automation_event(company_id, event_type, details=None):
    from models import BillingAutomationRule, LicenseEventLog
    rules = BillingAutomationRule.query.filter_by(event_type=event_type, enabled=True).all()
    created = []
    for rule in rules:
        if rule.company_id not in (None, company_id):
            continue
        entry = LicenseEventLog(company_id=company_id, event_type=f"billing_automation:{rule.action}", details_json={"trigger": event_type, "rule_id": rule.id, **(details or {})})
        db.session.add(entry)
        created.append(entry)
    if not created:
        db.session.add(LicenseEventLog(company_id=company_id, event_type=f"billing_automation:{event_type}", details_json=details or {}))
    return created


def sync_license_from_stripe_event(event):
    """Synchronize tenant billing/license tables from a verified Stripe event dict."""
    ev_type = event.get("type", "")
    obj = event.get("data", {}).get("object", {}) or {}
    customer_id = obj.get("customer")
    subscription_id = obj.get("subscription") or obj.get("id") if "subscription" in ev_type else obj.get("subscription")
    company = _company_for_stripe(customer_id=customer_id, subscription_id=subscription_id)

    # Recover company from checkout metadata/client_reference_id.
    if not company and ev_type == "checkout.session.completed":
        from models import Company
        cid = (obj.get("metadata") or {}).get("company_id") or obj.get("client_reference_id")
        try:
            company = db.session.get(Company, int(cid)) if cid else None
        except Exception:
            company = None
    if not company:
        return {"success": False, "skipped": True, "reason": "company_not_found"}

    acct = _ensure_billing_account(company)
    if customer_id:
        acct.stripe_customer_id = customer_id
        company.stripe_customer_id = customer_id
    # Internal owner tenants: record Stripe billing data (invoices,
    # subscriptions) so nothing is lost, but Stripe events never change their
    # license status and never trigger billing automations.
    owner_grant = get_internal_owner_grant(company.id)
    if owner_grant is not None:
        if ev_type.startswith("invoice."):
            _invoice_upsert(company, obj)
        elif "subscription" in ev_type:
            _subscription_upsert(company, obj)
        if ev_type in {"checkout.session.completed", "customer.subscription.created", "customer.subscription.updated",
                       "customer.subscription.deleted", "invoice.payment_failed", "invoice.payment_succeeded"}:
            log_license_event(company.id, None, "stripe_license_change_ignored_internal_owner", INTERNAL_OWNER_STATUS,
                              INTERNAL_OWNER_STATUS, {"stripe_event_type": ev_type, "stripe_event_id": event.get("id")})
        db.session.commit()
        return {"success": True, "company_id": company.id, "feature_key": PHONE_PWA_FEATURE,
                "status": INTERNAL_OWNER_STATUS, "internal_owner": True}

    # A plan subscription keeps an existing phone/PWA license in step with
    # billing but never creates one: the module runs on a provisioned sender,
    # so it is granted explicitly (T-16/T-8), not by buying any tier.
    lic = get_company_license(company.id, PHONE_PWA_FEATURE)
    has_phone_license = lic is not None
    if not has_phone_license:
        from models import TenantLicense
        lic = TenantLicense(company_id=company.id, feature_key=PHONE_PWA_FEATURE, status="missing")  # never added to the session
    _log_license = log_license_event if has_phone_license else (lambda *args, **kwargs: None)
    old_status = lic.status
    if lic.status == COMPLIMENTARY_STATUS:
        # Record invoices/subscriptions for visibility, but never downgrade a comp license.
        if ev_type.startswith("invoice."):
            _invoice_upsert(company, obj)
        elif "subscription" in ev_type:
            _subscription_upsert(company, obj)
        db.session.commit()
        return {"success": True, "company_id": company.id, "feature_key": PHONE_PWA_FEATURE, "status": lic.status, "complimentary": True}

    if ev_type in {"checkout.session.completed", "customer.subscription.created", "customer.subscription.updated"}:
        _subscription_upsert(company, obj)
        status = obj.get("status") or "active"
        lic.status = "active" if status in {"active", "trialing"} else status
        lic.renews_at = _stripe_ts(obj.get("current_period_end")) or lic.renews_at
        acct.payment_status = lic.status
        if old_status != lic.status:
            _log_license(company.id, lic, "stripe_subscription_synced", old_status, lic.status, {"stripe_event_type": ev_type})
    elif ev_type == "customer.subscription.deleted":
        _subscription_upsert(company, obj)
        lic.status = "canceled"
        lic.canceled_at = datetime.utcnow()
        acct.payment_status = "canceled"
        _log_license(company.id, lic, "stripe_subscription_deleted", old_status, "canceled", {"stripe_event_type": ev_type})
    elif ev_type in {"invoice.created", "invoice.finalized"}:
        _invoice_upsert(company, obj)
        create_billing_automation_event(company.id, "invoice_due", {"invoice_id": obj.get("id")})
    elif ev_type == "invoice.payment_failed":
        _invoice_upsert(company, obj)
        lic.status = "past_due"
        lic.renews_at = lic.renews_at or datetime.utcnow()
        acct.payment_status = "past_due"
        acct.last_payment_failed_at = datetime.utcnow()
        create_billing_automation_event(company.id, "payment_failed", {"invoice_id": obj.get("id")})
        _log_license(company.id, lic, "stripe_payment_failed", old_status, "past_due", {"invoice_id": obj.get("id")})
    elif ev_type == "invoice.payment_succeeded":
        _invoice_upsert(company, obj)
        lic.status = "active"
        lic.suspended_at = None
        lic.suspension_reason = None
        acct.payment_status = "active"
        acct.last_payment_at = datetime.utcnow()
        create_billing_automation_event(company.id, "license_reactivated", {"invoice_id": obj.get("id")})
        _log_license(company.id, lic, "stripe_payment_succeeded", old_status, "active", {"invoice_id": obj.get("id")})
    elif ev_type == "payment_method.attached":
        acct.default_payment_method_id = obj.get("id")
    elif ev_type == "customer.updated":
        acct.billing_email = obj.get("email") or acct.billing_email
        acct.billing_contact_name = obj.get("name") or acct.billing_contact_name
        acct.billing_address_json = obj.get("address") or acct.billing_address_json

    db.session.commit()
    return {"success": True, "company_id": company.id, "feature_key": PHONE_PWA_FEATURE,
            "status": lic.status if has_phone_license else "missing"}


# ── Internal owner license administration ────────────────────────────────────

def _require_platform_admin(actor_user):
    if actor_user is None or not getattr(actor_user, "is_admin", False):
        raise PermissionError("Only platform administrators may assign or revoke internal owner licenses.")
    if getattr(actor_user, "is_active", True) is False:
        raise PermissionError("Inactive administrator accounts may not change internal owner licenses.")


def _owner_audit(company, grant, event_type, old_status, new_status, actor_user, details):
    payload = {"company_name": company.name, "grant_id": grant.id, "classification": grant.classification, **details}
    log_license_event(company.id, None, event_type, old_status, new_status, payload,
                      actor_user_id=getattr(actor_user, "id", None), actor_role="platform_admin")
    security_audit_logger.warning(
        "%s company_id=%s company_name=%r classification=%s actor_user_id=%s details=%s",
        event_type, company.id, company.name, grant.classification, getattr(actor_user, "id", None), details,
    )


def _record_owner_security_audit(action, actor_user, company_id, reason, status, grant_id):
    """Append to security_audit_event. Call AFTER the license change is committed
    (security_audit.record commits its own savepoint and never raises)."""
    from services import security_audit
    security_audit.record(action, actor=actor_user, company_id=company_id,
                          detail={"reason": reason, "status": status, "license_id": grant_id})


def grant_internal_owner_license(company_id, actor_user, reason, classification="internal_owner",
                                 expected_company_name=None):
    """Assign a permanent complimentary owner license to one tenant. Idempotent.

    ``company_id`` is the authorization key. ``expected_company_name`` is only a
    typo guard for operators (the grant is refused if it does not match); it is
    never used to find or authorize a tenant.

    Returns ``(grant, changed)``; ``changed`` is False when the tenant already
    held an active grant (no write, no duplicate audit event).
    """
    _require_platform_admin(actor_user)
    reason = (reason or "").strip()
    if not reason:
        raise InternalOwnerLicenseError("A reason is required for the audit trail.")
    if classification not in INTERNAL_OWNER_CLASSIFICATIONS:
        raise InternalOwnerLicenseError(f"Unsupported classification {classification!r}.")
    try:
        cid = int(company_id)
    except (TypeError, ValueError):
        raise InternalOwnerLicenseError(f"Invalid company id {company_id!r}.")
    from models import Company, InternalOwnerLicense
    company = db.session.get(Company, cid)
    if company is None:
        raise InternalOwnerLicenseError(f"Company {cid} does not exist.")
    if expected_company_name is not None and (company.name or "").strip() != expected_company_name.strip():
        raise InternalOwnerLicenseError(
            f"Company {cid} is named {company.name!r}, not {expected_company_name!r}; refusing to grant."
        )

    grant = InternalOwnerLicense.query.filter_by(company_id=cid).first()
    now = datetime.utcnow()
    if grant is not None and grant.status == "active":
        return grant, False
    if grant is None:
        grant = InternalOwnerLicense(company_id=cid, classification=classification, status="active", reason=reason,
                                     granted_by_user_id=actor_user.id, granted_at=now)
        db.session.add(grant)
        db.session.flush()
        event_type, old = "internal_owner_license_granted", None
    else:
        grant.classification = classification
        grant.status = "active"
        grant.reason = reason
        grant.granted_by_user_id = actor_user.id
        grant.granted_at = now
        grant.revoked_by_user_id = None
        grant.revoked_at = None
        grant.revoke_reason = None
        event_type, old = "internal_owner_license_regranted", "revoked"
    _owner_audit(company, grant, event_type, old, INTERNAL_OWNER_STATUS, actor_user, {"reason": reason})
    db.session.commit()
    _record_owner_security_audit(event_type, actor_user, cid, reason, INTERNAL_OWNER_STATUS, grant.id)
    return grant, True


def revoke_internal_owner_license(company_id, actor_user, reason):
    """Revoke an owner license; the tenant returns to ordinary subscription licensing.

    Returns ``(grant, changed)``. The row is kept (status='revoked') for audit.
    """
    _require_platform_admin(actor_user)
    reason = (reason or "").strip()
    if not reason:
        raise InternalOwnerLicenseError("A reason is required for the audit trail.")
    try:
        cid = int(company_id)
    except (TypeError, ValueError):
        raise InternalOwnerLicenseError(f"Invalid company id {company_id!r}.")
    from models import Company, InternalOwnerLicense
    company = db.session.get(Company, cid)
    grant = InternalOwnerLicense.query.filter_by(company_id=cid).first()
    if company is None or grant is None or grant.status != "active":
        return grant, False
    grant.status = "revoked"
    grant.revoked_by_user_id = actor_user.id
    grant.revoked_at = datetime.utcnow()
    grant.revoke_reason = reason
    _owner_audit(company, grant, "internal_owner_license_revoked", INTERNAL_OWNER_STATUS, "revoked", actor_user,
                 {"reason": reason})
    db.session.commit()
    _record_owner_security_audit("internal_owner_license_revoked", actor_user, cid, reason, "revoked", grant.id)
    return grant, True
