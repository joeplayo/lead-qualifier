import logging
import secrets
from datetime import timedelta

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.models import AuthSession, Membership, Organization, PasswordResetToken, User, utcnow
from app.presets import PRESETS
from app.schemas import AuthUserRead, ForgotPasswordRequest, LoginRequest, RegisterRequest, RegisterResponse, ResetPasswordRequest
from app.security import (
    create_session,
    delete_session,
    get_principal,
    hash_api_key,
    hash_password,
    new_org_api_key,
    verify_password,
)
from app.services.profiles import replace_active_profile

router = APIRouter(prefix="/auth", tags=["auth"])
log = logging.getLogger(__name__)


@router.post("/forgot-password")
def forgot_password(payload: ForgotPasswordRequest, db: Session = Depends(get_db)):
    if not settings.password_reset_postmark_token or not settings.password_reset_from:
        raise HTTPException(status_code=503, detail="Password reset email is not configured. Contact your administrator.")

    email = payload.email.strip().lower()
    user = db.scalar(select(User).where(User.email == email, User.is_active.is_(True)))
    message = {"message": "If the account can receive email, a reset link has been sent."}
    if not user or "@" not in email:
        return message

    now = utcnow()
    recent = db.scalar(select(PasswordResetToken.id).where(
        PasswordResetToken.user_id == user.id,
        PasswordResetToken.created_at >= now - timedelta(seconds=60),
    ).limit(1))
    if recent:
        return message

    token = secrets.token_urlsafe(32)
    db.execute(update(PasswordResetToken).where(
        PasswordResetToken.user_id == user.id, PasswordResetToken.used_at.is_(None)
    ).values(used_at=now))
    reset = PasswordResetToken(user_id=user.id, token_hash=hash_api_key(token), expires_at=now + timedelta(minutes=30))
    db.add(reset)
    db.commit()
    reset_url = f"{settings.app_base_url}/dashboard/#reset={token}"
    try:
        response = httpx.post(
            "https://api.postmarkapp.com/email",
            headers={"X-Postmark-Server-Token": settings.password_reset_postmark_token},
            json={
                "From": settings.password_reset_from, "To": email,
                "Subject": "Reset your LeadLift password",
                "TextBody": f"Use this link within 30 minutes to reset your password:\n\n{reset_url}\n\nIf you did not request this, you can ignore this message.",
            },
            timeout=settings.email_http_timeout_seconds,
        )
        response.raise_for_status()
    except httpx.HTTPError:
        log.warning("Password reset email could not be sent")
        reset.used_at = utcnow()
        db.commit()
    return message


@router.post("/reset-password")
def reset_password(payload: ResetPasswordRequest, db: Session = Depends(get_db)):
    now = utcnow()
    valid_users = select(User.id).where(User.is_active.is_(True))
    claimed = db.execute(update(PasswordResetToken).where(
        PasswordResetToken.token_hash == hash_api_key(payload.token),
        PasswordResetToken.used_at.is_(None),
        PasswordResetToken.expires_at > now,
        PasswordResetToken.user_id.in_(valid_users),
    ).values(used_at=now).returning(PasswordResetToken.user_id)).scalar_one_or_none()
    if not claimed:
        db.rollback()
        raise HTTPException(status_code=400, detail="This reset link is invalid or has expired.")
    user = db.get(User, claimed)
    user.password_hash = hash_password(payload.password)
    db.execute(update(PasswordResetToken).where(
        PasswordResetToken.user_id == user.id, PasswordResetToken.used_at.is_(None)
    ).values(used_at=now))
    db.execute(delete(AuthSession).where(AuthSession.user_id == user.id))
    db.commit()
    return {"message": "Password updated. You can now log in."}

def _set_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        settings.session_cookie_name,
        token,
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite="lax",
        max_age=settings.session_ttl_days * 24 * 3600,
        path="/",
    )

@router.post("/register", response_model=RegisterResponse)
def register(payload: RegisterRequest, response: Response, db: Session = Depends(get_db)):
    email = payload.email.strip().lower()
    if db.scalar(select(User).where(User.email == email)):
        raise HTTPException(status_code=409, detail="Email is already registered")

    raw_key = new_org_api_key()
    industry = payload.industry if payload.industry in PRESETS else "custom"
    org = Organization(
        name=payload.organization_name.strip(),
        industry=industry,
        api_key_hash=hash_api_key(raw_key),
    )
    user = User(email=email, password_hash=hash_password(payload.password))
    db.add_all([org, user])
    db.flush()
    db.add(Membership(user_id=user.id, organization_id=org.id, role="admin"))
    replace_active_profile(db, org.id, PRESETS[industry]["name"], PRESETS[industry])
    db.commit()
    db.refresh(org)
    db.refresh(user)

    token = create_session(db, user)
    _set_cookie(response, token)
    return RegisterResponse(
        id=user.id,
        email=user.email,
        organization_id=org.id,
        organization_name=org.name,
        role="admin",
        plan=org.plan,
        subscription_status=org.subscription_status,
        api_key=raw_key,
    )

@router.post("/login", response_model=AuthUserRead)
def login(payload: LoginRequest, response: Response, db: Session = Depends(get_db)):
    email = payload.email.strip().lower()
    user = db.scalar(select(User).where(User.email == email))
    if not user or not user.is_active or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    membership_row = db.execute(
        select(Membership, Organization)
        .join(Organization, Organization.id == Membership.organization_id)
        .where(Membership.user_id == user.id)
        .order_by(Membership.id)
    ).first()
    if not membership_row:
        raise HTTPException(status_code=403, detail="User has no organization")
    membership, org = membership_row
    token = create_session(db, user)
    _set_cookie(response, token)
    return AuthUserRead(
        id=user.id,
        email=user.email,
        organization_id=org.id,
        organization_name=org.name,
        role=membership.role,
        plan=org.plan,
        subscription_status=org.subscription_status,
    )

@router.post("/logout", status_code=204)
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    token = request.cookies.get(settings.session_cookie_name)
    delete_session(db, token)
    response.delete_cookie(settings.session_cookie_name, path="/")
    response.status_code = 204
    return response

@router.get("/me", response_model=AuthUserRead)
def me(principal=Depends(get_principal)):
    if not principal.user:
        raise HTTPException(status_code=401, detail="Browser session required")
    org = principal.organization
    return AuthUserRead(
        id=principal.user.id,
        email=principal.user.email,
        organization_id=org.id,
        organization_name=org.name,
        role="admin" if principal.role == "owner" else (principal.role or "user"),
        plan=org.plan,
        subscription_status=org.subscription_status,
    )
