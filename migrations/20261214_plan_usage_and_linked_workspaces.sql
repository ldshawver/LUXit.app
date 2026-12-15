-- Phase 1 SaaS plans: usage allowances + linked workspaces.
-- Forward-only, idempotent, additive. Touches no existing rows:
--   * company_plan_policy.billing_parent_company_id: NULL for every existing
--     workspace, so current entitlements are unchanged.
--   * tenant_usage_counter: new empty table (monthly third-party usage).

ALTER TABLE company_plan_policy
    ADD COLUMN IF NOT EXISTS billing_parent_company_id INTEGER REFERENCES company(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS ix_company_plan_policy_parent
    ON company_plan_policy(billing_parent_company_id);

CREATE TABLE IF NOT EXISTS tenant_usage_counter (
    id SERIAL PRIMARY KEY,
    company_id INTEGER NOT NULL REFERENCES company(id) ON DELETE CASCADE,
    metric VARCHAR(40) NOT NULL,
    period VARCHAR(7) NOT NULL,              -- 'YYYY-MM' (UTC)
    quantity BIGINT NOT NULL DEFAULT 0,
    blocked_count BIGINT NOT NULL DEFAULT 0, -- requests refused by an allowance
    updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT (now() AT TIME ZONE 'utc'),
    CONSTRAINT uq_tenant_usage_counter UNIQUE (company_id, metric, period),
    CONSTRAINT ck_tenant_usage_counter_period CHECK (period ~ '^[0-9]{4}-[0-9]{2}$')
);
