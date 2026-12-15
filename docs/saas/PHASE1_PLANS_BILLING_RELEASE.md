# Phase 1 — Plans, billing and onboarding: release, acceptance and rollback

Branch `feature/saas-plans-billing-20261214`, based on `main` @ `d396773` (includes PR #240 owner licenses and
PR #242 tenant-switch fix). **Nothing here is deployed, no live Stripe object exists, and no customer is charged.**
Production activation needs separate authorization (section 7).

## 1. Approved development pricing (implemented in `services/plans.py`, version `v2026_12`)

| Plan | Monthly | Annual | Seats | Extra seat | Contacts | Workspaces | Optional onboarding |
|---|---:|---:|---:|---:|---:|---:|---:|
| Essentials | $99 | $990 | 2 | $25/mo | 2,500 | 1 | $149 |
| Professional | $199 | $1,990 | 5 | $25/mo | 10,000 | 1 | $299 |
| Business | $499 | $4,990 | 15 | $20/mo | 50,000 | 3 | $499 |
| Agency | $999 | $9,990 | 30 | $20/mo | 100,000 | 10 | $999 |

No setup fee. Free (1 seat, 250 contacts) and Enterprise (contact sales) unchanged.

### Assumptions made in development (owner to confirm)

| Item | Implemented default | Why |
|---|---|---|
| Annual extra seat | 10× monthly: $250/yr (Ess., Pro.), $200/yr (Bus., Agency) | Stripe can't mix monthly and annual items on one subscription |
| Contacts on new plans | Hard cap with upgrade prompt (no overage billing) | Avoids surprise charges; legacy plans keep metered overage |
| Workspaces | Extra workspaces are *linked* to the paying one; seats and contacts are counted across the account | One subscription per account |
| Feature split | Essentials: CRM, segments, email, calendar, social, basic automation. Professional adds SMS, phone/PWA, AI, advanced automation. Business/Agency add analytics, roles, integrations, multiple workspaces | From the business plan |
| Gates enforced now | Seats, contacts, workspaces, AI, phone/PWA, SMS | The others are recorded in the catalog; gating them needs per-route work and acceptance |
| Usage allowances / month | AI requests: Ess. 0, Pro. 1,000, Bus. 5,000, Agency 15,000. Email: 10k/50k/200k/500k. SMS/voice: tracked, not capped (customers pay their own Twilio) | Configurable per deployment: `LUXIT_ALLOWANCE__<PLAN>__<METRIC>` |
| Advertised features | Only features marked `accepted=True` in the catalog (today: CRM core). Limits and prices are always shown | "Do not advertise unaccepted functionality" |

## 2. What changed

- **`services/plans.py`**: the single, versioned catalog. Prices, limits, Stripe lookup keys, features (with
  acceptance status) and usage allowances. Published versions are immutable; a test pins the legacy terms.
- **`services/entitlements.py`**: one resolver for every surface. The order is internal owner (PR #240), then managed
  (pre-SaaS), then linked workspace, then paid plan by **versioned lookup key**, then custom, then free. It covers seats,
  contacts and workspaces (account-wide), features, monthly usage allowances and the AI gate.
- **Versioned terms**: entitlements key off `company.stripe_price_lookup_key`, not `billing_tier`. This matters
  because the legacy "professional" ($499, unlimited seats) and the new Professional ($199, 5 seats) share a tier
  name.
- **Checkout**: takes `{plan, interval, extra_seats, include_onboarding}`. It refuses legacy prices for new
  subscriptions, refuses a second subscription, refuses internal owner tenants, and resolves every price server-side.
- **`POST /api/stripe/change-plan`**: upgrades and downgrades with Stripe proration. A downgrade below the seats,
  contacts or workspaces in use is refused, and nothing is deleted.
- **Webhook**: applies catalog terms on activation and on every `customer.subscription.updated`. Seat add-ons are
  counted. Assisted onboarding is recorded. Signature checks, idempotency and ordering are unchanged.
- **One price source**: the marketing home and pricing pages, the in-app billing page and the new public
  `GET /api/plans` (for the PWA and native app) all render from the catalog. `/api/account/entitlements` reports plan,
  limits, usage and allowances.
- **Onboarding flow**: a plan chosen on the pricing page travels through signup and the email-verification link
  (validated against the catalog), and the billing page offers *Continue to checkout*.
- **Usage**: `tenant_usage_counter` holds monthly AI requests (gated) and SMS segments (tracked). Internal owner
  tenants are tracked and never capped.
- **Phone/SMS licenses** now also require a plan that includes them. Managed, custom and owner tenants are unaffected.
- **Scripts**:
  - `scripts/stripe_bootstrap_catalog.py`: test mode only, idempotent, never edits prices.
  - `scripts/inspect_billing_subscriptions.py`: read-only inventory of the database and Stripe.
  - `scripts/acceptance/staging_billing_acceptance.py`: the 16 checks against Stripe test mode.
  - The Stripe preflight now checks catalog prices **and amounts**.

## 3. Acceptance report

### 3a. Automated: in-process, **Stripe and OpenAI MOCKED**

`tests/test_saas_plans_billing.py` (34 tests) and `tests/test_billing_scripts.py` (4 tests). These prove the
application logic only. They are not Stripe integration acceptance.

| # | Check | Test(s) | Result |
|---|---|---|---|
| 1–4 | Registration, verification, tenant creation, plan carried through signup | existing `test_gtm_self_serve_signup.py` + `test_plan_chosen_on_pricing_page_survives_signup` | pass |
| 5 | Monthly checkout (plan + seats + optional onboarding) | `test_monthly_checkout_with_seats_and_optional_onboarding` | pass |
| 6 | Annual checkout | `test_annual_checkout_uses_annual_seat_price` | pass |
| 7 | Activation | `test_activation_applies_versioned_terms` | pass |
| 8 | Webhook signature | `test_webhook_signature_is_verified` | pass |
| 9 | Duplicate webhook | `test_duplicate_webhook_is_processed_once` | pass |
| 10 | Seat/contact enforcement | `test_seat_limit_enforced_with_extra_seats`, `test_contact_limit_enforced_for_new_plans_but_legacy_meters_overage`, `test_ai_gate_and_monthly_allowance`, `test_phone_license_requires_a_plan_with_phone`, `test_linked_workspaces_share_account_limits` | pass |
| 11 | Upgrade / downgrade | `test_upgrade_and_downgrade` | pass |
| 12 | Payment failure | `test_payment_failure_grace_then_free` | pass |
| 13 | Cancellation | `test_cancellation_drops_to_free_and_keeps_data` | pass |
| 14 | Renewal | `test_renewal_keeps_plan_and_moves_period` | pass |
| 15 | Internal owner immunity | `test_internal_owner_is_immune_to_billing_events`, `test_internal_owner_cannot_start_checkout` + PR #240's 18 tests | pass |
| 16 | Tenant isolation | `test_billing_is_tenant_isolated` + PR #242 switch tests | pass |
| — | Grandfathering | `test_legacy_subscribers_keep_their_terms`, `test_legacy_versions_are_frozen_and_not_sold` | pass |
| — | One price source | `test_every_surface_reads_the_catalog`, `test_catalog_matches_approved_pricing` | pass |

Full-suite comparison against `main` @ `d396773`: see the PR description (identical pre-existing failure set
required).

### 3b. Staging with Stripe test mode: **NOT RUN**

Blocked on credentials: this workspace cannot reach `api.stripe.com`, and no staging Stripe test keys have been
provided. To run, on the staging host:

1. Deploy this branch to staging (the ledgered migrations apply `20261204` and `20261214`).
2. Put the Stripe **test** secret key and the staging webhook secret in an env file readable only by the operator
   (e.g. `/etc/luxit-staging/stripe-test.env`, mode 600). Never commit them.
3. `python scripts/stripe_bootstrap_catalog.py --key-file /etc/luxit-staging/stripe-test.env` (dry run), then add
   `--apply`.
4. `python scripts/acceptance/stripe_testmode_preflight.py` (checks prices, amounts, webhook endpoint, tax).
5. `python scripts/acceptance/staging_customer_journey.py … --expect-stripe` (registration through isolation).
6. `python scripts/acceptance/staging_billing_acceptance.py --base … --db … --secret-env … --stripe-env … --app-dir … --admin-user-id …`
7. Complete the two checkout URLs it prints in a browser with card 4242 4242 4242 4242 (hosted Checkout can't be
   scripted).

Record the `RESULT:` lines here before requesting production activation.

## 4. Existing customers

Nothing is migrated or canceled. Legacy `$199 Starter` / `$499 Professional` subscribers keep their lookup keys, so
they keep their prices and terms. Legacy keys can't start new subscriptions. Before any migration decision, run the
read-only inventory with authorization:

```bash
python scripts/inspect_billing_subscriptions.py > /root/billing-inventory.json
STRIPE_INSPECT_KEY=<owner-provided restricted read-only key> \
  python scripts/inspect_billing_subscriptions.py --stripe > /root/billing-inventory-stripe.json
```

It lists active paying, legacy-price, trialing, complimentary ($0 or 100% coupon), canceled and unknown-price
subscriptions, plus the legacy Price IDs.

## 5. Production state found (2026-12-14) and migration inventory

- The last **code** deploy through the workflow was `ea388ff` (2026-09-08). The 2026-12-05 runs (`b5e2bae`,
  branch `ops/prod-grant-comp`) were *license-only*. They skipped the deploy step and set `tenant_license` rows to
  `active`, matching the company **by name**.
- `main` is 120 commits ahead of `ea388ff`. The `ops/prod-grant-comp` branch has 4 workflow-only commits that are
  not in `main`.
- PRs #240 and #242 are merged into `main` but **not deployed**.

Migrations a deploy of this branch would apply (forward-only, ledgered, additive; none rewrites existing rows):

| Migration | Source |
|---|---|
| 20261009_lux_connect_native.sql | main (Oct) |
| 20261019_deal_activity.sql | main |
| 20261023_user_email_verification.sql | main |
| 20261026_comms_identity_email.sql | main |
| 20261026_company_plan_policy.sql | main |
| 20261026_relationship_memory.sql | main |
| 20261026_team_invitation.sql | main |
| 20261027_security_audit_event.sql | main |
| 20261031_billing_event_cursor.sql | main |
| 20261106_workspace_closure.sql | main |
| 20261120_product_event.sql | main |
| 20261204_internal_owner_license.sql | PR #240 |
| 20261214_plan_usage_and_linked_workspaces.sql | this release |

Confirm against the server's `schema_migrations` ledger before deploying. Some of these may have been applied by
hand.

## 6. Rollback

1. **Code**: run *Push to Production* with the previous SHA. Every new migration is additive, and older code ignores
   the new table and column.
2. **Schema** (optional, only with approval): `migrations/20261214_plan_usage_and_linked_workspaces_rollback.sql`
   drops the usage table and the link column. It loses usage history, so it's not normally needed.
3. **Stripe test mode**: the bootstrap only creates test-mode products and prices; archive them in the dashboard
   if wanted. The acceptance harness deletes its test clocks, which removes its test customers and subscriptions.
4. **Owner licenses** are unaffected by a rollback to any SHA that includes PR #240.

## 7. Production activation (needs separate authorization; not done)

1. Reconcile `ops/prod-grant-comp` (4 workflow commits) with `main`, or confirm they're superseded.
2. Back up the database (the workflow does this), deploy the approved SHA, and verify the ledger shows all 13
   migrations.
3. Grant the permanent owner licenses by verified id (`scripts/assign_internal_owner_license.py`, PR #240 runbook).
4. Run the read-only inventory and decide on legacy customers.
5. Create **live** products and prices in Stripe, from the catalog, with a reviewed procedure. The test-mode
   bootstrap refuses live keys by design.
6. Configure the Stripe Customer Portal: invoices, payment method, cancel at period end; plan switching **off**
   (plan changes go through `/api/stripe/change-plan`, which enforces downgrade checks).
7. Mark features `accepted=True` in the catalog only with acceptance evidence. That is what puts them on the
   website.
