# LeadLift v0.7.1 — Email automation foundation

## What changed

V0.7.1 turns the V7 sandbox AI Sales Rep into a provider-backed email loop while preserving sandbox mode.

- Postmark production transport.
- Gmail OAuth transport for low-volume testing with a normal consumer Gmail account.
- Encrypted provider credentials via `EMAIL_CREDENTIALS_KEY`.
- Postmark inbound reply and delivery/bounce webhook endpoints.
- Gmail inbox polling in the existing worker.
- Reply parsing and auto-reply suppression inspired by the supplied support-desk email processor: Message-ID/In-Reply-To threading, plain/HTML extraction, quoted-reply stripping, and mail-loop safeguards.
- Three autonomy modes:
  - `draft_all` — every AI email requires approval.
  - `approval_on_reply` — proactive AI emails can send automatically; AI-authored responses after a lead reply require approval.
  - `full_auto` — AI email can continue two-way until the existing deterministic stop/handoff rules fire.
- Approval queue with edit-before-send, approve, and reject actions.
- Existing V7 opt-out, human-request, buying-intent, contact-gap, and seven-day-cap rules remain authoritative.

## Postmark setup

1. Set `EMAIL_CREDENTIALS_KEY`, `EMAIL_OAUTH_STATE_SECRET`, and `EMAIL_REPLY_TOKEN_SECRET`.
2. Set `POSTMARK_INBOUND_DOMAIN` to the inbound domain configured in Postmark.
3. In LeadLift, connect Postmark with a verified sender and server token.
4. Copy the returned inbound webhook URL into Postmark's inbound webhook configuration.
5. Copy the returned events webhook URL into Postmark's delivery/bounce webhook configuration.
6. Turn off AI Rep sandbox mode only after the provider is connected and verified.

Outbound Postmark messages use a signed per-lead Reply-To address when `POSTMARK_INBOUND_DOMAIN` is set. That gives LeadLift a deterministic lead/thread match even when provider message IDs differ from RFC reply headers.

## Gmail test setup

A paid Google Workspace account is not required.

1. Create a Google OAuth client with the Gmail API enabled.
2. Configure the redirect URI to match `GOOGLE_REDIRECT_URI`.
3. Set `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`.
4. Open the AI Sales Rep screen and choose Connect Gmail.
5. Authorize a normal Gmail account.
6. Keep `python -m app.worker` running. The worker polls the connected Gmail inbox for new replies without marking them read.

The requested OAuth scopes are Gmail send, Gmail read-only, and Google account email identity. Gmail is intended as a convenient test transport; Postmark is the production-oriented path.

## Database note

This release adds new tables only (`email_connections`, `email_drafts`, and `email_inbound_receipts`), so the project's current `Base.metadata.create_all()` bootstrap can create them in an existing V7 database. Production deployments should still move to Alembic migrations before onboarding customers.
