# P0 — Permanent owner licensing & PWA access repair (runbook)

Branch: `fix/internal-owner-licensing-20261204` (base `main` @ `4bb5d301a1ee05ca1e9045816fa4484ad3aa8a80`)
Scope: Lucifer Cruz and Adiken Inc. get permanent, complimentary `internal_owner` licenses; the PWA
evaluates the same tenant as the desktop app. **No production change is made until approval.**

---

## 1. Root cause (from code inspection)

Only one entitlement is enforced anywhere: `phone_pwa_communications`, resolved by
`services.license_service.license_status_details()` from `tenant_license` rows. It gates the PWA
(`/app/*`, `/api/inbox|calls|phone|pwa|push/*` → HTTP 402), desktop phone/SMS routes, outbound SMS
and SMS campaign workers. `company.billing_status` / `stripe_subscription_status` and the other
feature modules are not enforced.

The PWA returns 402 when that resolver says `missing`, `suspended`, an expired `past_due`, or ended
`canceled`. Four code paths produce that for owner tenants:

| # | Defect | Effect |
|---|--------|--------|
| 1 | `ensure_company_default_license()` auto-seeds the PWA license **only for company id 1**. | Any owner tenant that is not id 1 and has no row resolves `missing` → 402. |
| 2 | PWA tenant resolver (`inbox_pwa._get_company`) preferred the `is_default` access row; desktop switching (`/companies/switch/<id>`) only updates `user.default_company_id`. | After switching to Lucifer Cruz / Adiken on desktop, the PWA kept licensing (and loading data for) the **previous** tenant. |
| 3 | `scripts/verify_license_live_acceptance.sh` suspends **company 1's production license** (step 6) under `set -e`; any failed assertion in steps 6–8 exits before step 9 reactivates it. | Leaves a real tenant `suspended` with `suspension_reason='live_acceptance_test'`. |
| 4 | Stripe sync, `invoice.payment_failed`, subscription deletion and `auto_suspend_past_due()` had no owner exemption. | Any billing event on an owner tenant could suspend it. |

Not a cause: the service worker is network-first for `/app/*` and `/api/*`, and licensing is
evaluated server-side on every request; no license state is cached client- or server-side.

**Which of 1–3 hit production is confirmed by step 3 below** (read-only diagnostic).

## 2. What changed

