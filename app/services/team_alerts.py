"""Delivery to one explicitly configured organization's fixed staff destinations."""
import logging
import re

import httpx
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Lead, TeamAlert

log = logging.getLogger(__name__)
LABELS = {"lead.hot": "Hot lead ready for review", "lead.handoff": "Lead needs a human follow-up"}
EMAIL = re.compile(r"[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+")
PHONE = re.compile(r"\+[1-9][0-9]{7,14}")
ACCOUNT_SID = re.compile(r"AC[0-9a-fA-F]{32}")


def _destinations() -> dict[str, str]:
    result = {}
    if EMAIL.fullmatch(settings.team_alert_email_to):
        result["email"] = settings.team_alert_email_to
    if PHONE.fullmatch(settings.team_alert_sms_to):
        result["sms"] = settings.team_alert_sms_to
    return result


def enqueue_team_alert(db: Session, lead: Lead, event: str, event_key: str) -> None:
    """Commit with the lead change, not separately. Never send from this path."""
    mode = settings.team_alert_mode
    if (
        event not in LABELS
        or mode not in {"dry-run", "live"}
        or not settings.team_alert_org_id
        or settings.team_alert_org_id != lead.organization_id
    ):
        return
    for channel, recipient in _destinations().items():
        exists = db.scalar(select(TeamAlert.id).where(
            TeamAlert.event_key == event_key, TeamAlert.channel == channel,
        ))
        if not exists:
            db.add(TeamAlert(
                event_key=event_key, organization_id=lead.organization_id,
                lead_id=lead.id, event=event, channel=channel, mode=mode,
                recipient=recipient,
            ))


def _send(alert: TeamAlert, client: httpx.Client) -> tuple[str, str]:
    # Intentionally no names, contact info, lead notes, or LLM text.
    label = LABELS[alert.event]
    message = f"LeadLift: {label}. Open LeadLift to review the lead."
    if alert.channel == "email":
        if not EMAIL.fullmatch(settings.team_alert_email_from) or not settings.team_alert_postmark_token:
            return "failed", "Postmark configuration missing or invalid"
        response = client.post(
            "https://api.postmarkapp.com/email",
            headers={"X-Postmark-Server-Token": settings.team_alert_postmark_token},
            json={"From": settings.team_alert_email_from, "To": alert.recipient,
                  "Subject": f"LeadLift: {label}", "TextBody": message},
        )
        valid = lambda data: data.get("ErrorCode") == 0 and bool(data.get("MessageID"))
        provider = "Postmark"
    else:
        sid = settings.team_alert_twilio_account_sid
        token = settings.team_alert_twilio_auth_token
        sender = settings.team_alert_sms_from
        if not ACCOUNT_SID.fullmatch(sid) or not token or not PHONE.fullmatch(sender):
            return "failed", "Twilio configuration missing or invalid"
        response = client.post(
            f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
            auth=(sid, token),
            data={"From": sender, "To": alert.recipient, "Body": message},
        )
        valid = lambda data: bool(data.get("sid")) and data.get("status") not in {"failed", "undelivered", "canceled"}
        provider = "Twilio"

    if not response.is_success:
        state = "failed" if 400 <= response.status_code < 500 else "uncertain"
        return state, f"{provider} HTTP {response.status_code}"
    try:
        data = response.json()
    except ValueError:
        return "uncertain", f"{provider} returned an invalid response"
    if not isinstance(data, dict) or not valid(data):
        return "uncertain", f"{provider} did not confirm acceptance"
    return "accepted", provider


def dispatch_one_team_alert(db: Session) -> bool:
    candidate = db.scalar(
        select(TeamAlert.id).where(TeamAlert.status == "queued")
        .order_by(TeamAlert.created_at, TeamAlert.id).limit(1)
    )
    if candidate is None:
        return False
    # Atomic compare-and-set protects against two workers claiming the same row.
    claimed = db.execute(update(TeamAlert).where(
        TeamAlert.id == candidate, TeamAlert.status == "queued",
    ).values(status="sending"))
    db.commit()
    if claimed.rowcount != 1:
        return False

    alert = db.get(TeamAlert, candidate)
    if alert is None:
        return False
    current_recipient = _destinations().get(alert.channel)
    lead = db.get(Lead, alert.lead_id)
    if (alert.organization_id != settings.team_alert_org_id
            or alert.recipient != current_recipient
            or not lead or lead.organization_id != alert.organization_id
            or alert.event not in LABELS):
        status, outcome = "skipped", "Lead or alert configuration changed"
    elif alert.mode == "dry-run" and settings.team_alert_mode in {"dry-run", "live"}:
        status, outcome = "simulated", "No provider request made"
    elif alert.mode != "live" or settings.team_alert_mode != "live":
        status, outcome = "skipped", "Live team alerts not enabled"
    else:
        try:
            with httpx.Client(timeout=settings.notification_timeout_seconds, follow_redirects=False) as client:
                status, outcome = _send(alert, client)
        except httpx.HTTPError:
            # A timeout may have occurred after a provider accepted the message.
            status, outcome = "uncertain", "Provider request failed or timed out"
    alert.status, alert.outcome = status, outcome
    db.commit()
    log.info("team alert %s %s %s: %s", alert.id, alert.event, alert.channel, status)
    return True
