"""Tenant-aware Marketing Hub APIs and helpers.

This module intentionally keeps provider operations fail-safe: missing Twilio or
social credentials produce structured 4xx/200 responses instead of page-level
500s, while all persistence is tenant scoped by company_id.
"""
from __future__ import annotations

import os
from datetime import datetime

from flask import Blueprint, jsonify, request, current_app
from flask_login import current_user, login_required
from sqlalchemy import or_

from extensions import db, csrf
from models import (
    Campaign, Company, Contact, SMSCampaign, SMSRecipient,
    MarketingAuditLog, SMSAutoReplyRule, SMSKeywordRule, SocialPost, TwilioAccount, user_company,
)
from services.contact_consent import has_explicit_email_opt_out, has_sms_opt_out, suppression_badges

marketing_api_bp = Blueprint("marketing_api", __name__, url_prefix="/api/marketing")

SMS_STATUSES = {"draft", "scheduled", "sending", "sent", "paused", "canceled", "failed"}
HELP_KEYWORDS = {"HELP"}
STOP_KEYWORDS = {"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT"}
START_KEYWORDS = {"START", "UNSTOP"}


def tenant_id() -> int | None:
    cid = getattr(current_user, "default_company_id", None)
    if cid:
        return cid
    row = db.session.query(Company.id).join(
        user_company, Company.id == user_company.c.company_id
    ).filter(user_company.c.user_id == current_user.id).first()
    return row[0] if row else None


def _json_error(message: str, status: int = 400, **extra):
    payload = {"success": False, "error": message}
    payload.update(extra)
    return jsonify(payload), status


def _twilio_ready(company_id: int | None) -> tuple[bool, list[str], TwilioAccount | None]:
    if not company_id:
        return False, ["company_id"], None
    account = TwilioAccount.query.filter_by(company_id=company_id, is_active=True).first()
    if account and account.is_configured:
        return True, [], account
    missing = []
    for key in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN"):
        if not os.environ.get(key):
            missing.append(key)
    if not (os.environ.get("TWILIO_PHONE_NUMBER") or os.environ.get("TWILIO_FROM_NUMBER")):
        missing.append("TWILIO_PHONE_NUMBER")
    return not missing, missing, None


def _append_stop_language(message: str) -> str:
    body = (message or "").strip()
    if "STOP" not in body.upper():
        body = f"{body} Reply STOP to opt out.".strip()
    return body


def _contact_has_sms_consent(contact: Contact) -> bool:
    if marketing_skip_reason(contact, "sms") if "marketing_skip_reason" in globals() else False:
        return False
    if not contact.phone or not contact.is_active or not contact.is_subscribed:
        return False
    tags = (contact.tags or "").lower()
    if "sms_opt_out" in tags or "blocked" in tags or "invalid_phone" in tags:
        return False
    # If explicit consent tags are used, require them; otherwise honor legacy subscribed contacts.
    consent_markers = ("sms_consent", "sms_opt_in", "text_ok")
    return any(marker in tags for marker in consent_markers) or "no_sms" not in tags


def _audience_query(company_id: int, segment: str | None = None):
    q = Contact.query.filter_by(company_id=company_id, is_active=True)
    if segment:
        q = q.filter(or_(Contact.segment == segment, Contact.tags.ilike(f"%{segment}%")))
    return q


def _serialize_sms(c: SMSCampaign):
    rec = list(c.recipients) if hasattr(c, "recipients") else []
    counts = {
        "recipients_selected": len(rec),
        "queued": 0,
        "sent": 0,
        "delivered": 0,
        "failed": 0,
        "replied": 0,
        "opted_out": 0,
        "clicks": 0,
        "pending": 0,
        "skipped": 0,
        "sending": 0,
    }
    attempted = False
    for r in rec:
        status = (r.status or "").lower()
        if status in counts:
            counts[status] += 1
        if status not in ("", "pending") or r.provider_message_sid or r.sent_at:
            attempted = True
    audience = c.audience_filter or {}
    return {"id": c.id, "name": c.name, "message": c.message, "status": c.status or "draft",
            "objective": c.objective, "segment": c.segment,
            "selected_tag_ids": list(c.selected_tag_ids or audience.get("selected_tag_ids") or []),
            "campaign_purpose": audience.get("campaign_purpose") or "promotional",
            "from_phone_number_id": c.from_phone_number_id, "from_phone_number": c.from_phone_number,
            "media_urls": list(c.media_urls or []),
            "scheduled_at": c.scheduled_at.isoformat() if c.scheduled_at else None,
            "scheduled_timezone": c.scheduled_timezone,
            "editable": (c.status or "draft") in EDITABLE_SMS_STATUSES and not attempted,
            "metrics": counts}


@marketing_api_bp.get("/campaigns")
@login_required
def api_campaigns():
    cid = tenant_id()
    if not cid:
        return jsonify({"success": True, "campaigns": []})
    ctype = request.args.get("type")
    status = request.args.get("status")
    items = []
    if ctype in (None, "email"):
        q = Campaign.query.filter_by(company_id=cid)
        if status:
            q = q.filter_by(status=status)
        items.extend({"id": c.id, "type": "email", "name": c.name, "status": c.status or "draft"} for c in q.all())
    if ctype in (None, "sms"):
        q = SMSCampaign.query.filter_by(company_id=cid)
        if status:
            q = q.filter_by(status=status)
        items.extend(dict(_serialize_sms(c), type="sms") for c in q.all())
    if ctype in (None, "social"):
        q = SocialPost.query.filter_by(company_id=cid)
        if status:
            q = q.filter_by(status=status)
        items.extend({"id": p.id, "type": "social", "name": (p.content or "Social post")[:80], "status": p.status or "draft"} for p in q.all())
    return jsonify({"success": True, "campaigns": items})


@marketing_api_bp.post("/campaigns")
@login_required
def api_create_campaign():
    data = request.get_json(silent=True) or request.form
    cid = tenant_id()
    if not cid:
        return _json_error("tenant/company is required", 400)
    status = data.get("status") or "draft"
    if status not in EMAIL_CLIENT_STATUSES:
        return _json_error("status must be draft or scheduled", 400, code="bad_status")
    campaign = Campaign(company_id=cid, name=data.get("name") or "Untitled Campaign", subject=data.get("subject"),
                        status=status, created_by_user_id=current_user.id)
    err = _apply_email_fields(campaign, data)
    if err:
        return err
    db.session.add(campaign)
    db.session.commit()
    return jsonify({"success": True, "campaign": {"id": campaign.id, "name": campaign.name, "status": campaign.status}}), 201


# Statuses a client may set directly. Delivery statuses (queued, sending,
# sent, partial, failed) are set only by the delivery code.
EMAIL_CLIENT_STATUSES = {"draft", "scheduled", "archived"}
EMAIL_EDITABLE_STATUSES = {"draft", "scheduled", "paused", "failed_preflight", None}
_EMAIL_FIELD_LIMITS = {"subject": 500, "from_name": 120, "reply_to": 255, "audience_segment": 100,
                       "html_body": 500_000, "text_body": 200_000}


