from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import make_msgid, parseaddr
from html import unescape
from urllib.parse import urlencode

import httpx
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import ConversationMessage, EmailConnection, EmailDraft, EmailInboundReceipt, Lead
from app.services.leadops import ensure_lead_state, record_activity

log = logging.getLogger("leadlift.email")

AUTONOMY_MODES = {"draft_all", "approval_on_reply", "full_auto"}


class EmailTransportError(RuntimeError):
    pass


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _fernet() -> Fernet:
    key = (settings.email_credentials_key or "").strip()
    if not key:
        raise EmailTransportError(
            "EMAIL_CREDENTIALS_KEY is required before storing email provider credentials."
        )
    try:
        return Fernet(key.encode("ascii"))
    except Exception as exc:
        raise EmailTransportError("EMAIL_CREDENTIALS_KEY must be a valid Fernet key.") from exc


def encrypt_credentials(data: dict) -> str:
    raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
    return _fernet().encrypt(raw).decode("ascii")


def decrypt_credentials(connection: EmailConnection) -> dict:
    if not connection.credentials_encrypted:
        return {}
    try:
        raw = _fernet().decrypt(connection.credentials_encrypted.encode("ascii"))
        value = json.loads(raw.decode("utf-8"))
        return value if isinstance(value, dict) else {}
    except (InvalidToken, ValueError, json.JSONDecodeError) as exc:
        raise EmailTransportError("Could not decrypt email provider credentials.") from exc


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def active_email_connection(db: Session, organization_id: str) -> EmailConnection | None:
    return db.scalar(
        select(EmailConnection).where(
            EmailConnection.organization_id == organization_id,
            EmailConnection.active.is_(True),
            EmailConnection.selected.is_(True),
        )
    )


def create_or_replace_connection(
    db: Session,
    *,
    organization_id: str,
    provider: str,
    sender_email: str,
    sender_name: str = "",
    autonomy_mode: str = "approval_on_reply",
    credentials: dict,
) -> tuple[EmailConnection, str]:
    provider = provider.strip().lower()
    if provider not in {"postmark", "gmail"}:
        raise ValueError("Provider must be postmark or gmail.")
    if autonomy_mode not in AUTONOMY_MODES:
        raise ValueError("Invalid autonomy mode.")
    sender_email = sender_email.strip()
    if "@" not in sender_email:
        raise ValueError("A valid sender email is required.")

    existing = db.scalar(
        select(EmailConnection).where(
            EmailConnection.organization_id == organization_id,
            EmailConnection.provider == provider,
        )
    )
    for other in db.scalars(
        select(EmailConnection).where(EmailConnection.organization_id == organization_id)
    ).all():
        other.selected = False
    webhook_token = secrets.token_urlsafe(32)
    encrypted = encrypt_credentials(credentials)
    if existing:
        existing.provider = provider
        existing.sender_email = sender_email
        existing.sender_name = sender_name.strip()
        existing.autonomy_mode = autonomy_mode
        existing.active = True
        existing.selected = True
        existing.credentials_encrypted = encrypted
        existing.webhook_token_hash = hash_token(webhook_token)
        existing.last_error = None
        row = existing
    else:
        row = EmailConnection(
            organization_id=organization_id,
            provider=provider,
            sender_email=sender_email,
            sender_name=sender_name.strip(),
            autonomy_mode=autonomy_mode,
            active=True,
            selected=True,
            credentials_encrypted=encrypted,
            webhook_token_hash=hash_token(webhook_token),
        )
        db.add(row)
    db.commit()
    db.refresh(row)
    return row, webhook_token


def connection_payload(connection: EmailConnection) -> dict:
    return {
        "id": connection.id,
        "provider": connection.provider,
        "sender_email": connection.sender_email,
        "sender_name": connection.sender_name,
        "autonomy_mode": connection.autonomy_mode,
        "active": connection.active,
        "selected": connection.selected,
        "last_sync_at": connection.last_sync_at,
        "last_error": connection.last_error,
        "created_at": connection.created_at,
        "updated_at": connection.updated_at,
    }


