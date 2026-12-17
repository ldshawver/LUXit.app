"""Email campaign delivery (T-13): validate → materialize → queue → worker sends.

Web side (``prepare_send``):
  * delivery enabled and the transport configured (otherwise HTTP 501, honest);
  * the plan includes email campaigns (``services/plans.py``);
  * subject + body present; the workspace has a postal address (CAN-SPAM);
  * recipients materialized once from the audience with the canonical
    suppression rules (do-not-market, do-not-email, unsubscribed, no email),
    de-duplicated by address, with a row per skipped contact and its reason;
  * the month's email allowance must cover every eligible recipient, so a
    campaign is never half-sent for lack of allowance;
  * status → ``queued``.

Worker side (``run_campaign``, via ``services.campaign_dispatch``):
  * batches of pending recipients; each is re-checked at send time (an
    unsubscribe after queuing still wins), claimed (``sending``, committed),
    then sent; ``sent`` or ``failed`` recorded per recipient;
  * usage recorded per sent email (``tenant_usage_counter``, metric email_sends);
  * pause/cancel honoured between batches; a restart resumes the pending ones.

Rendering never evaluates tenant content as a template: personalization is a
fixed set of ``{{first_name}}``-style placeholders, HTML-escaped. Every email
gets an unsubscribe link (also as one-click List-Unsubscribe headers) and the
workspace's postal address.
"""
from __future__ import annotations

import html
import logging
import re
from datetime import datetime

from extensions import db

logger = logging.getLogger(__name__)

BATCH_SIZE = 50
SENDABLE_STATUSES = {"draft", "scheduled", "paused", "failed_preflight"}
_PLACEHOLDER = re.compile(r"\{\{\s*(first_name|last_name|full_name|company|email)\s*\}\}")
_TAGS = re.compile(r"<[^>]+>")


class DeliveryError(Exception):
    def __init__(self, message, status=400, code="email_send_refused", **extra):
        super().__init__(message)
        self.status, self.code, self.extra = status, code, extra


# ── Rendering ────────────────────────────────────────────────────────────────

def _values(contact):
    first, last = (contact.first_name or "").strip(), (contact.last_name or "").strip()
    return {"first_name": first, "last_name": last, "full_name": " ".join(p for p in (first, last) if p),
            "company": (getattr(contact, "company", None) or "").strip(), "email": contact.email or ""}


def personalize(template: str, contact, escape: bool) -> str:
    values = _values(contact)
    return _PLACEHOLDER.sub(lambda m: html.escape(values[m.group(1)]) if escape else values[m.group(1)],
                            template or "")


def html_to_text(markup: str) -> str:
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</h[1-6]>|</li>", "\n", markup or "")
    text = html.unescape(_TAGS.sub("", text))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def render(campaign, company, contact, unsubscribe_url: str) -> tuple[str, str, str]:
    """(subject, html, text) for one recipient."""
    subject = personalize(campaign.subject, contact, escape=False).replace("\r", " ").replace("\n", " ").strip()
    body_html = personalize(campaign.html_body or "", contact, escape=True)
    body_text = personalize(campaign.text_body, contact, escape=False) if campaign.text_body \
        else html_to_text(body_html)
    name = html.escape(company.name or "")
    address = (company.postal_address or "").strip()
    footer_html = (
        '<hr style="border:none;border-top:1px solid #ddd;margin:24px 0 12px">'
        '<p style="font-size:12px;color:#666;line-height:1.5">'
        f"{name}<br>{html.escape(address).replace(chr(10), '<br>')}<br>"
        f'You received this because you are a contact of {name}. '
        f'<a href="{html.escape(unsubscribe_url)}">Unsubscribe</a></p>'
    )
    footer_text = f"\n\n--\n{company.name}\n{address}\nUnsubscribe: {unsubscribe_url}\n"
    if "</body>" in body_html.lower():
        idx = body_html.lower().rindex("</body>")
        full_html = body_html[:idx] + footer_html + body_html[idx:]
    else:
        full_html = body_html + footer_html
    return subject, full_html, body_text + footer_text


# ── Web side ─────────────────────────────────────────────────────────────────

def _eligible_contacts(campaign):
    from marketing_api import _audience_query, marketing_skip_reason
    seen, eligible, skipped = set(), [], []
    for contact in _audience_query(campaign.company_id, campaign.audience_segment).order_by("id").all():
        reason = marketing_skip_reason(contact, "email")
        address = (contact.email or "").strip().lower()
        if not reason and address in seen:
            reason = "duplicate_email"
        if reason:
            skipped.append((contact, reason))
            continue
        seen.add(address)
        eligible.append(contact)
    return eligible, skipped