def _apply_email_fields(c, data):
    """Copy email content fields from a request, with size and format checks."""
    import re as _re
    for field, limit in _EMAIL_FIELD_LIMITS.items():
        if field in data:
            value = data[field]
            if value is not None and (not isinstance(value, str) or len(value) > limit):
                return _json_error(f"{field} must be text of at most {limit} characters", 400, code="bad_field")
            setattr(c, field, value.strip() if isinstance(value, str) and field != "html_body" else value)
    if getattr(c, "reply_to", None) and not _re.fullmatch(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+", c.reply_to):
        return _json_error("reply_to must be an email address", 400, code="bad_reply_to")
    if "scheduled_at" in data:
        raw = data["scheduled_at"]
        try:
            c.scheduled_at = datetime.fromisoformat(raw.replace("Z", "+00:00")).replace(tzinfo=None) if raw else None
        except (AttributeError, ValueError):
            return _json_error("scheduled_at must be an ISO 8601 UTC timestamp", 400, code="bad_scheduled_at")
    return None


def _email_campaign_json(c):
    return {"id": c.id, "name": c.name, "subject": c.subject, "status": c.status or "draft",
            "status_reason": c.status_reason, "from_name": c.from_name, "reply_to": c.reply_to,
            "audience_segment": c.audience_segment, "html_body": c.html_body, "text_body": c.text_body,
            "scheduled_at": c.scheduled_at.isoformat() if c.scheduled_at else None,
            "editable": c.status in EMAIL_EDITABLE_STATUSES}


@marketing_api_bp.get("/campaigns/<int:campaign_id>")
@login_required
def api_campaign_detail(campaign_id):
    c = Campaign.query.filter_by(id=campaign_id, company_id=tenant_id()).first_or_404()
    return jsonify({"success": True, "campaign": _email_campaign_json(c)})


@marketing_api_bp.put("/campaigns/<int:campaign_id>")
@login_required
def api_update_campaign(campaign_id):
    c = Campaign.query.filter_by(id=campaign_id, company_id=tenant_id()).first_or_404()
    err = _require_edit(c.company_id)
    if err:
        return err
    data = request.get_json(silent=True) or {}
    if c.status not in EMAIL_EDITABLE_STATUSES and set(data) - {"name"}:
        return _json_error(f"A campaign that is {c.status} can't be edited.", 409, code="not_editable")
    if "status" in data and data["status"] not in EMAIL_CLIENT_STATUSES:
        return _json_error("status must be draft, scheduled or archived", 400, code="bad_status")
    if "name" in data:
        c.name = data["name"]
    if "status" in data:
        c.status = data["status"]
    err = _apply_email_fields(c, data)
    if err:
        db.session.rollback()
        return err
    db.session.commit()
    return jsonify({"success": True, "campaign": _email_campaign_json(c)})


@marketing_api_bp.post("/campaigns/<int:campaign_id>/archive")
@login_required
def api_archive_campaign(campaign_id):
    c = Campaign.query.filter_by(id=campaign_id, company_id=tenant_id()).first_or_404()
    c.status = "archived"
    db.session.commit()
    return jsonify({"success": True})


@marketing_api_bp.post("/campaigns/<int:campaign_id>/duplicate")
@login_required
def api_duplicate_campaign(campaign_id):
    c = Campaign.query.filter_by(id=campaign_id, company_id=tenant_id()).first_or_404()
    dup = Campaign(company_id=c.company_id, name=f"{c.name} Copy", subject=c.subject, status="draft",
                   html_body=c.html_body, text_body=c.text_body, from_name=c.from_name, reply_to=c.reply_to,
                   audience_segment=c.audience_segment, created_by_user_id=current_user.id)
    db.session.add(dup)
    db.session.commit()
    return jsonify({"success": True, "campaign": {"id": dup.id}})


@marketing_api_bp.get("/sms-senders")
@login_required
def api_sms_senders():
    from services.phone_line_service import PhoneLineService
    from services.phone_normalization import format_phone_display
    lines = PhoneLineService.campaign_sender_options(tenant_id())
    return jsonify({"success": True, "senders": [
        {"id": line.id, "phone_number": line.phone_number, "display": (f"{line.phone_number[2:5]}-{line.phone_number[5:8]}-{line.phone_number[8:]}" if line.phone_number.startswith("+1") and len(line.phone_number) == 12 else format_phone_display(line.phone_number)),
         "friendly_name": line.friendly_name} for line in lines
    ]})


@marketing_api_bp.get("/sms-campaigns")
@login_required
def api_sms_list():
    cid = tenant_id()
    err = _sms_read_error(cid)
    if err:
        return err
    items = SMSCampaign.query.filter_by(company_id=cid).order_by(SMSCampaign.created_at.desc()).all() if cid else []
    return jsonify({"success": True, "campaigns": [_serialize_sms(c) for c in items]})


from services.sms_campaign_workflow import (  # noqa: E402  shared rules for API + HTML routes
    EDITABLE_STATUSES as EDITABLE_SMS_STATUSES, CampaignWorkflowError, audience_summary as _audience_summary,
)


def _workflow_error(exc: CampaignWorkflowError, campaign_id=None, step=None):
    db.session.rollback()
    from services.product_events import record_failure
    record_failure(company_id=tenant_id(), user_id=getattr(current_user, "id", None), entity_type="sms_campaign",
                   entity_id=campaign_id, code=exc.code, status=exc.status, step=step or request.endpoint)
    extra = {"code": exc.code}
    if exc.counts is not None:
        extra["counts"] = _audience_summary(exc.counts)
    return _json_error(exc.message, exc.status, **extra)


def _sms_read_error(cid):
    """Viewers may read campaigns; inbox-only/staff roles may not."""
    if not cid:
        return None
    if current_user.can_edit_company(cid):
        return None
    from services.comms_permissions import normalize_role
    if current_user.get_company_access(cid) and normalize_role(current_user.get_company_role(cid)) == "viewer":
        return None
    return _json_error("You do not have access to SMS campaigns in this workspace.", 403, code="role_required")


@marketing_api_bp.post("/sms-campaigns")
@login_required
def api_sms_create():
    from services.sms_campaign_workflow import create_campaign
    data = request.get_json(silent=True) or request.form
    cid = tenant_id()
    if not cid:
        return _json_error("tenant/company is required")
    try:
        c = create_campaign(cid, current_user, data, ensure_opt_out=_append_stop_language)
    except CampaignWorkflowError as exc:
        return _workflow_error(exc)
    db.session.commit()
    return jsonify({"success": True, "campaign": _serialize_sms(c)}), 201


@marketing_api_bp.get("/sms-campaigns/<int:cid>")
@login_required
def api_sms_detail(cid):
    err = _sms_read_error(tenant_id())
    if err:
        return err
    c = SMSCampaign.query.filter_by(id=cid, company_id=tenant_id()).first_or_404()
    return jsonify({"success": True, "campaign": _serialize_sms(c)})


@marketing_api_bp.put("/sms-campaigns/<int:cid>")
@login_required
def api_sms_update(cid):
    """Edit message, sender, audience, purpose, schedule and media of a draft,
    scheduled or paused campaign. 409 once sending has begun."""
    from services.sms_campaign_workflow import update_campaign
    c = SMSCampaign.query.filter_by(id=cid, company_id=tenant_id()).first_or_404()
    data = request.get_json(silent=True) or {}
    try:
        counts = update_campaign(c, current_user, data, ensure_opt_out=_append_stop_language)
    except CampaignWorkflowError as exc:
        return _workflow_error(exc, cid, "update")
    db.session.commit()
    payload = {"success": True, "campaign": _serialize_sms(c)}
    if counts is not None:
        payload["audience"] = _audience_summary(counts)
    return jsonify(payload)


@marketing_api_bp.post("/sms-campaigns/<int:cid>/preview")
@login_required
def api_sms_preview(cid):
    tid = tenant_id()
    err = _sms_read_error(tid)
    if err:
        return err
    c = SMSCampaign.query.filter_by(id=cid, company_id=tid).first_or_404()
    from services.contact_audience import resolve_sms_campaign_recipients
    result = resolve_sms_campaign_recipients(c)
    counts = result["counts"]
    return jsonify({"success": True, **counts, "recipients_selected": counts["eligible_recipients"],
                    "excluded": counts["matching_contacts"] - counts["eligible_recipients"],
                    "recipients": [{"id": contact.id, "phone": phone} for contact, phone in result["recipients"][:25]]})


@marketing_api_bp.post("/sms-campaigns/<int:cid>/schedule")
@login_required
def api_sms_schedule(cid):
    """Fails closed: no message, audience, authorized sender or eligible
    recipient (or a past time) means nothing is scheduled."""
    from services.sms_campaign_workflow import schedule_campaign
    c = SMSCampaign.query.filter_by(id=cid, company_id=tenant_id()).first_or_404()
    data = request.get_json(silent=True) or {}
    try:
        counts = schedule_campaign(c, current_user, when=data.get("scheduled_at"),
                                   timezone_name=data.get("timezone"), sender_id=data.get("from_phone_number_id"))
    except CampaignWorkflowError as exc:
        return _workflow_error(exc, cid, "schedule")
    db.session.commit()
    return jsonify({"success": True, "campaign": _serialize_sms(c), "audience": _audience_summary(counts)})


@marketing_api_bp.post("/sms-campaigns/<int:cid>/send")
@login_required
def api_sms_send(cid):
    """Send now through the canonical SMSService path (sender authorization,
    send-time STOP re-check, single claim per recipient, full batching)."""
    from services.sms_campaign_workflow import prepare_send_now
    from services.sms_service import SMSService
    tid = tenant_id()
    c = SMSCampaign.query.filter_by(id=cid, company_id=tid).first_or_404()
    data = request.get_json(silent=True) or {}
    try:
        prepare_send_now(c, current_user, sender_id=data.get("from_phone_number_id"))
    except CampaignWorkflowError as exc:
        return _workflow_error(exc, cid, "send")
    db.session.commit()
    from services.campaign_dispatch import worker_mode
    if worker_mode():
        result = SMSService.enqueue_campaign_send(c.id, user=current_user)
        if result.get("status_code") in (402, 403, 404, 409):
            return _json_error(result.get("error"), result["status_code"], code="send_refused")
        db.session.add(MarketingAuditLog(company_id=c.company_id, created_by_user_id=current_user.id,
                                         entity_type="sms_campaign", entity_id=c.id, action="sms_campaign_queued",
                                         details={"mode": "worker"}))
        db.session.commit()
        return jsonify({"success": True, "queued": True, "campaign_id": c.id, "status": "queued"}), 202
    result = SMSService.send_campaign(c.id, user=current_user)
    if result.get("status_code") in (402, 403, 404, 409):
        return _json_error(result.get("error"), result["status_code"], code="send_refused")
    summary = {k: result.get(k) for k in ("sent", "failed", "skipped", "total")}
    db.session.add(MarketingAuditLog(company_id=c.company_id, created_by_user_id=current_user.id,
                                     entity_type="sms_campaign", entity_id=c.id, action="sms_campaign_sent",
                                     details=summary))
    db.session.commit()
    db.session.refresh(c)
    return jsonify({"success": bool(result.get("success")), "campaign": _serialize_sms(c), "result": summary})


@marketing_api_bp.post("/sms-campaigns/<int:cid>/pause")
@login_required
def api_sms_pause(cid):
    from services.sms_campaign_workflow import require_edit
    tid = tenant_id()
    c = SMSCampaign.query.filter_by(id=cid, company_id=tid).first_or_404()
    try:
        require_edit(current_user, tid)
    except CampaignWorkflowError as exc:
        return _workflow_error(exc)
    if c.status not in {"scheduled", "queued", "sending"}:
        return _json_error(f"A {c.status or 'draft'} campaign cannot be paused.", 409, code="invalid_status_change")
    c.status = "paused"
    _audit(tid, "sms_campaign_paused", "sms_campaign", c.id, {})
    db.session.commit()
    return jsonify({"success": True})


@marketing_api_bp.post("/sms-campaigns/<int:cid>/cancel")
@login_required
def api_sms_cancel(cid):
    from services.sms_campaign_workflow import require_edit
    tid = tenant_id()
    c = SMSCampaign.query.filter_by(id=cid, company_id=tid).first_or_404()
    try:
        require_edit(current_user, tid)
    except CampaignWorkflowError as exc:
        return _workflow_error(exc)
    if c.status in {"sent", "completed", "canceled"}:
        return _json_error(f"A {c.status} campaign cannot be canceled.", 409, code="invalid_status_change")
    c.status = "canceled"
    c.canceled_at = datetime.utcnow()
    _audit(tid, "sms_campaign_canceled", "sms_campaign", c.id, {})
    db.session.commit()
    return jsonify({"success": True})


@marketing_api_bp.get("/sms-campaigns/<int:cid>/analytics")
@login_required
def api_sms_analytics(cid):
    c = SMSCampaign.query.filter_by(id=cid, company_id=tenant_id()).first_or_404()
    from services.contact_audience import resolve_sms_campaign_recipients
    analytics = _serialize_sms(c)["metrics"]
    analytics["audience"] = resolve_sms_campaign_recipients(c)["counts"]
    return jsonify({"success": True, "analytics": analytics})


def _contact_duplicate_json(contact: Contact):
    return {
        "id": contact.id,
        "name": contact.name or f"{contact.first_name or ''} {contact.last_name or ''}".strip(),
        "first_name": contact.first_name,
        "last_name": contact.last_name,
        "company": contact.company,
        "email": contact.email,
        "phone": contact.phone,
        "normalized_phone": contact.normalized_phone,
        "tags": contact.tags,
        "source_channel": getattr(contact, "source_channel", None),
        "source_phone_number": getattr(contact, "source_phone_number", None),
        "sms_opted_out": bool(contact.sms_opted_out or contact.do_not_sms or contact.sms_opt_out_at),
        "email_unsubscribed": bool(contact.email_unsubscribed or contact.do_not_email),
        "created_at": contact.created_at.isoformat() if contact.created_at else None,
    }


@marketing_api_bp.get("/contacts/duplicates")
@login_required
def api_contact_duplicates():
    cid = tenant_id()
    if not cid:
        return _json_error("tenant/company is required", 400)
    from services.contact_dedupe import find_duplicate_contacts
    groups = []
    for group in find_duplicate_contacts(cid):
        groups.append({
            "match_key": group["match_key"],
            "contact_ids": group["contact_ids"],
            "contacts": [_contact_duplicate_json(c) for c in group["contacts"]],
        })
    return jsonify({"success": True, "duplicate_groups": groups, "count": len(groups)})


@marketing_api_bp.post("/contacts/duplicates/merge")
@login_required
def api_contact_duplicates_merge():
    cid = tenant_id()
    if not cid:
        return _json_error("tenant/company is required", 400)
    data = request.get_json(silent=True) or {}
    primary_id = data.get("primary_contact_id")
    duplicate_ids = data.get("duplicate_contact_ids") or []
    if not primary_id or not duplicate_ids:
        return _json_error("primary_contact_id and duplicate_contact_ids are required", 400)
    from services.contact_dedupe import merge_contacts
    try:
        result = merge_contacts(
            int(primary_id),
            [int(x) for x in duplicate_ids],
            actor_user_id=current_user.id,
            company_id=cid,
        )
    except ValueError as exc:
        return _json_error(str(exc), 400)
    return jsonify({"success": True, "merge": result})


@marketing_api_bp.get("/sms-keywords")
@login_required
def api_keywords_get():
    rules = SMSKeywordRule.query.filter_by(company_id=tenant_id()).order_by(SMSKeywordRule.priority.asc(), SMSKeywordRule.id.asc()).all()
    return jsonify({"success": True, "rules": [_keyword_json(r) for r in rules]})

@marketing_api_bp.post("/sms-keywords")
@login_required
def api_keywords_post():
    data = request.get_json(silent=True) or {}
    cid = tenant_id()
    if not cid:
        return _json_error("tenant/company is required")
    rule = SMSKeywordRule(
        company_id=cid,
        campaign_id=data.get("campaign_id"),
        keyword=(data.get("keyword") or "").strip().upper(),
        match_type=data.get("match_type") or "exact",
        reply_message=data.get("reply_message") or data.get("message"),
        priority=int(data.get("priority") or 100),
        is_active=bool(data.get("is_active", data.get("active", True))),
        business_hours_only=bool(data.get("business_hours_only", False)),
        after_hours_message=data.get("after_hours_message"),
        tag_to_add=data.get("tag_to_add"),
        segment_to_add=data.get("segment_to_add"),
        notify_admin=bool(data.get("notify_admin", False)),
        created_by_user_id=current_user.id,
    )
    if not rule.keyword:
        return _json_error("keyword is required")
    db.session.add(rule)
    db.session.flush()
    _audit_log(cid, "sms_keyword_rule", rule.id, "sms_keyword_rule_create", {"keyword": rule.keyword})
    db.session.commit()
    return jsonify({"success": True, "rule": _keyword_json(rule)}), 201

@marketing_api_bp.put("/sms-keywords/<int:rid>")
@login_required
def api_keywords_put(rid):
    data = request.get_json(silent=True) or {}
    rule = SMSKeywordRule.query.filter_by(id=rid, company_id=tenant_id()).first()
    if not rule:
        return _json_error("rule not found", 404)
    for field in ("campaign_id", "keyword", "match_type", "reply_message", "priority", "business_hours_only", "after_hours_message", "tag_to_add", "segment_to_add", "notify_admin"):
        if field in data:
            setattr(rule, field, data[field])
    if "active" in data or "is_active" in data:
        rule.is_active = bool(data.get("is_active", data.get("active")))
    _audit_log(rule.company_id, "sms_keyword_rule", rule.id, "sms_keyword_rule_update", {"fields": list(data.keys())})
    db.session.commit()
    return jsonify({"success": True, "rule": _keyword_json(rule)})

@marketing_api_bp.delete("/sms-keywords/<int:rid>")
@login_required
def api_keywords_delete(rid):
    rule = SMSKeywordRule.query.filter_by(id=rid, company_id=tenant_id()).first_or_404()
    db.session.delete(rule)
    db.session.commit()
    return jsonify({"success": True})

@marketing_api_bp.get("/sms-auto-replies")
@login_required
def api_auto_get():
    rules = SMSAutoReplyRule.query.filter_by(company_id=tenant_id()).order_by(SMSAutoReplyRule.id.asc()).all()
    return jsonify({"success": True, "rules": [_auto_reply_json(r) for r in rules]})

@marketing_api_bp.post("/sms-auto-replies")
@login_required
def api_auto_post():
    data = request.get_json(silent=True) or {}
    cid = tenant_id()
    if not cid:
        return _json_error("tenant/company is required")
    rule = SMSAutoReplyRule(
        company_id=cid,
        campaign_id=data.get("campaign_id"),
        name=data.get("name") or "Auto reply",
        trigger_type=data.get("trigger_type") or "inbound",
        reply_message=data.get("reply_message") or data.get("message"),
        after_hours_message=data.get("after_hours_message"),
        is_active=bool(data.get("is_active", data.get("active", True))),
        created_by_user_id=current_user.id,
    )
    db.session.add(rule)
    db.session.flush()
    _audit_log(cid, "sms_auto_reply_rule", rule.id, "sms_auto_reply_rule_create", {"name": rule.name})
    db.session.commit()
    return jsonify({"success": True, "rule": _auto_reply_json(rule)}), 201

@marketing_api_bp.put("/sms-auto-replies/<int:rid>")
@login_required
def api_auto_put(rid):
    data = request.get_json(silent=True) or {}
    rule = SMSAutoReplyRule.query.filter_by(id=rid, company_id=tenant_id()).first()
    if not rule:
        return _json_error("rule not found", 404)
    for field in ("campaign_id", "name", "trigger_type", "reply_message", "after_hours_message"):
        if field in data:
            setattr(rule, field, data[field])
    if "active" in data or "is_active" in data:
        rule.is_active = bool(data.get("is_active", data.get("active")))
    _audit_log(rule.company_id, "sms_auto_reply_rule", rule.id, "sms_auto_reply_rule_update", {"fields": list(data.keys())})
    db.session.commit()
    return jsonify({"success": True, "rule": _auto_reply_json(rule)})

@marketing_api_bp.delete("/sms-auto-replies/<int:rid>")
@login_required
def api_auto_delete(rid):
    rule = SMSAutoReplyRule.query.filter_by(id=rid, company_id=tenant_id()).first_or_404()
    _audit_log(rule.company_id, "sms_auto_reply_rule", rule.id, "sms_auto_reply_rule_delete", {"name": rule.name})
    db.session.delete(rule)
    db.session.commit()
    return jsonify({"success": True})


def _audit_log(company_id: int, entity_type: str, entity_id: int, action: str, details: dict):
    db.session.add(MarketingAuditLog(
        company_id=company_id,
        created_by_user_id=current_user.id,
        entity_type=entity_type,
        entity_id=entity_id,
        action=action,
        details=details,
    ))


@marketing_api_bp.get("/audit-logs")
@login_required
def api_audit_logs():
    cid = tenant_id()
    logs = (
        MarketingAuditLog.query
        .filter_by(company_id=cid)
        .order_by(MarketingAuditLog.created_at.desc(), MarketingAuditLog.id.desc())
        .limit(100)
        .all()
    ) if cid else []
    return jsonify({
        "success": True,
        "audit_logs": [
            {
                "id": log.id,
                "entity_type": log.entity_type,
                "entity_id": log.entity_id,
                "action": log.action,
                "details": log.details or {},
                "created_at": log.created_at.isoformat() if log.created_at else None,
            }
            for log in logs
        ],
    })


def _keyword_json(rule: SMSKeywordRule):
    return {
        "id": rule.id,
        "campaign_id": rule.campaign_id,
        "keyword": rule.keyword,
        "match_type": rule.match_type,
        "reply_message": rule.reply_message,
        "priority": rule.priority,
        "is_active": rule.is_active,
        "business_hours_only": rule.business_hours_only,
        "after_hours_message": rule.after_hours_message,
        "tag_to_add": rule.tag_to_add,
        "segment_to_add": rule.segment_to_add,
        "notify_admin": rule.notify_admin,
    }


def _auto_reply_json(rule: SMSAutoReplyRule):
    return {
        "id": rule.id,
        "campaign_id": rule.campaign_id,
        "name": rule.name,
        "trigger_type": rule.trigger_type,
        "reply_message": rule.reply_message,
        "after_hours_message": rule.after_hours_message,
        "is_active": rule.is_active,
    }


@marketing_api_bp.get("/social-campaigns")
@login_required
def api_social_list():
    cid = tenant_id()
    posts = SocialPost.query.filter_by(company_id=cid).all() if cid else []
    connected = bool(os.environ.get("TWITTER_BEARER_TOKEN") or os.environ.get("FACEBOOK_ACCESS_TOKEN") or os.environ.get("INSTAGRAM_ACCESS_TOKEN") or os.environ.get("TIKTOK_CLIENT_SECRET"))
    return jsonify({"success": True, "connected": connected, "posts": [{"id": p.id, "content": p.content, "platforms": p.platforms or ([p.platform] if p.platform else []), "status": p.status or "draft"} for p in posts]})

@marketing_api_bp.post("/social-campaigns")
@login_required
def api_social_create():
    data = request.get_json(silent=True) or {}
    cid = tenant_id()
    if not cid:
        return _json_error("tenant/company is required")
    p = SocialPost(company_id=cid, user_id=current_user.id, content=data.get("content") or data.get("caption") or "", platforms=data.get("platforms") or [], status=data.get("status") or "draft")
    db.session.add(p)
    db.session.commit()
    return jsonify({"success": True, "post": {"id": p.id, "status": p.status}}), 201

@marketing_api_bp.put("/social-campaigns/<int:pid>")
@login_required
def api_social_update(pid):
    p = SocialPost.query.filter_by(id=pid, company_id=tenant_id()).first_or_404()
    data = request.get_json(silent=True) or {}
    for f in ("content", "platforms", "status"):
        if f in data:
            setattr(p, f, data[f])
    db.session.commit()
    return jsonify({"success": True})

@marketing_api_bp.post("/social-campaigns/<int:pid>/schedule")
@login_required
def api_social_schedule(pid):
    p = SocialPost.query.filter_by(id=pid, company_id=tenant_id()).first_or_404()
    data = request.get_json(silent=True) or {}
    p.scheduled_at = datetime.fromisoformat(data.get("scheduled_at")) if data.get("scheduled_at") else datetime.utcnow()
    p.status = "scheduled"
    db.session.commit()
    return jsonify({"success": True})

@marketing_api_bp.post("/social-campaigns/<int:pid>/publish")
@login_required
def api_social_publish(pid):
    p = SocialPost.query.filter_by(id=pid, company_id=tenant_id()).first_or_404()
    return jsonify({"success": False, "error": "Social platform is not connected", "post": {"id": p.id, "status": p.status or "draft"}}), 409


def _ai_payload(kind: str, data: dict):
    objective = data.get("objective") or data.get("goal") or "Drive bookings"
    audience = data.get("audience") or data.get("segment") or "VIP customers with SMS consent"
    base = data.get("message") or "Exclusive LUX offer: book today for priority service. Reply STOP to opt out."
    variants = [base, base.replace("Exclusive", "VIP"), base.replace("book today", "reserve your spot"), base.replace("priority", "white-glove")]
    shortened = [v[:130].rstrip() + (" Reply STOP." if "STOP" not in v.upper() else "") for v in variants[:5]]
    return {
        "success": True,
        "kind": kind,
        "strategy": {
            "objective": objective,
            "message_angle": data.get("angle") or "exclusive concierge offer",
            "recommended_send_window": "Tue-Thu 10:00-16:00 local time",
            "risk_level": "medium",
        },
        "objective": objective,
        "audience_suggestions": [
            {"segment": audience, "reason": "matches the requested campaign objective"},
            {"segment": "recent leads", "reason": "high intent and likely to respond"},
            {"segment": "repeat customers", "reason": "known consented audience with stronger conversion odds"},
        ],
        "variants": [{"label": f"Variant {idx + 1}", "body": body, "segments": 1 if len(body) <= 160 else 2} for idx, body in enumerate(shortened)],
        "compliance_warnings": [
            "Confirm prior express written consent before sending.",
            "Exclude opted-out, blocked, invalid, or unverified numbers.",
            "Respect quiet hours and frequency caps.",
            "Include clear STOP opt-out language.",
        ],
        "keyword_flow": {
            "keyword": "VIP",
            "match_type": "exact",
            "reply": "You are in. A concierge will follow up shortly. Reply STOP to opt out.",
            "tag_to_add": "vip_keyword",
            "segment_to_add": "vip_keyword_segment",
        },
        "follow_ups": [
            {"delay_hours": 24, "body": "Reminder: your VIP offer is still available. Reply BOOK for concierge help or STOP to opt out."},
            {"delay_hours": 72, "body": "Last call for VIP access. Reply VIP to reserve priority service. Reply STOP to opt out."},
        ],
        "ab_test": {"split": "50/50", "success_metric": "reply_rate", "variants": ["Variant 1", "Variant 2"]},
    }

@marketing_api_bp.post("/ai/generate-campaign")
@login_required
def ai_generate_campaign(): return jsonify(_ai_payload("generate-campaign", request.get_json(silent=True) or {}))
@marketing_api_bp.post("/ai/rewrite-sms")
@login_required
def ai_rewrite_sms(): return jsonify(_ai_payload("rewrite-sms", request.get_json(silent=True) or {}))
@marketing_api_bp.post("/ai/generate-keyword-flow")
@login_required
def ai_keyword_flow(): return jsonify(_ai_payload("keyword-flow", request.get_json(silent=True) or {}))
@marketing_api_bp.post("/ai/suggest-segment")
@login_required
def ai_suggest_segment(): return jsonify(_ai_payload("suggest-segment", request.get_json(silent=True) or {}))
@marketing_api_bp.post("/ai/compliance-check")
@login_required
def ai_compliance_check(): return jsonify(_ai_payload("compliance-check", request.get_json(silent=True) or {}))

@marketing_api_bp.errorhandler(404)
def _marketing_not_found(exc):
    db.session.rollback()
    return jsonify({"success": False, "code": "not_found", "error": "Not found in this workspace."}), 404


@marketing_api_bp.errorhandler(ValueError)
def _audience_error(exc):
    from services.contact_audience import AudienceError
    if not isinstance(exc, AudienceError):
        raise exc
    return jsonify({"success": False, "code": "audience_invalid", "error": str(exc)}), 422


# Not CSRF-exempt: every route here is session-authenticated and several
# send SMS/email or merge contacts. Browser pages on base.html send the token
# automatically; nginx logs 2026-10-23..11-06 show no other callers.

# ---------------------------------------------------------------------------
# Segment management and marketing suppression APIs (/api/*)
# ---------------------------------------------------------------------------
from flask import Blueprint
from sqlalchemy.exc import IntegrityError
from models import Segment, SegmentMember, CampaignRecipient

segment_api_bp = Blueprint("segment_api", __name__, url_prefix="/api")


@segment_api_bp.errorhandler(ValueError)
def _segment_value_error(exc):
    """Audience / condition / automation-contract problems are the caller's
    input, not a server fault: answer 422 JSON and discard partial writes."""
    from services.contact_audience import AudienceError
    from services.crm_automation import AutomationContractError
    from services.segment_engine import SegmentConditionError
    codes = ((AudienceError, "audience_invalid"), (SegmentConditionError, "invalid_conditions"),
             (AutomationContractError, "invalid_automation"))
    for cls, code in codes:
        if isinstance(exc, cls):
            db.session.rollback()
            return jsonify({"success": False, "code": code, "error": str(exc)}), 422
    raise exc


# 400 is deliberately not handled here: CSRF failures are 400s and must keep
# the app-level handler's {"code": "csrf_failed"} response.
@segment_api_bp.errorhandler(404)
@segment_api_bp.errorhandler(405)
def _segment_http_error(exc):
    db.session.rollback()
    code = {404: "not_found", 405: "method_not_allowed"}.get(exc.code, "error")
    message = "Not found in this workspace." if exc.code == 404 else exc.description
    return jsonify({"success": False, "code": code, "error": message}), exc.code

SEGMENT_FIELDS = ("name", "description", "segment_type", "category", "match_mode", "triggers", "conditions", "actions", "is_dynamic", "is_active")
SKIP_REASONS = {"do_not_market", "do_not_email", "email_unsubscribed", "do_not_sms", "sms_opted_out", "missing_email", "missing_phone", "invalid_phone", "tenant_mismatch"}


def _can_edit(cid):
    return bool(cid and current_user.is_authenticated and current_user.can_edit_company(cid))


def _can_admin(cid):
    return bool(cid and current_user.is_authenticated and current_user.can_admin_company(cid))


def _require_edit(cid):
    if not _can_edit(cid):
        return _json_error("admin, manager, or editor permission is required", 403)
    return None


def _require_admin(cid):
    if not _can_admin(cid):
        return _json_error("admin permission is required", 403)
    return None


def _audit(company_id, action, entity_type, entity_id=None, details=None):
    db.session.add(MarketingAuditLog(
        company_id=company_id,
        created_by_user_id=getattr(current_user, "id", None),
        entity_type=entity_type,
        entity_id=entity_id,
        action=action,
        details=details or {},
    ))


def _segment_event(s, event, **props):
    from services.product_events import record
    record(event, company_id=s.company_id, user_id=getattr(current_user, "id", None), entity_type="segment",
           entity_id=s.id, properties=props)


def _segment_or_404(segment_id):
    return Segment.query.filter_by(id=segment_id, company_id=tenant_id()).first_or_404()


def _contact_or_404(contact_id, company_id):
    return Contact.query.filter_by(id=contact_id, company_id=company_id).first_or_404()


def _segment_json(s, include_rules=True):
    data = {
        "id": s.id, "name": s.name, "description": s.description, "segment_type": s.segment_type,
        "category": s.category, "match_mode": s.match_mode, "is_dynamic": s.is_dynamic,
        "is_active": s.is_active, "member_count": s.members.filter_by(is_excluded=False, removed_at=None).count(),
        "created_at": s.created_at.isoformat() if s.created_at else None,
        "updated_at": s.updated_at.isoformat() if s.updated_at else None,
    }
    if include_rules:
        data.update({"triggers": s.triggers or [], "conditions": s.conditions or [], "actions": s.actions or []})
    return data


def _suppression_badges(c):
    return suppression_badges(c)


def _contact_json(c, membership=None):
    from services.contact_resolver import resolve_contact_identity
    resolved = resolve_contact_identity(c.company_id, contact_id=c.id, allow_enrichment=True)
    data = {"id": c.id, "email": c.email, "phone": c.phone, "first_name": c.first_name, "last_name": c.last_name,
            "do_not_market": c.do_not_market, "do_not_email": c.do_not_email, "do_not_sms": c.do_not_sms,
            "email_unsubscribed": "Email Unsubscribed" in suppression_badges(c), "sms_opted_out": has_sms_opt_out(c),
            "suppression_badges": _suppression_badges(c), **resolved.as_dict()}
    if membership:
        data["membership"] = {"source": membership.source, "added_by_user_id": membership.added_by_user_id,
            "added_at": membership.added_at.isoformat() if membership.added_at else None,
            "removed_at": membership.removed_at.isoformat() if membership.removed_at else None,
            "removed_by_user_id": membership.removed_by_user_id, "is_excluded": membership.is_excluded,
            "exclusion_reason": membership.exclusion_reason}
    return data


def marketing_skip_reason(contact, channel):
    if not contact:
        return "tenant_mismatch"
    if contact.do_not_market:
        return "do_not_market"
    if channel == "email":
        if contact.do_not_email: return "do_not_email"
        if has_explicit_email_opt_out(contact): return "email_unsubscribed"
        if not contact.email: return "missing_email"
    if channel == "sms":
        if contact.do_not_sms: return "do_not_sms"
        if contact.sms_opted_out or contact.sms_opt_out_at: return "sms_opted_out"
        if not contact.phone: return "missing_phone"
        if "invalid_phone" in (contact.tags or "").lower(): return "invalid_phone"
    return None


# NOTE: the previous _matching_dynamic_contacts()/refresh_dynamic_segment()
# pair lived here. It expected conditions as [{"field": ..., "value": ...}],
# but production segments store {"tag": [...]}; the shape mismatch meant
# every condition silently applied zero filters, matching every contact in
# the company. It also ran on every GET request. Replaced by the canonical
# services/segment_engine.py (validate_conditions / evaluate / refresh),
# which fails closed on unrecognized shapes and is never invoked by a GET.




@segment_api_bp.get("/contacts/search")
@login_required
def api_contacts_search_root():
    """Tenant-scoped contact picker search for segment membership UX."""
    cid = tenant_id()
    if not cid:
        return jsonify({"success": True, "contacts": []})
    term = (request.args.get("q") or "").strip()
    query = Contact.query.filter_by(company_id=cid)
    if term:
        like = f"%{term}%"
        query = query.filter(or_(
            Contact.first_name.ilike(like),
            Contact.last_name.ilike(like),
            Contact.email.ilike(like),
            Contact.phone.ilike(like),
            Contact.company.ilike(like),
        ))
    contacts = query.order_by(Contact.created_at.desc()).limit(25).all()
    return jsonify({"success": True, "contacts": [_contact_json(c) for c in contacts]})


@segment_api_bp.get("/segments")
@login_required
def api_segments_root():
    cid = tenant_id()
    return jsonify({"success": True, "segments": [_segment_json(s, False) for s in Segment.query.filter_by(company_id=cid).order_by(Segment.name).all()]})


@segment_api_bp.get("/segments/templates")
@login_required
def api_segment_templates():
    from services.segment_templates import list_templates
    return jsonify({"success": True, "templates": list_templates()})


@segment_api_bp.post("/segments")
@login_required
def api_segment_create_root():
    """Create a segment. ``template`` + ``params`` builds a guided dynamic
    segment (services/segment_templates.py); raw ``conditions`` are validated
    by the canonical engine. A dynamic segment's membership is computed in the
    same transaction, so the response already carries its real member count."""
    from services.product_events import record
    from services.segment_engine import SYSTEM_SEGMENT_TYPES, SegmentConditionError, refresh as engine_refresh
    cid = tenant_id(); err = _require_edit(cid)
    if err: return err
    data = request.get_json(silent=True) or {}
    template = data.get("template")
    try:
        if template:
            from services.segment_templates import build
            default_name, conditions = build(template, data.get("params") or {})
            data = {**{k: v for k, v in data.items() if k in ("name", "description", "category")},
                    "name": data.get("name") or default_name, "segment_type": "custom", "match_mode": "all",
                    "conditions": conditions, "is_dynamic": True, "is_active": True}
        if (data.get("segment_type") or "behavioral") in SYSTEM_SEGMENT_TYPES - {"automation_rule"}:
            return _json_error("That segment type is managed by the system and can't be created here.", 400,
                               code="system_managed_segment")
        name = " ".join(str(data.get("name") or "").split())[:255]
        if not name:
            return _json_error("Enter a segment name.", 400, code="name_required")
        if Segment.query.filter(Segment.company_id == cid, db.func.lower(Segment.name) == name.lower()).first():
            return _json_error("A segment with that name already exists in this workspace.", 409, code="duplicate_name")
        s = Segment(company_id=cid, name=name)
        for f in SEGMENT_FIELDS:
            if f in data and f != "name": setattr(s, f, data[f])
        if s.segment_type == "automation_rule":
            from services.crm_automation import validate_definition
            validate_definition(s.triggers or [], s.conditions or {}, s.actions or [], s.match_mode)
        elif s.is_dynamic:
            from services.segment_engine import validate_conditions
            validate_conditions(s.conditions, s.match_mode or "all")
        db.session.add(s); db.session.flush()
        additions = 0
        if s.is_dynamic and s.segment_type not in SYSTEM_SEGMENT_TYPES:
            result = engine_refresh(s, actor_user_id=current_user.id)
            if result.error:
                raise SegmentConditionError(result.error)
            additions = len(result.additions)
    except SegmentConditionError as exc:
        db.session.rollback()
        return _json_error(str(exc), 422, code="invalid_conditions")
    _audit(cid, "segment_created", "segment", s.id,
           {**_segment_json(s), "template": template or None, "initial_members": additions})
    record("segment_created", company_id=cid, user_id=current_user.id, entity_type="segment", entity_id=s.id,
           properties={"template": template or "custom", "is_dynamic": bool(s.is_dynamic), "members": additions})
    db.session.commit()
    return jsonify({"success": True, "segment": _segment_json(s)}), 201


@segment_api_bp.get("/segments/<int:sid>")
@login_required
def api_segment_get_root(sid):
    """Read-only. Does NOT refresh membership -- GET must never mutate.
    Use POST /segments/<id>/refresh to recompute membership."""
    s = _segment_or_404(sid)
    return jsonify({"success": True, "segment": _segment_json(s)})


@segment_api_bp.get("/segments/<int:sid>/preview")
@login_required
def api_segment_preview_root(sid):
    """Read-only: computes what a refresh WOULD do, without mutating anything."""
    from services.segment_engine import compute_membership_delta
    s = _segment_or_404(sid)
    result = compute_membership_delta(s)
    if result.error:
        return jsonify({"success": False, "error": result.error}), 422
    return jsonify({
        "success": True, "skipped": result.skipped_reason,
        "current_members": len(result.current_member_ids),
        "desired_members": len(result.desired_member_ids),
        "additions": len(result.additions), "removals": len(result.removals),
    })


@segment_api_bp.get("/segments/<int:sid>/audience-preview")
@login_required
def api_segment_audience_preview(sid):
    """Read-only aggregate of the SMS campaign audience this segment would
    resolve to, via the SAME canonical resolver that send/schedule/materialize
    use (services.contact_audience.resolve_sms_campaign_recipients). No PII.

    Segment membership is a customer/business classification; it is NOT SMS
    marketing consent. Only affirmatively opted-in, non-suppressed, valid,
    de-duplicated numbers are SMS-eligible.
    """
    from types import SimpleNamespace
    from services.contact_audience import resolve_sms_campaign_recipients

    from services.sms_consent_purpose import normalize_campaign_purpose

    s = _segment_or_404(sid)
    purpose = normalize_campaign_purpose(request.args.get("purpose"))
    probe = SimpleNamespace(
        company_id=s.company_id,
        segment=None,
        id=None,
        audience_filter={
            "selected_tag_ids": [s.id],
            "campaign_purpose": purpose,
        },
    )

    try:
        counts = resolve_sms_campaign_recipients(probe)["counts"]
    except ValueError as exc:
        # Fail closed when the segment cannot be used as an SMS audience.
        return jsonify({"success": False, "error": str(exc)}), 422

    return jsonify({
        "success": True,
        "selected_campaign_purpose": counts["campaign_purpose"],
        "total_customer_segment": counts["matching_contacts"],
        "segment_members": counts["matching_contacts"],
        "unique_valid_phones": counts["unique_phone_numbers"],
        "duplicate_phone_exclusions": counts["duplicate_phone_numbers"],
        "invalid_or_missing_phone": (
            counts["missing_phone_numbers"] + counts["invalid_phone_numbers"]
        ),
        "stop_suppressed": (
            counts["opted_out_contacts"] + counts["archived_or_suppressed"]
        ),
        "no_affirmative_consent": counts["missing_sms_consent"],
        # Purpose-specific eligibility counts; STOP/suppression excluded.
        "conversational_followup_eligible": counts["conversational_eligible"],
        "transactional_informational_eligible": counts["transactional_eligible"],
        "promotional_marketing_eligible": counts["promotional_eligible"],
        # Eligible recipients for the selected campaign purpose.
        "final_sms_eligible": counts["eligible_recipients"],
        "membership_is_not_sms_consent": True,
        "note": (
            "Segment membership is a customer/business classification, not SMS "
            "consent. Eligibility depends on the campaign purpose: promotional "
            "requires an affirmative marketing opt-in; conversational/transactional "
            "rely on verifiable prior inbound-SMS evidence. STOP/suppression "
            "overrides every purpose."
        ),
    })


@segment_api_bp.post("/segments/<int:sid>/refresh")
@login_required
def api_segment_refresh_root(sid):
    """The one mutating endpoint for dynamic-segment membership recomputation."""
    from services.segment_engine import refresh as engine_refresh
    s = _segment_or_404(sid); err = _require_edit(s.company_id)
    if err: return err
    result = engine_refresh(s, actor_user_id=getattr(current_user, "id", None))
    if result.error:
        db.session.rollback()
        return jsonify({"success": False, "error": result.error}), 422
    if result.skipped_reason:
        return jsonify({"success": True, "skipped": result.skipped_reason, "segment": _segment_json(s)})
    _audit(s.company_id, "segment_refreshed", "segment", s.id, {
        "additions": len(result.additions), "removals": len(result.removals),
        "total": len(result.desired_member_ids),
    })
    db.session.commit()
    return jsonify({
        "success": True, "segment": _segment_json(s),
        "additions": len(result.additions), "removals": len(result.removals),
        "total_members": len(result.desired_member_ids),
    })


@segment_api_bp.patch("/segments/<int:sid>")
@login_required
def api_segment_patch_root(sid):
    s = _segment_or_404(sid); err = _require_edit(s.company_id)
    if err: return err
    data = request.get_json(silent=True) or {}; was_active = s.is_active
    for f in SEGMENT_FIELDS:
        if f in data: setattr(s, f, data[f])
    if s.segment_type == "automation_rule":
        from services.crm_automation import validate_definition
        validate_definition(s.triggers or [], s.conditions or {}, s.actions or [], s.match_mode)
    elif "conditions" in data or "match_mode" in data:
        from services.segment_engine import validate_conditions
        validate_conditions(s.conditions, s.match_mode)
    action = "segment_updated"
    if "is_active" in data and bool(data["is_active"]) != bool(was_active):
        action = "segment_activated" if data["is_active"] else "segment_deactivated"
    _audit(s.company_id, action, "segment", s.id, data); db.session.commit()
    return jsonify({"success": True, "segment": _segment_json(s)})


@segment_api_bp.post("/segments/<int:sid>/copy")
@login_required
def api_segment_copy_root(sid):
    s = _segment_or_404(sid); err = _require_edit(s.company_id)
    if err: return err
    dup = Segment(company_id=s.company_id, name=f"{s.name} Copy", description=s.description, segment_type=s.segment_type,
        category=s.category, match_mode=s.match_mode, triggers=s.triggers, conditions=s.conditions, actions=s.actions,
        is_dynamic=s.is_dynamic, is_active=s.is_active)
    db.session.add(dup); db.session.flush(); _audit(s.company_id, "segment_copied", "segment", dup.id, {"source_segment_id": s.id}); db.session.commit()
    return jsonify({"success": True, "segment": _segment_json(dup)}), 201


@segment_api_bp.delete("/segments/<int:sid>")
@login_required
def api_segment_delete_root(sid):
    s = _segment_or_404(sid); err = _require_admin(s.company_id)
    if err: return err
    cid = s.company_id; details = {"name": s.name, "memberships_removed": s.members.count()}
    db.session.delete(s); _audit(cid, "segment_deleted", "segment", sid, details); db.session.commit()
    return jsonify({"success": True, "deleted": sid})


@segment_api_bp.get("/segments/<int:sid>/contacts")
@login_required
def api_segment_contacts_root(sid):
    """Read-only. Does NOT refresh membership -- GET must never mutate.
    Use POST /segments/<id>/refresh to recompute membership first."""
    s = _segment_or_404(sid)
    q = SegmentMember.query.filter_by(segment_id=s.id, removed_at=None)
    if request.args.get("include_excluded") != "true": q = q.filter_by(is_excluded=False)
    term = (request.args.get("q") or "").strip()
    rows = q.join(Contact).filter(Contact.company_id == s.company_id)
    if term: rows = rows.filter(or_(Contact.email.ilike(f"%{term}%"), Contact.first_name.ilike(f"%{term}%"), Contact.last_name.ilike(f"%{term}%"), Contact.phone.ilike(f"%{term}%")))
    members = rows.order_by(SegmentMember.added_at.desc()).all()
    return jsonify({"success": True, "contacts": [_contact_json(m.contact, m) for m in members]})


def _add_contact_to_segment(s, contact_id, source="manual", *, allow_restore=False):
    """Add (or re-add) one tenant contact. A permanently excluded member is
    left excluded unless ``allow_restore`` -- adding must never silently undo
    an exclusion decision. Returns the member, or None when skipped."""
    c = _contact_or_404(contact_id, s.company_id)
    member = SegmentMember.query.filter_by(segment_id=s.id, contact_id=c.id).first()
    if member and member.is_excluded and not allow_restore:
        return None
    if member:
        member.removed_at = None; member.removed_by_user_id = None
        member.is_excluded = False; member.exclusion_reason = None; member.source = source
    else:
        member = SegmentMember(segment_id=s.id, contact_id=c.id, source=source)
        db.session.add(member)
    member.added_by_user_id = current_user.id; member.added_at = datetime.utcnow()
    return member


def _tenant_contact_ids(company_id, raw_ids):
    """Split requested ids into (owned, not_found) for this tenant."""
    wanted = []
    for value in raw_ids or []:
        try:
            wanted.append(int(value))
        except (TypeError, ValueError):
            continue
    wanted = list(dict.fromkeys(wanted))
    owned = {row.id for row in Contact.query.with_entities(Contact.id).filter(
        Contact.company_id == company_id, Contact.id.in_(wanted)).all()} if wanted else set()
    return [i for i in wanted if i in owned], [i for i in wanted if i not in owned]


MAX_BULK_CONTACTS = 5000


@segment_api_bp.post("/segments/<int:sid>/contacts")
@login_required
def api_segment_add_contact_root(sid):
    s = _segment_or_404(sid); err = _require_edit(s.company_id)
    if err: return err
    data = request.get_json(silent=True) or {}
    if not data.get("contact_id"):
        return _json_error("Choose a contact to add.", 400, code="contact_required")
    m = _add_contact_to_segment(s, data.get("contact_id"), data.get("source") or "manual")
    if m is None:
        return _json_error("This contact is permanently excluded from this segment. Restore it from the Excluded tab first.",
                           409, code="contact_excluded")
    _audit(s.company_id, "segment_contact_added", "segment", s.id, {"contact_id": m.contact_id, "source": m.source})
    _segment_event(s, "segment_membership_changed", action="add", added=1)
    db.session.commit()
    return jsonify({"success": True, "contact": _contact_json(m.contact, m)}), 201


@segment_api_bp.delete("/segments/<int:sid>/contacts/<int:contact_id>")
@login_required
def api_segment_remove_contact_root(sid, contact_id):
    s = _segment_or_404(sid); err = _require_edit(s.company_id)
    if err: return err
    permanent = (request.get_json(silent=True) or {}).get("permanent_exclusion") or request.args.get("permanent_exclusion") == "true"
    m = SegmentMember.query.filter_by(segment_id=s.id, contact_id=contact_id).first_or_404()
    if permanent:
        m.is_excluded = True; m.exclusion_reason = "permanent_exclusion"; m.source = m.source or "manual"
    m.removed_at = datetime.utcnow(); m.removed_by_user_id = current_user.id
    _audit(s.company_id, "segment_contact_excluded" if permanent else "segment_contact_removed", "segment", s.id, {"contact_id": contact_id})
    _segment_event(s, "segment_membership_changed", action="exclude" if permanent else "remove", removed=1)
    db.session.commit()
    return jsonify({"success": True})


@segment_api_bp.post("/segments/<int:sid>/contacts/bulk-add")
@login_required
def api_segment_bulk_add_root(sid):
    s = _segment_or_404(sid); err = _require_edit(s.company_id)
    if err: return err
    raw = (request.get_json(silent=True) or {}).get("contact_ids") or []
    if len(raw) > MAX_BULK_CONTACTS:
        return _json_error(f"At most {MAX_BULK_CONTACTS} contacts per bulk action.", 400, code="too_many")
    owned, not_found = _tenant_contact_ids(s.company_id, raw)
    added, skipped_excluded = [], []
    for cid_ in owned:
        m = _add_contact_to_segment(s, cid_)
        (added if m is not None else skipped_excluded).append(cid_)
    _audit(s.company_id, "segment_contact_added", "segment", s.id,
           {"contact_ids": added, "bulk": True, "skipped_excluded": skipped_excluded, "not_found": len(not_found)})
    _segment_event(s, "segment_membership_changed", action="bulk_add", added=len(added),
                   skipped_excluded=len(skipped_excluded), not_found=len(not_found))
    db.session.commit()
    return jsonify({"success": True, "added": len(added), "skipped_excluded": skipped_excluded, "not_found": not_found})


@segment_api_bp.post("/segments/<int:sid>/contacts/<int:contact_id>/restore")
@login_required
def api_segment_restore_contact_root(sid, contact_id):
    s = _segment_or_404(sid); err = _require_edit(s.company_id)
    if err: return err
    member = SegmentMember.query.filter_by(segment_id=s.id, contact_id=contact_id).first_or_404()
    _contact_or_404(contact_id, s.company_id)
    was = {"is_excluded": member.is_excluded, "removed": bool(member.removed_at)}
    _add_contact_to_segment(s, contact_id, member.source or "manual", allow_restore=True)
    _audit(s.company_id, "segment_contact_restored", "segment", s.id, {"contact_id": contact_id, "previous": was})
    _segment_event(s, "segment_membership_changed", action="restore", added=1)
    db.session.commit()
    return jsonify({"success": True})


# Tags that encode consent or suppression state. Bulk tagging must never be a
# way to grant consent (segment membership is not consent) or undo a STOP.
PROTECTED_CONTACT_TAGS = {
    "sms_consent", "sms_opt_in", "text_ok", "sms_opt_out", "no_sms", "blocked", "invalid_phone",
    "unsubscribed", "email_unsubscribed", "do_not_contact", "do_not_market", "do_not_sms", "do_not_email",
    "stop", "opted_out", "opted_in",
}


@segment_api_bp.post("/segments/<int:sid>/contacts/bulk-tag")
@login_required
def api_segment_bulk_tag(sid):
    """Add or remove one plain tag on selected members of this segment."""
    from services.contact_audience import _split_tags, add_contact_tag
    s = _segment_or_404(sid); err = _require_edit(s.company_id)
    if err: return err
    data = request.get_json(silent=True) or {}
    action = (data.get("action") or "add").strip().lower()
    tag = " ".join(str(data.get("tag") or "").split())
    if action not in {"add", "remove"}:
        return _json_error("action must be 'add' or 'remove'.", 400, code="invalid_action")
    if not tag or len(tag) > 64 or any(ch in tag for ch in ",;|"):
        return _json_error("Enter a tag of 1-64 characters without commas, semicolons or pipes.", 400, code="invalid_tag")
    if tag.lower().replace(" ", "_") in PROTECTED_CONTACT_TAGS:
        return _json_error("That tag records consent or suppression and can't be changed in bulk. "
                           "Consent comes only from the customer; use the contact's marketing preferences for opt-outs.",
                           400, code="protected_tag")
    raw = data.get("contact_ids") or []
    if not raw:
        return _json_error("Select at least one contact.", 400, code="contacts_required")
    if len(raw) > MAX_BULK_CONTACTS:
        return _json_error(f"At most {MAX_BULK_CONTACTS} contacts per bulk action.", 400, code="too_many")
    owned, not_found = _tenant_contact_ids(s.company_id, raw)
    member_ids = {m.contact_id for m in SegmentMember.query.filter(
        SegmentMember.segment_id == s.id, SegmentMember.contact_id.in_(owned or [-1])).all()}
    from services.contact_audience import resolve_segment_contacts
    in_segment = member_ids | {c.id for c in resolve_segment_contacts(s.company_id, None, {"selected_tag_ids": [s.id]})
                               if c.id in set(owned)}
    changed, unchanged, not_in_segment = [], [], []
    for contact in Contact.query.filter(Contact.company_id == s.company_id, Contact.id.in_(owned or [-1])).all():
        if contact.id not in in_segment:
            not_in_segment.append(contact.id)
            continue
        if action == "add":
            did = add_contact_tag(contact, tag, source="segment_bulk_tag")
        else:
            tags = _split_tags(contact.tags)
            keep = [t for t in tags if t.strip().lower() != tag.lower()]
            did = len(keep) != len(tags)
            if did:
                contact.tags = ", ".join(keep)
        (changed if did else unchanged).append(contact.id)
    _audit(s.company_id, f"segment_bulk_tag_{action}", "segment", s.id,
           {"tag": tag, "changed": changed, "unchanged": len(unchanged), "not_in_segment": not_in_segment,
            "not_found": len(not_found)})
    _segment_event(s, "segment_tagged", action=action, changed=len(changed), unchanged=len(unchanged),
                   not_in_segment=len(not_in_segment), not_found=len(not_found))
    db.session.commit()
    return jsonify({"success": True, "action": action, "tag": tag, "changed": len(changed), "unchanged": len(unchanged),
                    "not_in_segment": not_in_segment, "not_found": not_found})


def _csv_safe(value):
    text = "" if value is None else str(value)
    # Neutralise spreadsheet formula injection; keep E.164 phones ("+1...") readable.
    if text[:1] in ("=", "@", "\t", "\r") or (text[:1] in ("+", "-") and not text[1:2].isdigit()):
        return "'" + text
    return text


@segment_api_bp.get("/segments/<int:sid>/export.csv")
@login_required
def api_segment_export_csv(sid):
    """CSV of current (non-excluded) members with consent/suppression state.
    No notes, no message history. Audited."""
    import csv as _csv
    import io as _io
    from flask import Response
    from services.contact_audience import resolve_segment_contacts
    from services.sms_consent_purpose import has_promotional_optin, is_suppressed
    s = _segment_or_404(sid); err = _require_edit(s.company_id)
    if err: return err
    try:
        contacts = resolve_segment_contacts(s.company_id, None, {"selected_tag_ids": [s.id]})
    except ValueError:
        active = {m.contact_id for m in SegmentMember.query.filter_by(segment_id=s.id, is_excluded=False, removed_at=None)}
        contacts = Contact.query.filter(Contact.company_id == s.company_id, Contact.id.in_(active or [-1])).all()
    buf = _io.StringIO()
    w = _csv.writer(buf)
    w.writerow(["contact_id", "first_name", "last_name", "email", "phone", "tags",
                "sms_promotional_opt_in", "sms_opted_out", "email_unsubscribed", "do_not_market", "suppressed"])
    for c in sorted(contacts, key=lambda x: x.id):
        w.writerow([c.id, _csv_safe(c.first_name), _csv_safe(c.last_name), _csv_safe(c.email), _csv_safe(c.phone),
                    _csv_safe(c.tags), "yes" if has_promotional_optin(c) else "no",
                    "yes" if has_sms_opt_out(c) else "no",
                    "yes" if (c.email_unsubscribed or c.do_not_email or has_explicit_email_opt_out(c)) else "no",
                    "yes" if c.do_not_market else "no", "yes" if is_suppressed(c) else "no"])
    _audit(s.company_id, "segment_exported", "segment", s.id, {"rows": len(contacts), "format": "csv"})
    _segment_event(s, "segment_exported", rows=len(contacts), format="csv")
    db.session.commit()
    safe_name = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in (s.name or "segment"))[:60]
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="segment-{s.id}-{safe_name}.csv"',
                             "Cache-Control": "no-store"})


