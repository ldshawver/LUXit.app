"""Durable campaign delivery queue: email delivery (T-13) and SMS off the web (T-14).

MOCKED: SMS provider calls go to a stub ``SMSService.send_sms``; email goes to
a fake SMTP connection (or the ``log`` transport). No real Twilio, SMTP or
OpenAI traffic. All tenants are synthetic.
"""
import smtplib
from datetime import datetime, timedelta

import pytest
from flask import g
from werkzeug.security import generate_password_hash

from app import create_app
from extensions import db
from models import (Campaign, CampaignRecipient, Company, CompanyPlanPolicy, Contact, SMSCampaign, SMSRecipient,
                    TenantUsageCounter, TwilioAccount, TwilioPhoneNumber, User, UserCompanyAccess)
from services import campaign_dispatch
from services.sms_service import SMSService

SMTP_ENV = {"EMAIL_CAMPAIGN_SMTP_HOST": "smtp.test.invalid", "EMAIL_CAMPAIGN_SMTP_PORT": "587",
            "EMAIL_CAMPAIGN_SMTP_USERNAME": "user", "EMAIL_CAMPAIGN_SMTP_PASSWORD": "secret-not-logged",
            "EMAIL_CAMPAIGN_FROM_ADDRESS": "campaigns@mail.luxit.test"}


class FakeSMTP:
    """MOCKED smtplib.SMTP: records messages, can refuse chosen addresses."""
    sent = []
    refuse = set()

    def __init__(self, host, port, timeout=None):
        self.host = host

    def starttls(self, context=None):
        pass

    def login(self, user, password):
        pass

    def send_message(self, msg):
        if msg["To"] in FakeSMTP.refuse:
            raise smtplib.SMTPRecipientsRefused({msg["To"]: (550, b"no such user")})
        FakeSMTP.sent.append(msg)
        return {}

    def quit(self):
        pass


@pytest.fixture
def env(monkeypatch):
    for k, v in SMTP_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr("services.email_transport.smtplib.SMTP", FakeSMTP)
    FakeSMTP.sent, FakeSMTP.refuse = [], set()
    app = create_app()
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False, SECRET_KEY="delivery-test", SERVER_NAME="localhost")
    with app.app_context():
        db.create_all()
        from services import license_service
        license_service._reset_internal_owner_table_cache()
        company = Company(name="Synthetic Sender Co", postal_address="100 Test St\nSacramento, CA 95814")
        other = Company(name="Synthetic Other Co", postal_address="1 Elsewhere")
        db.session.add_all([company, other])
        db.session.flush()
        admin = User(username="ops-admin", email="ops-admin@example.test", is_admin=True,
                     default_company_id=company.id, password_hash=generate_password_hash("pw"))
        editor = User(username="editor", email="editor@example.test", default_company_id=company.id,
                      password_hash=generate_password_hash("pw"))
        viewer = User(username="viewer", email="viewer@example.test", default_company_id=company.id,
                      password_hash=generate_password_hash("pw"))
        outsider = User(username="outsider", email="outsider@example.test", default_company_id=other.id,
                        password_hash=generate_password_hash("pw"))
        db.session.add_all([admin, editor, viewer, outsider])
        db.session.flush()
        db.session.add_all([
            UserCompanyAccess(user_id=admin.id, company_id=company.id, role="admin", is_default=True),
            UserCompanyAccess(user_id=editor.id, company_id=company.id, role="editor", is_default=True),
            UserCompanyAccess(user_id=viewer.id, company_id=company.id, role="viewer", is_default=True),
            UserCompanyAccess(user_id=outsider.id, company_id=other.id, role="owner", is_default=True),
        ])
        db.session.commit()
        yield {"app": app, "client": app.test_client(), "company": company, "other": other, "admin": admin,
               "editor": editor, "viewer": viewer, "outsider": outsider}
        db.session.remove()
        db.drop_all()


def login(client, user):
    g.pop("_login_user", None)
    with client.session_transaction() as sess:
        sess.clear()
        sess["_user_id"] = str(user.id)
        sess["_fresh"] = True


# ── SMS (T-14) ──────────────────────────────────────────────────────────────