def all_email_connections(db: Session, organization_id: str) -> list[EmailConnection]:
    return list(
        db.scalars(
            select(EmailConnection)
            .where(EmailConnection.organization_id == organization_id)
            .order_by(EmailConnection.provider.asc())
        ).all()
    )


def select_email_connection(db: Session, organization_id: str, provider: str) -> EmailConnection:
    row = db.scalar(
        select(EmailConnection).where(
            EmailConnection.organization_id == organization_id,
            EmailConnection.provider == provider,
            EmailConnection.active.is_(True),
        )
    )
    if not row:
        raise ValueError("Active email connection not found.")
    for other in db.scalars(
        select(EmailConnection).where(EmailConnection.organization_id == organization_id)
    ).all():
        other.selected = other.id == row.id
    db.commit()
    db.refresh(row)
    return row


def should_require_approval(connection: EmailConnection, trigger: str) -> bool:
    if connection.autonomy_mode == "draft_all":
        return True
    if connection.autonomy_mode == "approval_on_reply" and trigger == "reply":
        return True
    return False


def _sender_header(connection: EmailConnection) -> str:
    return (
        f"{connection.sender_name} <{connection.sender_email}>"
        if connection.sender_name.strip()
        else connection.sender_email
    )


def _reply_token(connection_id: str, lead_id: str) -> str:
    secret = (settings.email_reply_token_secret or settings.email_oauth_state_secret or "").encode("utf-8")
    if not secret:
        return ""
    payload = f"{connection_id}:{lead_id}"
    sig = hmac.new(secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()[:20]
    return f"{connection_id}.{lead_id}.{sig}"


def _verify_reply_token(token: str) -> tuple[str, str] | None:
    try:
        connection_id, lead_id, sig = token.split(".", 2)
    except ValueError:
        return None
    expected = _reply_token(connection_id, lead_id)
    if not expected or not hmac.compare_digest(expected, token):
        return None
    return connection_id, lead_id


def _postmark_reply_to(connection: EmailConnection, lead: Lead) -> str | None:
    domain = (settings.postmark_inbound_domain or "").strip().lstrip("@")
    if not domain:
        return None
    token = _reply_token(connection.id, lead.id)
    if not token:
        return None
    return f"reply+{token}@{domain}"


def send_postmark(
    connection: EmailConnection,
    *,
    lead: Lead,
    subject: str,
    body: str,
) -> dict:
    credentials = decrypt_credentials(connection)
    server_token = (credentials.get("server_token") or "").strip()
    if not server_token:
        raise EmailTransportError("Postmark server token is missing.")

    payload = {
        "From": _sender_header(connection),
        "To": lead.email,
        "Subject": subject,
        "TextBody": body,
        "MessageStream": credentials.get("message_stream") or "outbound",
        "Metadata": {
            "leadlift_connection_id": connection.id,
            "leadlift_lead_id": lead.id,
        },
    }
    reply_to = _postmark_reply_to(connection, lead)
    if reply_to:
        payload["ReplyTo"] = reply_to

    try:
        with httpx.Client(timeout=settings.email_http_timeout_seconds) as client:
            response = client.post(
                "https://api.postmarkapp.com/email",
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "X-Postmark-Server-Token": server_token,
                },
                json=payload,
            )
    except httpx.HTTPError as exc:
        raise EmailTransportError(f"Postmark request failed: {exc}") from exc
    if response.status_code >= 400:
        raise EmailTransportError(
            f"Postmark rejected the message ({response.status_code}): {response.text[:500]}"
        )
    data = response.json()
    return {
        "provider_message_id": str(data.get("MessageID") or ""),
        "provider_thread_id": None,
    }


