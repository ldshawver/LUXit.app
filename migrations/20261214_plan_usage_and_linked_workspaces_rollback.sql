-- Manual rollback for 20261214_plan_usage_and_linked_workspaces.sql.
-- Not run by apply_migrations.py (files named *rollback* are skipped).
-- Only needed if the code is rolled back AND the owner wants the schema
-- removed; the previous release ignores both objects, so leaving them is safe.
-- Drops usage history. Run only with explicit approval.

DROP TABLE IF EXISTS tenant_usage_counter;
DROP INDEX IF EXISTS ix_company_plan_policy_parent;
ALTER TABLE company_plan_policy DROP COLUMN IF EXISTS billing_parent_company_id;
