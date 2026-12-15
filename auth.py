import logging
from urllib.parse import urlparse

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required, login_user, logout_user
from extensions import csrf, db, limiter
from jinja2 import TemplateNotFound
from sqlalchemy import or_, text as db_text
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.security import check_password_hash

from models import Company, User
from services import security_audit

logger = logging.getLogger(__name__)

auth_bp = Blueprint("auth", __name__, url_prefix="/auth", template_folder="templates")

auth_bp = Blueprint(
    "auth",
    __name__,
    url_prefix="/auth",
    template_folder="templates",
)

@auth_bp.app_context_processor
def _signup_flag():
    from services.signup import signup_enabled
    return {"self_serve_signup_enabled": signup_enabled()}


# --------------------------------------------------
# Helpers
# --------------------------------------------------

def _is_safe_next(value: str) -> bool:
    if not value:
        return False
    if value.startswith("/"):
        return True
    try:
        parsed = urlparse(value)
        return not (parsed.scheme or parsed.netloc)
    except Exception:
        return False

# --------------------------------------------------
# Routes
# --------------------------------------------------

def _hub_redirect(user):
    """Return a redirect to the user's preferred hub after login."""
    # Inbox-only users go directly to the Mobile Inbox PWA — never dashboard
    try:
        from models import UserCompanyAccess
        acc = UserCompanyAccess.query.filter_by(user_id=user.id).first()
        if acc and not acc.has_full_app_access() and acc.has_mobile_inbox_access():
            return redirect("/app/inbox")
    except Exception:
        pass
    if getattr(user, 'default_hub', 'sales') == 'marketing':
        return redirect("/marketing-hub")
    return redirect("/dashboard")


@auth_bp.after_request
def no_cache_auth(response):
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response