@segment_api_bp.post("/segments/<int:sid>/contacts/bulk-remove")
@login_required
def api_segment_bulk_remove_root(sid):
    s = _segment_or_404(sid); err = _require_edit(s.company_id)
    if err: return err
    raw = (request.get_json(silent=True) or {}).get("contact_ids") or []
    if not isinstance(raw, list) or not raw:
        return _json_error("Select at least one contact.", 400, code="contacts_required")
    if len(raw) > MAX_BULK_CONTACTS:
        return _json_error(f"At most {MAX_BULK_CONTACTS} contacts per bulk action.", 400, code="too_many")
    owned, not_found = _tenant_contact_ids(s.company_id, raw)
    now = datetime.utcnow(); removed = []
    for m in SegmentMember.query.filter(SegmentMember.segment_id == s.id, SegmentMember.contact_id.in_(owned or [-1]),
                                        SegmentMember.removed_at.is_(None)).all():
        m.removed_at = now; m.removed_by_user_id = current_user.id; removed.append(m.contact_id)
    _audit(s.company_id, "segment_contact_removed", "segment", s.id,
           {"contact_ids": removed, "bulk": True, "not_found": len(not_found)})
    _segment_event(s, "segment_membership_changed", action="bulk_remove", removed=len(removed), not_found=len(not_found))
    db.session.commit()
    return jsonify({"success": True, "removed": len(removed), "not_found": not_found})


