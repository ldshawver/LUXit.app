"""What the current workspace is entitled to, in one read model (M7).

Shared by the web app and LUXit Phone so both show the same plan, limits and
feature switches. It reads the existing sources of truth and decides
nothing on its own: plan (``entitlements``), seats (``invitations``),
contact allowance (``stripe_billing``), phone/SMS module (``license_service``).
"""
from __future__ import annotations

import os

from extensions import db


def _contacts_used(company_id):
    from models import Contact
    return (Contact.query
            .filter(Contact.company_id == company_id, Contact.is_active.is_(True),
                    Contact.merged_into_contact_id.is_(None))
            .count())


def _plan_source(company_id):
    from sqlalchemy.exc import SQLAlchemyError
    from models import CompanyPlanPolicy
    try:
        with db.session.begin_nested():
            policy = db.session.get(CompanyPlanPolicy, company_id)
    except SQLAlchemyError:
        return "managed"
    return policy.plan_source if policy else "managed"


def account_status(company, user):
    from saas_mgmt import _user_can_manage_billing
    from services import entitlements, invitations
    from services.license_service import PHONE_PWA_FEATURE, license_status_details
    from services.stripe_billing import compute_contacts_overage, included_contacts_for_tier

    resolved = entitlements.resolve(company.id)
    free = resolved.is_free
    source = _plan_source(company.id)
    tier = company.billing_tier or company.subscription_tier

    pending = len(invitations.pending_invitations(company.id))
    members = entitlements.seats_used(company.id)
    seat_limit = resolved.seats

    used = entitlements.contacts_used(company.id)
    contact_limit = resolved.contacts
    overage = compute_contacts_overage(used, contact_limit) if resolved.contact_overage else 0
    usage = {m: {"used": entitlements.usage_this_period(company.id, m), "allowance": resolved.allowance(m)}
             for m in ("ai_requests", "sms_segments", "voice_minutes", "email_sends")}

    phone = license_status_details(company.id, PHONE_PWA_FEATURE)
    access = user.get_company_access(company.id) if user is not None else None
    return {
        "workspace": {"id": company.id, "name": company.name},
        "role": "platform_admin" if getattr(user, "is_admin", False) and access is None else getattr(access, "role", None),
        "plan": {
            "source": source,
            "tier": "free" if free else tier,
            "plan_id": resolved.plan_id,
            "plan_name": resolved.plan.name if resolved.plan else None,
            "entitlement_source": resolved.source,
            "workspaces": {"limit": resolved.workspaces,
                           "used": len(entitlements.account_company_ids(company.id))},
            "billing_status": company.billing_status,
            "free": free,
            "grace_period_ends_at": company.grace_period_ends_at.isoformat() if company.grace_period_ends_at else None,
        },
        "seats": {"members": members, "pending_invites": pending, "used": members + pending, "limit": seat_limit},
        "contacts": {"used": used, "limit": contact_limit, "overage": overage,
                     "metered": bool(company.stripe_contact_usage_subscription_item_id)},
        "features": {
            "crm": True,
            "ask_luxit": True,
            "automations": True,
            "ai": resolved.has("ai"),
            "plan_features": sorted(resolved.features),
            "phone_sms": {"allowed": phone["allowed"], "status": phone["status"], "warning": phone["warning"]},
            "tenant_email_send": os.environ.get("LUXIT_TENANT_EMAIL_SEND_ENABLED", "").lower() in ("1", "true", "yes"),
        },
        "usage": usage,
        "can_manage_billing": _user_can_manage_billing(user, company),
        "billing_url": "/app/billing",
    }
