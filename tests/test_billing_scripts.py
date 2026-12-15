"""Stripe catalog bootstrap + subscription inventory scripts (MOCKED Stripe)."""
import importlib.util
import json
import os
import types

import pytest

from services import plans as catalog

ROOT = os.path.join(os.path.dirname(__file__), "..")


def _load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "scripts", f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Pager(list):
    def auto_paging_iter(self):
        return iter(self)


class FakeStripe:
    def __init__(self, prices=None):
        self.api_key = None
        self.prices = prices or {}
        self.products = []
        self.created_prices = []
        fake = self

        class Price:
            @staticmethod
            def list(lookup_keys, active=True, limit=3):
                return types.SimpleNamespace(data=list(fake.prices.get(lookup_keys[0], [])))

            @staticmethod
            def create(**kw):
                price = types.SimpleNamespace(id=f"price_{len(fake.created_prices)}", unit_amount=kw["unit_amount"],
                                              currency=kw["currency"], recurring=kw.get("recurring"))
                fake.created_prices.append(kw)
                fake.prices.setdefault(kw["lookup_key"], []).append(price)
                return price

            @staticmethod
            def modify(*a, **k):
                raise AssertionError("bootstrap must never modify an existing price")

        class Product:
            @staticmethod
            def list(active=True, limit=100):
                return _Pager(fake.products)

            @staticmethod
            def create(**kw):
                p = types.SimpleNamespace(id=f"prod_{len(fake.products)}", metadata=kw["metadata"])
                fake.products.append(p)
                return p

        self.Price, self.Product = Price, Product


def test_bootstrap_refuses_live_and_missing_keys(monkeypatch, capsys):
    mod = _load("stripe_bootstrap_catalog")
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    assert mod.main([], stripe_module=FakeStripe()) == 2
    for live in ("sk_live_abc", "rk_live_abc", "pk_test_abc"):
        monkeypatch.setenv("STRIPE_SECRET_KEY", live)
        assert mod.main(["--apply"], stripe_module=FakeStripe()) == 2
    out = capsys.readouterr()
    assert "sk_live_abc" not in out.out + out.err   # key never printed


def test_bootstrap_dry_run_then_apply_is_idempotent(monkeypatch, capsys):
    mod = _load("stripe_bootstrap_catalog")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_abc")
    fake = FakeStripe()
    assert mod.main([], stripe_module=fake) == 0
    report = json.loads(capsys.readouterr().out)
    wanted = [k for k, r in catalog.PRICE_INDEX.items() if r.plan.version == catalog.CURRENT_VERSION]
    assert len(report["would_create"]) == len(wanted) and fake.created_prices == []
    assert mod.main(["--apply"], stripe_module=fake) == 0
    created = {p["lookup_key"]: p for p in fake.created_prices}
    assert set(created) == set(wanted)
    assert created["luxit_v2026_12_agency_annual"]["unit_amount"] == 999_000
    assert created["luxit_v2026_12_agency_annual"]["recurring"]["interval"] == "year"
    assert "recurring" not in created["luxit_v2026_12_business_onboarding"]     # one-time
    capsys.readouterr()
    assert mod.main(["--apply"], stripe_module=fake) == 0                       # re-run: nothing new
    assert len(fake.created_prices) == len(wanted)


def test_bootstrap_reports_conflicting_price_without_touching_it(monkeypatch, capsys):
    mod = _load("stripe_bootstrap_catalog")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_abc")
    wrong = types.SimpleNamespace(id="price_old", unit_amount=14_900, currency="usd",
                                  recurring={"interval": "month"})
    fake = FakeStripe(prices={"luxit_v2026_12_professional_monthly": [wrong]})
    assert mod.main(["--apply"], stripe_module=fake) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["conflicts"][0]["lookup_key"] == "luxit_v2026_12_professional_monthly"
    assert "luxit_v2026_12_professional_monthly" not in {p["lookup_key"] for p in fake.created_prices}


def test_inventory_classifies_and_is_read_only(capsys):
    from app import create_app
    from extensions import db
    from models import Company, CompanyPlanPolicy
    mod = _load("inspect_billing_subscriptions")
    app = create_app()
    app.config.update(TESTING=True)
    with app.app_context():
        db.create_all()
        rows = [
            Company(name="Legacy", stripe_subscription_id="sub_l", stripe_customer_id="cus_l",
                    stripe_price_lookup_key="luxit_professional_monthly", billing_status="active"),
            Company(name="New", stripe_subscription_id="sub_n", stripe_customer_id="cus_n",
                    stripe_price_lookup_key="luxit_v2026_12_business_monthly", billing_status="active"),
            Company(name="Odd", stripe_subscription_id="sub_o", stripe_customer_id="cus_o",
                    stripe_price_lookup_key="price_handmade", billing_status="grace_period"),
            Company(name="Free"),
        ]
        db.session.add_all(rows)
        db.session.commit()
        db.session.add(CompanyPlanPolicy(company_id=rows[1].id, plan_source="self_serve"))
        db.session.commit()
        before = Company.query.count()

        class Sub(dict):
            pass

        def sub(sid, status, lk, amount, coupon=None):
            return Sub(id=sid, customer="cus", status=status, trial_end=None, cancel_at_period_end=False,
                       metadata={"company_id": "1"}, discount={"coupon": coupon} if coupon else None,
                       items={"data": [{"quantity": 1, "price": {"id": f"price_{lk}", "lookup_key": lk,
                                                                 "unit_amount": amount, "currency": "usd",
                                                                 "recurring": {"interval": "month"}}}]})
        subs = _Pager([sub("sub_l", "active", "luxit_professional_monthly", 49_900),
                       sub("sub_t", "trialing", "luxit_v2026_12_essentials_monthly", 9_900),
                       sub("sub_c", "canceled", "luxit_starter_monthly", 19_900),
                       sub("sub_z", "active", "luxit_v2026_12_agency_monthly", 99_900, coupon={"percent_off": 100})])
        fake = types.SimpleNamespace(api_key=None, Subscription=types.SimpleNamespace(list=lambda **kw: subs))
        os.environ["STRIPE_INSPECT_KEY"] = "rk_test_readonly"
        try:
            assert mod.main(["--stripe"], app=app, stripe_module=fake) == 0
        finally:
            os.environ.pop("STRIPE_INSPECT_KEY", None)
        out = capsys.readouterr().out
        report = json.loads(out[out.index('{\n  "read_only"'):])   # app startup lines precede the JSON
        dbr, sr = report["database"], report["stripe"]
        assert dbr["by_key_class"] == {"legacy_base": 1, "current_base": 1, "unknown": 1}
        assert dbr["legacy_subscribers"][0]["lookup_key"] == "luxit_professional_monthly"
        assert dbr["unknown_key_subscribers"][0]["lookup_key"] == "price_handmade"
        assert [s["subscription"] for s in sr["legacy_price_subscriptions"]] == ["sub_l", "sub_c"]
        assert [s["subscription"] for s in sr["trialing"]] == ["sub_t"]
        assert [s["subscription"] for s in sr["complimentary"]] == ["sub_z"]
        assert sr["canceled"] == ["sub_c"]
        assert [s["subscription"] for s in sr["active_paying"]] == ["sub_l"]
        assert Company.query.count() == before
        db.session.remove()
        db.drop_all()