def _gmail_access_token(connection: EmailConnection) -> str:
    credentials = decrypt_credentials(connection)
    refresh_token = credentials.get("refresh_token")
    if not refresh_token:
        raise EmailTransportError("Gmail refresh token is missing.")
    if not settings.google_client_id or not settings.google_client_secret:
        raise EmailTransportError("Google OAuth client credentials are not configured.")
    try:
        with httpx.Client(timeout=settings.email_http_timeout_seconds) as client:
            response = client.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "client_id": settings.google_client_id,
                    "client_secret": settings.google_client_secret,
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                },
            )
    except httpx.HTTPError as exc:
        raise EmailTransportError(f"Google token refresh failed: {exc}") from exc
    if response.status_code >= 400:
        raise EmailTransportError(
            f"Google token refresh failed ({response.status_code}): {response.text[:500]}"
        )
    token = response.json().get("access_token")
    if not token:
        raise EmailTransportError("Google token refresh did not return an access token.")
    return str(token)


def send_gmail(
    connection: EmailConnection,
    *,
    lead: Lead,
    subject: str,
    body: str,
) -> dict:
    token = _gmail_access_token(connection)
    msg = EmailMessage()
    msg["From"] = _sender_header(connection)
    msg["To"] = lead.email
    msg["Subject"] = subject
    domain = connection.sender_email.split("@", 1)[1] if "@" in connection.sender_email else None
    msg_id = make_msgid(domain=domain)
    msg["Message-ID"] = msg_id
    msg.set_content(body)

    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii").rstrip("=")
    try:
        with httpx.Client(timeout=settings.email_http_timeout_seconds) as client:
            response = client.post(
                "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json={"raw": raw},
            )
            if response.status_code >= 400:
                raise EmailTransportError(
                    f"Gmail rejected the message ({response.status_code}): {response.text[:500]}"
                )
            sent = response.json()
            gmail_id = sent.get("id")
            thread_id = sent.get("threadId")
            actual_msg_id = msg_id
            if gmail_id:
                meta = client.get(
                    f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{gmail_id}",
                    headers={"Authorization": f"Bearer {token}"},
                    params={"format": "metadata", "metadataHeaders": "Message-ID"},
                )
                if meta.status_code < 400:
                    headers = ((meta.json().get("payload") or {}).get("headers") or [])
                    for item in headers:
                        if str(item.get("name", "")).lower() == "message-id" and item.get("value"):
                            actual_msg_id = item["value"]
                            break
    except httpx.HTTPError as exc:
        raise EmailTransportError(f"Gmail send failed: {exc}") from exc

    return {
        "provider_message_id": actual_msg_id,
        "provider_thread_id": thread_id,
    }


def send_live_email(
    db: Session,
    *,
    connection: EmailConnection,
    lead: Lead,
    conversation_message: ConversationMessage,
    subject: str,
) -> ConversationMessage:
    if not lead.email:
        raise EmailTransportError("Lead has no email address.")
    if connection.provider == "postmark":
        result = send_postmark(connection, lead=lead, subject=subject, body=conversation_message.body)
    elif connection.provider == "gmail":
        result = send_gmail(connection, lead=lead, subject=subject, body=conversation_message.body)
    else:
        raise EmailTransportError(f"Unsupported provider: {connection.provider}")

    conversation_message.provider_message_id = result.get("provider_message_id") or None
    conversation_message.status = "sent"
    conversation_message.sandbox = False
    connection.last_error = None
    db.commit()
    db.refresh(conversation_message)
    return conversation_message


def normalize_subject(value: str | None) -> str:
    subject = re.sub(r"[\r\n]+", " ", (value or "").strip())
    return subject[:300] or "Following up"


