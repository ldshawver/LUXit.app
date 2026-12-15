"""Unified plan entitlements: one resolver for features, limits and usage.

``resolve(company_id)`` answers "what may this workspace use, and how much?"
from, in priority order:

1. **internal_owner**: an active internal owner grant (``internal_owner_license``,
   PR #240). Every feature, no seat/contact/workspace limits, usage tracked
   but never capped. Bound to the immutable company id.
2. **managed**: workspaces with no ``company_plan_policy`` row (pre-SaaS
   tenants and platform-admin-created workspaces). Unrestricted, as before.
3. **linked**: a workspace attached to a paying Business/Agency account; it
   uses the parent's plan. Seats and contacts are counted across the account.
4. **plan**: a self-serve workspace with a paid, trialing or in-grace
   subscription, resolved from its **versioned Stripe lookup key**
   (``company.stripe_price_lookup_key``) via ``services.plans``. Legacy
   $199/$499 subscribers keep their legacy terms.
5. **custom**: paid, but the lookup key is not in the catalog (hand-made
   Stripe price). Limits come from the stored company fields.
6. **free**: self-serve without a paid subscription (incl. canceled/suspended).

Feature-level licenses (``tenant_license``: phone/PWA, add-ons, complimentary)
stay in ``services.license_service`` and are checked on top of this.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from extensions import db
from services import plans as catalog

logger = logging.getLogger(__name__)

FREE_PLAN_MAX_SEATS = catalog.FREE_PLAN.seats
FREE_PLAN_MAX_CONTACTS = catalog.FREE_PLAN.contacts
PAID_BILLING_STATUSES = {"active", "trialing"}
GRACE_BILLING_STATUSES = {"grace_period", "past_due"}


class PlanLimitReached(PermissionError):
    """Raised when a workspace hits a plan feature gate, limit or allowance."""

    def __init__(self, feature: str, message: str, limit: int | None = None):
        self.feature = feature
        self.limit = limit
        super().__init__(message)


@dataclass(frozen=True)
class Resolved:
    company_id: int
    source: str                       # internal_owner | managed | linked | plan | custom | free
    plan: Optional[catalog.Plan]
    seats: Optional[int]              # None = unlimited
    contacts: Optional[int]           # None = unlimited
    contact_overage: bool             # True = metered overage instead of a hard cap
    workspaces: Optional[int]         # None = unlimited
    features: frozenset
    allowances: dict = field(default_factory=dict)   # metric -> int | None (None = tracked only)
    account_root_id: Optional[int] = None            # paying workspace for linked accounts

    @property
    def plan_id(self) -> Optional[str]:
        return self.plan.plan_id if self.plan else None

    @property
    def is_free(self) -> bool:
        return self.source == "free"

    @property
    def unlimited(self) -> bool:
        return self.source in ("internal_owner", "managed")

    def has(self, feature: str) -> bool:
        return feature in self.features

    def allowance(self, metric: str) -> Optional[int]:
        return self.allowances.get(metric)

    def as_dict(self) -> dict:
        return {
            "company_id": self.company_id,
            "source": self.source,
            "plan_id": self.plan_id,
            "plan_name": self.plan.name if self.plan else None,
            "seats": self.seats,
            "contacts": self.contacts,
            "contact_overage": self.contact_overage,
            "workspaces": self.workspaces,
            "features": sorted(self.features),
            "allowances": dict(self.allowances),
            "account_root_id": self.account_root_id,
        }


def _get_policy(company_id):
    """Plan policy row, or None. Savepoint-guarded: never poisons the caller's transaction."""
    from sqlalchemy.exc import SQLAlchemyError
    from models import CompanyPlanPolicy
    try:
        with db.session.begin_nested():
            return db.session.get(CompanyPlanPolicy, int(company_id))
    except SQLAlchemyError:
        # Table not migrated yet → no self-serve workspaces can exist. Don't
        # turn a missed migration into an outage for everyone.
        logger.error("company_plan_policy unavailable; treating workspace %s as managed", company_id)
        return None


def _is_paid(company) -> bool:
    status = (company.billing_status or "").lower()
    if status in PAID_BILLING_STATUSES:
        return True
    # The webhook records a failed renewal as "grace_period"; both keep paid
    # limits until the grace window ends.
    return bool(status in GRACE_BILLING_STATUSES and company.grace_period_ends_at
                and datetime.utcnow() < company.grace_period_ends_at)


def _unlimited(company_id, source, seats=None) -> Resolved:
    return Resolved(company_id, source, None, seats, None, False, None, catalog.ALL_FEATURES,
                    {m: None for m in catalog.USAGE_METRICS})