@segment_api_bp.post("/segments/<int:sid>/contacts/<int:contact_id>/exclude")
@login_required
def api_segment_exclude_contact_root(sid, contact_id):
    s = _segment_or_404(sid); err = _require_edit(s.company_id)
    if err: return err
    data = request.get_json(silent=True) or {}; _contact_or_404(contact_id, s.company_id)
    m = SegmentMember.query.filter_by(segment_id=s.id, contact_id=contact_id).first() or SegmentMember(segment_id=s.id, contact_id=contact_id, source="manual")
    db.session.add(m); m.is_excluded = True; m.removed_at = datetime.utcnow(); m.removed_by_user_id = current_user.id; m.exclusion_reason = data.get("reason") or "permanent_exclusion"
    _audit(s.company_id, "segment_contact_excluded", "segment", s.id, {"contact_id": contact_id, "reason": m.exclusion_reason})
    _segment_event(s, "segment_membership_changed", action="exclude", removed=1)
    db.session.commit()
    return jsonify({"success": True})


@segment_api_bp.patch("/contacts/<int:contact_id>/marketing-preferences")
@login_required
def api_contact_marketing_preferences(contact_id):
    cid = tenant_id(); err = _require_edit(cid)
    if err: return err
    c = _contact_or_404(contact_id, cid); data = request.get_json(silent=True) or {}; old = {f: getattr(c, f) for f in ("do_not_market", "do_not_email", "do_not_sms")}
    for f in ("do_not_market", "do_not_email", "do_not_sms", "email_unsubscribed", "sms_opted_out"):
        if f in data: setattr(c, f, bool(data[f]))
    c.marketing_preferences_reason = data.get("reason", c.marketing_preferences_reason); c.marketing_preferences_source = data.get("source", c.marketing_preferences_source)
    c.marketing_preferences_updated_by_user_id = current_user.id; c.marketing_preferences_updated_at = datetime.utcnow()
    for f, action in (("do_not_market", "contact_do_not_market"), ("do_not_email", "contact_do_not_email"), ("do_not_sms", "contact_do_not_sms")):
        if f in data and bool(data[f]) != bool(old[f]): _audit(cid, f"{action}_{'enabled' if data[f] else 'disabled'}", "contact", c.id, {"reason": c.marketing_preferences_reason})
    db.session.commit(); return jsonify({"success": True, "contact": _contact_json(c)})