def _sms_campaign(company, count, batch_size=50):
    account = TwilioAccount(company_id=company.id, from_phone="+15550009999", is_active=True)
    account.set_account_sid("ACqueue")
    account.set_auth_token("token")
    line = TwilioPhoneNumber(company_id=company.id, phone_number="+15550009999", is_active=True, sms_enabled=True,
                             campaign_sender_enabled=True, is_primary=True)
    db.session.add_all([account, line])
    db.session.flush()
    from models import Segment
    segment = Segment(company_id=company.id, name=f"queue-{count}-{batch_size}")
    db.session.add(segment)
    db.session.flush()
    campaign = SMSService.create_campaign("Queue test", "Hello", company_id=company.id)
    campaign.from_phone_number_id, campaign.from_phone_number = line.id, line.phone_number
    campaign.batch_size = batch_size
    campaign.segment = segment.name
    campaign.selected_tag_ids = [segment.id]
    campaign.audience_filter = {"selected_tag_ids": [segment.id]}
    contacts = [Contact(company_id=company.id, phone=f"+1415555{i:04d}", tags=segment.name, sms_marketing_opt_in=True,
                        sms_consent_status="opted_in") for i in range(count)]
    db.session.add_all(contacts)
    db.session.flush()
    SMSService.add_recipients(campaign.id, [c.id for c in contacts])
    return campaign


@pytest.fixture
def sms_sent(monkeypatch):
    sent = []

    def fake_send(to_number, message, company_id=None, from_phone=None, media_urls=None):
        sent.append(to_number)
        return {"success": True, "message_sid": f"SM{len(sent):05d}"}

    monkeypatch.setattr(SMSService, "send_sms", classmethod(lambda cls, *a, **k: fake_send(*a, **k)))
    return sent


def test_worker_mode_web_request_only_enqueues(env, sms_sent, monkeypatch):
    monkeypatch.setenv("CAMPAIGN_SEND_MODE", "worker")
    campaign = _sms_campaign(env["company"], 3)
    login(env["client"], env["admin"])
    resp = env["client"].post(f"/sms/campaign/{campaign.id}/send")
    assert resp.status_code in (302, 303)
    db.session.expire_all()
    assert campaign.status == "queued" and campaign.queued_at is not None
    assert sms_sent == []                                     # nothing sent in the web request
    result = campaign_dispatch.dispatch_once()
    assert result["sms"][campaign.id]["sent"] == 3
    db.session.expire_all()
    assert campaign.status == "completed" and campaign.dispatch_lease_until is None
    assert SMSRecipient.query.filter_by(campaign_id=campaign.id, status="sent").count() == 3


def test_sms_send_survives_a_worker_crash_without_double_sending(env, sms_sent, monkeypatch):
    monkeypatch.setenv("CAMPAIGN_SEND_MODE", "worker")
    campaign = _sms_campaign(env["company"], 5, batch_size=2)
    assert SMSService.enqueue_campaign_send(campaign.id, user=env["admin"])["queued"] is True
    real_heartbeat = campaign_dispatch.heartbeat
    calls = {"n": 0}

    def dying_heartbeat(model, cid, owner=None):
        calls["n"] += 1
        raise RuntimeError("worker process killed")          # dies right after the first batch

    monkeypatch.setattr(campaign_dispatch, "heartbeat", dying_heartbeat)
    campaign_dispatch.dispatch_once(owner="worker-a")
    db.session.expire_all()
    assert len(sms_sent) == 2 and campaign.status == "sending"
    assert campaign.dispatch_lease_owner == "worker-a" and campaign.dispatch_lease_until is not None
    # Lease still valid: another worker must not take it yet.
    monkeypatch.setattr(campaign_dispatch, "heartbeat", real_heartbeat)
    assert campaign_dispatch.dispatch_once(owner="worker-b")["sms"] == {}
    # After the lease expires (restart), the next worker resumes the pending rest.
    later = datetime.utcnow() + timedelta(seconds=campaign_dispatch.LEASE_SECONDS + 5)
    campaign_dispatch.dispatch_once(owner="worker-b", now=later)
    db.session.expire_all()
    assert len(sms_sent) == 5 and len(set(sms_sent)) == 5        # each number exactly once
    assert campaign.status == "completed" and campaign.dispatch_lease_owner == "worker-b"


def test_only_one_worker_can_claim_a_campaign(env, sms_sent, monkeypatch):
    monkeypatch.setenv("CAMPAIGN_SEND_MODE", "worker")
    campaign = _sms_campaign(env["company"], 1)
    SMSService.enqueue_campaign_send(campaign.id, user=env["admin"])
    assert campaign_dispatch.claim(SMSCampaign, campaign.id, owner="a") is True
    assert campaign_dispatch.claim(SMSCampaign, campaign.id, owner="b") is False
    with pytest.raises(campaign_dispatch.LeaseLost):
        campaign_dispatch.heartbeat(SMSCampaign, campaign.id, owner="b")


