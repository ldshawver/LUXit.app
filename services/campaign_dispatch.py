"""Durable campaign delivery queue, processed by the worker (T-13, T-14).

Web requests no longer send campaigns. They validate, materialize recipients
and mark the campaign ``queued``. The worker (``scripts/run_durable_scheduler.py``
→ ``scheduler.init_scheduler``) runs ``dispatch_once`` every few seconds:

1. **Claim** a queued campaign, or one whose previous lease has expired
   (worker crash or restart), by an atomic conditional UPDATE that sets a
   lease owner and expiry. Only one worker can win a given campaign.
2. **Send** its pending recipients in batches. Each recipient is claimed
   (``status='sending'``, committed) before the provider call, so a crash can
   never send it twice; a claimed-but-unconfirmed row is left for review,
   never auto-retried (same rule as the SMS path already had).
3. **Heartbeat** after every batch extends the lease. If another worker has
   taken the lease over, the current one stops.
4. **Release** the lease when the campaign finishes, pauses or fails.

A restart therefore resumes exactly the recipients still ``pending``.

Cut-over is controlled by ``CAMPAIGN_SEND_MODE``:
  * ``worker``: web enqueues; the worker sends (the target state).
  * unset / ``thread``: legacy behaviour (SMS sent in the web process).
    Kept so a web deploy can't strand campaigns before the worker runs this
    code (T-18). Email delivery always uses the worker.
"""
from __future__ import annotations

import logging
import os
import socket
import uuid
from datetime import datetime, timedelta

from sqlalchemy import and_, or_

from extensions import db

logger = logging.getLogger(__name__)

LEASE_SECONDS = int(os.environ.get("CAMPAIGN_DISPATCH_LEASE_SECONDS", "300"))
_OWNER = f"{socket.gethostname()[:30]}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


class LeaseLost(RuntimeError):
    """Another worker took over this campaign's lease; stop sending."""


def send_mode() -> str:
    return "worker" if (os.environ.get("CAMPAIGN_SEND_MODE") or "").strip().lower() == "worker" else "thread"


def worker_mode() -> bool:
    return send_mode() == "worker"


def email_delivery_enabled() -> bool:
    return os.environ.get("EMAIL_CAMPAIGN_DELIVERY_ENABLED") == "1"


def dispatcher_enabled() -> bool:
    """The worker runs the dispatcher when either queue is in use."""
    return worker_mode() or email_delivery_enabled()


def _resumable(model, now):
    """Campaigns a worker may claim: queued and unleased, or a sending
    campaign whose lease (set by this dispatcher) has expired.

    Legacy ``sending`` campaigns that never had a lease (stranded by the old
    web thread) are deliberately NOT resumed automatically: an operator
    decides those (see the runbook).
    """
    return or_(
        and_(model.status == "queued",
             or_(model.dispatch_lease_until.is_(None), model.dispatch_lease_until < now)),
        and_(model.status == "sending", model.dispatch_lease_owner.isnot(None),
             model.dispatch_lease_until.isnot(None), model.dispatch_lease_until < now),
    )


def claim(model, campaign_id, owner=None, now=None) -> bool:
    """Atomically take the lease on one campaign. True if this worker won it."""
    now = now or datetime.utcnow()
    owner = owner or _OWNER
    won = (model.query
           .filter(model.id == campaign_id, _resumable(model, now))
           .update({"dispatch_lease_owner": owner,
                    "dispatch_lease_until": now + timedelta(seconds=LEASE_SECONDS)},
                   synchronize_session=False))
    db.session.commit()
    return bool(won)


def heartbeat(model, campaign_id, owner=None):
    """Extend the lease; raise LeaseLost if someone else holds it now."""
    owner = owner or _OWNER
    renewed = (model.query
               .filter(model.id == campaign_id, model.dispatch_lease_owner == owner)
               .update({"dispatch_lease_until": datetime.utcnow() + timedelta(seconds=LEASE_SECONDS)},
                       synchronize_session=False))
    db.session.commit()
    if not renewed:
        raise LeaseLost(f"{model.__tablename__} {campaign_id}: lease taken over")


def release(model, campaign_id, owner=None):
    """Drop the lease (owner kept for audit; expiry cleared)."""
    owner = owner or _OWNER
    (model.query.filter(model.id == campaign_id, model.dispatch_lease_owner == owner)
     .update({"dispatch_lease_until": None}, synchronize_session=False))
    db.session.commit()


def _candidates(model, now, limit):
    rows = (model.query.with_entities(model.id)
            .filter(_resumable(model, now))
            .order_by(model.id.asc()).limit(limit).all())
    db.session.commit()
    return [r[0] for r in rows]


def _run_sms(campaign_id, owner):
    from models import SMSCampaign
    from services.sms_service import SMSService
    # Released only on a normal return. After an exception the lease is left
    # to expire, so another tick (or worker) resumes the pending recipients.
    result = SMSService.send_campaign(campaign_id, transition=False,
                                      heartbeat=lambda: heartbeat(SMSCampaign, campaign_id, owner))
    release(SMSCampaign, campaign_id, owner)
    return result


def _run_email(campaign_id, owner):
    from models import Campaign
    from services import email_campaign_delivery as email
    result = email.run_campaign(campaign_id, heartbeat=lambda: heartbeat(Campaign, campaign_id, owner))
    release(Campaign, campaign_id, owner)
    return result


def dispatch_once(owner=None, now=None, max_campaigns=5) -> dict:
    """One worker tick: promote due scheduled emails, then claim and send."""
    from models import Campaign, SMSCampaign
    owner = owner or _OWNER
    now = now or datetime.utcnow()
    results = {"sms": {}, "email": {}, "promoted_email": []}

    if email_delivery_enabled():
        from services import email_campaign_delivery as email
        results["promoted_email"] = email.promote_due_scheduled(now=now)

    queues = []
    if worker_mode():
        queues.append(("sms", SMSCampaign, _run_sms))
    if email_delivery_enabled():
        queues.append(("email", Campaign, _run_email))

    handled = 0
    for name, model, runner in queues:
        for campaign_id in _candidates(model, now, max_campaigns):
            if handled >= max_campaigns:
                return results
            if not claim(model, campaign_id, owner=owner, now=now):
                continue  # another worker won it
            handled += 1
            try:
                results[name][campaign_id] = runner(campaign_id, owner)
            except LeaseLost as exc:
                db.session.rollback()
                logger.warning("%s", exc)
                results[name][campaign_id] = {"success": False, "error": "lease_lost"}
            except Exception:
                db.session.rollback()
                logger.exception("%s campaign %s dispatch failed; lease will expire and it will resume",
                                 name, campaign_id)
                results[name][campaign_id] = {"success": False, "error": "dispatch_exception"}
    return results
