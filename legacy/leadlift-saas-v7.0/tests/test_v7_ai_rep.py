
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base
from app.models import (
    AIRepDecision,
    ConversationMessage,
    Lead,
    LeadLifecycle,
    Organization,
    OutreachTask,
)
from app.services.ai_rep import (
    add_simulated_reply,
    claim_due_ai_rep_task,
    process_ai_rep_task,
    start_ai_rep,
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


def make_lead(db, *, status="Warm", score=7):
    org = Organization(name="AI Rep Co", industry="custom", api_key_hash="v" * 64)
    db.add(org)
    db.flush()
    lead = Lead(
        organization_id=org.id,
        name="Jordan",
        email="jordan@example.com",
        phone="5552223333",
        source="CRM",
        notes="Asked for information",
        status=status,
        score=score,
    )
    db.add(lead)
    db.commit()
    return org, lead


def test_ai_rep_uses_reasoning_output_and_simulates_message():
    db = memory_session()
    org, lead = make_lead(db)

    task = start_ai_rep(db, lead)
    assert task is not None
    claimed = claim_due_ai_rep_task(db)
    assert claimed is not None

    provider = FakeProvider(
        {
            "action": "send",
            "channel": "email",
            "message": "Hi Jordan — checking in on the information you requested. Is this still a priority?",
            "reason": "A concise first follow-up is appropriate.",
            "wait_minutes": 1440,
            "confidence": 91,
        }
    )
    decision = process_ai_rep_task(db, claimed, provider=provider)

    assert decision.action == "send"
    assert decision.channel == "email"
    assert provider.calls == 1

    message = db.scalar(
        select(ConversationMessage).where(
            ConversationMessage.lead_id == lead.id,
            ConversationMessage.direction == "outbound",
        )
    )
    assert message is not None
    assert message.status == "simulated"
    assert message.sandbox is True
    assert "priority" in message.body

    lifecycle = db.scalar(select(LeadLifecycle).where(LeadLifecycle.lead_id == lead.id))
    assert lifecycle.automation_state == "active"
    assert lifecycle.next_followup_at is not None

    next_task = db.scalar(
        select(OutreachTask).where(
            OutreachTask.lead_id == lead.id,
            OutreachTask.channel == "task",
            OutreachTask.status == "ai_queued",
        )
    )
    assert next_task is not None


def test_buying_intent_reply_hands_off_without_model_call():
    db = memory_session()
    org, lead = make_lead(db)
    start_ai_rep(db, lead)

    _, task = add_simulated_reply(
        db,
        lead,
        text="Yes, I'm ready to buy. Let's move forward.",
        channel="email",
    )
    claimed = claim_due_ai_rep_task(db)
    assert claimed is not None
    provider = FakeProvider(
        {
            "action": "wait",
            "reason": "should not be used",
            "wait_minutes": 60,
            "confidence": 1,
        }
    )

    decision = process_ai_rep_task(db, claimed, provider=provider)

    assert provider.calls == 0
    assert decision.action == "handoff"
    db.refresh(lead)
    assert lead.status == "Hot"
    lifecycle = db.scalar(select(LeadLifecycle).where(LeadLifecycle.lead_id == lead.id))
    assert lifecycle.automation_state == "paused"
    assert "buying intent" in lifecycle.handoff_reason.lower()


def test_opt_out_reply_stops_ai_rep_without_model_call():
    db = memory_session()
    org, lead = make_lead(db)
    start_ai_rep(db, lead)

    add_simulated_reply(db, lead, text="Please unsubscribe me.", channel="email")
    claimed = claim_due_ai_rep_task(db)
    provider = FakeProvider({"action": "send", "channel": "email", "message": "Nope"})

    decision = process_ai_rep_task(db, claimed, provider=provider)

    assert provider.calls == 0
    assert decision.action == "stop"
    lifecycle = db.scalar(select(LeadLifecycle).where(LeadLifecycle.lead_id == lead.id))
    assert lifecycle.automation_state == "disabled"
    assert lifecycle.next_followup_at is None


def test_hot_lead_goes_directly_to_handoff():
    db = memory_session()
    org, lead = make_lead(db, status="Hot", score=10)

    task = start_ai_rep(db, lead)

    assert task is None
    lifecycle = db.scalar(select(LeadLifecycle).where(LeadLifecycle.lead_id == lead.id))
    assert lifecycle.automation_state == "paused"
    assert lifecycle.stage == "hot"
    assert "hot" in lifecycle.handoff_reason.lower()


def test_timing_reply_can_wait_instead_of_forcing_handoff():
    db = memory_session()
    org, lead = make_lead(db)
    start_ai_rep(db, lead)

    add_simulated_reply(
        db,
        lead,
        text="Still interested, but please follow up with me next month.",
        channel="email",
    )
    claimed = claim_due_ai_rep_task(db)
    provider = FakeProvider(
        {
            "action": "wait",
            "channel": None,
            "message": "",
            "reason": "The lead explicitly asked for a later follow-up.",
            "wait_minutes": 60 * 24 * 21,
            "confidence": 96,
        }
    )

    decision = process_ai_rep_task(db, claimed, provider=provider)

    assert provider.calls == 1
    assert decision.action == "wait"
    lifecycle = db.scalar(select(LeadLifecycle).where(LeadLifecycle.lead_id == lead.id))
    assert lifecycle.automation_state == "active"
    assert lifecycle.handoff_reason is None
    assert lifecycle.next_followup_at is not None
