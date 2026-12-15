"""LUXit plan catalog — the single source of truth for plans, prices and limits.

Everything that shows or enforces a plan reads from here: checkout, the Stripe
webhook, the entitlement resolver, the marketing pricing pages, the in-app
billing page and ``GET /api/plans`` (PWA / native app).

Versioning
----------
Every published plan belongs to a pricing version (``v2026_11`` legacy,
``v2026_12`` current). A workspace's terms are determined by the Stripe lookup
key it subscribed to (``company.stripe_price_lookup_key``), so publishing a new
version never changes an existing subscription. **Published versions are
immutable**: change prices or limits by adding a new version, never by editing
an old one (``tests/test_plan_catalog.py`` pins their contents).

Amounts are in US cents. Stripe holds the authoritative price objects; the
amounts here are what ``scripts/stripe_bootstrap_catalog.py`` creates in Stripe
**test mode** and what the website displays. The bootstrap verifies they match.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Optional

CURRENT_VERSION = "v2026_12"
LEGACY_VERSION = "v2026_11"
INTERVALS = ("month", "year")

# ── Features ─────────────────────────────────────────────────────────────────
# ``accepted``: passed acceptance testing, so it may be advertised publicly.
# ``enforced``: the server gates it by plan today (otherwise the catalog only
# records the intended packaging). Update both only with evidence: an
# acceptance report entry and a gate with tests.
@dataclass(frozen=True)
class Feature:
    key: str
    label: str
    accepted: bool
    enforced: bool


FEATURES = {f.key: f for f in (
    Feature("crm_core", "CRM, unified contacts and timelines", accepted=True, enforced=False),
    Feature("segments", "Contact segmentation", accepted=False, enforced=False),
    Feature("email_campaigns", "Email campaigns", accepted=False, enforced=False),
    Feature("marketing_calendar", "Marketing calendar", accepted=False, enforced=False),
    Feature("social_scheduling", "Social media scheduling", accepted=False, enforced=False),
    Feature("automation_basic", "Basic workflow automation", accepted=False, enforced=False),
    Feature("automation_advanced", "Advanced workflow automation", accepted=False, enforced=False),
    Feature("sms_campaigns", "SMS campaigns (your own Twilio account)", accepted=False, enforced=True),
    Feature("phone_pwa", "Business phone, PWA and LUXit Phone (your own Twilio account)", accepted=False, enforced=True),
    Feature("ai", "Ask LUXit and AI content", accepted=False, enforced=True),
    Feature("analytics_advanced", "Advanced analytics and reports", accepted=False, enforced=False),
    Feature("team_roles", "Team roles and permissions", accepted=False, enforced=False),
    Feature("integrations_api", "Integrations and API access", accepted=False, enforced=False),
    Feature("multi_workspace", "Multiple workspaces", accepted=False, enforced=True),
)}
ALL_FEATURES = frozenset(FEATURES)

# ── Usage metrics (third-party consumption) ──────────────────────────────────
# ``None`` allowance = tracked but not capped. Under bring-your-own Twilio the
# tenant pays Twilio directly, so SMS/voice are tracked, not capped, by default.
USAGE_METRICS = {
    "ai_requests": "AI requests",
    "sms_segments": "SMS segments sent",
    "voice_minutes": "Voice minutes",
    "email_sends": "Emails sent",
}


@dataclass(frozen=True)
class Plan:
    key: str                      # stable plan id within its version, e.g. "professional"
    version: str
    name: str
    audience: str
    monthly_cents: Optional[int]  # None = not sold monthly / custom
    annual_cents: Optional[int]
    seats: Optional[int]          # None = unlimited
    extra_seat_monthly_cents: Optional[int]
    extra_seat_annual_cents: Optional[int]
    contacts: Optional[int]       # None = unlimited
    contact_overage: bool         # True = metered overage, False = hard cap
    workspaces: Optional[int]     # None = unlimited
    features: frozenset
    usage_allowances: dict = field(default_factory=dict)
    onboarding_cents: Optional[int] = None   # optional assisted onboarding (one-time)
    public: bool = True           # shown on pricing pages / sold at checkout
    sort: int = 0

    @property
    def plan_id(self) -> str:
        return f"{self.version}:{self.key}"

    def lookup_key(self, interval: str) -> str:
        if self.version == LEGACY_VERSION:
            if interval != "month":
                raise ValueError("legacy plans were sold monthly only")
            return f"luxit_{self.key}_monthly"
        return f"luxit_{self.version}_{self.key}_{'monthly' if interval == 'month' else 'annual'}"

    def seat_lookup_key(self, interval: str) -> str:
        if self.version == LEGACY_VERSION:
            return "luxit_additional_account_monthly"
        return f"luxit_{self.version}_{self.key}_seat_{'monthly' if interval == 'month' else 'annual'}"

    def onboarding_lookup_key(self) -> Optional[str]:
        if self.onboarding_cents is None:
            return None
        return f"luxit_{self.version}_{self.key}_onboarding"

    def price_cents(self, interval: str) -> Optional[int]:
        return self.monthly_cents if interval == "month" else self.annual_cents

    def extra_seat_cents(self, interval: str) -> Optional[int]:
        return self.extra_seat_monthly_cents if interval == "month" else self.extra_seat_annual_cents


_ESSENTIALS_FEATURES = frozenset({
    "crm_core", "segments", "email_campaigns", "marketing_calendar", "social_scheduling", "automation_basic",
})
_PROFESSIONAL_FEATURES = _ESSENTIALS_FEATURES | {"automation_advanced", "sms_campaigns", "phone_pwa", "ai"}
_BUSINESS_FEATURES = _PROFESSIONAL_FEATURES | {"analytics_advanced", "team_roles", "integrations_api", "multi_workspace"}

# Default usage allowances. Owner-confirmable; override per deployment with
# LUXIT_ALLOWANCE__<PLANKEY>__<METRIC>=<int|none> (see allowance_for()).
_ALLOW = {
    "essentials":   {"ai_requests": 0,      "email_sends": 10_000,  "sms_segments": None, "voice_minutes": None},
    "professional": {"ai_requests": 1_000,  "email_sends": 50_000,  "sms_segments": None, "voice_minutes": None},
    "business":     {"ai_requests": 5_000,  "email_sends": 200_000, "sms_segments": None, "voice_minutes": None},
    "agency":       {"ai_requests": 15_000, "email_sends": 500_000, "sms_segments": None, "voice_minutes": None},
}

PLANS: dict[str, Plan] = {p.plan_id: p for p in (
    # ── Free (no Stripe price). Unchanged from the self-serve launch (T-8). ──
    Plan("free", CURRENT_VERSION, "Free", "Try LUXit", 0, 0, seats=1,
         extra_seat_monthly_cents=None, extra_seat_annual_cents=None,
         contacts=250, contact_overage=False, workspaces=1,
         features=ALL_FEATURES - {"ai", "phone_pwa", "sms_campaigns", "multi_workspace"},
         usage_allowances={"ai_requests": 0, "email_sends": 1_000, "sms_segments": None, "voice_minutes": None},
         public=True, sort=0),
    # ── Current pricing (approved for development 2026-12-14) ────────────────
    Plan("essentials", CURRENT_VERSION, "Essentials", "Independent professionals",
         9_900, 99_000, seats=2, extra_seat_monthly_cents=2_500, extra_seat_annual_cents=25_000,
         contacts=2_500, contact_overage=False, workspaces=1, features=_ESSENTIALS_FEATURES,
         usage_allowances=_ALLOW["essentials"], onboarding_cents=14_900, sort=10),
    Plan("professional", CURRENT_VERSION, "Professional", "Small businesses",
         19_900, 199_000, seats=5, extra_seat_monthly_cents=2_500, extra_seat_annual_cents=25_000,
         contacts=10_000, contact_overage=False, workspaces=1, features=_PROFESSIONAL_FEATURES,
         usage_allowances=_ALLOW["professional"], onboarding_cents=29_900, sort=20),
    Plan("business", CURRENT_VERSION, "Business", "Growing businesses",
         49_900, 499_000, seats=15, extra_seat_monthly_cents=2_000, extra_seat_annual_cents=20_000,
         contacts=50_000, contact_overage=False, workspaces=3, features=_BUSINESS_FEATURES,
         usage_allowances=_ALLOW["business"], onboarding_cents=49_900, sort=30),
    Plan("agency", CURRENT_VERSION, "Agency", "Marketing agencies",
         99_900, 999_000, seats=30, extra_seat_monthly_cents=2_000, extra_seat_annual_cents=20_000,
         contacts=100_000, contact_overage=False, workspaces=10, features=_BUSINESS_FEATURES,
         usage_allowances=_ALLOW["agency"], onboarding_cents=99_900, sort=40),
    Plan("enterprise", CURRENT_VERSION, "Enterprise", "Larger organizations", None, None, seats=None,
         extra_seat_monthly_cents=None, extra_seat_annual_cents=None, contacts=None, contact_overage=False,
         workspaces=None, features=ALL_FEATURES, usage_allowances={}, public=True, sort=50),
    # ── Legacy pricing (self-serve launch, 2026-11). Grandfathered: never sold
    #    again, never migrated automatically. Terms as enforced before 2026-12.
    Plan("starter", LEGACY_VERSION, "Starter (legacy)", "Grandfathered", 19_900, None, seats=5,
         extra_seat_monthly_cents=None, extra_seat_annual_cents=None, contacts=2_500, contact_overage=True,
         workspaces=1, features=ALL_FEATURES - {"multi_workspace"}, usage_allowances={}, public=False, sort=100),
    Plan("professional", LEGACY_VERSION, "Professional (legacy)", "Grandfathered", 49_900, None, seats=None,
         extra_seat_monthly_cents=None, extra_seat_annual_cents=None, contacts=50_000, contact_overage=True,
         workspaces=1, features=ALL_FEATURES - {"multi_workspace"}, usage_allowances={}, public=False, sort=110),
)}

FREE_PLAN = PLANS[f"{CURRENT_VERSION}:free"]

# ── Lookup-key index ─────────────────────────────────────────────────────────
@dataclass(frozen=True)
class PriceRef:
    lookup_key: str
    plan: Plan
    kind: str            # "base" | "seat" | "onboarding"
    interval: Optional[str]  # "month" | "year" | None (one-time)
    amount_cents: Optional[int]


def _build_index():
    idx = {}
    for plan in PLANS.values():
        if plan.key in ("free", "enterprise"):
            continue
        for interval in INTERVALS:
            if plan.price_cents(interval) is None:
                continue
            idx[plan.lookup_key(interval)] = PriceRef(plan.lookup_key(interval), plan, "base", interval,
                                                      plan.price_cents(interval))
            if plan.extra_seat_cents(interval) is not None:
                key = plan.seat_lookup_key(interval)
                idx[key] = PriceRef(key, plan, "seat", interval, plan.extra_seat_cents(interval))
        ob = plan.onboarding_lookup_key()
        if ob:
            idx[ob] = PriceRef(ob, plan, "onboarding", None, plan.onboarding_cents)
    return idx


PRICE_INDEX: dict[str, PriceRef] = _build_index()


def price_ref(lookup_key: Optional[str]) -> Optional[PriceRef]:
    return PRICE_INDEX.get(lookup_key or "")


def plan_for_lookup_key(lookup_key: Optional[str]) -> Optional[Plan]:
    ref = price_ref(lookup_key)
    return ref.plan if ref and ref.kind == "base" else None


def get_plan(plan_id: str) -> Optional[Plan]:
    return PLANS.get(plan_id)


def current_plan(key: str) -> Optional[Plan]:
    return PLANS.get(f"{CURRENT_VERSION}:{key}")


def sellable_plans() -> list[Plan]:
    """Plans a new customer can buy right now (current version, public, priced)."""
    return sorted((p for p in PLANS.values()
                   if p.version == CURRENT_VERSION and p.public and p.monthly_cents),
                  key=lambda p: p.sort)


def allowance_for(plan: Plan, metric: str) -> Optional[int]:
    """Usage allowance for a metric; env override LUXIT_ALLOWANCE__<PLAN>__<METRIC>."""
    env = os.environ.get(f"LUXIT_ALLOWANCE__{plan.key.upper()}__{metric.upper()}")
    if env is not None:
        return None if env.strip().lower() in ("", "none", "unlimited") else int(env)
    return plan.usage_allowances.get(metric)


def advertised_features(plan: Plan) -> list[str]:
    """Only features that passed acceptance testing may be shown publicly."""
    return [FEATURES[k].label for k in sorted(plan.features) if k in FEATURES and FEATURES[k].accepted]


def _money(cents: Optional[int]) -> Optional[str]:
    if cents is None:
        return None
    return f"${cents / 100:,.0f}" if cents % 100 == 0 else f"${cents / 100:,.2f}"


def public_catalog() -> dict:
    """Serializable catalog for the website, billing page and /api/plans."""
    plans = []
    for p in sorted((p for p in PLANS.values() if p.version == CURRENT_VERSION and p.public), key=lambda p: p.sort):
        plans.append({
            "key": p.key,
            "plan_id": p.plan_id,
            "name": p.name,
            "audience": p.audience,
            "custom_pricing": p.monthly_cents is None,
            "monthly": {"cents": p.monthly_cents, "display": _money(p.monthly_cents),
                        "lookup_key": p.lookup_key("month") if p.monthly_cents else None},
            "annual": {"cents": p.annual_cents, "display": _money(p.annual_cents),
                       "lookup_key": p.lookup_key("year") if p.annual_cents else None},
            "seats": p.seats,
            "extra_seat": {"monthly_display": _money(p.extra_seat_monthly_cents),
                           "annual_display": _money(p.extra_seat_annual_cents)},
            "contacts": p.contacts,
            "workspaces": p.workspaces,
            "onboarding": {"display": _money(p.onboarding_cents), "optional": True} if p.onboarding_cents else None,
            "features": advertised_features(p),
        })
    return {"version": CURRENT_VERSION, "currency": "usd", "plans": plans,
            "setup_fee_required": False,
            "notes": ["Third-party messaging (Twilio) is billed by your own Twilio account.",
                      "AI usage is included up to each plan's monthly allowance."]}