@auth_bp.route("/login", methods=["GET", "POST"])
@limiter.limit("10 per minute;50 per hour", methods=["POST"])
@csrf.exempt
def login():
    if current_user.is_authenticated:
        return _hub_redirect(current_user)

    if request.method == "POST":
        identifier = (
            request.form.get("username")
            or request.form.get("email")
            or ""
        ).strip()
        password = request.form.get("password") or ""

        logger.info("LOGIN ATTEMPT: identifier=%r, has_password=%s", identifier, bool(password))

        if not identifier or not password:
            logger.warning("LOGIN FAIL: empty identifier or password")
            flash("Username/email and password are required.", "error")
            try:
                return render_template("auth/login.html")
            except TemplateNotFound as exc:
                logger.warning("Auth login template missing: %s", exc)
                return render_template("login.html")

        user = None
        for _attempt in range(3):
            try:
                from extensions import db as _db
                user = User.query.filter(
                    or_(
                        User.username == identifier,
                        User.email == identifier.lower(),
                    )
                ).first()
                break
            except SQLAlchemyError:
                logger.warning("Login query attempt %d failed, retrying...", _attempt + 1)
                try:
                    from extensions import db as _db
                    _db.session.rollback()
                    _db.session.remove()
                except Exception:
                    pass
        else:
            logger.exception("Login query failed after retries")
            flash("Login temporarily unavailable.", "error")
            try:
                return render_template("auth/login.html")
            except TemplateNotFound as exc:
                logger.warning("Auth login template missing: %s", exc)
                return render_template("login.html")

        logger.info("LOGIN: user found=%s, has_hash=%s", user is not None, bool(getattr(user, 'password_hash', None)))

        if not user:
            logger.warning("LOGIN FAIL: user not found for %r", identifier)
            security_audit.record("auth.login", outcome="failure", detail={"reason": "unknown_account"})
            flash("Invalid credentials.", "error")
            try:
                return render_template("auth/login.html")
            except TemplateNotFound as exc:
                logger.warning("Auth login template missing: %s", exc)
                return render_template("login.html")

        if not bool(getattr(user, "is_active", True)):
            logger.warning(
                "LOGIN FAIL: archived/inactive account user_id=%s",
                getattr(user, "id", None),
            )
            security_audit.record("auth.login", outcome="denied", target_user_id=user.id,
                                  detail={"reason": "archived"})
            flash(
                "This account has been archived. Ask an administrator to restore access.",
                "error", )
            try:
                return render_template("auth/login.html")
            except TemplateNotFound as exc:
                logger.warning("Auth login template missing: %s", exc)
                return render_template("login.html")

        if not user.password_hash:
            logger.warning("LOGIN FAIL: user has no password hash for %r", identifier)
            security_audit.record("auth.login", outcome="denied", target_user_id=user.id,
                                  detail={"reason": "no_password"})
            flash("This account doesn't have a password set. Use SSO or ask an admin to set a password.", "error")
            try:
                return render_template("auth/login.html")
            except TemplateNotFound as exc:
                logger.warning("Auth login template missing: %s", exc)
                return render_template("login.html")

        pw_ok = check_password_hash(user.password_hash, password)
        logger.info("LOGIN: password check for user_id=%s ok=%s", user.id, pw_ok)
        if not pw_ok:
            security_audit.record("auth.login", outcome="failure", target_user_id=user.id,
                                  detail={"reason": "bad_password"})
            flash("Invalid credentials.", "error")
            try:
                return render_template("auth/login.html")
            except TemplateNotFound as exc:
                logger.warning("Auth login template missing: %s", exc)
                return render_template("login.html")

        from services.signup import needs_verification
        if needs_verification(user):
            logger.warning("LOGIN FAIL: email not verified user_id=%s", user.id)
            security_audit.record("auth.login", outcome="denied", target_user_id=user.id,
                                  detail={"reason": "email_unverified"})
            flash("Confirm your email address first — we sent you a link. "
                  "Didn't get it? Request a new one below.", "error")
            return render_template("auth/signup_sent.html", show_resend=True)

        from flask import session as _session
        _session.permanent = True
        login_user(user, remember=True)
        revoked = getattr(user, "session_revoked_at", None)
        _session["user_session_revoked_at"] = revoked.isoformat() if revoked else None
        logger.info("LOGIN: after login_user — session keys=%s, _user_id=%s, is_authenticated=%s, user.id=%s, is_secure=%s, scheme=%s",
                    list(_session.keys()), _session.get('_user_id'), current_user.is_authenticated, user.id,
                    request.is_secure, request.environ.get('wsgi.url_scheme'))

        try:
            from models import ActivityLog
            from app import db as _db
            entry = ActivityLog(user_id=user.id, action='Logged in', detail='Session started', icon='log-in')
            _db.session.add(entry)
            _db.session.commit()
        except Exception:
            pass
        security_audit.record("auth.login", actor=user, company_id=user.default_company_id,
                              target_user_id=user.id, detail={"via": "password"})

        # Ensure platform admins keep a company context after restores/DB resets.
        # ``get_default_company`` also performs this fallback, but doing it at
        # login makes the repair explicit and immediately visible in the logs.
        try:
            if getattr(user, "is_admin", False):
                company = user.ensure_default_company_context()
                if company:
                    logger.info(
                        "LOGIN: ensured admin user %s has company %s (%s)",
                        user.id,
                        company.id,
                        company.name,
                    )
        except Exception as _exc:
            logger.warning("LOGIN: company self-heal failed: %s", _exc)
            try:
                from extensions import db as _db2
                _db2.session.rollback()
            except Exception:
                pass

        try:
            from services.posthog_client import track_event, identify_user, group_company
            company = user.get_default_company() if hasattr(user, 'get_default_company') else None
            identify_user(user.id, {
                'email':      user.email,
                'name':       f"{user.first_name or ''} {user.last_name or ''}".strip(),
                'role':       'admin' if user.is_admin else 'member',
                'company':    company.name if company else None,
                'company_id': company.id   if company else None,
                'tenant_id':  company.id   if company else None,
                'plan':       getattr(company, 'billing_tier', None) if company else None,
            })
            track_event(user.id, 'user_login', {
                'method':     'password',
                'company_id': company.id   if company else None,
                'tenant_id':  company.id   if company else None,
            })
            if company:
                group_company(user.id, company.id, company.name,
                              getattr(company, 'billing_tier', None))
        except Exception:
            pass

        nxt = request.args.get("next")
        hub_roots = {"/dashboard", "/marketing-hub"}
        if nxt and _is_safe_next(nxt) and nxt.rstrip("/") not in {h.rstrip("/") for h in hub_roots}:
            return redirect(nxt)

        return _hub_redirect(user)

    try:
        return render_template("auth/login.html")
    except TemplateNotFound as exc:
        logger.warning("Auth login template missing: %s", exc)
        return render_template("login.html")


