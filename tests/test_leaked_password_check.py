import importlib.util
import os

from werkzeug.security import generate_password_hash

from app import create_app
from extensions import db
from models import User


def _load():
    path = os.path.join(os.path.dirname(__file__), "..", "scripts", "check_leaked_default_passwords.py")
    spec = importlib.util.spec_from_file_location("check_leaked", path)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    return mod


def test_reports_only_accounts_using_a_leaked_password(monkeypatch, capsys):
    app = create_app()
    app.config.update(TESTING=True)
    mod = _load()
    with app.app_context():
        db.create_all()
        db.session.add_all([
            User(username="leaky", email="leaky@example.test", password_hash=generate_password_hash("leaked-one")),
            User(username="safe", email="safe@example.test", password_hash=generate_password_hash("unique-strong")),
        ])
        db.session.commit()
        monkeypatch.setenv("LEAKED_PASSWORDS", "leaked-one\nleaked-two")
        assert mod.main(app=app) == 1
        out = capsys.readouterr().out
        assert "leaky" in out and "'safe'" not in out
        monkeypatch.setenv("LEAKED_PASSWORDS", "leaked-two")
        assert mod.main(app=app) == 0
        monkeypatch.delenv("LEAKED_PASSWORDS")
        assert mod.main(app=app) == 2
        db.session.remove(); db.drop_all()
