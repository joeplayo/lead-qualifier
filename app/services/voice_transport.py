import re

import httpx

from app.config import settings
from app.models import TwilioConnection
from app.services.sms_transport import DeliveryRejected, DeliveryUnknown

CALL_SID = re.compile(r"CA[0-9a-fA-F]{32}")


def queue_voicemail(connection: TwilioConnection, token: str, to_phone: str, callback_url: str) -> str:
    data = {
        "From": connection.sender_phone,
        "To": to_phone,
        "Url": callback_url + "/answer",
        "Method": "POST",
        "MachineDetection": "DetectMessageEnd",
        "StatusCallback": callback_url + "/status",
        "StatusCallbackMethod": "POST",
    }
    try:
        with httpx.Client(timeout=settings.email_http_timeout_seconds) as client:
            response = client.post(
                f"https://api.twilio.com/2010-04-01/Accounts/{connection.account_sid}/Calls.json",
                auth=(connection.account_sid, token),
                data=data,
            )
    except httpx.HTTPError as exc:
        raise DeliveryUnknown("The provider response was interrupted.") from exc

    if response.status_code >= 500:
        raise DeliveryUnknown("Twilio returned a server error.")
    try:
        result = response.json()
    except ValueError:
        result = {}
    if not isinstance(result, dict):
        result = {}

    if response.status_code >= 400:
        code = result.get("code")
        detail = f", code {code}" if isinstance(code, int) else ""
        raise DeliveryRejected(f"Twilio rejected the call (HTTP {response.status_code}{detail}).")
    sid = result.get("sid")
    if not isinstance(sid, str) or not CALL_SID.fullmatch(sid):
        raise DeliveryUnknown("Twilio did not return a valid call ID.")
    return sid
