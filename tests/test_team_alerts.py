import json
from dataclasses import replace
from urllib.parse import parse_qs

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base
from app.models import Lead, Organization, QualificationProfile, TeamAlert
from app.services import team_alerts
from app.services.outreach import maybe_autopilot_after_qualification, pause_for_handoff
from app.services.queue import claim_next_job, enqueue_qualification, process_qualification_job
from app.worker import run_once
import app.worker as worker


@pytest.fixture
def workspace(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as db:
        org = Organization(name="Sales", api_key_hash="a" * 64)
        db.add(org)
        db.flush()
        lead = Lead(organization_id=org.id, name="Private Lead",
                    email="lead@example.test", phone="+12025550104",
                    notes="Private acquisition details")
        db.add_all([lead, QualificationProfile(
            organization_id=org.id, name="Custom", rules_json="{}", active=True,
        )])
        db.commit()
        monkeypatch.setattr(team_alerts, "settings", replace(
            team_alerts.settings, team_alert_org_id=org.id, team_alert_mode="dry-run",
            team_alert_email_to="staff@example.test", team_alert_email_from="alerts@example.test",
            team_alert_postmark_token="test-token", team_alert_sms_to="+12025550102",
            team_alert_sms_from="+12025550103", team_alert_twilio_account_sid="AC" + "1" * 32,
            team_alert_twilio_auth_token="test-token",
        ))
        monkeypatch.setattr(worker, "SessionLocal", sessions)
        yield db, org, lead
    engine.dispose()


def test_qualification_creates_one_notification_per_channel_and_worker_simulates(workspace, monkeypatch):
    db, org, lead = workspace

    class FakeProvider:
        def complete_json(self, system, user):
            return {"score": 9, "status": "Hot", "next_action": "Call", "reason": "Requested quote"}

    def unexpected_http(*args, **kwargs):
        pytest.fail("dry run must not create an HTTP client")

    monkeypatch.setattr(team_alerts.httpx, "Client", unexpected_http)
    for _ in range(2):
        enqueue_qualification(db, org, lead)
        job = claim_next_job(db)
        assert process_qualification_job(db, job, provider=FakeProvider()).status == "Hot"
        maybe_autopilot_after_qualification(db, lead)

    # Changing the config cannot turn already-simulated messages into live sends.
    monkeypatch.setattr(team_alerts, "settings", replace(team_alerts.settings, team_alert_mode="live"))
    assert run_once() and run_once()
    db.expire_all()
    alerts = db.scalars(select(TeamAlert)).all()
    assert {(row.event, row.channel, row.status) for row in alerts} == {
        ("lead.hot", "sms", "simulated"), ("lead.hot", "email", "simulated"),
    }
    assert len(alerts) == 2
    assert not run_once()


def test_handoff_enqueues_only_on_transition(workspace):
    db, _, lead = workspace
    pause_for_handoff(db, lead, "Needs a person", reply_text="Private message")
    pause_for_handoff(db, lead, "Still needs a person")
    rows = db.scalars(select(TeamAlert)).all()
    assert len(rows) == 2
    assert {row.event for row in rows} == {"lead.handoff"}


@pytest.mark.parametrize("mode, wrong_org", [("off", False), ("live", True)])
def test_defaults_and_org_boundary_prevent_enqueue(workspace, monkeypatch, mode, wrong_org):
    db, org, lead = workspace
    monkeypatch.setattr(team_alerts, "settings", replace(
        team_alerts.settings, team_alert_mode=mode,
        team_alert_org_id="different-org" if wrong_org else org.id,
    ))
    team_alerts.enqueue_team_alert(db, lead, "lead.hot", "test:h1")
    db.commit()
    assert db.scalars(select(TeamAlert)).all() == []


@pytest.mark.parametrize("twilio_times_out", [False, True])
def test_mock_provider_requests_use_staff_only_and_do_not_retry_timeouts(workspace, monkeypatch, twilio_times_out):
    db, _, lead = workspace
    monkeypatch.setattr(team_alerts, "settings", replace(team_alerts.settings, team_alert_mode="live"))
    pause_for_handoff(db, lead, "Private reason", reply_text="Private reply")
    real_client = httpx.Client
    requests = []

    def handle(request):
        requests.append(request)
        assert "Private" not in request.content.decode()
        assert str(request.url.host) in {"api.twilio.com", "api.postmarkapp.com"}
        if request.url.host == "api.postmarkapp.com":
            assert request.headers["X-Postmark-Server-Token"] == "test-token"
            assert json.loads(request.content)["To"] == "staff@example.test"
            return httpx.Response(200, json={"ErrorCode": 0, "MessageID": "test-message"})
        assert request.url.path.endswith("/Messages.json")
        assert request.headers["authorization"].startswith("Basic ")
        assert parse_qs(request.content.decode())["To"] == ["+12025550102"]
        if twilio_times_out:
            raise httpx.ReadTimeout("Mock ambiguous timeout", request=request)
        return httpx.Response(201, json={"sid": "SM" + "1" * 32, "status": "queued"})

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(team_alerts.httpx, "Client", lambda **kw: real_client(transport=transport, **kw))
    assert run_once() and run_once()
    assert not run_once()
    assert len(requests) == 2
    db.expire_all()
    assert {row.channel: row.status for row in db.scalars(select(TeamAlert))} == {
        "email": "accepted", "sms": "uncertain" if twilio_times_out else "accepted",
    }


def test_changed_recipient_cannot_receive_a_previously_queued_message(workspace, monkeypatch):
    db, _, lead = workspace
    monkeypatch.setattr(team_alerts, "settings", replace(team_alerts.settings, team_alert_mode="live", team_alert_sms_to=""))
    team_alerts.enqueue_team_alert(db, lead, "lead.hot", "test:h2")
    db.commit()
    monkeypatch.setattr(team_alerts, "settings", replace(team_alerts.settings, team_alert_email_to="new@example.test"))

    def unexpected_http(*args, **kwargs):
        pytest.fail("a queued alert must not be rerouted")

    monkeypatch.setattr(team_alerts.httpx, "Client", unexpected_http)
    assert team_alerts.dispatch_one_team_alert(db)
    assert db.scalar(select(TeamAlert)).status == "skipped"