def _plan_resolved(company_id, plan: catalog.Plan, seats_override=None, source="plan", root=None) -> Resolved:
    seats = plan.seats if plan.seats is None else (seats_override if seats_override is not None else plan.seats)
    contacts = plan.contacts
    if plan is catalog.FREE_PLAN:
        # Module-level names stay the free plan's knobs (tests and ops tune them).
        seats, contacts = FREE_PLAN_MAX_SEATS, FREE_PLAN_MAX_CONTACTS
    allowances = {m: catalog.allowance_for(plan, m) for m in catalog.USAGE_METRICS}
    return Resolved(company_id, source, plan, seats, contacts, plan.contact_overage, plan.workspaces,
                    plan.features, allowances, root)


def resolve(company_id, _depth=0) -> Optional[Resolved]:
    if not company_id:
        return None
    from models import Company
    from services.license_service import get_internal_owner_grant
    cid = int(company_id)
    if get_internal_owner_grant(cid) is not None:
        return _unlimited(cid, "internal_owner")
    policy = _get_policy(cid)
    company = db.session.get(Company, cid)
    if policy is None:
        # Managed (pre-SaaS / admin-created): every feature and no contact cap,
        # but a seat limit stored on the company (e.g. from a legacy Stripe
        # subscription) is still honoured, exactly as before.
        return _unlimited(cid, "managed", seats=getattr(company, "max_team_members", None))
    if company is None:
        return _plan_resolved(cid, catalog.FREE_PLAN, source="free")

    parent_id = getattr(policy, "billing_parent_company_id", None)
    if parent_id and policy.plan_source == "linked" and _depth == 0:
        parent = resolve(parent_id, _depth=1)
        if parent is not None and parent.source in ("plan", "custom", "internal_owner", "managed") \
                and parent.has("multi_workspace"):
            return Resolved(cid, "linked", parent.plan, parent.seats, parent.contacts, parent.contact_overage,
                            parent.workspaces, parent.features, parent.allowances, parent_id)
        # Parent no longer pays (or downgraded below multi-workspace): this
        # workspace falls back to free limits; its data is untouched.
        return _plan_resolved(cid, catalog.FREE_PLAN, source="free")

    if policy.plan_source not in ("self_serve", "linked") or not _is_paid(company):
        if policy.plan_source not in ("self_serve", "linked"):
            return _unlimited(cid, "managed", seats=company.max_team_members)
        return _plan_resolved(cid, catalog.FREE_PLAN, source="free")

    plan = catalog.plan_for_lookup_key(getattr(company, "stripe_price_lookup_key", None))
    if plan is not None:
        return _plan_resolved(cid, plan, seats_override=company.max_team_members)
    # Paid with a price the catalog doesn't know: keep the stored limits.
    return Resolved(cid, "custom", None, company.max_team_members, getattr(company, "included_contacts", None),
                    True, None, catalog.ALL_FEATURES, {m: None for m in catalog.USAGE_METRICS})


# ── Backwards-compatible helpers ─────────────────────────────────────────────

def is_free_plan(company_id) -> bool:
    """True when the workspace is a self-serve signup without a paid subscription."""
    r = resolve(company_id)
    return bool(r and r.is_free)


def has_plan_feature(company_id, feature: str) -> bool:
    r = resolve(company_id)
    return True if r is None else r.has(feature)


def require_plan_feature(company_id, feature: str, label: str | None = None):
    r = resolve(company_id)
    if r is not None and not r.has(feature):
        name = label or catalog.FEATURES.get(feature, catalog.Feature(feature, feature, False, False)).label
        raise PlanLimitReached(feature, f"{name} is not included in your plan. Choose a plan that includes it.")


# ── Account (linked workspaces) ──────────────────────────────────────────────

def account_company_ids(company_id) -> list[int]:
    """The paying workspace plus every workspace linked to it."""
    r = resolve(company_id)
    root = (r.account_root_id if r and r.account_root_id else int(company_id))
    from sqlalchemy.exc import SQLAlchemyError
    from models import CompanyPlanPolicy
    ids = [root]
    try:
        with db.session.begin_nested():
            rows = CompanyPlanPolicy.query.filter_by(billing_parent_company_id=root, plan_source="linked").all()
        ids += [row.company_id for row in rows if row.company_id != root]
    except SQLAlchemyError:
        logger.error("company_plan_policy.billing_parent_company_id unavailable; counting one workspace")
    return ids


# ── Seats ────────────────────────────────────────────────────────────────────

