"""Canonical active-tenant resolution shared by desktop, PWA, and license APIs.

Before this module the desktop app (``user.get_default_company()`` /
``default_company_id``) and the PWA (``UserCompanyAccess.is_default`` first)
resolved the active company differently. ``/companies/switch/<id>`` only
updates ``default_company_id``, so after switching tenants on desktop the PWA
kept evaluating licenses — and loading data — for the old tenant.

Resolution order (first match wins):
  1. ``user.default_company_id`` — the tenant the user last switched to — but
     only when the user still holds active access to it (or is a platform admin).
  2. The user's ``is_default`` active access row.
  3. Any active access row.
  4. Platform admins only: the first active company (unchanged legacy fallback).
"""
from __future__ import annotations

import logging

from extensions import db

logger = logging.getLogger(__name__)


def _active_access(user_id, company_id):
    from models import UserCompanyAccess
    acc = UserCompanyAccess.query.filter_by(user_id=user_id, company_id=company_id).first()
    if acc is None or getattr(acc, "is_active", True) is False:
        return None
    return acc


def resolve_active_company(user):
    """Return the user's active Company, or None. Never crosses tenant boundaries."""
    if user is None or not getattr(user, "id", None):
        return None
    from models import Company, UserCompanyAccess

    default_id = getattr(user, "default_company_id", None)
    if default_id:
        company = db.session.get(Company, default_id)
        if company is not None and (getattr(user, "is_admin", False) or _active_access(user.id, company.id)):
            return company

    for filters in ({"is_default": True}, {}):
        rows = UserCompanyAccess.query.filter_by(user_id=user.id, **filters).order_by(UserCompanyAccess.id).all()
        for acc in rows:
            if getattr(acc, "is_active", True) is False:
                continue
            company = db.session.get(Company, acc.company_id)
            if company is not None:
                return company

    if getattr(user, "is_admin", False):
        return Company.query.filter_by(is_active=True).order_by(Company.id).first()
    return None