def test_legacy_stranded_sending_campaign_is_not_auto_resumed(env, sms_sent, monkeypatch):
    monkeypatch.setenv("CAMPAIGN_SEND_MODE", "worker")
    campaign = _sms_campaign(env["company"], 2)
    campaign.status = "sending"          # stranded by the old web thread: no lease
    db.session.commit()
    later = datetime.utcnow() + timedelta(days=1)
    assert campaign_dispatch.dispatch_once(now=later)["sms"] == {}
    assert sms_sent == []


def test_scheduled_sms_in_worker_mode_is_enqueued_not_sent_inline(env, sms_sent, monkeypatch):
    monkeypatch.setenv("CAMPAIGN_SEND_MODE", "worker")
    campaign = _sms_campaign(env["company"], 2)
    monkeypatch.setattr("services.contact_audience.resolve_sms_campaign_recipients",
                        lambda c, materialize=True: {"counts": {"eligible_recipients": 2, "explanation": ""}})
    campaign.status, campaign.scheduled_at = "scheduled", datetime.utcnow() - timedelta(minutes=1)
    db.session.commit()
    result = SMSService.execute_scheduled_campaign(campaign.id)
    assert result.get("queued") is True and sms_sent == []
    campaign_dispatch.dispatch_once()
    assert len(sms_sent) == 2


def test_thread_mode_is_still_the_default(monkeypatch):
    monkeypatch.delenv("CAMPAIGN_SEND_MODE", raising=False)
    assert campaign_dispatch.send_mode() == "thread"
    monkeypatch.setenv("CAMPAIGN_SEND_MODE", "WORKER")
    assert campaign_dispatch.worker_mode() is True


# ── Email (T-13) ────────────────────────────────────────────────────────────

def _contacts(company, n, **kw):
    rows = [Contact(company_id=company.id, email=f"person{i}@example.test", first_name=f"P{i}", is_active=True, **kw)
            for i in range(n)]
    db.session.add_all(rows)
    db.session.commit()
    return rows


def _email_campaign(env, **fields):
    login(env["client"], env["editor"])
    body = {"name": "Spring", "subject": "Hi {{first_name}}", "html_body": "<p>Hello {{first_name}}!</p>",
            "from_name": "Sender Co", "reply_to": "owner@sender.test"}
    body.update(fields)
    r = env["client"].post("/api/marketing/campaigns", json=body)
    assert r.status_code == 201, r.get_json()
    return db.session.get(Campaign, r.get_json()["campaign"]["id"])


def test_email_send_is_honest_when_delivery_is_off(env, monkeypatch):
    monkeypatch.delenv("EMAIL_CAMPAIGN_DELIVERY_ENABLED", raising=False)
    _contacts(env["company"], 2)
    c = _email_campaign(env)
    r = env["client"].post(f"/api/marketing/campaigns/{c.id}/send")
    assert r.status_code == 501 and r.get_json()["eligible"] == 2
    assert CampaignRecipient.query.filter_by(campaign_id=c.id).count() == 0


def test_email_send_refuses_without_transport_or_postal_address(env, monkeypatch):
    monkeypatch.setenv("EMAIL_CAMPAIGN_DELIVERY_ENABLED", "1")
    _contacts(env["company"], 1)
    c = _email_campaign(env)
    monkeypatch.delenv("EMAIL_CAMPAIGN_SMTP_PASSWORD")
    r = env["client"].post(f"/api/marketing/campaigns/{c.id}/send")
    assert r.status_code == 503 and "secret-not-logged" not in r.get_data(as_text=True)
    monkeypatch.setenv("EMAIL_CAMPAIGN_SMTP_PASSWORD", "secret-not-logged")
    env["company"].postal_address = None
    db.session.commit()
    r = env["client"].post(f"/api/marketing/campaigns/{c.id}/send")
    assert r.status_code == 409 and r.get_json()["code"] == "postal_address_required"