def create_pending_draft(
    db: Session,
    *,
    lead: Lead,
    decision_id: str | None,
    subject: str,
    body: str,
    wait_minutes: int,
) -> tuple[ConversationMessage, EmailDraft]:
    message = ConversationMessage(
        organization_id=lead.organization_id,
        lead_id=lead.id,
        direction="outbound",
        channel="email",
        body=body,
        status="pending_approval",
        sandbox=False,
    )
    db.add(message)
    db.flush()
    draft = EmailDraft(
        organization_id=lead.organization_id,
        lead_id=lead.id,
        conversation_message_id=message.id,
        ai_rep_decision_id=decision_id,
        subject=normalize_subject(subject),
        body=body,
        wait_minutes=max(15, int(wait_minutes or 1440)),
        status="pending",
    )
    db.add(draft)
    _, lifecycle = ensure_lead_state(db, lead)
    lifecycle.next_followup_at = None
    record_activity(
        db,
        lead,
        "email.approval_required",
        "AI email draft is waiting for approval",
        channel="email",
        payload={"message_id": message.id, "subject": draft.subject},
    )
    db.commit()
    db.refresh(message)
    db.refresh(draft)
    return message, draft


def pending_drafts(db: Session, organization_id: str) -> list[EmailDraft]:
    return list(
        db.scalars(
            select(EmailDraft)
            .where(
                EmailDraft.organization_id == organization_id,
                EmailDraft.status == "pending",
            )
            .order_by(EmailDraft.created_at.asc())
        ).all()
    )


def approve_draft(
    db: Session,
    *,
    draft: EmailDraft,
    reviewer_user_id: str | None,
    subject: str | None = None,
    body: str | None = None,
) -> ConversationMessage:
    connection = active_email_connection(db, draft.organization_id)
    if not connection:
        raise EmailTransportError("No active email connection is configured.")
    lead = db.get(Lead, draft.lead_id)
    message = db.get(ConversationMessage, draft.conversation_message_id)
    if not lead or not message:
        raise EmailTransportError("Draft lead or conversation message no longer exists.")
    if draft.status != "pending":
        raise EmailTransportError("Draft has already been reviewed.")

    if subject is not None:
        draft.subject = normalize_subject(subject)
    if body is not None:
        clean = body.strip()
        if not clean:
            raise EmailTransportError("Email body cannot be empty.")
        draft.body = clean
        message.body = clean

    message.status = "sending"
    db.commit()
    try:
        send_live_email(db, connection=connection, lead=lead, conversation_message=message, subject=draft.subject)
    except EmailTransportError as exc:
        message.status = "failed"
        draft.status = "failed"
        connection.last_error = str(exc)
        db.commit()
        raise

    now = utcnow()
    draft.status = "sent"
    draft.reviewed_by_user_id = reviewer_user_id
    draft.reviewed_at = now
    _, lifecycle = ensure_lead_state(db, lead)
    lifecycle.last_contact_at = now
    wait_minutes = max(draft.wait_minutes, 15)
    due = now + timedelta(minutes=wait_minutes)
    lifecycle.next_followup_at = due
    record_activity(
        db,
        lead,
        "email.sent",
        "Approved AI email sent",
        channel="email",
        payload={"message_id": message.id, "subject": draft.subject, "provider": connection.provider},
    )
    db.commit()

    from app.services.ai_rep import schedule_ai_reassessment
    schedule_ai_reassessment(db, lead, trigger="timer", due_at=due, replace_pending=True)
    return message


def reject_draft(
    db: Session,
    *,
    draft: EmailDraft,
    reviewer_user_id: str | None,
    note: str = "",
) -> None:
    if draft.status != "pending":
        raise EmailTransportError("Draft has already been reviewed.")
    message = db.get(ConversationMessage, draft.conversation_message_id)
    lead = db.get(Lead, draft.lead_id)
    draft.status = "rejected"
    draft.review_note = note.strip()[:4000]
    draft.reviewed_by_user_id = reviewer_user_id
    draft.reviewed_at = utcnow()
    if message:
        message.status = "rejected"
    if lead:
        _, lifecycle = ensure_lead_state(db, lead)
        lifecycle.automation_state = "paused"
        lifecycle.next_followup_at = None
        record_activity(
            db,
            lead,
            "email.draft_rejected",
            "AI email draft rejected; automation paused",
            channel="email",
            payload={"note": draft.review_note},
        )
    db.commit()