def preflight(campaign, company):
    from services import entitlements
    from services.campaign_dispatch import email_delivery_enabled
    from services.email_transport import configuration_problem
    if not email_delivery_enabled():
        raise DeliveryError("Email campaign delivery is not available yet; nothing was sent.", 501,
                            code="email_delivery_disabled")
    problem = configuration_problem()
    if problem:
        logger.error("Email campaign transport not configured: %s", problem)
        raise DeliveryError("Email delivery is not configured on this server; nothing was sent.", 503,
                            code="email_transport_unconfigured")
    if not entitlements.has_plan_feature(campaign.company_id, "email_campaigns"):
        raise DeliveryError("Email campaigns are not included in your plan.", 402, code="PLAN_LIMIT",
                            feature="email_campaigns", billing_url="/app/billing")
    if (campaign.status or "draft") not in SENDABLE_STATUSES:
        raise DeliveryError(f"Campaign cannot be sent while status is {campaign.status}.", 409, code="bad_status")
    if not (campaign.subject or "").strip():
        raise DeliveryError("Add a subject before sending.", 400, code="subject_required")
    if not (campaign.html_body or campaign.text_body or "").strip():
        raise DeliveryError("Add the email body before sending.", 400, code="body_required")
    if not (company.postal_address or "").strip():
        raise DeliveryError("Add your business postal address in company settings: the law (CAN-SPAM) requires it "
                            "in every marketing email.", 409, code="postal_address_required")


def prepare_send(campaign, user=None, now=None) -> dict:
    """Validate, materialize recipients and queue. Commits. Raises DeliveryError."""
    from models import CampaignRecipient, Company
    from services import entitlements
    company = db.session.get(Company, campaign.company_id)
    preflight(campaign, company)
    eligible, skipped = _eligible_contacts(campaign)
    if not eligible:
        raise DeliveryError("No eligible recipients: everyone in this audience is unsubscribed, suppressed or has "
                            "no email address.", 409, code="no_eligible_recipients",
                            skipped=len(skipped))
    try:
        entitlements.check_usage_allowance(campaign.company_id, "email_sends", adding=len(eligible), now=now)
    except entitlements.PlanLimitReached as exc:
        raise DeliveryError(str(exc), 402, code="PLAN_LIMIT", feature=exc.feature, limit=exc.limit,
                            eligible=len(eligible), billing_url="/app/billing")

    existing = {r.contact_id: r for r in CampaignRecipient.query
                .filter(CampaignRecipient.campaign_id == campaign.id, CampaignRecipient.status.isnot(None)).all()}
    for contact in eligible:
        row = existing.get(contact.id)
        if row is None:
            db.session.add(CampaignRecipient(campaign_id=campaign.id, company_id=campaign.company_id,
                                             contact_id=contact.id, email=contact.email.strip(), status="pending"))
        elif row.status == "skipped":
            row.status, row.error_message, row.email = "pending", None, contact.email.strip()
    for contact, reason in skipped:
        if contact.id not in existing:
            db.session.add(CampaignRecipient(campaign_id=campaign.id, company_id=campaign.company_id,
                                             contact_id=contact.id, email=(contact.email or "").strip() or None,
                                             status="skipped", error_message=reason))
    campaign.status = "queued"
    campaign.status_reason = None
    campaign.queued_at = now or datetime.utcnow()
    if user is not None and not campaign.created_by_user_id:
        campaign.created_by_user_id = user.id
    db.session.commit()
    return {"queued": True, "eligible": len(eligible), "skipped": len(skipped)}


def promote_due_scheduled(now=None) -> list:
    """Worker: queue scheduled email campaigns whose time has come."""
    from models import Campaign
    now = now or datetime.utcnow()
    due = [c.id for c in Campaign.query.filter(Campaign.status == "scheduled", Campaign.scheduled_at.isnot(None),
                                               Campaign.scheduled_at <= now,
                                               Campaign.company_id.isnot(None)).limit(20).all()]
    db.session.commit()
    promoted = []
    for cid in due:
        claimed = (Campaign.query.filter(Campaign.id == cid, Campaign.status == "scheduled")
                   .update({"status": "draft"}, synchronize_session=False))
        db.session.commit()
        if not claimed:
            continue
        campaign = db.session.get(Campaign, cid)
        try:
            prepare_send(campaign, user=None, now=now)
            promoted.append(cid)
        except DeliveryError as exc:
            db.session.rollback()
            campaign = db.session.get(Campaign, cid)
            campaign.status = "failed_preflight"
            campaign.status_reason = str(exc)[:255]
            db.session.commit()
            logger.warning("Scheduled email campaign %s not sent: %s", cid, exc)
    return promoted


# ── Worker side ──────────────────────────────────────────────────────────────

