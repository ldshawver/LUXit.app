-- LUXit owner-licensing diagnostics — READ ONLY.
--
-- Usage (on the VPS, as the app's DB role):
--   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f scripts/diagnose_owner_licensing.sql
--
-- Runs inside a READ ONLY transaction that is rolled back; it cannot change data.
-- Name matching below is ONLY for discovering candidate tenant ids for a human
-- to verify. Licensing is never granted by name — grants use the verified id.

BEGIN TRANSACTION READ ONLY;

\echo '== 1. Candidate owner tenants (discovery only — verify ids by hand) =='
SELECT id, name, is_active, created_at,
       stripe_customer_id IS NOT NULL      AS has_stripe_customer,
       stripe_subscription_id IS NOT NULL  AS has_stripe_subscription,
       stripe_subscription_status, billing_status, subscription_tier, grace_period_ends_at
FROM company
WHERE name ILIKE '%lucifer%' OR name ILIKE '%cruz%' OR name ILIKE '%adiken%' OR id = 1
ORDER BY id;

\echo '== 2. tenant_license rows for those tenants (the PWA gate reads phone_pwa_communications) =='
SELECT tl.company_id, c.name, tl.feature_key, tl.status, tl.monthly_price, tl.trial_ends_at, tl.renews_at,
       tl.suspended_at, tl.suspension_reason, tl.auto_disable_enabled, tl.grace_period_days, tl.updated_at
FROM tenant_license tl JOIN company c ON c.id = tl.company_id
WHERE c.name ILIKE '%lucifer%' OR c.name ILIKE '%cruz%' OR c.name ILIKE '%adiken%' OR c.id = 1
ORDER BY tl.company_id, tl.feature_key;

\echo '== 3. Tenants with NO phone_pwa_communications row (resolve as "missing" => PWA 402) =='
SELECT c.id, c.name
FROM company c
WHERE (c.name ILIKE '%lucifer%' OR c.name ILIKE '%cruz%' OR c.name ILIKE '%adiken%' OR c.id = 1)
  AND NOT EXISTS (SELECT 1 FROM tenant_license tl WHERE tl.company_id = c.id AND tl.feature_key = 'phone_pwa_communications');

\echo '== 4. Recent license events (look for license_suspended / live_acceptance_test / stripe_*) =='
SELECT l.created_at, l.company_id, l.event_type, l.old_status, l.new_status, l.actor_user_id, l.actor_role,
       l.details_json
FROM license_event_log l JOIN company c ON c.id = l.company_id
WHERE c.name ILIKE '%lucifer%' OR c.name ILIKE '%cruz%' OR c.name ILIKE '%adiken%' OR c.id = 1
ORDER BY l.created_at DESC
LIMIT 50;

\echo '== 5. Stripe subscription / billing records (review before any Stripe change) =='
SELECT ts.company_id, ts.stripe_subscription_id, ts.status, ts.current_period_end, ts.cancel_at_period_end, ts.amount_due
FROM tenant_subscription ts JOIN company c ON c.id = ts.company_id
WHERE c.name ILIKE '%lucifer%' OR c.name ILIKE '%cruz%' OR c.name ILIKE '%adiken%' OR c.id = 1
ORDER BY ts.company_id;
SELECT tba.company_id, tba.stripe_customer_id IS NOT NULL AS has_customer,
       tba.default_payment_method_id IS NOT NULL AS has_payment_method,
       tba.payment_status, tba.last_payment_at, tba.last_payment_failed_at
FROM tenant_billing_account tba JOIN company c ON c.id = tba.company_id
WHERE c.name ILIKE '%lucifer%' OR c.name ILIKE '%cruz%' OR c.name ILIKE '%adiken%' OR c.id = 1
ORDER BY tba.company_id;

\echo '== 6. Legacy saas_license rows (informational; not enforced by the app) =='
SELECT sl.company_id, sl.app_name, sl.plan, sl.status, sl.renewal_date
FROM saas_license sl JOIN company c ON c.id = sl.company_id
WHERE c.name ILIKE '%lucifer%' OR c.name ILIKE '%cruz%' OR c.name ILIKE '%adiken%' OR c.id = 1
ORDER BY sl.company_id;

\echo '== 7. Platform admins: desktop tenant vs. the tenant the OLD PWA resolver picked =='
-- Old PWA order: is_default access row, then any access row, then default_company_id.
-- If old_pwa_company_id <> default_company_id the PWA was licensing a different tenant.
SELECT u.id AS user_id, u.username, u.is_admin, u.active,
       u.default_company_id,
       COALESCE(
         (SELECT a.company_id FROM user_company_access a WHERE a.user_id = u.id AND a.is_default ORDER BY a.id LIMIT 1),
         (SELECT a.company_id FROM user_company_access a WHERE a.user_id = u.id ORDER BY a.id LIMIT 1),
         u.default_company_id
       ) AS old_pwa_company_id
FROM "user" u
WHERE u.is_admin
ORDER BY u.id;

\echo '== 8. Admin access rows for candidate tenants (role, default flag, PWA flags) =='
SELECT a.user_id, a.company_id, c.name, a.role, a.is_default, a.is_active,
       a.can_access_mobile_inbox, a.pwa_access_enabled, a.communications_license
FROM user_company_access a
JOIN company c ON c.id = a.company_id
JOIN "user" u ON u.id = a.user_id
WHERE u.is_admin
  AND (c.name ILIKE '%lucifer%' OR c.name ILIKE '%cruz%' OR c.name ILIKE '%adiken%' OR c.id = 1)
ORDER BY a.user_id, a.company_id;

\echo '== 9. Internal owner grants (table exists only after migration 20261204) =='
SELECT to_regclass('public.internal_owner_license') IS NOT NULL AS has_owner_table \gset
\if :has_owner_table
SELECT g.company_id, c.name, g.classification, g.status, g.granted_by_user_id, g.granted_at,
       g.revoked_at, g.reason
FROM internal_owner_license g JOIN company c ON c.id = g.company_id
ORDER BY g.company_id;
\else
\echo 'internal_owner_license table not present yet (migration 20261204 not applied).'
\endif

ROLLBACK;
