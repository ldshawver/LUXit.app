# Campaign delivery on the worker (T-13 email, T-14 SMS): design, cut-over, rollback

Branch `feature/campaign-delivery-worker-20261216`, stacked on PR #243. **Not deployed. Both features ship switched
off**, so deploying the code changes nothing until the steps in §4 are done with approval.

## 1. What changed

| Before | After |
|---|---|
| SMS campaigns sent inside the web request (`/api/marketing/sms-campaigns/<id>/send`, small sends on `/sms/campaign/<id>/send`) or in a web-process daemon thread (large sends). A restart or deploy mid-send stranded the campaign in `sending`. | `CAMPAIGN_SEND_MODE=worker`: the web request validates the sender line (against the user), marks the campaign `queued`, and returns at once. The worker sends. A restart resumes exactly the recipients still `pending`. |
| Scheduled SMS ran inline in the scheduler thread, with no resume. | In worker mode they're handed to the same queue. |
| Email campaigns: no delivery path (`/send` returned 501). The old `EmailService.send_campaign` referenced columns that don't exist. | Real delivery via a bulk-email SMTP relay, per-recipient status, pause and resume, scheduled sends, usage allowance, CAN-SPAM footer and one-click unsubscribe. Off until enabled. |

### How the queue works (`services/campaign_dispatch.py`)
- The worker job `campaign_dispatch` runs every `CAMPAIGN_DISPATCH_INTERVAL_SECONDS` (default 10 s), only when a
  queue is in use.
- **Claim:** an atomic conditional UPDATE takes a lease (`dispatch_lease_owner` plus `dispatch_lease_until`,
  default 300 s) on a `queued` campaign, or on a `sending` campaign whose lease expired. One worker wins.
