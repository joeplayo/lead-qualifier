from types import SimpleNamespace

from cryptography.fernet import Fernet
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base
from app.models import (
    AIRepSettings,
    ConversationMessage,
    EmailConnection,
    EmailDraft,
    Lead,
    Organization,
    OutreachTask,
)
from app.services import email_transport
from app.services.ai_rep import claim_due_ai_rep_task, process_ai_rep_task
from app.services.email_transport import (
    create_or_replace_connection,
    record_inbound_email,
)


def memory_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


class FakeProvider:
    def __init__(self, response):
        self.response = response
        self.calls = 0

    def complete_json(self, system, user):
        self.calls += 1
        return dict(self.response)


def make_org_lead(db):
    org = Organization(name="Email Co", industry="custom", api_key_hash="e" * 64)
    db.add(org)
    db.flush()
    lead = Lead(
        organization_id=org.id,
        name="Jordan",
        email="jordan@example.com",
        source="CRM",
        notes="Asked for information",
        status="Warm",
        score=7,
    )
    db.add(lead)
    db.add(
        AIRepSettings(
            organization_id=org.id,
            enabled=True,
            sandbox_mode=False,
            tone="concise, helpful, professional",
            min_contact_gap_hours=1,
            max_contacts_per_7_days=5,
        )
    )
    db.commit()
    return org, lead


def add_connection(db, org, *, mode="approval_on_reply", provider="postmark"):
    row = EmailConnection(
        organization_id=org.id,
        provider=provider,
        sender_email="sender@example.com",
        autonomy_mode=mode,
        active=True,
        selected=True,
        credentials_encrypted="unused-in-test",
    )
    db.add(row)
    db.commit()
    return row


def test_reply_in_mode_b_creates_approval_draft_without_sending():
    db = memory_session()
    org, lead = make_org_lead(db)
    add_connection(db, org, mode="approval_on_reply")

    inbound = record_inbound_email(
        db,
        connection=select_connection(db, org.id),
        provider_event_id="incoming-1",
        sender_email=lead.email,
        recipient_email="sender@example.com",
        subject="Re: Checking in",
        text_body="Thanks. Can you share more details?",
        message_id="<incoming-1@example.com>",
        headers={},
    )
    assert inbound is not None

    task = claim_due_ai_rep_task(db)
    assert task is not None
    provider = FakeProvider(
        {
            "action": "send",
            "channel": "email",
            "subject": "Re: Checking in",
            "message": "Absolutely. Here is the information I can share from the approved context.",
            "reason": "Answer the lead's question.",
            "wait_minutes": 1440,
            "confidence": 90,
        }
    )
    process_ai_rep_task(db, task, provider=provider)

    draft = db.scalar(select(EmailDraft).where(EmailDraft.lead_id == lead.id))
    assert draft is not None
    assert draft.status == "pending"
    message = db.get(ConversationMessage, draft.conversation_message_id)
    assert message.status == "pending_approval"
    assert message.sandbox is False
    assert provider.calls == 1

    future = db.scalars(
        select(OutreachTask).where(
            OutreachTask.lead_id == lead.id,
            OutreachTask.status == "ai_queued",
        )
    ).all()
    assert future == []


def test_full_auto_reply_uses_live_transport(monkeypatch):
    db = memory_session()
    org, lead = make_org_lead(db)
    connection = add_connection(db, org, mode="full_auto")

    record_inbound_email(
        db,
        connection=connection,
        provider_event_id="incoming-2",
        sender_email=lead.email,
        recipient_email="sender@example.com",
        subject="Re: Hello",
        text_body="Can you send the next details?",
        message_id="<incoming-2@example.com>",
        headers={},
    )
    task = claim_due_ai_rep_task(db)

    sent = {"calls": 0}

    def fake_send(db, *, connection, lead, conversation_message, subject):
        sent["calls"] += 1
        conversation_message.status = "sent"
        conversation_message.provider_message_id = "<outbound-test@example.com>"
        conversation_message.sandbox = False
        db.commit()
        db.refresh(conversation_message)
        return conversation_message

    monkeypatch.setattr(email_transport, "send_live_email", fake_send)
    provider = FakeProvider(
        {
            "action": "send",
            "channel": "email",
            "subject": "Re: Hello",
            "message": "Here are the next details available from the approved context.",
            "reason": "Continue the conversation.",
            "wait_minutes": 60,
            "confidence": 92,
        }
    )
    process_ai_rep_task(db, task, provider=provider)

    outbound = db.scalar(
        select(ConversationMessage).where(
            ConversationMessage.lead_id == lead.id,
            ConversationMessage.direction == "outbound",
        )
    )
    assert outbound is not None
    assert outbound.status == "sent"
    assert outbound.provider_message_id == "<outbound-test@example.com>"
    assert sent["calls"] == 1

    next_task = db.scalar(
        select(OutreachTask).where(
            OutreachTask.lead_id == lead.id,
            OutreachTask.status == "ai_queued",
        )
    )
    assert next_task is not None


def test_autoreply_is_recorded_but_does_not_trigger_ai():
    db = memory_session()
    org, lead = make_org_lead(db)
    connection = add_connection(db, org)

    msg = record_inbound_email(
        db,
        connection=connection,
        provider_event_id="ooo-1",
        sender_email=lead.email,
        recipient_email="sender@example.com",
        subject="Automatic reply",
        text_body="I am out of office.",
        message_id="<ooo-1@example.com>",
        headers={"Auto-Submitted": "auto-replied"},
    )
    assert msg is not None
    assert msg.status == "auto_reply"
    task = db.scalar(
        select(OutreachTask).where(
            OutreachTask.lead_id == lead.id,
            OutreachTask.status == "ai_queued",
        )
    )
    assert task is None


def test_postmark_and_gmail_connections_can_coexist_and_switch(monkeypatch):
    db = memory_session()
    org, _ = make_org_lead(db)
    fake_settings = SimpleNamespace(email_credentials_key=Fernet.generate_key().decode())
    monkeypatch.setattr(email_transport, "settings", fake_settings)

    postmark, _ = create_or_replace_connection(
        db,
        organization_id=org.id,
        provider="postmark",
        sender_email="sales@example.com",
        autonomy_mode="approval_on_reply",
        credentials={"server_token": "server-token"},
    )
    gmail, _ = create_or_replace_connection(
        db,
        organization_id=org.id,
        provider="gmail",
        sender_email="test@gmail.com",
        autonomy_mode="approval_on_reply",
        credentials={"refresh_token": "refresh-token"},
    )

    rows = db.scalars(
        select(EmailConnection).where(EmailConnection.organization_id == org.id)
    ).all()
    assert len(rows) == 2
    assert gmail.selected is True
    db.refresh(postmark)
    assert postmark.selected is False

    email_transport.select_email_connection(db, org.id, "postmark")
    db.refresh(postmark)
    db.refresh(gmail)
    assert postmark.selected is True
    assert gmail.selected is False


def select_connection(db, organization_id):
    return db.scalar(
        select(EmailConnection).where(
            EmailConnection.organization_id == organization_id,
            EmailConnection.selected.is_(True),
        )
    )