def _headers_dict(headers) -> dict[str, str]:
    out = {}
    for item in headers or []:
        if isinstance(item, dict):
            name = str(item.get("Name") or item.get("name") or "").strip().lower()
            value = str(item.get("Value") or item.get("value") or "").strip()
            if name:
                out[name] = value
    return out


def is_autoreply(headers: dict[str, str]) -> bool:
    auto_submitted = headers.get("auto-submitted", "").strip().lower()
    suppress = headers.get("x-auto-response-suppress", "").strip().lower()
    if auto_submitted and auto_submitted != "no":
        return True
    if suppress in {"dr", "autoreply", "all", "auto_reply"}:
        return True
    if headers.get("list-id") or headers.get("list-unsubscribe"):
        return True
    return False


def _strip_html(html: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", html or "")
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", unescape(text)).strip()


def strip_quoted_reply(text: str) -> str:
    clean = (text or "").replace("\r\n", "\n").strip()
    if not clean:
        return ""
    try:
        from email_reply_parser import EmailReplyParser
        parsed = EmailReplyParser.parse_reply(clean)
        if parsed.strip():
            return parsed.strip()
    except Exception:
        pass
    parts = re.split(
        r"\n(?:On .+ wrote:|From:\s.+\nSent:\s.+|[- ]{2,}Original Message[- ]{2,})",
        clean,
        maxsplit=1,
        flags=re.I,
    )
    return parts[0].strip()


def _lead_from_reply_recipient(db: Session, connection: EmailConnection, recipient: str) -> Lead | None:
    local = (recipient or "").split("@", 1)[0]
    if not local.startswith("reply+"):
        return None
    verified = _verify_reply_token(local[len("reply+"):])
    if not verified:
        return None
    connection_id, lead_id = verified
    if connection_id != connection.id:
        return None
    return db.scalar(
        select(Lead).where(
            Lead.id == lead_id,
            Lead.organization_id == connection.organization_id,
        )
    )


def _lead_from_thread_header(db: Session, connection: EmailConnection, in_reply_to: str) -> Lead | None:
    value = (in_reply_to or "").strip()
    if not value:
        return None
    message = db.scalar(
        select(ConversationMessage).where(
            ConversationMessage.organization_id == connection.organization_id,
            ConversationMessage.direction == "outbound",
            ConversationMessage.channel == "email",
            ConversationMessage.provider_message_id == value,
        ).order_by(ConversationMessage.created_at.desc()).limit(1)
    )
    return db.get(Lead, message.lead_id) if message else None


def _lead_from_sender(db: Session, connection: EmailConnection, sender_email: str) -> Lead | None:
    sender_email = sender_email.strip().lower()
    if not sender_email:
        return None
    return db.scalar(
        select(Lead)
        .where(
            Lead.organization_id == connection.organization_id,
            Lead.email == sender_email,
        )
        .order_by(Lead.created_at.desc())
        .limit(1)
    )


def record_inbound_email(
    db: Session,
    *,
    connection: EmailConnection,
    provider_event_id: str,
    sender_email: str,
    recipient_email: str,
    subject: str,
    text_body: str,
    html_body: str = "",
    message_id: str | None = None,
    in_reply_to: str | None = None,
    headers: dict[str, str] | None = None,
) -> ConversationMessage | None:
    provider_event_id = str(provider_event_id or message_id or "").strip()
    if not provider_event_id:
        provider_event_id = secrets.token_hex(16)

    existing = db.scalar(
        select(EmailInboundReceipt).where(
            EmailInboundReceipt.connection_id == connection.id,
            EmailInboundReceipt.provider_event_id == provider_event_id,
        )
    )
    if existing:
        return None

    headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    lead = (
        _lead_from_reply_recipient(db, connection, recipient_email)
        or _lead_from_thread_header(db, connection, in_reply_to or headers.get("in-reply-to", ""))
        or _lead_from_sender(db, connection, sender_email)
    )
    auto = is_autoreply(headers)
    body = strip_quoted_reply(text_body or "")
    if not body and html_body:
        body = strip_quoted_reply(_strip_html(html_body))

    receipt = EmailInboundReceipt(
        connection_id=connection.id,
        organization_id=connection.organization_id,
        lead_id=lead.id if lead else None,
        provider_event_id=provider_event_id[:255],
        message_id=(message_id or "")[:255] or None,
        sender_email=sender_email[:320],
        subject=normalize_subject(subject),
        auto_reply=auto,
    )
    db.add(receipt)

    if not lead:
        db.commit()
        return None

    message = ConversationMessage(
        organization_id=connection.organization_id,
        lead_id=lead.id,
        direction="inbound",
        channel="email",
        body=body or "(No text body)",
        status="auto_reply" if auto else "received",
        sandbox=False,
        provider_message_id=message_id,
    )
    db.add(message)
    record_activity(
        db,
        lead,
        "email.auto_reply_received" if auto else "ai_rep.reply_received",
        "Email auto-reply received" if auto else "Email reply received",
        channel="email",
        payload={"subject": subject, "provider": connection.provider, "auto_reply": auto},
    )
    db.commit()
    db.refresh(message)

    if auto:
        return message

    _, lifecycle = ensure_lead_state(db, lead)
    if lifecycle.stage not in {"won", "lost", "disqualified"}:
        lifecycle.stage = "nurturing"
        lifecycle.automation_state = "active"
    db.commit()

    from app.services.ai_rep import schedule_ai_reassessment
    schedule_ai_reassessment(
        db,
        lead,
        trigger="reply",
        trigger_text=message.body,
        replace_pending=True,
    )
    return message


def postmark_inbound_payload(db: Session, connection: EmailConnection, payload: dict) -> ConversationMessage | None:
    headers = _headers_dict(payload.get("Headers"))
    sender = (
        ((payload.get("FromFull") or {}).get("Email") if isinstance(payload.get("FromFull"), dict) else None)
        or payload.get("From")
        or ""
    )
    recipient = payload.get("OriginalRecipient") or ""
    if not recipient:
        to_full = payload.get("ToFull") or []
        if to_full and isinstance(to_full[0], dict):
            recipient = to_full[0].get("Email") or ""
        else:
            recipient = payload.get("To") or ""

    return record_inbound_email(
        db,
        connection=connection,
        provider_event_id=str(payload.get("MessageID") or ""),
        sender_email=parseaddr(str(sender))[1] or str(sender),
        recipient_email=parseaddr(str(recipient))[1] or str(recipient),
        subject=str(payload.get("Subject") or ""),
        text_body=str(payload.get("TextBody") or ""),
        html_body=str(payload.get("HtmlBody") or ""),
        message_id=str(payload.get("MessageID") or "") or None,
        in_reply_to=headers.get("in-reply-to"),
        headers=headers,
    )


def apply_postmark_event(db: Session, connection: EmailConnection, payload: dict) -> None:
    message_id = str(payload.get("MessageID") or "")
    if not message_id:
        return
    message = db.scalar(
        select(ConversationMessage).where(
            ConversationMessage.organization_id == connection.organization_id,
            ConversationMessage.provider_message_id == message_id,
        ).order_by(ConversationMessage.created_at.desc()).limit(1)
    )
    if not message:
        return
    record_type = str(payload.get("RecordType") or "").lower()
    if record_type in {"bounce", "spamcomplaint"}:
        message.status = "bounced" if record_type == "bounce" else "complained"
    elif record_type == "delivery":
        message.status = "delivered"
    elif record_type == "subscriptionchange":
        message.status = message.status
    db.commit()


def validate_webhook_token(connection: EmailConnection, token: str) -> bool:
    return bool(
        connection.webhook_token_hash
        and hmac.compare_digest(connection.webhook_token_hash, hash_token(token))
    )


def gmail_authorization_url(organization_id: str) -> str:
    if not settings.google_client_id:
        raise EmailTransportError("GOOGLE_CLIENT_ID is not configured.")
    state = _oauth_state(organization_id)
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": settings.google_redirect_uri,
        "response_type": "code",
        "scope": "https://www.googleapis.com/auth/gmail.send https://www.googleapis.com/auth/gmail.readonly https://www.googleapis.com/auth/userinfo.email",
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    }
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params)