@auth_bp.route("/forgot-password", methods=["GET", "POST"])
@limiter.limit("5 per 15 minutes", methods=["POST"])
def forgot_password():
    # The reset link is only ever delivered to the account's email address and
    # the response is identical whether or not an account matched: rendering the
    # link here let anyone take over any account (incl. platform admins), and a
    # match/no-match message enumerates accounts.
    sent = False

    if request.method == "POST":
        identifier = (request.form.get("identifier") or "").strip()
        if identifier:
            from extensions import db as _db
            from models import PasswordResetToken
            import secrets, datetime
            try:
                user = User.query.filter(
                    or_(
                        User.email == identifier.lower(),
                        User.username == identifier,
                        User.username == identifier.lower(),
                    )
                ).first()
                if user and user.email and getattr(user, "active", True):
                    token = secrets.token_urlsafe(32)
                    expires = datetime.datetime.utcnow() + datetime.timedelta(hours=2)
                    PasswordResetToken.query.filter_by(user_id=user.id, used=False).update({"used": True})
                    prt = PasswordResetToken(
                        user_id=user.id,
                        token=token,
                        expires_at=expires,
                    )
                    _db.session.add(prt)
                    _db.session.commit()
                    security_audit.record("auth.password_reset.requested", target_user_id=user.id)
                    reset_url = url_for("auth.reset_password", token=token, _external=True)
                    _send_account_email(
                        user.email,
                        "Reset your LUXit password",
                        render_template("auth/email_password_reset.html", user=user, reset_url=reset_url),
                    )
            except Exception as exc:
                _db.session.rollback()
                logger.error("Forgot password error: %s", exc)
            sent = True

    return render_template(
        "auth/forgot_password.html",
        sent=sent,
        admin_email="luke@adiken.com",
    )


def _send_account_email(to_email, subject, html):
    """Deliver an account-security email. Never raises; logs no address."""
    try:
        from email_service import EmailService
        ok = EmailService().send_email(to_email, subject, html)
    except Exception as exc:
        logger.error("Account email send failed: %s", type(exc).__name__)
        ok = False
    if not ok:
        logger.error("Account email '%s' could not be delivered", subject)
    return ok


@auth_bp.route("/reset-password/<token>", methods=["GET", "POST"])
@limiter.limit("10 per hour", methods=["POST"])
def reset_password(token):
    import datetime
    from extensions import db as _db
    from models import PasswordResetToken

    error = None
    success = False

    prt = PasswordResetToken.query.filter_by(token=token).first()

    if not prt or prt.used or prt.expires_at < datetime.datetime.utcnow():
        return render_template("auth/reset_password.html", invalid=True, success=False, error=None)

    if request.method == "POST":
        from werkzeug.security import generate_password_hash
        new_pw  = request.form.get("password") or ""
        confirm = request.form.get("confirm") or ""
        if len(new_pw) < 8:
            error = "Password must be at least 8 characters."
        elif new_pw != confirm:
            error = "Passwords do not match."
        else:
            try:
                user = db.session.get(User, prt.user_id)
                if user:
                    user.password_hash = generate_password_hash(new_pw)
                    # A reset means the old password may be known to someone
                    # else: end every existing session for this account.
                    user.session_revoked_at = datetime.datetime.utcnow()
                    prt.used = True
                    # The link was emailed, so using it proves the address.
                    from models import UserEmailVerification
                    pending = _db.session.get(UserEmailVerification, user.id)
                    if pending is not None and pending.verified_at is None and pending.email == user.email:
                        pending.verified_at = datetime.datetime.utcnow()
                    _db.session.commit()
                    security_audit.record("auth.password_reset.completed", actor=user,
                                          company_id=user.default_company_id, target_user_id=user.id)
                    success = True
                else:
                    error = "User not found."
            except Exception as exc:
                _db.session.rollback()
                logger.error("Reset password error: %s", exc)
                error = "Something went wrong. Please try again."

    return render_template("auth/reset_password.html", invalid=False, success=success, error=error)


@auth_bp.route("/forgot-username", methods=["GET", "POST"])
@limiter.limit("5 per 15 minutes", methods=["POST"])
def forgot_username():
    # Usernames are emailed, never displayed: showing them let anyone map an
    # email address to its login name.
    sent = False

    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        if email:
            from extensions import db as _db
            try:
                user = User.query.filter(User.email == email).first()
                if user and getattr(user, "active", True):
                    _send_account_email(
                        user.email,
                        "Your LUXit username",
                        render_template("auth/email_forgot_username.html", user=user,
                                        login_url=url_for("auth.login", _external=True)),
                    )
            except SQLAlchemyError:
                _db.session.rollback()
            sent = True

    return render_template(
        "auth/forgot_username.html",
        sent=sent,
        admin_email="luke@adiken.com",
    )


