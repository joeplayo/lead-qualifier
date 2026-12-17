from __future__ import annotations

import hashlib
import json
import re
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from twilio.request_validator import RequestValidator

from app.config import settings
from app.db import get_db
from app.models import ConversationMessage, Lead, MessageAttempt, SmsOptOut, TwilioConnection, TwilioDeliveryStatus, TwilioInboundReceipt, utcnow
from app.security import require_session_user
from app.services.access import lead_is_visible, normalized_role
from app.services.email_transport import EmailTransportError, active_email_connection, decrypt_credentials, encrypt_credentials, normalize_subject, send_live_email
from app.services.leadops import ensure_lead_state, record_activity
from app.services.sms_transport import DeliveryRejected, DeliveryUnknown, _send_sms, normalize_phone

router = APIRouter(prefix="/communications", tags=["communications"])
ACCOUNT_SID = re.compile(r"^AC[0-9a-fA-F]{32}$")
STOP_WORDS = {"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT"}
START_WORDS = {"START", "UNSTOP"}


class TwilioSettings(BaseModel):
    account_sid: str = Field(min_length=34, max_length=34)
    auth_token: str = Field(min_length=1, max_length=200)
    sender_phone: str = Field(min_length=8, max_length=40)
    ai_enabled: bool = False


class SendMessage(BaseModel):
    request_key: str = Field(min_length=16, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    channel: str = Field(pattern=r"^(sms|email)$")
    body: str = Field(min_length=1, max_length=30000)
    subject: str = Field(default="", max_length=300)



def _admin(principal):
    if normalized_role(principal.role) not in {"admin", "superuser"}:
        raise HTTPException(status_code=403, detail="Admin access required")


def _connection(db: Session, organization_id: str) -> TwilioConnection | None:
    return db.scalar(select(TwilioConnection).where(
        TwilioConnection.organization_id == organization_id,
        TwilioConnection.active.is_(True),
    ))


def _webhook_url(connection: TwilioConnection, event: str) -> str:
    return f"{settings.app_base_url}/api/v1/communications/twilio/{connection.id}/{event}"


def _connection_info(row: TwilioConnection | None) -> dict:
    if not row:
        return {"connected": False}
    return {
        "connected": bool(row.active), "account_sid": row.account_sid, "sender_phone": row.sender_phone, "ai_enabled": row.ai_enabled,
        "inbound_url": _webhook_url(row, "inbound"),
        "status_url": _webhook_url(row, "status"),
        "public_https": urlparse(settings.app_base_url).scheme == "https",
    }


@router.get("/twilio")
def get_twilio(principal=Depends(require_session_user), db: Session = Depends(get_db)):
    _admin(principal)
    return _connection_info(_connection(db, principal.organization.id))


@router.post("/twilio")
def configure_twilio(payload: TwilioSettings, principal=Depends(require_session_user), db: Session = Depends(get_db)):
    _admin(principal)
    sid = payload.account_sid.strip()
    phone = normalize_phone(payload.sender_phone)
    if not ACCOUNT_SID.fullmatch(sid) or not phone or not payload.auth_token.strip():
        raise HTTPException(status_code=422, detail="Enter a valid Twilio Account SID and phone number.")
    occupied = db.scalar(select(TwilioConnection).where(
        TwilioConnection.sender_phone == phone,
        TwilioConnection.organization_id != principal.organization.id,
    ))
    if occupied:
        raise HTTPException(status_code=409, detail="That phone number is already connected to another workspace.")
    try:
        encrypted = encrypt_credentials({"auth_token": payload.auth_token.strip()})
    except EmailTransportError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    row = db.scalar(select(TwilioConnection).where(TwilioConnection.organization_id == principal.organization.id))
    if row is None:
        row = TwilioConnection(organization_id=principal.organization.id, account_sid=sid,
                               sender_phone=phone, credentials_encrypted=encrypted, active=True, ai_enabled=payload.ai_enabled)
        db.add(row)
    else:
        row.account_sid, row.sender_phone, row.credentials_encrypted, row.active = sid, phone, encrypted, True
        row.ai_enabled = payload.ai_enabled
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="That number or workspace is already connected.") from exc
    db.refresh(row)
    return _connection_info(row)


@router.delete("/twilio", status_code=204)
def disconnect_twilio(principal=Depends(require_session_user), db: Session = Depends(get_db)):
    _admin(principal)
    row = _connection(db, principal.organization.id)
    if row:
        row.active = False
        db.commit()
    return Response(status_code=204)


