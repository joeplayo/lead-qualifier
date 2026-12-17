from __future__ import annotations

import re
from urllib.parse import urlparse

import httpx

from app.config import settings
from app.models import Lead, TwilioConnection
from app.services.email_transport import EmailTransportError, decrypt_credentials

PHONE = re.compile(r"^\+[1-9]\d{7,14}$")


def normalize_phone(value: str) -> str:
    value = (value or "").strip()
    digits = re.sub(r"[^0-9]", "", value)
    if value.startswith("+"):
        number = "+" + digits
    elif len(digits) == 10:
        number = "+1" + digits
    elif len(digits) == 11 and digits.startswith("1"):
        number = "+" + digits
    else:
        return ""
    return number if PHONE.fullmatch(number) else ""




def _webhook_url(connection: TwilioConnection, event: str) -> str:
    return f"{settings.app_base_url}/api/v1/communications/twilio/{connection.id}/{event}"


def _send_sms(connection: TwilioConnection, lead: Lead, body: str) -> dict:
    if not body.strip() or len(body) > 1600:
        raise DeliveryRejected("SMS must contain between 1 and 1,600 characters.")
    token = decrypt_credentials(connection).get("auth_token", "")
    if not token:
        raise EmailTransportError("Twilio credentials are unavailable.")
    recipient = normalize_phone(lead.phone)
    data = {"From": connection.sender_phone, "To": recipient, "Body": body}
    if urlparse(settings.app_base_url).scheme == "https":
        data["StatusCallback"] = _webhook_url(connection, "status")
    try:
        with httpx.Client(timeout=settings.email_http_timeout_seconds) as client:
            response = client.post(
                f"https://api.twilio.com/2010-04-01/Accounts/{connection.account_sid}/Messages.json",
                auth=(connection.account_sid, token), data=data,
            )
    except httpx.HTTPError as exc:
        raise DeliveryUnknown("The provider response was interrupted. Check the conversation before retrying.") from exc
    if response.status_code >= 500:
        raise DeliveryUnknown("Twilio returned a server error. Check delivery before retrying.")
    if response.status_code >= 400:
        try:
            code = response.json().get("code")
        except (ValueError, AttributeError):
            code = None
        detail = f", code {code}" if isinstance(code, int) else ""
        raise DeliveryRejected(f"Twilio rejected the message (HTTP {response.status_code}{detail}).")
    try:
        payload = response.json()
        sid = payload["sid"]
    except (ValueError, KeyError, TypeError) as exc:
        raise DeliveryUnknown("Twilio returned an unexpected response. Check delivery before retrying.") from exc
    if not isinstance(sid, str) or not re.fullmatch(r"SM[0-9a-fA-F]{32}", sid):
        raise DeliveryUnknown("Twilio did not confirm a message ID. Check delivery before retrying.")
    return {"sid": sid, "status": payload.get("status") or "queued"}


class DeliveryRejected(RuntimeError):
    pass


class DeliveryUnknown(RuntimeError):
    pass

