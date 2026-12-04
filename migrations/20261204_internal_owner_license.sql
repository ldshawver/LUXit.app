-- LUXit internal owner (complimentary, non-expiring) licensing classification.
--
-- Additive, idempotent, forward-only. Creates the table only; it does NOT grant
-- any tenant an owner license. Grants are applied separately, per verified
-- immutable company.id, by an authorized platform administrator using
-- scripts/assign_internal_owner_license.py (audited in license_event_log).
--
-- Design notes:
--   * Bound to company.id (immutable PK). No email/name-based matching.
--   * Deliberately has NO expiration / trial / renewal column: an owner license
--     is permanent until explicitly revoked by a platform administrator.
--   * Independent of Stripe: no customer, subscription, or payment method needed.
--   * Revocation keeps the row (status='revoked') for the audit trail.

CREATE TABLE IF NOT EXISTS internal_owner_license (
    id SERIAL PRIMARY KEY,
    company_id INTEGER NOT NULL REFERENCES company(id),
    classification VARCHAR(40) NOT NULL DEFAULT 'internal_owner',
    status VARCHAR(20) NOT NULL DEFAULT 'active',
    reason TEXT NOT NULL,
    granted_by_user_id INTEGER REFERENCES "user"(id),
    granted_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
    revoked_by_user_id INTEGER REFERENCES "user"(id),
    revoked_at TIMESTAMP WITHOUT TIME ZONE,
    revoke_reason TEXT,
    created_at TIMESTAMP WITHOUT TIME ZONE DEFAULT NOW(),
    updated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT NOW(),
    CONSTRAINT uq_internal_owner_license_company UNIQUE (company_id),
    CONSTRAINT ck_internal_owner_license_classification
        CHECK (classification IN ('internal_owner', 'complimentary_lifetime')),
    CONSTRAINT ck_internal_owner_license_status
        CHECK (status IN ('active', 'revoked'))
);

CREATE INDEX IF NOT EXISTS ix_internal_owner_license_company_status
    ON internal_owner_license(company_id, status);