def _state_secret() -> bytes:
    secret = (settings.email_oauth_state_secret or "").strip()
    if not secret:
        raise EmailTransportError("EMAIL_OAUTH_STATE_SECRET is required for Gmail OAuth.")
    return secret.encode("utf-8")


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64url_decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def _oauth_state(organization_id: str) -> str:
    payload = json.dumps(
        {"organization_id": organization_id, "iat": int(utcnow().timestamp())},
        separators=(",", ":"),
    ).encode("utf-8")
    sig = hmac.new(_state_secret(), payload, hashlib.sha256).digest()
    return f"{_b64url(payload)}.{_b64url(sig)}"


def verify_oauth_state(state: str, max_age_seconds: int = 900) -> str:
    try:
        payload_b64, sig_b64 = state.split(".", 1)
        payload = _b64url_decode(payload_b64)
        provided = _b64url_decode(sig_b64)
        expected = hmac.new(_state_secret(), payload, hashlib.sha256).digest()
        if not hmac.compare_digest(expected, provided):
            raise ValueError
        data = json.loads(payload.decode("utf-8"))
        issued = int(data.get("iat") or 0)
        if abs(int(utcnow().timestamp()) - issued) > max_age_seconds:
            raise ValueError
        organization_id = str(data.get("organization_id") or "")
        if not organization_id:
            raise ValueError
        return organization_id
    except Exception as exc:
        raise EmailTransportError("Invalid or expired Gmail OAuth state.") from exc