def run_campaign(campaign_id, heartbeat=None) -> dict:
    from models import Campaign, CampaignRecipient, Company, Contact
    from marketing_api import marketing_skip_reason
    from services import entitlements
    from services.email_transport import OutboundEmail, TransportError, connection
    from services.email_unsubscribe import unsubscribe_url

    campaign = db.session.get(Campaign, campaign_id)
    if campaign is None:
        return {"success": False, "error": "not_found"}
    company = db.session.get(Company, campaign.company_id)
    if campaign.status == "queued":
        campaign.status = "sending"
        campaign.send_started_at = campaign.send_started_at or datetime.utcnow()
        db.session.commit()
    sent = failed = skipped = 0
    halted = None
    while True:
        db.session.refresh(campaign)
        if campaign.status in ("paused", "canceled", "cancelled"):
            halted = campaign.status
            break
        batch = (CampaignRecipient.query
                 .filter_by(campaign_id=campaign_id, company_id=campaign.company_id, status="pending")
                 .order_by(CampaignRecipient.id.asc()).limit(BATCH_SIZE).all())
        if not batch:
            break
        try:
            with connection() as conn:
                for rec in batch:
                    contact = db.session.get(Contact, rec.contact_id) if rec.contact_id else None
                    reason = marketing_skip_reason(contact, "email") if contact is not None else "contact_missing"
                    if not reason and contact.company_id != campaign.company_id:
                        reason = "tenant_mismatch"
                    if reason:
                        rec.status, rec.error_message = "skipped", f"Not sent: {reason} at send time"
                        skipped += 1
                        db.session.commit()
                        continue
                    try:
                        entitlements.check_usage_allowance(campaign.company_id, "email_sends", adding=1)
                    except entitlements.PlanLimitReached as exc:
                        campaign.status, campaign.status_reason = "paused", str(exc)[:255]
                        db.session.commit()
                        halted = "paused"
                        break
                    rec.status = "sending"  # claim before the provider call
                    db.session.commit()
                    subject, body_html, body_text = render(campaign, company, contact, unsubscribe_url(contact))
                    try:
                        message_id = conn.send(OutboundEmail(
                            to=rec.email, subject=subject, html=body_html, text=body_text,
                            from_name=(campaign.from_name or company.name or "LUXit")[:120],
                            reply_to=campaign.reply_to, unsubscribe_url=unsubscribe_url(contact),
                            campaign_id=campaign.id, company_id=campaign.company_id))
                    except TransportError as exc:
                        rec.status, rec.error_message = "failed", str(exc)[:500]
                        failed += 1
                        db.session.commit()
                        continue
                    rec.status, rec.sent_at, rec.provider_message_id = "sent", datetime.utcnow(), message_id
                    entitlements.record_usage(campaign.company_id, "email_sends", 1, commit=False)
                    sent += 1
                    db.session.commit()
        except TransportError as exc:
            # Could not connect / authenticate: stop; the lease expires and a later tick retries.
            logger.error("Email campaign %s transport unavailable: %s", campaign_id, exc)
            raise
        if halted:
            break
        if heartbeat is not None:
            heartbeat()

    if halted:
        return {"success": sent > 0, "sent": sent, "failed": failed, "skipped": skipped, "halted": halted}
    total_sent = CampaignRecipient.query.filter_by(campaign_id=campaign_id, status="sent").count()
    total_failed = CampaignRecipient.query.filter_by(campaign_id=campaign_id, status="failed").count()
    campaign.status = "sent" if total_sent and not total_failed else ("partial" if total_sent else "failed")
    campaign.sent_at = campaign.sent_at or (datetime.utcnow() if total_sent else None)
    campaign.send_completed_at = datetime.utcnow()
    db.session.commit()
    return {"success": total_sent > 0, "sent": sent, "failed": failed, "skipped": skipped,
            "status": campaign.status}


def delivery_summary(campaign) -> dict:
    from sqlalchemy import func
    from models import CampaignRecipient
    rows = (db.session.query(CampaignRecipient.status, func.count(CampaignRecipient.id))
            .filter(CampaignRecipient.campaign_id == campaign.id, CampaignRecipient.status.isnot(None))
            .group_by(CampaignRecipient.status).all())
    counts = {s: 0 for s in ("pending", "sending", "sent", "failed", "skipped")}
    counts.update({status: n for status, n in rows})
    return {"campaign_id": campaign.id, "status": campaign.status, "status_reason": campaign.status_reason,
            "queued_at": campaign.queued_at.isoformat() if campaign.queued_at else None,
            "send_started_at": campaign.send_started_at.isoformat() if campaign.send_started_at else None,
            "send_completed_at": campaign.send_completed_at.isoformat() if campaign.send_completed_at else None,
            "counts": counts}