def test_email_end_to_end_with_suppression_personalization_and_footer(env, monkeypatch):
    monkeypatch.setenv("EMAIL_CAMPAIGN_DELIVERY_ENABLED", "1")
    ok = _contacts(env["company"], 2)
    ok[0].first_name = "<b>Eve</b>"
    unsub = Contact(company_id=env["company"].id, email="gone@example.test", do_not_email=True, is_active=True)
    dup = Contact(company_id=env["company"].id, email="PERSON0@example.test", is_active=True)
    noaddr = Contact(company_id=env["company"].id, phone="+15551112222", is_active=True)
    foreign = Contact(company_id=env["other"].id, email="other@example.test", is_active=True)
    db.session.add_all([unsub, dup, noaddr, foreign])
    db.session.commit()
    c = _email_campaign(env, html_body="<p>Hello {{first_name}}! {{ 7*7 }} {{config}}</p>")
    r = env["client"].post(f"/api/marketing/campaigns/{c.id}/send")
    assert r.status_code == 202, r.get_json()
    assert (r.get_json()["eligible"], r.get_json()["skipped"]) == (2, 3)
    assert FakeSMTP.sent == []                                   # queued, not sent in the request
    campaign_dispatch.dispatch_once()
    db.session.expire_all()
    assert c.status == "sent" and len(FakeSMTP.sent) == 2
    first = next(m for m in FakeSMTP.sent if m["To"] == "person0@example.test")
    html = first.get_body(("html",)).get_content()
    text = first.get_body(("plain",)).get_content()
    assert "&lt;b&gt;Eve&lt;/b&gt;" in html and "<b>Eve</b>" not in html     # escaped, not injected
    assert "{{ 7*7 }}" in html and "{{config}}" in html                       # never evaluated
    assert "100 Test St<br>Sacramento, CA 95814" in html and "Sacramento, CA 95814" in text
    assert first["List-Unsubscribe"].startswith("<") and "/email/unsubscribe/" in first["List-Unsubscribe"]
    assert first["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert first["Reply-To"] == "owner@sender.test" and "Sender Co" in first["From"]
    assert first["Subject"] == "Hi <b>Eve</b>"                   # plain-text header, no HTML context
    reasons = {r.error_message for r in CampaignRecipient.query.filter_by(campaign_id=c.id, status="skipped")}
    assert reasons == {"do_not_email", "duplicate_email", "missing_email"}
    assert CampaignRecipient.query.filter_by(campaign_id=c.id, email="other@example.test").count() == 0
    usage = TenantUsageCounter.query.filter_by(company_id=env["company"].id, metric="email_sends").one()
    assert usage.quantity == 2
    detail = env["client"].get(f"/api/marketing/campaigns/{c.id}/delivery").get_json()
    assert detail["counts"]["sent"] == 2 and detail["counts"]["skipped"] == 3


def test_unsubscribe_after_queueing_still_wins(env, monkeypatch):
    monkeypatch.setenv("EMAIL_CAMPAIGN_DELIVERY_ENABLED", "1")
    people = _contacts(env["company"], 2)
    c = _email_campaign(env)
    assert env["client"].post(f"/api/marketing/campaigns/{c.id}/send").status_code == 202
    people[1].do_not_email = True
    db.session.commit()
    campaign_dispatch.dispatch_once()
    assert [m["To"] for m in FakeSMTP.sent] == ["person0@example.test"]
    row = CampaignRecipient.query.filter_by(campaign_id=c.id, contact_id=people[1].id).one()
    assert row.status == "skipped" and "at send time" in row.error_message


def test_permanent_smtp_failure_marks_recipient_failed(env, monkeypatch):
    monkeypatch.setenv("EMAIL_CAMPAIGN_DELIVERY_ENABLED", "1")
    _contacts(env["company"], 2)
    FakeSMTP.refuse = {"person1@example.test"}
    c = _email_campaign(env)
    env["client"].post(f"/api/marketing/campaigns/{c.id}/send")
    campaign_dispatch.dispatch_once()
    db.session.expire_all()
    assert c.status == "partial"
    assert CampaignRecipient.query.filter_by(campaign_id=c.id, status="failed").one().email == "person1@example.test"


def test_email_allowance_is_checked_before_queueing(env, monkeypatch):
    monkeypatch.setenv("EMAIL_CAMPAIGN_DELIVERY_ENABLED", "1")
    db.session.add(CompanyPlanPolicy(company_id=env["company"].id, plan_source="self_serve"))   # free plan
    db.session.commit()
    monkeypatch.setenv("LUXIT_ALLOWANCE__FREE__EMAIL_SENDS", "2")
    _contacts(env["company"], 3)
    c = _email_campaign(env)
    r = env["client"].post(f"/api/marketing/campaigns/{c.id}/send")
    assert r.status_code == 402 and r.get_json()["code"] == "PLAN_LIMIT"
    assert CampaignRecipient.query.filter_by(campaign_id=c.id).count() == 0   # nothing half-queued


def test_pause_then_resume_continues_where_it_stopped(env, monkeypatch):
    monkeypatch.setenv("EMAIL_CAMPAIGN_DELIVERY_ENABLED", "1")
    monkeypatch.setattr("services.email_campaign_delivery.BATCH_SIZE", 2)
    _contacts(env["company"], 5)
    c = _email_campaign(env)
    env["client"].post(f"/api/marketing/campaigns/{c.id}/send")

    def pause_after_first_batch(model, cid, owner=None):
        Campaign.query.filter_by(id=cid).update({"status": "paused"})
        db.session.commit()

    monkeypatch.setattr(campaign_dispatch, "heartbeat", pause_after_first_batch)
    campaign_dispatch.dispatch_once()
    db.session.expire_all()
    assert c.status == "paused" and len(FakeSMTP.sent) == 2
    assert env["client"].post(f"/api/marketing/campaigns/{c.id}/send").status_code == 202   # resume
    monkeypatch.undo()
    for k, v in SMTP_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("EMAIL_CAMPAIGN_DELIVERY_ENABLED", "1")
    monkeypatch.setattr("services.email_transport.smtplib.SMTP", FakeSMTP)
    campaign_dispatch.dispatch_once()
    db.session.expire_all()
    assert c.status == "sent" and len(FakeSMTP.sent) == 5
    assert len({m["To"] for m in FakeSMTP.sent}) == 5


def test_pause_endpoint(env, monkeypatch):
    monkeypatch.setenv("EMAIL_CAMPAIGN_DELIVERY_ENABLED", "1")
    _contacts(env["company"], 1)
    c = _email_campaign(env)
    assert env["client"].post(f"/api/marketing/campaigns/{c.id}/pause").status_code == 409   # draft
    env["client"].post(f"/api/marketing/campaigns/{c.id}/send")
    assert env["client"].post(f"/api/marketing/campaigns/{c.id}/pause").status_code == 200
    campaign_dispatch.dispatch_once()
    assert FakeSMTP.sent == []


def test_scheduled_email_is_promoted_by_the_worker(env, monkeypatch):
    monkeypatch.setenv("EMAIL_CAMPAIGN_DELIVERY_ENABLED", "1")
    _contacts(env["company"], 1)
    due = _email_campaign(env, status="scheduled",
                          scheduled_at=(datetime.utcnow() - timedelta(minutes=1)).isoformat())
    later = _email_campaign(env, status="scheduled",
                            scheduled_at=(datetime.utcnow() + timedelta(days=1)).isoformat())
    nobody = _email_campaign(env, status="scheduled", html_body="",
                             scheduled_at=(datetime.utcnow() - timedelta(minutes=1)).isoformat())
    result = campaign_dispatch.dispatch_once()
    db.session.expire_all()
    assert result["promoted_email"] == [due.id]
    assert due.status == "sent" and later.status == "scheduled"
    assert nobody.status == "failed_preflight" and "body" in nobody.status_reason


def test_email_permissions_and_tenant_isolation(env, monkeypatch):
    monkeypatch.setenv("EMAIL_CAMPAIGN_DELIVERY_ENABLED", "1")
    _contacts(env["company"], 1)
    c = _email_campaign(env)
    login(env["client"], env["viewer"])
    assert env["client"].post(f"/api/marketing/campaigns/{c.id}/send").status_code == 403
    login(env["client"], env["outsider"])
    assert env["client"].post(f"/api/marketing/campaigns/{c.id}/send").status_code == 404
    assert env["client"].get(f"/api/marketing/campaigns/{c.id}/delivery").status_code == 404
    assert FakeSMTP.sent == []


def test_client_cannot_set_delivery_status(env):
    c = _email_campaign(env)
    r = env["client"].put(f"/api/marketing/campaigns/{c.id}", json={"status": "sent"})
    assert r.status_code == 400
    r = env["client"].put(f"/api/marketing/campaigns/{c.id}", json={"reply_to": "not-an-address"})
    assert r.status_code == 400


def test_log_transport_refused_in_production(monkeypatch):
    from services import email_transport
    monkeypatch.setenv("EMAIL_CAMPAIGN_TRANSPORT", "log")
    monkeypatch.setenv("LUXIT_ENV", "production")
    assert "not allowed in production" in email_transport.configuration_problem()
    monkeypatch.setenv("LUXIT_ENV", "staging")
    assert email_transport.configuration_problem() is None