@auth_bp.route("/signup", methods=["GET", "POST"])
@limiter.limit("5 per hour;20 per day", methods=["POST"])
def signup():
    from services import signup as svc
    if not svc.signup_enabled():
        abort(404)
    if current_user.is_authenticated:
        return _hub_redirect(current_user)
    if request.method == "GET":
        return render_template("auth/signup.html", form={}, errors=[])

    # Bots fill every field; people never see this one.
    if request.form.get("website"):
        return render_template("auth/signup_sent.html", show_resend=False)

    data, errors = svc.validate(request.form)
    if errors:
        return render_template("auth/signup.html", form=data, errors=errors), 400

    from extensions import _client_ip
    try:
        user, status = svc.create_account(data, ip=_client_ip())
    except SQLAlchemyError:
        # Most likely a concurrent signup for the same email or username.
        db.session.rollback()
        logger.warning("Signup: account creation failed", exc_info=True)
        return render_template("auth/signup_sent.html", show_resend=False)

    if status == "created":
        security_audit.record("auth.signup", actor=user, company_id=user.default_company_id,
                              target_user_id=user.id)
    if status in ("created", "unverified_existing"):
        _send_verification_email(user, **_intended_plan(request.form))
    elif status == "exists":
        _send_account_email(
            user.email,
            "Someone tried to create a LUXit account with your email",
            render_template(
                "auth/email_signup_existing.html",
                user=user,
                login_url=url_for("auth.login", _external=True),
                reset_url=url_for("auth.forgot_password", _external=True),
            ),
        )
    return render_template("auth/signup_sent.html", show_resend=False)


def _intended_plan(source) -> dict:
    """A plan picked on the pricing page, validated against the catalog.

    Only current, sellable plan keys and known intervals pass; anything else
    is dropped, so the value is safe to put in a URL.
    """
    from services import plans as catalog
    plan = catalog.current_plan(str(source.get("plan") or "").strip().lower())
    interval = str(source.get("interval") or "month").strip().lower()
    if plan is None or not plan.monthly_cents or interval not in catalog.INTERVALS:
        return {}
    return {"plan": plan.key, "interval": interval}


def _send_verification_email(user, plan=None, interval=None):
    from services import signup as svc
    if not svc.may_send(user):
        return False
    extra = _intended_plan({"plan": plan, "interval": interval}) if plan else {}
    verify_url = url_for("auth.verify_email", token=svc.make_token(user.id, user.email), _external=True, **extra)
    ok = _send_account_email(
        user.email,
        "Confirm your email for LUXit",
        render_template("auth/email_verify.html", user=user, verify_url=verify_url),
    )
    svc.mark_sent(user)
    return ok


@auth_bp.route("/verify-email/<token>")
@limiter.limit("30 per hour")
def verify_email(token):
    from services import signup as svc
    user, outcome = svc.verify_token(token)
    if outcome == "verified" and user is not None:
        security_audit.record("auth.email_verified", actor=user, company_id=user.default_company_id,
                              target_user_id=user.id)
    if outcome == "verified" and user is not None and user.is_active:
        from flask import session as _session
        _session.permanent = True
        login_user(user, remember=True)
        revoked = getattr(user, "session_revoked_at", None)
        _session["user_session_revoked_at"] = revoked.isoformat() if revoked else None
        flash("Email confirmed. Choose a plan to finish setting up your workspace.", "success")
        return redirect(url_for("main.billing_page", **_intended_plan(request.args)))
    return render_template("auth/verify_result.html", outcome=outcome)


@auth_bp.route("/verify-email/resend", methods=["POST"])
@limiter.limit("5 per hour", methods=["POST"])
def resend_verification():
    from services import signup as svc
    email = (request.form.get("email") or "").strip().lower()
    if email:
        user = User.query.filter(User.email == email).first()
        if user is not None and user.is_active and svc.needs_verification(user):
            _send_verification_email(user)
    # Same answer whether or not the address has an account.
    return render_template("auth/signup_sent.html", show_resend=False, resent=True)