@router.get("/twilio/unmatched")
def unmatched_messages(principal=Depends(require_session_user), db: Session = Depends(get_db)):
    _admin(principal)
    connection = _connection(db, principal.organization.id)
    if not connection:
        return []
    rows = db.scalars(select(TwilioInboundReceipt).where(
        TwilioInboundReceipt.connection_id == connection.id,
        TwilioInboundReceipt.lead_id.is_(None),
    ).order_by(TwilioInboundReceipt.created_at.desc()).limit(50)).all()
    return [{"from_phone": row.from_phone, "body": row.body, "created_at": row.created_at} for row in rows]



def _existing_attempt(db: Session, organization_id: str, key: str, payload_hash: str):
    attempt = db.scalar(select(MessageAttempt).where(
        MessageAttempt.organization_id == organization_id, MessageAttempt.request_key == key,
    ))
    if not attempt:
        return None
    if attempt.payload_hash != payload_hash:
        raise HTTPException(status_code=409, detail="This request key was already used for another message.")
    return db.get(ConversationMessage, attempt.message_id)


def _message_result(message: ConversationMessage):
    return {"id": message.id, "status": message.status, "channel": message.channel}


@router.post("/leads/{lead_id}/messages")
def send_message(lead_id: str, payload: SendMessage, principal=Depends(require_session_user), db: Session = Depends(get_db)):
    lead = db.scalar(select(Lead).where(Lead.id == lead_id, Lead.organization_id == principal.organization.id))
    if not lead or not lead_is_visible(db, principal, lead):
        raise HTTPException(status_code=404, detail="Lead not found.")
    body = payload.body.strip()
    if not body:
        raise HTTPException(status_code=422, detail="Enter a message.")
    if payload.channel == "sms" and len(body) > 1600:
        raise HTTPException(status_code=422, detail="Text messages must be 1,600 characters or fewer.")
    signature = json.dumps({"lead": lead.id, "channel": payload.channel, "body": body, "subject": payload.subject}, sort_keys=True)
    payload_hash = hashlib.sha256(signature.encode()).hexdigest()
    existing = _existing_attempt(db, lead.organization_id, payload.request_key, payload_hash)
    if existing:
        return _message_result(existing)

    connection = _connection(db, lead.organization_id) if payload.channel == "sms" else active_email_connection(db, lead.organization_id)
    if not connection:
        raise HTTPException(status_code=409, detail=f"Connect a {'Twilio' if payload.channel == 'sms' else 'email'} provider first.")
    if payload.channel == "sms":
        number = normalize_phone(lead.phone)
        if not number:
            raise HTTPException(status_code=422, detail="This lead needs a valid phone number.")
        if db.scalar(select(SmsOptOut.id).where(SmsOptOut.organization_id == lead.organization_id, SmsOptOut.phone == number)):
            raise HTTPException(status_code=409, detail="This phone number opted out of SMS.")
    elif not lead.email:
        raise HTTPException(status_code=422, detail="This lead needs an email address.")

    message = ConversationMessage(organization_id=lead.organization_id, lead_id=lead.id,
                                  direction="outbound", channel=payload.channel, body=body,
                                  status="sending", sandbox=False)
    db.add(message)
    db.flush()
    db.add(MessageAttempt(organization_id=lead.organization_id, request_key=payload.request_key,
                          payload_hash=payload_hash, message_id=message.id))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = _existing_attempt(db, lead.organization_id, payload.request_key, payload_hash)
        if not existing:
            raise HTTPException(status_code=409, detail="Could not reserve this message.")
        return _message_result(existing)

    try:
        if payload.channel == "sms":
            result = _send_sms(connection, lead, body)
            message.provider_message_id = result["sid"]
            message.status = result["status"]
        else:
            send_live_email(db, connection=connection, lead=lead, conversation_message=message,
                            subject=normalize_subject(payload.subject))
    except DeliveryRejected as exc:
        message.status = "failed"
        db.commit()
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except (DeliveryUnknown, EmailTransportError) as exc:
        message.status = "unknown"
        db.commit()
        raise HTTPException(status_code=502, detail="Delivery could not be confirmed. Check the conversation before retrying.") from exc

    _, lifecycle = ensure_lead_state(db, lead)
    lifecycle.last_contact_at = utcnow()
    record_activity(db, lead, f"{payload.channel}.sent", f"Manual {payload.channel.upper()} sent",
                    channel=payload.channel, actor_user_id=principal.user.id,
                    payload={"message_id": message.id})
    db.commit()
    return _message_result(message)


async def _signed_twilio_request(request: Request, connection: TwilioConnection):
    try:
        token = decrypt_credentials(connection).get("auth_token", "")
    except EmailTransportError as exc:
        raise HTTPException(status_code=503, detail="Twilio credentials are unavailable.") from exc
    params = await request.form()
    url = settings.app_base_url + request.url.path
    if request.url.query:
        url += "?" + request.url.query
    signature = request.headers.get("X-Twilio-Signature", "")
    if not token or not RequestValidator(token).validate(url, params, signature):
        raise HTTPException(status_code=403, detail="Invalid Twilio signature.")
    if params.get("AccountSid") != connection.account_sid:
        raise HTTPException(status_code=403, detail="Invalid Twilio account.")
    return params