@marketing_api_bp.post("/campaigns/<int:campaign_id>/send")
@login_required
def api_email_campaign_send(campaign_id):
    """Queue an email campaign for the delivery worker (T-13).

    Nothing is sent in this request. Until delivery is enabled on the server
    (EMAIL_CAMPAIGN_DELIVERY_ENABLED + a configured transport) this returns
    501 and reports who *would* be eligible, so no one is told a send happened.
    """
    from services import email_campaign_delivery as delivery
    c = Campaign.query.filter_by(id=campaign_id, company_id=tenant_id()).first_or_404()
    err = _require_edit(c.company_id)
    if err:
        return err
    try:
        result = delivery.prepare_send(c, user=current_user)
    except delivery.DeliveryError as exc:
        db.session.rollback()
        extra = dict(exc.extra)
        if exc.status == 501:
            eligible, skipped = delivery._eligible_contacts(c)
            extra.update(eligible=len(eligible),
                         skipped=[{"contact_id": ct.id, "reason": r} for ct, r in skipped])
        return _json_error(str(exc), exc.status, code=exc.code, campaign_id=c.id, campaign_status=c.status, **extra)
    _audit(c.company_id, "email_campaign_queued", "campaign", c.id,
           {"eligible": result["eligible"], "skipped": result["skipped"]})
    db.session.commit()
    return jsonify({"success": True, "status": "queued", "campaign_id": c.id, **result}), 202