- **Per recipient:** each recipient is claimed (`sending`, committed) **before** the provider call, so a crash can
  never send to it twice. A claimed-but-unconfirmed row is left for review and never retried automatically (the
  SMS path's existing rule).
- **Heartbeat:** after each batch the lease is extended. If another worker holds it, the current one stops.
- **Release:** only on a normal finish. After a crash the lease simply expires, and the next tick resumes.
- Legacy campaigns stranded in `sending` by the old web thread (no lease) are **not** resumed automatically. See §4.

### Email specifics (`services/email_campaign_delivery.py`, `services/email_transport.py`)
- Campaigns gain `html_body`, `text_body`, `from_name`, `reply_to` and `audience_segment` (API:
  `POST/PUT /api/marketing/campaigns`).
- **Send** (`POST /api/marketing/campaigns/<id>/send`, editor or above) checks, in order:
  1. Delivery is enabled and the transport configured (otherwise 501 or 503, and nothing is sent).
  2. The plan includes email campaigns.
  3. The campaign has a subject and a body.
  4. **The workspace has a postal address** (CAN-SPAM; the new field is in Company settings).
  5. The month's email allowance covers **every** eligible recipient, so a campaign is never half-sent.

  Recipients are materialized once, using the existing suppression rules, and de-duplicated by address. Each
  skipped contact gets a row with its reason. Then the campaign is queued (202).
- At send time each recipient is re-checked, so an unsubscribe after queuing still wins.
- Each email carries `List-Unsubscribe` and `List-Unsubscribe-Post: One-Click` (Gmail and Yahoo bulk-sender
  rules), plus a footer with the workspace name, postal address and unsubscribe link.
- Personalization uses fixed placeholders only (`{{first_name}}`, `{{last_name}}`, `{{full_name}}`,
  `{{company}}`, `{{email}}`), HTML-escaped. Tenant content is never evaluated as a template.
- `GET /api/marketing/campaigns/<id>/delivery` gives status counts plus recipients (100 per page).
  `POST …/pause` stops after the current batch; sending again resumes.
- Scheduled email campaigns (`status=scheduled`, `scheduled_at`) are queued by the worker when due. A campaign that
  fails its checks at that time ends in `failed_preflight` with the reason.
- Usage `email_sends` is recorded per sent email (plan allowances in `services/plans.py`). If the allowance runs out
  mid-send, the campaign pauses.
- **The transport is not the Microsoft 365 mailbox.** Bulk marketing through it breaks Microsoft's sending limits and
  terms and puts the domain at risk. Any provider that offers an SMTP relay works (Amazon SES, SendGrid, Postmark,
  Mailgun).

## 2. Configuration (environment or secret manager; never committed)

| Variable | Purpose |
|---|---|
| `CAMPAIGN_SEND_MODE=worker` | SMS sends move to the worker (web **and** worker must have it) |
| `EMAIL_CAMPAIGN_DELIVERY_ENABLED=1` | Turns email delivery on (web and worker) |
| `EMAIL_CAMPAIGN_TRANSPORT` | `smtp` (default), or `log` for staging dry runs (refused when `LUXIT_ENV=production`) |
| `EMAIL_CAMPAIGN_SMTP_HOST` / `_PORT` / `_USERNAME` / `_PASSWORD` | Provider SMTP relay (587 STARTTLS or 465 TLS) |
| `EMAIL_CAMPAIGN_FROM_ADDRESS` | Verified sending address, e.g. `campaigns@mail.luxit.app` (SPF, DKIM and DMARC set up with the provider) |
| `CAMPAIGN_DISPATCH_INTERVAL_SECONDS`, `CAMPAIGN_DISPATCH_LEASE_SECONDS` | Tuning (10 s, 300 s) |

## 3. Verification done (2026-12-16)

| Check | Result |
|---|---|
| New tests `tests/test_campaign_delivery_queue.py` (18) | SQLite and **PostgreSQL 16**: pass |
| PR #243 and #240 suites (52) | PostgreSQL 16: pass |
| Repo's PostgreSQL-only suites (119; skipped in normal runs) | Pass on this branch and on `main` |
| Migrations `20261204`, `20261214`, `20261216` on a schema built by `main`'s models, with legacy duplicate `campaign_recipient` rows | Each applies twice without error; the new unique index builds; legacy rows untouched; a second delivery row per contact is refused |
| Full SQLite suite | See PR (failure set compared with the base) |

All provider traffic in tests is **MOCKED**: SMS is stubbed, SMTP is faked, and nothing goes to OpenAI.

**Not done:** a real send through an SMTP relay (no provider account yet), and a real SMS campaign on the worker on
staging.

## 4. Cut-over (each step needs approval; in this order)

1. **Worker on current code first (T-18).** Production's worker last ran old code. Deploy, then confirm the worker
   runs the release SHA. Until it does, **don't** set `CAMPAIGN_SEND_MODE=worker`, because queued campaigns would
   wait for a worker that can't process them.
2. **Find stranded SMS campaigns** (read-only):
   `SELECT id, company_id, status, updated_at FROM sms_campaign WHERE status IN ('sending','queued') AND dispatch_lease_owner IS NULL;`
   For each, decide: cancel it, or let it be resumed by setting `status='queued'`. Only `pending` recipients get
   sent.
3. **SMS:** set `CAMPAIGN_SEND_MODE=worker` on the worker, restart it, confirm the `campaign_dispatch` job is
   listed, then set it on the web tier. On staging, send a 3-recipient campaign to test numbers, restart the worker
   mid-send (use `batch_size=1`), and confirm each number got exactly one message.
4. **Email:** choose a provider, verify the sending domain (SPF, DKIM, DMARC), put the SMTP credentials in the
   secret store, and set `LUXIT_ENV`. On staging, first run with `EMAIL_CAMPAIGN_TRANSPORT=log`, then do a real send
   to seed inboxes (Gmail, Outlook, Yahoo): check the inbox placement, the footer, and that one-click unsubscribe
   works. Then enable production.
5. Mark `email_campaigns` (and later `sms_campaigns`) `accepted=True` in `services/plans.py` only with that
   evidence. That's what lets the pricing page list them.

## 5. Rollback
- **Instant, no deploy:** unset `CAMPAIGN_SEND_MODE` (back to the old SMS behaviour) and/or
  `EMAIL_CAMPAIGN_DELIVERY_ENABLED` (email send returns 501 again), then restart. Campaigns already `queued` stay
  queued, with nothing sent twice, until re-enabled or canceled.
- **Code:** deploy the previous SHA. The migration only adds nullable columns and indexes, and older code ignores
  them.
- To pause one campaign: `POST /api/marketing/campaigns/<id>/pause` (email), or the existing SMS pause.
