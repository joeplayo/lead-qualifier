from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.models import EmailConnection, EmailDraft, Lead
from app.security import require_session_user
from app.services.access import normalized_role
from app.services.email_transport import (
    AUTONOMY_MODES,
    EmailTransportError,
    active_email_connection,
    all_email_connections,
    apply_postmark_event,
    approve_draft,
    connection_payload,
    create_or_replace_connection,
    exchange_gmail_code,
    gmail_authorization_url,
    pending_drafts,
    postmark_inbound_payload,
    reject_draft,
    select_email_connection,
    validate_webhook_token,
    verify_oauth_state,
)

router = APIRouter(prefix="/email", tags=["email"])


class PostmarkConnectRequest(BaseModel):
    sender_email: str = Field(min_length=3, max_length=320)
    sender_name: str = Field(default="", max_length=200)
    server_token: str = Field(min_length=1, max_length=500)
    message_stream: str = Field(default="outbound", max_length=100)
    autonomy_mode: Literal["draft_all", "approval_on_reply", "full_auto"] = "approval_on_reply"


class EmailConnectionUpdate(BaseModel):
    autonomy_mode: Literal["draft_all", "approval_on_reply", "full_auto"] | None = None
    sender_name: str | None = Field(default=None, max_length=200)
    active: bool | None = None


class DraftApproveRequest(BaseModel):
    subject: str | None = Field(default=None, max_length=300)
    body: str | None = Field(default=None, max_length=30000)


class DraftRejectRequest(BaseModel):
    note: str = Field(default="", max_length=4000)


def _require_manager(principal):
    if normalized_role(principal.role) not in {"manager", "admin", "superuser"}:
        raise HTTPException(status_code=403, detail="Manager or admin access required")


def _connection_or_404(db: Session, organization_id: str) -> EmailConnection:
    row = db.scalar(
        select(EmailConnection).where(
            EmailConnection.organization_id == organization_id,
            EmailConnection.selected.is_(True),
        )
    )
    if not row:
        row = db.scalar(
            select(EmailConnection)
            .where(EmailConnection.organization_id == organization_id)
            .order_by(EmailConnection.updated_at.desc())
            .limit(1)
        )
    if not row:
        raise HTTPException(status_code=404, detail="No email connection configured")
    return row


def _postmark_urls(connection: EmailConnection, raw_token: str) -> dict:
    root = settings.app_base_url
    return {
        "inbound_webhook_url": f"{root}/api/v1/email/webhooks/postmark/{connection.id}/{raw_token}/inbound",
        "events_webhook_url": f"{root}/api/v1/email/webhooks/postmark/{connection.id}/{raw_token}/events",
    }


@router.get("/connection")
def get_connection(
    principal=Depends(require_session_user),
    db: Session = Depends(get_db),
):
    row = active_email_connection(db, principal.organization.id)
    return connection_payload(row) if row else None


@router.get("/connections")
def list_connections(
    principal=Depends(require_session_user),
    db: Session = Depends(get_db),
):
    return [
        connection_payload(row)
        for row in all_email_connections(db, principal.organization.id)
    ]


@router.post("/connections/{provider}/select")
def choose_connection(
    provider: Literal["postmark", "gmail"],
    principal=Depends(require_session_user),
    db: Session = Depends(get_db),
):
    _require_manager(principal)
    try:
        row = select_email_connection(db, principal.organization.id, provider)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return connection_payload(row)