@auth_bp.route("/invite/<token>", methods=["GET", "POST"])
@limiter.limit("20 per hour", methods=["POST"])
def accept_invite(token):
    """Join a workspace from an emailed invitation (T-5).

    Holding the token proves control of the invited inbox, so it may reveal
    whether that address already has an account and counts as verifying it.
    """
    from services import invitations as inv_svc
    from services import signup as signup_svc

    invitation, state = inv_svc.find_by_token(token)
    company = db.session.get(Company, invitation.company_id) if invitation else None
    if state != "pending" or company is None:
        return render_template("auth/invite_result.html", outcome=state if state != "pending" else "invalid")

    def _join(user):
        try:
            inv_svc.accept(invitation, user)
            db.session.commit()
        except inv_svc.InvitationError as exc:
            db.session.rollback()
            return render_template("auth/invite_result.html", outcome="error", message=str(exc), company=company), 409
        security_audit.record("team.invitation.accepted", actor=user, company_id=company.id, target_user_id=user.id,
                              detail={"invitation_id": invitation.id, "role": invitation.role, "via": "existing_account"})
        flash(f"You've joined {company.name}.", "success")
        return _hub_redirect(user)

    if current_user.is_authenticated:
        if (current_user.email or "").strip().lower() != invitation.email:
            return render_template("auth/invite_result.html", outcome="wrong_account", company=company,
                                   invitation=invitation), 403
        if request.method == "POST":
            return _join(current_user)
        return render_template("auth/invite_accept.html", mode="join", company=company, invitation=invitation,
                               token=token, errors=[])

    existing = User.query.filter(db.func.lower(User.email) == invitation.email).first()
    if existing is not None:
        from models import UserEmailVerification
        pending = db.session.get(UserEmailVerification, existing.id)
        if pending is not None and pending.verified_at is None:
            from datetime import datetime as _dt
            pending.verified_at = _dt.utcnow()
            db.session.commit()
        return render_template("auth/invite_accept.html", mode="signin", company=company, invitation=invitation,
                               token=token, errors=[],
                               login_url=url_for("auth.login", next=url_for("auth.accept_invite", token=token)))

    if request.method == "GET":
        return render_template("auth/invite_accept.html", mode="create", company=company, invitation=invitation,
                               token=token, errors=[], form={})

    form = {"full_name": (request.form.get("full_name") or "").strip()}
    password = request.form.get("password") or ""
    errors = []
    if len(form["full_name"]) > 128:
        errors.append("Name is too long.")
    if len(password) < signup_svc.MIN_PASSWORD:
        errors.append(f"Password must be at least {signup_svc.MIN_PASSWORD} characters.")
    elif password != (request.form.get("confirm_password") or ""):
        errors.append("Passwords do not match.")
    if errors:
        return render_template("auth/invite_accept.html", mode="create", company=company, invitation=invitation,
                               token=token, errors=errors, form=form), 400

    from werkzeug.security import generate_password_hash
    first, _, last = form["full_name"].partition(" ")
    user = User(
        username=signup_svc._unique_username(invitation.email),
        email=invitation.email,
        password_hash=generate_password_hash(password),
        is_admin=False,
        default_company_id=company.id,
        first_name=first[:64] or None,
        last_name=last[:64] or None,
    )
    try:
        db.session.add(user)
        db.session.flush()
        inv_svc.accept(invitation, user)
        db.session.commit()
    except inv_svc.InvitationError as exc:
        db.session.rollback()
        return render_template("auth/invite_result.html", outcome="error", message=str(exc), company=company), 409
    except SQLAlchemyError:
        db.session.rollback()
        logger.warning("Invite: account creation failed", exc_info=True)
        return render_template("auth/invite_result.html", outcome="error", company=company,
                               message="We couldn't create your account. Try the link again."), 409

    security_audit.record("team.invitation.accepted", actor=user, company_id=company.id, target_user_id=user.id,
                          detail={"invitation_id": invitation.id, "role": invitation.role, "via": "new_account"})
    from flask import session as _session
    _session.permanent = True
    login_user(user, remember=True)
    _session["user_session_revoked_at"] = None
    flash(f"Welcome to {company.name}.", "success")
    return _hub_redirect(user)