def exchange_gmail_code(code: str) -> dict:
    if not settings.google_client_id or not settings.google_client_secret:
        raise EmailTransportError("Google OAuth client credentials are not configured.")
    try:
        with httpx.Client(timeout=settings.email_http_timeout_seconds) as client:
            token_response = client.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "code": code,
                    "client_id": settings.google_client_id,
                    "client_secret": settings.google_client_secret,
                    "redirect_uri": settings.google_redirect_uri,
                    "grant_type": "authorization_code",
                },
            )
            if token_response.status_code >= 400:
                raise EmailTransportError(
                    f"Google OAuth exchange failed ({token_response.status_code}): {token_response.text[:500]}"
                )
            token_data = token_response.json()
            access_token = token_data.get("access_token")
            refresh_token = token_data.get("refresh_token")
            if not access_token or not refresh_token:
                raise EmailTransportError(
                    "Google OAuth did not return a refresh token. Reconnect with consent enabled."
                )
            profile_response = client.get(
                "https://www.googleapis.com/oauth2/v2/userinfo",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if profile_response.status_code >= 400:
                raise EmailTransportError("Could not read the connected Google account email.")
            sender_email = str(profile_response.json().get("email") or "")
    except httpx.HTTPError as exc:
        raise EmailTransportError(f"Google OAuth request failed: {exc}") from exc
    if not sender_email:
        raise EmailTransportError("Connected Google account did not provide an email address.")
    return {"refresh_token": refresh_token, "sender_email": sender_email}


def _gmail_raw_to_fields(raw_b64: str) -> dict:
    try:
        raw = _b64url_decode(raw_b64)
        msg = BytesParser(policy=policy.default).parsebytes(raw)
    except Exception as exc:
        raise EmailTransportError("Could not parse Gmail message.") from exc

    sender = parseaddr(str(msg.get("From") or ""))[1]
    recipient = parseaddr(str(msg.get("To") or ""))[1]
    text_body = ""
    html_body = ""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_disposition() == "attachment":
                continue
            ctype = part.get_content_type()
            if ctype == "text/plain" and not text_body:
                try:
                    text_body = part.get_content()
                except Exception:
                    pass
            elif ctype == "text/html" and not html_body:
                try:
                    html_body = part.get_content()
                except Exception:
                    pass
    else:
        try:
            content = msg.get_content()
        except Exception:
            content = ""
        if msg.get_content_type() == "text/html":
            html_body = content
        else:
            text_body = content

    headers = {str(k).lower(): str(v) for k, v in msg.items()}
    return {
        "sender_email": sender,
        "recipient_email": recipient,
        "subject": str(msg.get("Subject") or ""),
        "text_body": text_body,
        "html_body": html_body,
        "message_id": str(msg.get("Message-ID") or "") or None,
        "in_reply_to": str(msg.get("In-Reply-To") or "") or None,
        "headers": headers,
    }


def poll_gmail_connection(db: Session, connection: EmailConnection, max_messages: int = 20) -> int:
    if connection.provider != "gmail" or not connection.active:
        return 0
    now = utcnow()
    last = connection.last_sync_at
    if last is not None and last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    if last and (now - last).total_seconds() < settings.gmail_poll_seconds:
        return 0

    token = _gmail_access_token(connection)
    since = last or (now - timedelta(minutes=10))
    after_epoch = max(0, int(since.timestamp()) - 60)
    query = f"after:{after_epoch} -from:{connection.sender_email}"
    processed = 0

    try:
        with httpx.Client(timeout=settings.email_http_timeout_seconds) as client:
            listing = client.get(
                "https://gmail.googleapis.com/gmail/v1/users/me/messages",
                headers={"Authorization": f"Bearer {token}"},
                params={"q": query, "maxResults": max_messages},
            )
            if listing.status_code >= 400:
                raise EmailTransportError(
                    f"Gmail inbox poll failed ({listing.status_code}): {listing.text[:500]}"
                )
            for item in listing.json().get("messages") or []:
                gmail_id = str(item.get("id") or "")
                if not gmail_id:
                    continue
                already = db.scalar(
                    select(EmailInboundReceipt).where(
                        EmailInboundReceipt.connection_id == connection.id,
                        EmailInboundReceipt.provider_event_id == gmail_id,
                    )
                )
                if already:
                    continue
                response = client.get(
                    f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{gmail_id}",
                    headers={"Authorization": f"Bearer {token}"},
                    params={"format": "raw"},
                )
                if response.status_code >= 400:
                    continue
                fields = _gmail_raw_to_fields(str(response.json().get("raw") or ""))
                record_inbound_email(
                    db,
                    connection=connection,
                    provider_event_id=gmail_id,
                    **fields,
                )
                processed += 1
    except httpx.HTTPError as exc:
        connection.last_error = str(exc)
        db.commit()
        raise EmailTransportError(f"Gmail inbox poll failed: {exc}") from exc

    connection.last_sync_at = now
    connection.last_error = None
    db.commit()
    return processed


def poll_due_gmail_connections(db: Session, max_connections: int = 10) -> int:
    rows = list(
        db.scalars(
            select(EmailConnection)
            .where(
                EmailConnection.provider == "gmail",
                EmailConnection.active.is_(True),
            )
            .order_by(EmailConnection.last_sync_at.asc())
            .limit(max_connections)
        ).all()
    )
    count = 0
    for connection in rows:
        try:
            count += poll_gmail_connection(db, connection)
        except EmailTransportError as exc:
            connection.last_error = str(exc)
            db.commit()
            log.warning("gmail poll failed for connection %s: %s", connection.id, exc)
    return count