| Area | Change |
|------|--------|
| `migrations/20261204_internal_owner_license.sql` | New additive table `internal_owner_license` (unique per `company_id`, no expiry/trial/renewal column, status `active`/`revoked`). Creates no grants. |
| `services/license_service.py` | Authoritative resolver short-circuits to `allowed` / status `internal_owner` for every feature (current and future) when an active grant exists. Stripe sync records invoices/subscriptions but never changes an owner's license status and skips billing automations; `auto_suspend_past_due` skips owners; system suspend/cancel is a logged no-op; global-admin suspend/cancel returns 409 ("revoke first"). Admin-only `grant_/revoke_internal_owner_license()` (idempotent, audited). Safe fallback if the table is not yet migrated. |
| `services/tenant_context.py` | One tenant resolver for PWA, desktop route gate and license pages: `default_company_id` (only with active access) → `is_default` row → any active row → admin fallback. |
| `license_routes.py` | `GET /api/entitlements` (ungated, caller's own tenant only, `no-store`); `GET /api/global/internal-owner-licenses`; `POST`/`DELETE /api/global/tenants/<id>/internal-owner-license` (platform admin, `confirm_company_id` + optional name guard + reason). |
| Blocked page / 402 JSON | States the tenant name + id and the real reason; Retry / Switch workspace buttons; JSON includes `company_id`. |
| `scripts/assign_internal_owner_license.py` | Idempotent CLI, dry-run by default, before/after entitlement checks. |
| `scripts/diagnose_owner_licensing.sql` | Read-only (`BEGIN READ ONLY … ROLLBACK`) diagnostics. |
| `scripts/verify_license_live_acceptance.sh` | Requires `LICENSE_TEST_COMPANY_ID` (synthetic tenant), refuses owner tenants, always reactivates via `trap`. |
| Tests | `tests/test_internal_owner_license.py` — 18 tests on synthetic tenants covering all 13 required cases plus idempotency, revoke, 409 guard, migration shape, missing-table fallback and the CLI. |

Security properties: bound to immutable `company.id`; no email/name/global/client-side bypass;
authentication, roles, per-user PWA approval (`can_access_mobile_inbox`), consent, rate limits and
tenant isolation unchanged. Every grant/revoke/blocked change is written to `license_event_log`
(actor id, role, reason) and the `luxit.security_audit` logger.

Behaviour change to note: the PWA now follows the workspace selected on desktop, and a deactivated
membership (`user_company_access.is_active = false`) no longer resolves in the PWA.

## 3. Pre-change verification (read-only)

On the VPS, in the production app dir with the production env:

```bash
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f scripts/diagnose_owner_licensing.sql | tee /root/owner-license-before.txt
```

Record and have the owner confirm:

| Company | Verified `company.id` | PWA license row status | Notes |
|---------|----------------------|------------------------|-------|
| Lucifer Cruz | `<LUCIFER_CRUZ_ID>` | | |
| Adiken Inc. | `<ADIKEN_ID>` | | |

Sections 2–4 and 7 of the output show which defect applied (missing row, `live_acceptance_test`
suspension, Stripe event, or `old_pwa_company_id ≠ default_company_id`). Use the **exact**
`company.name` strings from section 1 in the commands below.

**Stripe:** section 5 lists any `tenant_subscription` / billing rows. This change does **not** cancel,
modify or create anything in Stripe. If either company has a live paid subscription, decide
separately (and explicitly) whether to cancel it in the Stripe dashboard — that is not part of this
release.

## 4. Deploy (after approval)

1. Merge the PR into `main`; the deploy SHA is the resulting `main` commit (the production workflow
   only accepts SHAs reachable from `origin/main`).
2. Actions → **Push to Production** → `deploy_sha=<merge SHA>`. The workflow backs up the DB and runs
   the ledgered migrations, which applies `20261204_internal_owner_license.sql`.
3. Confirm: `psql "$DATABASE_URL" -c "\d internal_owner_license"`.

## 5. Assign owner licenses (after approval)

`<ADMIN_USER_ID>` = the platform admin's `user.id` (section 7 of the diagnostic).

```bash
cd /root/luxit-main-canonicalize && set -a && . /etc/luxit/prod.env && set +a
PY=/root/lux-email-bot/.venv/bin/python
ARGS=(--actor-user-id <ADMIN_USER_ID>
      --tenant "<LUCIFER_CRUZ_ID>=Lucifer Cruz"
      --tenant "<ADIKEN_ID>=Adiken Inc."
      --reason "Platform-owned company: permanent complimentary owner license (P0 PWA access, 2026-12-04)")

$PY scripts/assign_internal_owner_license.py "${ARGS[@]}"            # dry run — review JSON
$PY scripts/assign_internal_owner_license.py "${ARGS[@]}" --apply    # exit 0 + post_check PASS for both
$PY scripts/assign_internal_owner_license.py "${ARGS[@]}" --apply    # re-run: changed=false (idempotent)
```

The script refuses (exit 2, nothing written) if the actor is not an active platform admin or a name
does not match its id.

## 6. After-change checks

```bash
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f scripts/diagnose_owner_licensing.sql | tee /root/owner-license-after.txt
psql "$DATABASE_URL" -c "SELECT company_id, event_type, actor_user_id, actor_role, created_at FROM license_event_log WHERE event_type LIKE 'internal_owner_license_%' ORDER BY created_at DESC;"
journalctl -u lux-email-bot.service --since '15 minutes ago' --no-pager | grep -E 'internal_owner|PWA license gate denied|Traceback' || true
```

Expected: section 9 shows both grants `active`; no new `PWA license gate denied` lines for the two ids.

### PWA acceptance (owner's phone, installed PWA — no reinstall)

1. Open the installed PWA → inbox loads (no "Feature unavailable").
2. In the phone browser, open `https://luxit.app/api/entitlements` → `"internal_owner": true`,
   `company_name` = current workspace, every feature `"allowed": true`.
3. Desktop: switch to the other company → back on the phone, pull to refresh → `/api/entitlements`
   shows the switched company, still `internal_owner: true`; inbox loads its conversations.
4. Calls tab, dial pad and voicemail open; send one test SMS from each company.
5. Log out and back in on the PWA → access preserved.
6. A paying-customer test tenant (if available) still shows its normal license status.

## 7. Rollback

- **Grants only** (fast, no deploy): same `ARGS` + `--revoke --apply`. Tenants return to ordinary
  licensing with their original records untouched; grant rows stay as `revoked` for audit.
- **Code:** run **Push to Production** with the previous SHA `4bb5d301a1ee05ca1e9045816fa4484ad3aa8a80`.
  The `internal_owner_license` table is additive and ignored by old code; leave it in place.
- Note: rolling back code restores the old PWA tenant resolver and the company-1-only seeding, i.e.
  the original incident.