@router.post("/twilio/{connection_id}/inbound")
async def twilio_inbound(connection_id: str, request: Request, db: Session = Depends(get_db)):
    connection = db.get(TwilioConnection, connection_id)
    if not connection or not connection.active:
        raise HTTPException(status_code=404, detail="Connection not found.")
    params = await _signed_twilio_request(request, connection)
    sender = normalize_phone(str(params.get("From", "")))
    destination = normalize_phone(str(params.get("To", "")))
    sid = str(params.get("MessageSid", "")).strip()
    body = str(params.get("Body", "")).strip()[:30000]
    if not sender or destination != connection.sender_phone or not sid:
        raise HTTPException(status_code=400, detail="Invalid incoming message.")
    existing = db.scalar(select(TwilioInboundReceipt.id).where(
        TwilioInboundReceipt.connection_id == connection.id, TwilioInboundReceipt.provider_message_id == sid,
    ))
    if existing:
        return Response("<Response/>", media_type="application/xml")

    matches = [lead for lead in db.scalars(select(Lead).where(
        Lead.organization_id == connection.organization_id,
    )).all() if normalize_phone(lead.phone) == sender]
    lead = matches[0] if len(matches) == 1 else None
    receipt = TwilioInboundReceipt(connection_id=connection.id, provider_message_id=sid,
                                    from_phone=sender, body=body, lead_id=lead.id if lead else None)
    db.add(receipt)
    keyword = str(params.get("OptOutType", "")).strip().upper() or body.upper()
    optout = db.scalar(select(SmsOptOut).where(SmsOptOut.organization_id == connection.organization_id, SmsOptOut.phone == sender))
    if keyword in STOP_WORDS and not optout:
        db.add(SmsOptOut(organization_id=connection.organization_id, phone=sender))
    elif keyword in START_WORDS and optout:
        db.delete(optout)
    if lead:
        db.add(ConversationMessage(organization_id=connection.organization_id, lead_id=lead.id,
                                   direction="inbound", channel="sms", body=body or "(No text body)",
                                   status="received", sandbox=False, provider_message_id=sid))
        record_activity(db, lead, "sms.received", "Text message received", channel="sms")
    try:
        if lead and keyword in STOP_WORDS:
            from app.services.ai_rep import pause_ai_rep
            pause_ai_rep(db, lead, "Contact opted out of SMS")
        elif lead:
            _, lifecycle = ensure_lead_state(db, lead)
            if lifecycle.automation_state == "active":
                from app.services.ai_rep import schedule_ai_reassessment
                schedule_ai_reassessment(db, lead, trigger="reply", trigger_text=body, replace_pending=True)
            else:
                db.commit()
        else:
            db.commit()
    except IntegrityError:
        db.rollback()
        if db.scalar(select(TwilioInboundReceipt.id).where(
            TwilioInboundReceipt.connection_id == connection.id, TwilioInboundReceipt.provider_message_id == sid,
        )):
            return Response("<Response/>", media_type="application/xml")
        raise
    return Response("<Response/>", media_type="application/xml")


@router.post("/twilio/{connection_id}/status")
async def twilio_status(connection_id: str, request: Request, db: Session = Depends(get_db)):
    connection = db.get(TwilioConnection, connection_id)
    if not connection or not connection.active:
        raise HTTPException(status_code=404, detail="Connection not found.")
    params = await _signed_twilio_request(request, connection)
    sid, status = str(params.get("MessageSid", "")), str(params.get("MessageStatus", ""))
    allowed = {"accepted": 0, "queued": 1, "sending": 2, "sent": 3, "delivered": 4, "undelivered": 4, "failed": 4}
    if not sid or status not in allowed:
        return Response(status_code=204)
    event = db.scalar(select(TwilioDeliveryStatus).where(
        TwilioDeliveryStatus.connection_id == connection.id,
        TwilioDeliveryStatus.provider_message_id == sid,
    ).with_for_update())
    if not event:
        event = TwilioDeliveryStatus(connection_id=connection.id, provider_message_id=sid, status=status)
        db.add(event)
    elif allowed[status] > allowed.get(event.status, -1):
        event.status = status
    message = db.scalar(select(ConversationMessage).where(
        ConversationMessage.organization_id == connection.organization_id,
        ConversationMessage.channel == "sms", ConversationMessage.direction == "outbound",
        ConversationMessage.provider_message_id == sid,
    ))
    if message:
        message.status = event.status
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Please retry the status callback.")
    return Response(status_code=204)
