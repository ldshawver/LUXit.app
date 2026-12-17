-- Campaign delivery queue (T-13 email delivery, T-14 SMS sends off the web).
-- Forward-only, idempotent, additive. ADD COLUMN IF NOT EXISTS throughout,
-- because `campaign` / `campaign_recipient` were created by db.create_all()
-- (no migration), so their exact production columns aren't known.
-- No existing row is rewritten. Legacy campaign_recipient rows keep
-- status NULL and are ignored by the new delivery code.

-- Worker lease: a campaign is processed by one worker at a time; a lease that
-- expires (crash/restart) lets another worker resume the pending recipients.
ALTER TABLE sms_campaign ADD COLUMN IF NOT EXISTS queued_at TIMESTAMP WITHOUT TIME ZONE;
ALTER TABLE sms_campaign ADD COLUMN IF NOT EXISTS dispatch_lease_owner VARCHAR(64);
ALTER TABLE sms_campaign ADD COLUMN IF NOT EXISTS dispatch_lease_until TIMESTAMP WITHOUT TIME ZONE;
CREATE INDEX IF NOT EXISTS ix_sms_campaign_dispatch ON sms_campaign(status, dispatch_lease_until);

-- Email campaign content + delivery state.
ALTER TABLE campaign ADD COLUMN IF NOT EXISTS html_body TEXT;
ALTER TABLE campaign ADD COLUMN IF NOT EXISTS text_body TEXT;
ALTER TABLE campaign ADD COLUMN IF NOT EXISTS from_name VARCHAR(120);
ALTER TABLE campaign ADD COLUMN IF NOT EXISTS reply_to VARCHAR(255);
ALTER TABLE campaign ADD COLUMN IF NOT EXISTS audience_segment VARCHAR(100);
ALTER TABLE campaign ADD COLUMN IF NOT EXISTS created_by_user_id INTEGER REFERENCES "user"(id) ON DELETE SET NULL;
ALTER TABLE campaign ADD COLUMN IF NOT EXISTS queued_at TIMESTAMP WITHOUT TIME ZONE;
ALTER TABLE campaign ADD COLUMN IF NOT EXISTS send_started_at TIMESTAMP WITHOUT TIME ZONE;
ALTER TABLE campaign ADD COLUMN IF NOT EXISTS send_completed_at TIMESTAMP WITHOUT TIME ZONE;
ALTER TABLE campaign ADD COLUMN IF NOT EXISTS status_reason VARCHAR(255);
ALTER TABLE campaign ADD COLUMN IF NOT EXISTS dispatch_lease_owner VARCHAR(64);
ALTER TABLE campaign ADD COLUMN IF NOT EXISTS dispatch_lease_until TIMESTAMP WITHOUT TIME ZONE;
CREATE INDEX IF NOT EXISTS ix_campaign_dispatch ON campaign(status, dispatch_lease_until);

-- Per-recipient email delivery status.
ALTER TABLE campaign_recipient ADD COLUMN IF NOT EXISTS company_id INTEGER REFERENCES company(id) ON DELETE CASCADE;
ALTER TABLE campaign_recipient ADD COLUMN IF NOT EXISTS email VARCHAR(255);
ALTER TABLE campaign_recipient ADD COLUMN IF NOT EXISTS status VARCHAR(20);
ALTER TABLE campaign_recipient ADD COLUMN IF NOT EXISTS sent_at TIMESTAMP WITHOUT TIME ZONE;
ALTER TABLE campaign_recipient ADD COLUMN IF NOT EXISTS error_message TEXT;
ALTER TABLE campaign_recipient ADD COLUMN IF NOT EXISTS provider_message_id VARCHAR(255);
ALTER TABLE campaign_recipient ADD COLUMN IF NOT EXISTS created_at TIMESTAMP WITHOUT TIME ZONE DEFAULT (now() AT TIME ZONE 'utc');
ALTER TABLE campaign_recipient ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT (now() AT TIME ZONE 'utc');
-- One delivery row per contact per campaign. Partial, so legacy rows
-- (status NULL, written by the old pre-delivery endpoint) can't block it.
CREATE UNIQUE INDEX IF NOT EXISTS uq_campaign_recipient_delivery
    ON campaign_recipient(campaign_id, contact_id) WHERE status IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_campaign_recipient_status ON campaign_recipient(campaign_id, status);

-- CAN-SPAM: commercial email must carry the sender's valid physical postal address.
ALTER TABLE company ADD COLUMN IF NOT EXISTS postal_address TEXT;