@marketing_api_bp.get("/campaigns/<int:campaign_id>/delivery")
@login_required
def api_email_campaign_delivery(campaign_id):
    """Per-recipient delivery status (counts, plus one page of recipients)."""
    from services import email_campaign_delivery as delivery
    c = Campaign.query.filter_by(id=campaign_id, company_id=tenant_id()).first_or_404()
    status = request.args.get("status")
    page = max(1, int(request.args.get("page") or 1))
    q = CampaignRecipient.query.filter(CampaignRecipient.campaign_id == c.id, CampaignRecipient.status.isnot(None))
    if status:
        q = q.filter(CampaignRecipient.status == status)
    rows = q.order_by(CampaignRecipient.id.asc()).offset((page - 1) * 100).limit(100).all()
    return jsonify({"success": True, **delivery.delivery_summary(c), "page": page, "recipients": [
        {"id": r.id, "contact_id": r.contact_id, "email": r.email, "status": r.status,
         "sent_at": r.sent_at.isoformat() if r.sent_at else None, "error": r.error_message} for r in rows]})


@marketing_api_bp.post("/campaigns/<int:campaign_id>/pause")
@login_required
def api_email_campaign_pause(campaign_id):
    """Stop a queued or sending campaign after the current batch. Send again to resume."""
    c = Campaign.query.filter_by(id=campaign_id, company_id=tenant_id()).first_or_404()
    err = _require_edit(c.company_id)
    if err:
        return err
    paused = (Campaign.query.filter(Campaign.id == c.id, Campaign.status.in_(("queued", "sending")))
              .update({"status": "paused", "status_reason": "paused by user"}, synchronize_session=False))
    if not paused:
        db.session.rollback()
        return _json_error(f"Only a queued or sending campaign can be paused (it is {c.status}).", 409,
                           code="bad_status")
    _audit(c.company_id, "email_campaign_paused", "campaign", c.id, {})
    db.session.commit()
    return jsonify({"success": True, "status": "paused"})

