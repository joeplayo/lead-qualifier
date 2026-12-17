# LeadLift internal team alerts

This is separate from automated outreach. LeadLift queues internal alerts when a qualification changes a lead to Hot or an outreach workflow transitions to a handoff. The recipient is a deployment-configured staff address or number, never a lead. The message contains the event type only, not the lead's name, contact details, notes, or reply. Existing lead email and webhooks are unchanged. This is a single-organization deployment setting, not a tenant-editable feature.

## Dry run first

1. Set `TEAM_ALERT_ORG_ID` in your private `.env` to the organization ID from `GET /api/v1/auth/me` while signed in to the intended workspace. Set `TEAM_ALERT_MODE=dry-run`.
2. Set one or both staff destinations: `TEAM_ALERT_EMAIL_TO` (one email address) and `TEAM_ALERT_SMS_TO` (one E.164 phone number, including the country code). No sender credentials needed for dry run.
3. Start the app and the worker (`python -m app.worker`, or `docker compose up --build` if using Compose). The app/worker creates the new outbox table on startup; use your usual migration review for production.
4. Qualify a synthetic lead to Hot or trigger a synthetic handoff. Run `python -m scripts.team_alert_status` (Compose: `docker compose exec worker python -m scripts.team_alert_status`). Look for `simulated` on each configured channel. Dry-run rows can never become live sends.

## Live provider setup

Confirm the staff destinations and obtain provider credentials directly. Store them in the deployment secret store or private environment, not Git or chat.

- Email: `TEAM_ALERT_EMAIL_FROM` must be an authorized sender; set `TEAM_ALERT_POSTMARK_TOKEN` to your server token. [Postmark Email API](https://postmarkapp.com/developer/api/email-api).
- SMS: set `TEAM_ALERT_SMS_FROM` to your messaging-enabled Twilio number (E.164), plus `TEAM_ALERT_TWILIO_ACCOUNT_SID` and `TEAM_ALERT_TWILIO_AUTH_TOKEN`. Verify the sender and messaging registration appropriate to your destination before enabling. [Twilio Messages API](https://www.twilio.com/docs/messaging/api/message-resource) · [Twilio test credentials](https://www.twilio.com/docs/iam/test-credentials).
- When ready, set `TEAM_ALERT_MODE=live` and restart both app and worker. Leave a destination blank to disable that channel. Set mode `off` to disable new alerts; a worker in off mode skips queued ones.
- `accepted` means the provider accepted a request, not delivery. An uncertain request (including a timeout) or a row left `sending` after a worker crash is not automatically retried; check the provider logs before sending again. Changing the configured recipient skips a previously queued alert instead of forwarding it. There is no customer SMS or inbound SMS in this change.

## Verification

`python -m pytest -q tests` exercises the queue, handoff transition, organization boundary, dry-run mode, and both provider requests through mocks. Tests do not send real messages or require provider accounts.
