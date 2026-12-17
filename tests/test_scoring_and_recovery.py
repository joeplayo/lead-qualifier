import json
from dataclasses import replace
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import auth, leads
from app.db import Base
from app.models import AuthSession, Lead, Membership, Organization, QualificationJob, QualificationProfile, User, utcnow
from app.schemas import BulkLeadIds, ForgotPasswordRequest, LeadCreate, ResetPasswordRequest
from app.security import Principal, hash_password, verify_password
from app.services.provider import GroqProvider, ProviderRateLimitError
from app.services.queue import claim_next_job, enqueue_qualification, process_qualification_job


@pytest.fixture
def workspace():
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    org = Organization(name='Test', industry='custom', api_key_hash='a' * 64)
    user = User(email='owner@example.com', password_hash=hash_password('original-password'))
    db.add_all([org, user])
    db.flush()
    db.add_all([
        Membership(user_id=user.id, organization_id=org.id, role='admin'),
        QualificationProfile(organization_id=org.id, name='Custom', rules_json='{}', active=True),
    ])
    db.commit()
    yield db, org, user, Principal(organization=org, user=user, role='admin', auth_type='session')
    db.close()


def test_rate_limit_delays_other_jobs_and_preserves_existing_score(workspace):
    db, org, _, _ = workspace
    first = Lead(organization_id=org.id, name='First', score=7, status='Warm')
    second = Lead(organization_id=org.id, name='Second')
    db.add_all([first, second])
    db.commit()
    job = enqueue_qualification(db, org, first)
    enqueue_qualification(db, org, second)
    assert claim_next_job(db).id == job.id

    class RateLimited:
        def complete_json(self, system, user):
            raise ProviderRateLimitError(120)

    assert process_qualification_job(db, job, provider=RateLimited()) is None
    db.refresh(job)
    db.refresh(first)
    assert job.status == 'retry'
    assert job.attempts == 0
    assert first.score == 7 and first.status == 'Warm'
    assert claim_next_job(db) is None
    job.available_at = utcnow() - timedelta(seconds=1)
    db.commit()
    assert claim_next_job(db) is not None


def test_groq_429_captures_retry_after(monkeypatch):
    from app.services import provider
    monkeypatch.setattr(provider, 'settings', replace(provider.settings, groq_api_key='test-key'))
    request = httpx.Request('POST', GroqProvider.endpoint)
    response = httpx.Response(429, headers={'Retry-After': '75'}, request=request)

    class Client:
        def __init__(self, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def post(self, *args, **kwargs): return response

    monkeypatch.setattr(provider.httpx, 'Client', Client)
    with pytest.raises(ProviderRateLimitError) as error:
        GroqProvider().complete_json('system', 'user')
    assert error.value.retry_after_seconds == 75


def test_queue_manual_lead_and_retry_does_not_duplicate_pending_work(workspace):
    db, org, _, principal = workspace
    lead = leads.create_queued_lead(LeadCreate(name='Alex', email='alex@example.com'), principal, db)
    same = leads.create_queued_lead(LeadCreate(name='Alex', email='alex@example.com'), principal, db)
    assert same.id == lead.id
    assert len(db.scalars(select(QualificationJob).where(QualificationJob.lead_id == lead.id)).all()) == 1
    result = leads.bulk_queue_qualification(BulkLeadIds(lead_ids=[lead.id]), principal, db)
    assert result.succeeded == 0 and result.skipped == 1


def test_password_reset_link_is_single_use_and_revokes_sessions(workspace, monkeypatch):
    db, _, user, _ = workspace
    monkeypatch.setattr(auth, 'settings', replace(auth.settings, password_reset_postmark_token='test', password_reset_from='support@example.com'))
    sent = []

    def send(*args, **kwargs):
        sent.append(kwargs['json'])
        return httpx.Response(200, request=httpx.Request('POST', args[0]))

    monkeypatch.setattr(auth.httpx, 'post', send)
    db.add(AuthSession(user_id=user.id, token_hash='a' * 64, expires_at=utcnow() + timedelta(days=1)))
    db.commit()
    result = auth.forgot_password(ForgotPasswordRequest(email=user.email), db)
    assert 'If the account' in result['message']
    link = next(word for word in sent[0]['TextBody'].split() if word.startswith('http'))
    token = parse_qs(urlparse(link).fragment)['reset'][0]
    auth.reset_password(ResetPasswordRequest(token=token, password='new-password-123'), db)
    db.refresh(user)
    assert verify_password('new-password-123', user.password_hash)
    assert not db.scalars(select(AuthSession).where(AuthSession.user_id == user.id)).all()
    with pytest.raises(HTTPException):
        auth.reset_password(ResetPasswordRequest(token=token, password='another-password'), db)


def test_password_reset_rejects_expired_and_disabled_accounts(workspace):
    from app.models import PasswordResetToken
    from app.security import hash_api_key
    db, _, user, _ = workspace
    expired = 'expired-token-' + 'x' * 32
    disabled = 'disabled-token-' + 'x' * 32
    db.add_all([
        PasswordResetToken(user_id=user.id, token_hash=hash_api_key(expired), expires_at=utcnow() - timedelta(seconds=1)),
        PasswordResetToken(user_id=user.id, token_hash=hash_api_key(disabled), expires_at=utcnow() + timedelta(minutes=5)),
    ])
    db.commit()
    with pytest.raises(HTTPException):
        auth.reset_password(ResetPasswordRequest(token=expired, password='new-password-123'), db)
    user.is_active = False
    db.commit()
    with pytest.raises(HTTPException):
        auth.reset_password(ResetPasswordRequest(token=disabled, password='new-password-123'), db)


def test_unknown_recovery_address_has_same_response(workspace, monkeypatch):
    db, _, user, _ = workspace
    monkeypatch.setattr(auth, 'settings', replace(auth.settings, password_reset_postmark_token='test', password_reset_from='support@example.com'))
    monkeypatch.setattr(auth.httpx, 'post', lambda url, **kwargs: httpx.Response(200, request=httpx.Request('POST', url)))
    known = auth.forgot_password(ForgotPasswordRequest(email=user.email), db)
    unknown = auth.forgot_password(ForgotPasswordRequest(email='unknown@example.com'), db)
    assert known == unknown