# ---------------------------------------------------------------------------
# Contact Intelligence / CRM admin APIs
# ---------------------------------------------------------------------------

def _require_contact_admin():
    if not getattr(current_user, "is_admin", False):
        return False
    return True


def _contact_job_json(job):
    return {
        "id": job.id, "company_id": job.company_id, "job_type": job.job_type, "status": job.status,
        "cursor": job.cursor, "batch_size": job.batch_size, "total_found": job.total_found,
        "processed": job.processed, "updated": job.updated, "skipped": job.skipped,
        "ambiguous": job.ambiguous, "failed": job.failed, "dry_run": job.dry_run,
        "sanitized_last_error": job.sanitized_last_error,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "completed_at": job.completed_at.isoformat() if job.completed_at else None,
    }


@marketing_api_bp.post("/contacts/intelligence/jobs")
@login_required
def api_contact_intelligence_create_job():
    if not _require_contact_admin():
        return _json_error("admin required", 403)
    cid = tenant_id()
    data = request.get_json(silent=True) or {}
    from services.contact_intelligence_jobs import create_job
    try:
        job = create_job(cid, data.get("job_type"), user_id=current_user.id, batch_size=int(data.get("batch_size") or 100), dry_run=data.get("dry_run", True))
    except Exception as exc:
        return _json_error(str(exc), 400)
    return jsonify({"success": True, "job": _contact_job_json(job)})


@marketing_api_bp.post("/contacts/intelligence/jobs/<int:job_id>/run")
@login_required
def api_contact_intelligence_run_job(job_id):
    if not _require_contact_admin():
        return _json_error("admin required", 403)
    cid = tenant_id()
    from models import ContactIntelligenceJob
    from services.contact_intelligence_jobs import run_job
    job = ContactIntelligenceJob.query.filter_by(id=job_id, company_id=cid).first()
    if not job:
        return _json_error("job not found", 404)
    job = run_job(job.id, max_batches=int((request.get_json(silent=True) or {}).get("max_batches") or 1))
    return jsonify({"success": True, "job": _contact_job_json(job)})


@marketing_api_bp.get("/contacts/intelligence/jobs/<int:job_id>")
@login_required
def api_contact_intelligence_job_status(job_id):
    cid = tenant_id()
    from models import ContactIntelligenceJob
    job = ContactIntelligenceJob.query.filter_by(id=job_id, company_id=cid).first()
    if not job:
        return _json_error("job not found", 404)
    return jsonify({"success": True, "job": _contact_job_json(job)})


@marketing_api_bp.get("/contacts/google/status")
@login_required
def api_google_contacts_status():
    cid = tenant_id()
    from services.google_contacts import get_token, token_needs_reconnect, upsert_connection_from_token, SCOPES
    tok = get_token(current_user.id)
    conn = upsert_connection_from_token(current_user.id, cid) if tok else None
    db.session.commit()
    return jsonify({
        "success": True, "connected": bool(tok), "scope": SCOPES,
        "oauth_expired": bool(token_needs_reconnect(tok)) if tok else False,
        "google_account_email": getattr(tok, "google_account_email", None) if tok else None,
        "connection_id": conn.id if conn else None,
        "sync_status": getattr(conn, "sync_status", "disconnected") if conn else "disconnected",
        "last_successful_sync_at": conn.last_successful_sync_at.isoformat() if conn and conn.last_successful_sync_at else None,
    })


@marketing_api_bp.post("/contacts/google/disconnect")
@login_required
def api_google_contacts_disconnect():
    cid = tenant_id()
    from services.google_contacts import disconnect
    from models import GoogleContactConnection
    disconnect(current_user.id)
    conn = GoogleContactConnection.query.filter_by(company_id=cid, user_id=current_user.id).first()
    if conn:
        conn.sync_status = "disconnected"; conn.disconnected_at = datetime.utcnow()
    db.session.commit()
    return jsonify({"success": True, "connected": False})


@marketing_api_bp.post("/contacts/google/sync")
@login_required
def api_google_contacts_sync():
    if not _require_contact_admin():
        return _json_error("admin required", 403)
    cid = tenant_id(); data = request.get_json(silent=True) or {}
    from services.google_contacts import sync_contacts, upsert_connection_from_token
    result = sync_contacts(current_user.id, cid, dry_run=bool(data.get("dry_run", False)))
    conn = upsert_connection_from_token(current_user.id, cid)
    conn.sync_status = "failed" if result.get("error") else "synced"
    conn.last_error = result.get("error")
    if not result.get("error"):
        conn.last_successful_sync_at = datetime.utcnow()
    db.session.commit()
    result.pop("access_token", None); result.pop("refresh_token", None)
    return jsonify({"success": not bool(result.get("error")), "result": result})


@marketing_api_bp.post("/contacts/google/match-unnamed")
@login_required
def api_google_match_unnamed():
    if not _require_contact_admin():
        return _json_error("admin required", 403)
    cid = tenant_id(); data = request.get_json(silent=True) or {}
    from services.contact_intelligence_jobs import create_job, run_job
    job = create_job(cid, "unnamed_match", user_id=current_user.id, batch_size=int(data.get("batch_size") or 100), dry_run=bool(data.get("dry_run", False)))
    job = run_job(job.id, max_batches=int(data.get("max_batches") or 1))
    return jsonify({"success": True, "job": _contact_job_json(job)})


@marketing_api_bp.post("/contacts/<int:contact_id>/google/recheck")
@login_required
def api_google_recheck_contact(contact_id):
    cid = tenant_id()
    from models import Contact, GoogleContactLookup
    from services.contact_intelligence import apply_google_name_match
    contact = Contact.query.filter_by(id=contact_id, company_id=cid, is_active=True).first()
    if not contact:
        return _json_error("contact not found", 404)
    lookups = GoogleContactLookup.query.filter_by(company_id=cid, normalized_phone=contact.normalized_phone).all() if contact.normalized_phone else []
    candidates = []
    for l in lookups:
        candidates.extend(l.candidates or [{"normalized_phone": l.normalized_phone, "name": l.display_name, "resource_id": l.resource_id, "etag": l.etag}])
    status = apply_google_name_match(contact, candidates) if candidates else "not_found"
    db.session.commit()
    return jsonify({"success": True, "status": status, "contact_id": contact.id})


@marketing_api_bp.get("/contacts/google/ambiguous")
@login_required
def api_google_ambiguous_matches():
    cid = tenant_id()
    from models import GoogleContactLookup
    rows = GoogleContactLookup.query.filter_by(company_id=cid, is_ambiguous=True).limit(200).all()
    return jsonify({"success": True, "matches": [{"id": r.id, "normalized_phone": r.normalized_phone, "candidate_count": r.candidate_count, "candidates": r.candidates} for r in rows]})


@marketing_api_bp.post("/contacts/<int:contact_id>/google/suggestion")
@login_required
def api_google_suggestion_action(contact_id):
    cid = tenant_id(); data = request.get_json(silent=True) or {}; action = data.get("action")
    from models import Contact
    from services.contact_intelligence import meaningful_name
    contact = Contact.query.filter_by(id=contact_id, company_id=cid, is_active=True).first()
    if not contact:
        return _json_error("contact not found", 404)
    if action == "accept":
        name = (data.get("name") or "").strip()
        if not name:
            return _json_error("name is required", 400)
        if not meaningful_name(contact):
            contact.name = name; contact.display_name = name; contact.name_source = "google_contacts"; contact.google_match_status = "accepted"
        else:
            return _json_error("reliable contact name will not be overwritten", 409)
    elif action == "reject":
        contact.google_match_status = "rejected"
    else:
        return _json_error("action must be accept or reject", 400)
    db.session.commit()
    return jsonify({"success": True, "contact_id": contact.id, "google_match_status": contact.google_match_status})


@marketing_api_bp.post("/contacts/duplicates/not-duplicate")
@login_required
def api_contact_not_duplicate():
    if not _require_contact_admin():
        return _json_error("admin required", 403)
    cid = tenant_id(); data = request.get_json(silent=True) or {}
    a, b = sorted([int(data.get("contact_id_a") or 0), int(data.get("contact_id_b") or 0)])
    if not a or not b or a == b:
        return _json_error("two distinct contact ids are required", 400)
    from models import Contact, ContactDuplicateExclusion
    if Contact.query.filter(Contact.company_id == cid, Contact.id.in_([a,b])).count() != 2:
        return _json_error("contacts must belong to your company", 400)
    row = ContactDuplicateExclusion.query.filter_by(company_id=cid, contact_id_a=a, contact_id_b=b).first()
    if not row:
        row = ContactDuplicateExclusion(company_id=cid, contact_id_a=a, contact_id_b=b, reason=data.get("reason"), created_by_user_id=current_user.id)
        db.session.add(row)
    db.session.commit()
    return jsonify({"success": True, "excluded_pair": [a, b]})


@marketing_api_bp.get("/contacts/reports/attribution")
@login_required
def api_contact_attribution_report():
    cid = tenant_id()
    from sqlalchemy import func
    from models import Opportunity, ContactTask
    by_original = db.session.query(Contact.original_source, func.count(Contact.id)).filter(Contact.company_id == cid).group_by(Contact.original_source).all()
    by_latest = db.session.query(Contact.latest_source, func.count(Contact.id)).filter(Contact.company_id == cid).group_by(Contact.latest_source).all()
    open_pipeline = db.session.query(Opportunity.stage, Opportunity.owner_user_id, func.coalesce(func.sum(Opportunity.estimated_value), 0)).filter(Opportunity.company_id == cid, Opportunity.status == "open").group_by(Opportunity.stage, Opportunity.owner_user_id).all()
    won_by_source = db.session.query(Contact.original_source, func.coalesce(func.sum(Opportunity.estimated_value), 0)).join(Contact, Contact.id == Opportunity.contact_id).filter(Opportunity.company_id == cid, Opportunity.status == "won").group_by(Contact.original_source).all()
    overdue = ContactTask.query.filter(ContactTask.company_id == cid, ContactTask.status == "open", ContactTask.due_at < datetime.utcnow()).count()
    unnamed = Contact.query.filter(Contact.company_id == cid, Contact.is_active.is_(True), (Contact.name.is_(None)) | (Contact.name == "")).count()
    return jsonify({"success": True, "labels": {"won_value": "won opportunity value, not collected revenue"}, "contacts_by_original_source": dict(by_original), "contacts_by_latest_source": dict(by_latest), "open_pipeline_value_by_stage_owner": [{"stage": s, "owner_user_id": o, "value": float(v or 0)} for s,o,v in open_pipeline], "won_opportunity_value_by_original_source": {k or "unknown": float(v or 0) for k,v in won_by_source}, "unnamed_contacts": unnamed, "followups_overdue": overdue})

@marketing_api_bp.get("/contacts/google/connect")
@login_required
def api_google_contacts_connect():
    from services.google_contacts import get_auth_url, SCOPES
    if not os.environ.get("GOOGLE_CLIENT_ID"):
        return _json_error("GOOGLE_CLIENT_ID is not configured", 400, scope=SCOPES)
    return jsonify({"success": True, "auth_url": get_auth_url(state=str(current_user.id)), "scope": SCOPES, "callback": "/twilio/google-contacts/callback"})


@marketing_api_bp.get("/contacts/google/callback")
@login_required
def api_google_contacts_callback_compat():
    # Preserve existing Twilio callback and expose a CRM-scoped compatibility endpoint.
    from flask import redirect, url_for
    qs = request.query_string.decode()
    return redirect((url_for("twilio.google_contacts_callback") if "twilio.google_contacts_callback" in current_app.view_functions else "/twilio/google-contacts/callback") + (f"?{qs}" if qs else ""))