@auth_bp.route("/register", methods=["GET", "POST"])
def register():
    from extensions import db as _db

    admin_exists = False
    try:
        row = _db.session.execute(
            db_text("SELECT 1 FROM \"user\" WHERE is_admin = TRUE LIMIT 1")
        ).fetchone()
        admin_exists = row is not None
    except SQLAlchemyError:
        _db.session.rollback()

    if admin_exists:
        flash("Admin registration is closed — an admin already exists.", "error")
        return redirect(url_for("auth.login"))

    if request.method == "POST":
        from werkzeug.security import generate_password_hash

        username = (request.form.get("username") or "").strip()
        email = (request.form.get("email") or "").strip().lower()
        company_name = (request.form.get("company_name") or "").strip()
        password = request.form.get("password") or ""
        confirm = request.form.get("confirm_password") or ""

        if not all([username, email, password, confirm]):
            flash("All fields are required.", "error")
            return render_template("register.html", is_admin_registration=True)
        if password != confirm:
            flash("Passwords do not match.", "error")
            return render_template("register.html", is_admin_registration=True)
        if len(password) < 8:
            flash("Password must be at least 8 characters.", "error")
            return render_template("register.html", is_admin_registration=True)

        try:
            existing = User.query.filter(
                or_(User.username == username, User.email == email)
            ).first()
            if existing:
                flash("Username or email already taken.", "error")
                return render_template("register.html", is_admin_registration=True)

            company_id = None
            if company_name:
                # Create via the ORM so the canonical Company model column
                # defaults are applied — a raw INSERT skips them and trips the
                # NOT NULL columns that only carry a Python-side default.
                company = Company(name=company_name, is_active=True)
                _db.session.add(company)
                _db.session.flush()
                company_id = company.id

            user = User(
                username=username,
                email=email,
                password_hash=generate_password_hash(password),
                is_admin=True,
            )
            if company_id is not None:
                user.default_company_id = company_id
            _db.session.add(user)
            _db.session.commit()

            login_user(user, remember=True)
            try:
                from services.posthog_client import track_event, identify_user
                identify_user(user.id, {'email': user.email, 'role': 'admin'})
                track_event(user.id, 'user_registered', {
                    'method': 'password',
                    'company_name': company_name or None,
                })
            except Exception:
                pass
            flash("Admin account created successfully!", "success")
            return redirect(url_for("auth.login"))
        except SQLAlchemyError:
            _db.session.rollback()
            logger.exception("Registration failed")
            flash("Registration failed. Please try again.", "error")
            return render_template("register.html", is_admin_registration=True)

    return render_template("register.html", is_admin_registration=True)


@auth_bp.route("/logout")
@login_required
def logout():
    try:
        from flask_login import current_user as _cu
        if _cu.is_authenticated:
            from services.posthog_client import track_event
            track_event(_cu.id, 'user_logout', {})
    except Exception:
        pass
    logout_user()
    return redirect(url_for("auth.login", _external=False))


# --------------------------------------------------
# Session diagnostics (temp debug endpoint)
# --------------------------------------------------

@auth_bp.route("/debug-session")
@csrf.exempt
def debug_session():
    """Session diagnostics — restricted to local/dev environments only."""
    import os
    from flask import session, jsonify, abort
    from flask_login import current_user
    from models import User

    from diagnostics_service import is_diagnostics_admin

    # X-Forwarded-For is client-controlled and behind nginx remote_addr is
    # always loopback, so neither can prove a local caller.
    is_dev = os.environ.get("FLASK_ENV") == "development" or os.environ.get("REPLIT_DEPLOYMENT") or os.environ.get("REPL_ID")

    if not is_dev and not is_diagnostics_admin(current_user):
        abort(404)

    try:
        uid = session.get('_user_id')
        user_from_loader = None
        if uid:
            try:
                user_from_loader = db.session.get(User, int(uid))
            except Exception as e:
                user_from_loader = f"error: {e}"
        return jsonify({
            'session_keys': list(session.keys()),
            'user_id_in_session': uid,
            'user_found_by_loader': str(user_from_loader),
            'is_authenticated': current_user.is_authenticated,
            'is_secure': request.is_secure,
            'scheme': request.environ.get('wsgi.url_scheme'),
            'forwarded_proto': request.headers.get('X-Forwarded-Proto'),
            'cookie_names': [c for c in request.cookies],
        })
    except Exception as exc:
        return jsonify({'error': str(exc)}), 500


# --------------------------------------------------
# Template helper
# --------------------------------------------------

def _render_login():
    try:
        return render_template("auth/login.html")
    except TemplateNotFound as exc:
        logger.warning("Auth login template missing: %s", exc)
        return render_template("login.html")
