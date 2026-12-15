"""Workspace switching must not cross tenant boundaries.

Before this fix, POST /companies/switch/<id> and POST /api/user/set-default-company
created a viewer membership for ANY active company, so any signed-in user could
enter another tenant and read its data.
"""
import json

import pytest
from flask import g
from flask_login import FlaskLoginClient
from werkzeug.security import generate_password_hash

from app import create_app
from extensions import db
from models import Company, SecurityAuditEvent, User, UserCompanyAccess


@pytest.fixture
def ctx():
    app = create_app()
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False, SECRET_KEY="switch-test", SERVER_NAME="localhost")
    app.test_client_class = FlaskLoginClient
    with app.app_context():
        db.create_all()
        home = Company(name="Synthetic Home")
        second = Company(name="Synthetic Second")
        victim = Company(name="Synthetic Victim")
        closed = Company(name="Synthetic Closed", is_active=False)
        db.session.add_all([home, second, victim, closed]); db.session.flush()
        member = User(username="member", email="member@example.test", password_hash=generate_password_hash("pw"),
                      default_company_id=home.id)
        admin = User(username="padmin", email="padmin@example.test", password_hash=generate_password_hash("pw"),
                     is_admin=True, default_company_id=home.id)
        db.session.add_all([member, admin]); db.session.flush()
        db.session.add_all([
            UserCompanyAccess(user_id=member.id, company_id=home.id, role="owner", is_default=True),
            UserCompanyAccess(user_id=member.id, company_id=second.id, role="viewer"),
            UserCompanyAccess(user_id=member.id, company_id=closed.id, role="owner"),
        ])
        db.session.commit()
        yield {"app": app, "client": app.test_client(), "home": home, "second": second, "victim": victim,
               "closed": closed, "member": member, "admin": admin}
        db.session.remove(); db.drop_all()


def login(client, user):
    g.pop("_login_user", None)
    with client.session_transaction() as sess:
        sess.clear()
        sess["_user_id"] = str(user.id)
        sess["_fresh"] = True


def _memberships(user_id, company_id):
    return UserCompanyAccess.query.filter_by(user_id=user_id, company_id=company_id).count()


@pytest.mark.parametrize("endpoint", ["switch", "set_default"])
def test_member_cannot_enter_a_tenant_they_do_not_belong_to(ctx, endpoint):
    member, victim = ctx["member"], ctx["victim"]
    login(ctx["client"], member)
    if endpoint == "switch":
        resp = ctx["client"].post(f"/companies/switch/{victim.id}")
    else:
        resp = ctx["client"].post("/api/user/set-default-company", json={"company_id": victim.id})
    assert resp.status_code == 404
    assert _memberships(member.id, victim.id) == 0
    assert db.session.get(User, member.id).default_company_id == ctx["home"].id
    evt = SecurityAuditEvent.query.filter_by(action="workspace_switch", outcome="denied").one()
    assert evt.company_id == victim.id and evt.actor_user_id == member.id


def test_not_a_member_and_unknown_tenant_look_identical(ctx):
    login(ctx["client"], ctx["member"])
    a = ctx["client"].post(f"/companies/switch/{ctx['victim'].id}")
    b = ctx["client"].post("/companies/switch/999999")
    assert a.status_code == b.status_code == 404
    strip = lambda body: {k: v for k, v in body.items() if k != "request_id"}  # per-request id
    assert strip(a.get_json()) == strip(b.get_json())


def test_member_can_switch_between_their_own_workspaces(ctx):
    member, second = ctx["member"], ctx["second"]
    login(ctx["client"], member)
    resp = ctx["client"].post(f"/companies/switch/{second.id}")
    assert resp.status_code == 200 and resp.get_json()["company_name"] == second.name
    assert db.session.get(User, member.id).default_company_id == second.id
    resp = ctx["client"].post("/api/user/set-default-company", json={"company_id": ctx["home"].id})
    assert resp.status_code == 200
    assert db.session.get(User, member.id).default_company_id == ctx["home"].id


def test_deactivated_membership_cannot_be_switched_to(ctx):
    member, second = ctx["member"], ctx["second"]
    acc = UserCompanyAccess.query.filter_by(user_id=member.id, company_id=second.id).one()
    acc.is_active = False
    db.session.commit()
    login(ctx["client"], member)
    assert ctx["client"].post(f"/companies/switch/{second.id}").status_code == 404


def test_inactive_workspace_cannot_be_switched_to_even_by_a_member(ctx):
    login(ctx["client"], ctx["member"])
    assert ctx["client"].post(f"/companies/switch/{ctx['closed'].id}").status_code == 404


def test_platform_admin_support_entry_is_allowed_and_audited(ctx):
    admin, victim = ctx["admin"], ctx["victim"]
    login(ctx["client"], admin)
    resp = ctx["client"].post(f"/companies/switch/{victim.id}")
    assert resp.status_code == 200
    assert _memberships(admin.id, victim.id) == 1
    evt = SecurityAuditEvent.query.filter_by(action="platform_admin_workspace_entry").one()
    assert evt.company_id == victim.id and evt.actor_user_id == admin.id
    assert json.loads(evt.detail)["via"] == "companies_switch"


def test_bad_company_id_is_rejected(ctx):
    login(ctx["client"], ctx["member"])
    resp = ctx["client"].post("/api/user/set-default-company", json={"company_id": "abc"})
    assert resp.status_code == 400