# ---------------------------------------------------------------------------
# Promotional opt-in workflow (operator surface)
# ---------------------------------------------------------------------------

@segment_api_bp.get("/promotional-optin/overview")
@login_required
def api_promotional_optin_overview():
    """Aggregate counts for the operator: My Order Customers, Already
    Promotional, Needs Promotional Opt-In, STOP/Suppressed, No Conversational
    Evidence. Tenant-scoped, read-only, no consent mutation.
    """
    from services.promotional_optin import classify_audience, SUGGESTED_SOLICITATION_COPY
    cid = tenant_id()
    if not cid:
        return _json_error("tenant/company is required", 400)
    err = _require_edit(cid)
    if err:
        return err
    sid = request.args.get("segment_id", type=int)
    if sid and not Segment.query.filter_by(id=sid, company_id=cid).first():
        return _json_error("segment not found", 404)
    result = classify_audience(cid, sid, include_solicitation_status=True)
    return jsonify({
        "success": True,
        "segment_id": sid,
        "counts": result["counts"],
        "can_send": _can_admin(cid),
        "suggested_solicitation_copy": SUGGESTED_SOLICITATION_COPY,
        "note": ("'Needs Promotional Opt-In' is a derived status, not consent. "
                 "Nobody here is contacted automatically; a YES only grants "
                 "promotional consent when it answers a pending, operator-"
                 "approved solicitation."),
    })


@segment_api_bp.get("/promotional-optin/audience")
@login_required
def api_promotional_optin_audience():
    """The Needs Promotional Opt-In audience for the operator's own tenant,
    each row annotated with its latest solicitation state (not_sent / sent /
    delivered / failed / blocked / replied_yes / stopped). Viewable by
    editors and above; sending stays admin-only."""
    from services.promotional_optin import classify_audience, MAX_SOLICITATION_ATTEMPTS
    cid = tenant_id()
    if not cid:
        return _json_error("tenant/company is required", 400)
    err = _require_edit(cid)
    if err:
        return err
    sid = request.args.get("segment_id", type=int)
    if sid and not Segment.query.filter_by(id=sid, company_id=cid).first():
        return _json_error("segment not found", 404)
    result = classify_audience(cid, sid, include_solicitation_status=True)
    return jsonify({
        "success": True, "segment_id": sid,
        "count": len(result["audience"]), "audience": result["audience"],
        "delivery": result["counts"].get("delivery"),
        "is_status_not_consent": True,
        "can_send": _can_admin(cid),
        "max_attempts_per_request": MAX_SOLICITATION_ATTEMPTS,
    })


@segment_api_bp.get("/promotional-optin/history/<int:contact_id>")
@login_required
def api_promotional_optin_history(contact_id: int):
    """Opt-in request / delivery / consent / STOP timeline for one contact."""
    from services.promotional_optin import consent_history
    cid = tenant_id()
    if not cid:
        return _json_error("tenant/company is required", 400)
    err = _require_edit(cid)
    if err:
        return err
    _contact_or_404(contact_id, cid)
    return jsonify({"success": True, "contact_id": contact_id, "events": consent_history(cid, contact_id)})


@segment_api_bp.post("/promotional-optin/solicitations")
@login_required
def api_promotional_optin_create_solicitation():
    """Record an operator-approved pending solicitation for one contact.
    Does NOT send an SMS and does NOT change consent. Idempotent per contact.
    """
    from services.promotional_optin import create_solicitation
    cid = tenant_id()
    if not cid:
        return _json_error("tenant/company is required", 400)
    err = _require_admin(cid)
    if err:
        return err
    data = request.get_json(silent=True) or {}
    contact_id = data.get("contact_id")
    if not contact_id:
        return _json_error("contact_id is required", 400)
    result = create_solicitation(
        cid, int(contact_id),
        business_phone_number=data.get("business_phone_number"),
        actor_user_id=getattr(current_user, "id", None),
        body=data.get("body"),
        solicitation_message_sid=data.get("solicitation_message_sid"),
    )
    if not result.get("ok"):
        return _json_error(result.get("error", "could not create solicitation"), 422)
    db.session.commit()
    row = result["solicitation"]
    return jsonify({
        "success": True, "created": result.get("created", False),
        "solicitation": {
            "id": row.id, "contact_id": row.contact_id, "status": row.status,
            "canonical_phone": row.canonical_phone,
            "business_phone_number": row.business_phone_number,
            "solicited_at": row.solicited_at.isoformat() if row.solicited_at else None,
        },
    })


@segment_api_bp.post("/promotional-optin/solicitations/send")
@login_required
def api_promotional_optin_send_solicitations():
    """Dispatch the opt-in *request* SMS ("Reply YES to opt in") to one or more
    contacts from the Needs Promotional Opt-In audience.

    - Admin, tenant-scoped. The company is resolved server-side; a cross-tenant
      contact_id is silently dropped (never contacted, reported as skipped).
    - The submitted list is re-intersected against the CURRENT eligible audience
      inside the service, so STOP/suppressed/already-promotional/duplicate/
      out-of-segment contacts can never be reached even with a stale client list.
    - Consent is NOT changed here. A contact becomes promotional-eligible only
      by replying YES (services.promotional_optin.record_contextual_yes).
    - Where outbound Twilio is disabled the per-contact result is 'blocked' and
      no SMS leaves the system.
    """
    from services.promotional_optin import send_solicitation_batch
    cid = tenant_id()
    if not cid:
        return _json_error("tenant/company is required", 400)
    err = _require_admin(cid)
    if err:
        return err
    data = request.get_json(silent=True) or {}
    contact_ids = data.get("contact_ids")
    if not isinstance(contact_ids, list) or not contact_ids:
        return _json_error("contact_ids (non-empty list) is required", 400)
    try:
        contact_ids = [int(c) for c in contact_ids]
    except (TypeError, ValueError):
        return _json_error("contact_ids must be integers", 400)
    sid = data.get("segment_id")
    if sid is not None:
        sid = int(sid)
        if not Segment.query.filter_by(id=sid, company_id=cid).first():
            return _json_error("segment not found", 404)
    if len(contact_ids) > 500:
        return _json_error("at most 500 contacts per request", 400)

    summary = send_solicitation_batch(
        cid, contact_ids,
        actor_user_id=getattr(current_user, "id", None),
        segment_id=sid,
        body=(data.get("body") or None),
        retry=bool(data.get("retry")),
    )
    db.session.commit()
    return jsonify({"success": True, **summary})


# ---------------------------------------------------------------------------
# Hosted web opt-in: per-contact consent link + QR + status. Generates a link
# for an operator to share out-of-band (checkout / QR / print / customer
# account). NEVER sends an SMS. Consent is still granted only when the customer
# submits the hosted page (services.promotional_optin.record_web_optin).
# ---------------------------------------------------------------------------

def _web_optin_link_payload(cid: int, contact_id: int, link: dict) -> dict:
    from services.promotional_optin import (
        latest_solicitation_status_map, WEB_OPTIN_DISCLOSURE_VERSION,
    )
    status = latest_solicitation_status_map(cid, [contact_id]).get(contact_id) or {
        "state": "not_sent", "label": "Not sent",
    }
    return {
        "success": True,
        "contact_id": contact_id,
        "url": link["url"],
        "path": link["path"],
        "token": link["token"],
        "created": link.get("created", False),
        "disclosure_version": link.get("disclosure_version", WEB_OPTIN_DISCLOSURE_VERSION),
        "qr_svg_url": f"/api/promotional-optin/consent-link/{contact_id}/qr.svg",
        "consent_status": status,
    }


@segment_api_bp.post("/promotional-optin/consent-link")
@login_required
def api_promotional_optin_consent_link_create():
    """Generate (or return the existing) hosted opt-in link for one contact.
    Admin, tenant-scoped, idempotent. Does NOT send anything."""
    from services.promotional_optin import generate_web_optin_link
    cid = tenant_id()
    if not cid:
        return _json_error("tenant/company is required", 400)
    err = _require_admin(cid)
    if err:
        return err
    data = request.get_json(silent=True) or {}
    contact_id = data.get("contact_id")
    if not contact_id:
        return _json_error("contact_id is required", 400)
    link = generate_web_optin_link(
        cid, int(contact_id),
        actor_user_id=getattr(current_user, "id", None),
        business_phone_number=data.get("business_phone_number"),
    )
    if not link.get("ok"):
        return _json_error(link.get("error", "could not generate link"), 422)
    db.session.commit()
    return jsonify(_web_optin_link_payload(cid, int(contact_id), link))


@segment_api_bp.get("/promotional-optin/consent-link/<int:contact_id>")
@login_required
def api_promotional_optin_consent_link_status(contact_id: int):
    """Current hosted opt-in link + consent status for one contact. Read-only.
    Returns the link only if one has already been generated."""
    from services.promotional_optin import (
        latest_solicitation_status_map, _encode_web_token, web_optin_link_base_url,
        WEB_OPTIN_DISCLOSURE_VERSION,
    )
    from models import PromotionalOptInSolicitation
    cid = tenant_id()
    if not cid:
        return _json_error("tenant/company is required", 400)
    err = _require_admin(cid)
    if err:
        return err
    if not Contact.query.filter_by(id=contact_id, company_id=cid).first():
        return _json_error("contact not found", 404)
    status = latest_solicitation_status_map(cid, [contact_id]).get(contact_id) or {
        "state": "not_sent", "label": "Not sent",
    }
    row = (
        PromotionalOptInSolicitation.query
        .filter(PromotionalOptInSolicitation.company_id == cid,
                PromotionalOptInSolicitation.contact_id == contact_id,
                PromotionalOptInSolicitation.web_token_jti.isnot(None))
        .order_by(PromotionalOptInSolicitation.id.desc())
        .first()
    )
    out = {"success": True, "contact_id": contact_id, "consent_status": status}
    if row:
        token = _encode_web_token(cid, contact_id, row.web_token_jti)
        base = web_optin_link_base_url()
        path = f"/promo-optin/{token}"
        out.update({
            "url": (base + path) if base else path,
            "path": path,
            "token": token,
            "disclosure_version": row.web_link_disclosure_version or WEB_OPTIN_DISCLOSURE_VERSION,
            "qr_svg_url": f"/api/promotional-optin/consent-link/{contact_id}/qr.svg",
        })
    return jsonify(out)


@segment_api_bp.get("/promotional-optin/consent-link/<int:contact_id>/qr.svg")
@login_required
def api_promotional_optin_consent_link_qr(contact_id: int):
    """SVG QR code for a contact's existing hosted opt-in link. Admin, tenant
    scoped. 404 if no link has been generated; 503 if the QR library is not
    installed in this environment (the link/copy path still works)."""
    from services.promotional_optin import _encode_web_token, web_optin_link_base_url
    from models import PromotionalOptInSolicitation
    cid = tenant_id()
    if not cid:
        return _json_error("tenant/company is required", 400)
    err = _require_admin(cid)
    if err:
        return err
    row = (
        PromotionalOptInSolicitation.query
        .filter(PromotionalOptInSolicitation.company_id == cid,
                PromotionalOptInSolicitation.contact_id == contact_id,
                PromotionalOptInSolicitation.web_token_jti.isnot(None))
        .order_by(PromotionalOptInSolicitation.id.desc())
        .first()
    )
    if not row:
        return _json_error("no consent link for this contact", 404)
    base = web_optin_link_base_url()
    token = _encode_web_token(cid, contact_id, row.web_token_jti)
    url = (base + f"/promo-optin/{token}") if base else f"/promo-optin/{token}"
    try:
        import qrcode
        import qrcode.image.svg as qrsvg
        img = qrcode.make(url, image_factory=qrsvg.SvgPathImage, box_size=10, border=2)
        from io import BytesIO
        buf = BytesIO()
        img.save(buf)
        from flask import Response
        return Response(buf.getvalue(), mimetype="image/svg+xml",
                        headers={"Cache-Control": "no-store"})
    except ImportError:
        return _json_error("QR generation is not available in this environment", 503,
                           qr_available=False)