@router.post("/connections/postmark", status_code=201)
def connect_postmark(
    payload: PostmarkConnectRequest,
    principal=Depends(require_session_user),
    db: Session = Depends(get_db),
):
    _require_manager(principal)
    try:
        row, webhook_token = create_or_replace_connection(
            db,
            organization_id=principal.organization.id,
            provider="postmark",
            sender_email=payload.sender_email,
            sender_name=payload.sender_name,
            autonomy_mode=payload.autonomy_mode,
            credentials={
                "server_token": payload.server_token,
                "message_stream": payload.message_stream,
            },
        )
    except (ValueError, EmailTransportError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {**connection_payload(row), **_postmark_urls(row, webhook_token)}


@router.patch("/connection")
def update_connection(
    payload: EmailConnectionUpdate,
    principal=Depends(require_session_user),
    db: Session = Depends(get_db),
):
    _require_manager(principal)
    row = _connection_or_404(db, principal.organization.id)
    supplied = payload.model_fields_set
    if "autonomy_mode" in supplied and payload.autonomy_mode:
        if payload.autonomy_mode not in AUTONOMY_MODES:
            raise HTTPException(status_code=422, detail="Invalid autonomy mode")
        row.autonomy_mode = payload.autonomy_mode
    if "sender_name" in supplied and payload.sender_name is not None:
        row.sender_name = payload.sender_name.strip()
    if "active" in supplied and payload.active is not None:
        row.active = payload.active
    db.commit()
    db.refresh(row)
    return connection_payload(row)


@router.delete("/connection", status_code=204)
def disconnect_email(
    principal=Depends(require_session_user),
    db: Session = Depends(get_db),
):
    _require_manager(principal)
    row = _connection_or_404(db, principal.organization.id)
    row.active = False
    row.selected = False
    db.commit()


@router.get("/gmail/connect")
def connect_gmail(
    principal=Depends(require_session_user),
):
    _require_manager(principal)
    try:
        return {"authorization_url": gmail_authorization_url(principal.organization.id)}
    except EmailTransportError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/gmail/callback", include_in_schema=False)
def gmail_callback(
    code: str,
    state: str,
    db: Session = Depends(get_db),
):
    try:
        organization_id = verify_oauth_state(state)
        token_data = exchange_gmail_code(code)
        create_or_replace_connection(
            db,
            organization_id=organization_id,
            provider="gmail",
            sender_email=token_data["sender_email"],
            sender_name="",
            autonomy_mode="approval_on_reply",
            credentials={"refresh_token": token_data["refresh_token"]},
        )
    except (ValueError, EmailTransportError) as exc:
        print(f"GMAIL OAUTH ERROR: {type(exc).__name__}: {exc}", flush=True)
        target = f"{settings.app_base_url}/dashboard/?email_error=1#outreach"
        return RedirectResponse(target, status_code=302)
    return RedirectResponse(
        f"{settings.app_base_url}/dashboard/?email_connected=gmail#outreach",
        status_code=302,
    )


@router.get("/approvals")
def list_approvals(
    principal=Depends(require_session_user),
    db: Session = Depends(get_db),
):
    rows = pending_drafts(db, principal.organization.id)
    result = []
    for draft in rows:
        lead = db.get(Lead, draft.lead_id)
        result.append({
            "id": draft.id,
            "lead_id": draft.lead_id,
            "lead_name": (
                lead.name or lead.company or lead.email or lead.phone or "Unnamed lead"
                if lead else "Deleted lead"
            ),
            "lead_email": lead.email if lead else "",
            "subject": draft.subject,
            "body": draft.body,
            "status": draft.status,
            "created_at": draft.created_at,
        })
    return result


@router.post("/approvals/{draft_id}/approve")
def approve_email(
    draft_id: str,
    payload: DraftApproveRequest,
    principal=Depends(require_session_user),
    db: Session = Depends(get_db),
):
    _require_manager(principal)
    draft = db.scalar(
        select(EmailDraft).where(
            EmailDraft.id == draft_id,
            EmailDraft.organization_id == principal.organization.id,
        )
    )
    if not draft:
        raise HTTPException(status_code=404, detail="Draft not found")
    try:
        message = approve_draft(
            db,
            draft=draft,
            reviewer_user_id=principal.user.id,
            subject=payload.subject,
            body=payload.body,
        )
    except EmailTransportError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "ok": True,
        "draft_id": draft.id,
        "conversation_message_id": message.id,
        "provider_message_id": message.provider_message_id,
        "status": message.status,
    }


@router.post("/approvals/{draft_id}/reject")
def reject_email(
    draft_id: str,
    payload: DraftRejectRequest,
    principal=Depends(require_session_user),
    db: Session = Depends(get_db),
):
    _require_manager(principal)
    draft = db.scalar(
        select(EmailDraft).where(
            EmailDraft.id == draft_id,
            EmailDraft.organization_id == principal.organization.id,
        )
    )
    if not draft:
        raise HTTPException(status_code=404, detail="Draft not found")
    try:
        reject_draft(
            db,
            draft=draft,
            reviewer_user_id=principal.user.id,
            note=payload.note,
        )
    except EmailTransportError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True, "draft_id": draft.id, "status": draft.status}


@router.post("/webhooks/postmark/{connection_id}/{token}/inbound")
async def postmark_inbound(
    connection_id: str,
    token: str,
    request: Request,
    db: Session = Depends(get_db),
):
    connection = db.get(EmailConnection, connection_id)
    if not connection or connection.provider != "postmark" or not connection.active:
        raise HTTPException(status_code=404, detail="Email connection not found")
    if not validate_webhook_token(connection, token):
        raise HTTPException(status_code=401, detail="Invalid webhook token")
    payload = await request.json()
    postmark_inbound_payload(db, connection, payload)
    return {"ok": True}


@router.post("/webhooks/postmark/{connection_id}/{token}/events")
async def postmark_events(
    connection_id: str,
    token: str,
    request: Request,
    db: Session = Depends(get_db),
):
    connection = db.get(EmailConnection, connection_id)
    if not connection or connection.provider != "postmark" or not connection.active:
        raise HTTPException(status_code=404, detail="Email connection not found")
    if not validate_webhook_token(connection, token):
        raise HTTPException(status_code=401, detail="Invalid webhook token")
    payload = await request.json()
    apply_postmark_event(db, connection, payload)
    return {"ok": True}
