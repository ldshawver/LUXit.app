#!/usr/bin/env python3
"""READ-ONLY: find accounts whose password is one that was committed to this public repo.

Older deployment scripts and docs contained hard-coded admin passwords. They
were removed from the working tree, but remain in public git history, so treat
them as leaked. This script compares every user's password hash against those
values and prints matching accounts. It never changes data.

The candidate list comes from the LEAKED_PASSWORDS environment variable
(newline-separated) so the values are not re-committed here. Example:

    LEAKED_PASSWORDS="$(cat /root/leaked-passwords.txt)" \\
        /root/lux-email-bot/.venv/bin/python scripts/check_leaked_default_passwords.py

Exit code 1 if any account matches (rotate those passwords), else 0.
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def main(app=None) -> int:
    candidates = [p for p in (os.environ.get("LEAKED_PASSWORDS") or "").splitlines() if p.strip()]
    if not candidates:
        print("Set LEAKED_PASSWORDS (newline-separated) to the passwords to check.", file=sys.stderr)
        return 2
    if app is None:
        from app import app as _app
        app = _app
    from models import User

    matches = []
    with app.app_context():
        for user in User.query.order_by(User.id).all():
            if not user.password_hash:
                continue
            if any(user.check_password(pw) for pw in candidates):
                matches.append(user)
        for user in matches:
            print(f"MATCH user_id={user.id} username={user.username!r} email={user.email!r} is_admin={bool(user.is_admin)}")
    print(f"checked {len(candidates)} leaked value(s); {len(matches)} account(s) need a password change")
    return 1 if matches else 0


if __name__ == "__main__":
    sys.exit(main())