def seat_limit(company_id) -> Optional[int]:
    r = resolve(company_id)
    return None if r is None else r.seats


def seats_used(company_id) -> int:
    """Distinct active users across the account (paying workspace + linked)."""
    from models import User, UserCompanyAccess
    ids = account_company_ids(company_id)
    via_access = db.session.query(UserCompanyAccess.user_id).join(User, User.id == UserCompanyAccess.user_id) \
        .filter(UserCompanyAccess.company_id.in_(ids), User.active.is_(True))
    via_default = db.session.query(User.id).filter(User.default_company_id.in_(ids), User.active.is_(True))
    return len({row[0] for row in via_access.all()} | {row[0] for row in via_default.all()})


def seats_available(company_id, pending: int = 0) -> Optional[int]:
    limit = seat_limit(company_id)
    if limit is None:
        return None
    return limit - seats_used(company_id) - int(pending or 0)


def check_seat_capacity(company_id, adding: int = 1, pending: int = 0):
    left = seats_available(company_id, pending=pending)
    if left is not None and left < adding:
        raise PlanLimitReached("seats", f"Team seat limit reached ({seat_limit(company_id)}). "
                               "Add seats or upgrade your plan before adding more people.",
                               limit=seat_limit(company_id))


# ── Contacts ─────────────────────────────────────────────────────────────────

def contacts_used(company_id) -> int:
    from models import Contact
    ids = account_company_ids(company_id)
    return (Contact.query
            .filter(Contact.company_id.in_(ids), Contact.is_active.is_(True), Contact.merged_into_contact_id.is_(None))
            .count())


def check_contact_capacity(company_id, adding: int = 1):
    r = resolve(company_id)
    if r is None or r.contacts is None or r.contact_overage:
        return
    if contacts_used(company_id) + adding > r.contacts:
        if r.is_free:
            msg = f"The free plan includes up to {r.contacts:,} contacts. Choose a plan to add more."
        else:
            msg = (f"Your {r.plan.name if r.plan else 'current'} plan includes up to {r.contacts:,} contacts. "
                   "Upgrade your plan to add more.")
        raise PlanLimitReached("contacts", msg, limit=r.contacts)


# ── Workspaces ───────────────────────────────────────────────────────────────

def workspace_capacity(company_id) -> Optional[int]:
    """Workspaces still available on the account (None = unlimited)."""
    r = resolve(company_id)
    if r is None or r.workspaces is None:
        return None
    if not r.has("multi_workspace"):
        return 0
    return max(0, r.workspaces - len(account_company_ids(company_id)))


def apply_new_workspace_policy(company, creator, parent_company=None) -> bool:
    """Set the plan policy for a workspace created by a non-admin.

    Platform admins create managed (unrestricted) workspaces. Anyone else gets
    the free plan, unless they create it from a paying Business/Agency
    workspace they own that has workspace capacity left: then it is linked to
    that account and shares its plan. A second workspace can never be used to
    step around the first one's plan. Call after the company has an id.
    Returns True when a self-serve (free or linked) policy was applied.
    """
    if creator is not None and getattr(creator, "is_admin", False):
        return False
    from models import CompanyPlanPolicy
    linked_to = None
    if parent_company is not None and creator is not None:
        role = creator.get_company_role(parent_company.id) if hasattr(creator, "get_company_role") else None
        if role in ("owner", "admin") and (workspace_capacity(parent_company.id) or 0) > 0:
            parent_res = resolve(parent_company.id)
            linked_to = parent_res.account_root_id or parent_company.id
    policy = db.session.get(CompanyPlanPolicy, company.id)
    if policy is None:
        policy = CompanyPlanPolicy(company_id=company.id)
        db.session.add(policy)
    if linked_to:
        policy.plan_source = "linked"
        policy.billing_parent_company_id = linked_to
        company.subscription_tier = company.billing_tier = "linked"
        company.billing_status = "none"
        company.max_team_members = None   # counted across the account
        return True
    policy.plan_source = "self_serve"
    company.subscription_tier = "free"
    company.billing_tier = "free"
    company.billing_status = "none"
    company.max_team_members = FREE_PLAN_MAX_SEATS
    return True


# ── Usage allowances (third-party consumption) ───────────────────────────────

def _period(now=None) -> str:
    return (now or datetime.utcnow()).strftime("%Y-%m")


def usage_this_period(company_id, metric: str, now=None) -> int:
    from sqlalchemy.exc import SQLAlchemyError
    from models import TenantUsageCounter
    try:
        with db.session.begin_nested():
            row = TenantUsageCounter.query.filter_by(company_id=int(company_id), metric=metric,
                                                     period=_period(now)).first()
        return int(row.quantity) if row else 0
    except SQLAlchemyError:
        logger.error("tenant_usage_counter unavailable; usage reads as 0")
        return 0


def _bump(company_id, metric, quantity=0, blocked=0, now=None, commit=True):
    from sqlalchemy.exc import SQLAlchemyError
    from models import TenantUsageCounter
    try:
        with db.session.begin_nested():
            row = TenantUsageCounter.query.filter_by(company_id=int(company_id), metric=metric,
                                                     period=_period(now)).with_for_update().first()
            if row is None:
                row = TenantUsageCounter(company_id=int(company_id), metric=metric, period=_period(now),
                                         quantity=0, blocked_count=0)
                db.session.add(row)
            row.quantity = int(row.quantity or 0) + int(quantity)
            row.blocked_count = int(row.blocked_count or 0) + int(blocked)
            row.updated_at = datetime.utcnow()
        # Usage must persist even if the surrounding request later rolls back
        # (a refused AI call, an error page). The AI gate runs at the start of
        # a request; tracking-only callers inside other work pass commit=False.
        if commit:
            db.session.commit()
    except SQLAlchemyError:
        # The savepoint already rolled back only its own work.
        logger.error("tenant_usage_counter unavailable; usage for %s/%s not recorded", company_id, metric)


def record_usage(company_id, metric: str, quantity: int = 1, now=None, commit=True):
    """Track third-party consumption. Always recorded, including owner tenants.

    ``commit=False`` leaves the row in the caller's transaction (use inside
    loops or larger units of work).
    """
    if not company_id or metric not in catalog.USAGE_METRICS or quantity <= 0:
        return
    _bump(company_id, metric, quantity=quantity, now=now, commit=commit)


def check_usage_allowance(company_id, metric: str, adding: int = 1, now=None):
    """Raise PlanLimitReached when ``adding`` would exceed the monthly allowance."""
    r = resolve(company_id)
    if r is None:
        return
    limit = r.allowance(metric)
    if limit is None:
        return
    if usage_this_period(company_id, metric, now=now) + adding > limit:
        _bump(company_id, metric, blocked=1, now=now)
        label = catalog.USAGE_METRICS.get(metric, metric)
        raise PlanLimitReached(f"usage:{metric}",
                               f"Your plan's monthly allowance for {label.lower()} ({limit:,}) is used up. "
                               "It resets next month, or upgrade your plan.", limit=limit)


def consume_usage(company_id, metric: str, quantity: int = 1, now=None):
    """Check the allowance, then record the usage."""
    check_usage_allowance(company_id, metric, adding=quantity, now=now)
    record_usage(company_id, metric, quantity=quantity, now=now)


# ── AI gate ──────────────────────────────────────────────────────────────────

def _request_company_id():
    from flask import has_request_context
    if not has_request_context():
        return None
    from flask_login import current_user
    if not getattr(current_user, "is_authenticated", False):
        return None
    try:
        from services.tenant_context import resolve_active_company
        company = resolve_active_company(current_user)
    except Exception:
        company = None
    return getattr(company, "id", None) or getattr(current_user, "default_company_id", None)


def require_ai_entitlement(company_id=None):
    """Gate AI by plan feature and monthly AI allowance; counts the request.

    With no ``company_id`` the signed-in user's workspace is used; background
    jobs without a request context are not gated here.
    """
    company_id = company_id or _request_company_id()
    if not company_id:
        return
    r = resolve(company_id)
    if r is not None and not r.has("ai"):
        if r.is_free:
            raise PlanLimitReached("ai", "AI features are included in paid plans. Choose a plan to use them.")
        raise PlanLimitReached("ai", "AI features are included from the Professional plan. Upgrade to use them.")
    consume_usage(company_id, "ai_requests", 1)


def plan_limit_response(exc: PlanLimitReached):
    """Error handler body: JSON 402 for API callers, a redirect to billing otherwise."""
    from flask import flash, jsonify, redirect, request
    wants_json = request.path.startswith("/api/") or (
        request.accept_mimetypes.accept_json and not request.accept_mimetypes.accept_html
    )
    db.session.rollback()
    if wants_json:
        return jsonify({
            "success": False, "error": str(exc), "code": "PLAN_LIMIT",
            "feature": exc.feature, "limit": exc.limit, "billing_url": "/app/billing",
        }), 402
    flash(str(exc), "warning")
    return redirect("/app/billing")
