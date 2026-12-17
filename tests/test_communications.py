from dataclasses import replace
from xml.etree.ElementTree import fromstring

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from twilio.request_validator import RequestValidator

from app.api import communications
from app.db import Base, get_db
from app.main import app
from app.models import ConversationMessage, Lead, SmsOptOut, TwilioConnection, TwilioDeliveryStatus
from app.services import email_transport


@pytest.fixture
def scenario(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    def override_db():
        with sessions() as session:
            yield session
    app.dependency_overrides[get_db] = override_db
    monkeypatch.setattr(email_transport, "settings", replace(email_transport.settings, email_credentials_key=Fernet.generate_key().decode()))
    monkeypatch.setattr(communications, "settings", replace(communications.settings, app_base_url="https://leadlift.example"))
    client = TestClient(app)
    register = client.post("/api/v1/auth/register", json={
        "email":"owner@example.com", "password":"test-password-123", "organization_name":"Test Co", "industry":"custom",
    })
    assert register.status_code == 200, register.text
    with sessions() as db:
        lead = Lead(organization_id=register.json()["organization_id"], name="Jane", email="jane@example.com", phone="202-555-0101")
        db.add(lead)
        db.commit()
        lead_id = lead.id
    sid = "AC" + "1" * 32
    token = "auth-token-for-testing"
    conn = client.post("/api/v1/communications/twilio", json={"account_sid":sid, "auth_token":token, "sender_phone":"+12025550102"})
    assert conn.status_code == 200, conn.text
    with sessions() as db:
        row = db.scalar(select(TwilioConnection))
        conn_id = row.id
        assert token not in row.credentials_encrypted
    yield client, sessions, lead_id, conn_id, sid, token
    client.close()
    app.dependency_overrides.clear()
    engine.dispose()


def test_sms_send_is_idempotent_and_records_history(scenario, monkeypatch):
    client, sessions, lead_id, _, _, _ = scenario
    calls = []
    def send(connection, lead, body):
        calls.append((lead.phone, body))
        return {"sid": "SM" + "1" * 32, "status": "queued"}
    monkeypatch.setattr(communications, "_send_sms", send)
    payload = {"request_key":"request-key-1234567890", "channel":"sms", "body":"Hello there!", "subject":""}
    first = client.post(f"/api/v1/communications/leads/{lead_id}/messages", json=payload)
    second = client.post(f"/api/v1/communications/leads/{lead_id}/messages", json=payload)
    assert first.status_code == 200, first.text
    assert second.json() == first.json()
    assert len(calls) == 1
    payload["body"] = "Changed"
    assert client.post(f"/api/v1/communications/leads/{lead_id}/messages", json=payload).status_code == 409
    with sessions() as db:
        messages = db.scalars(select(ConversationMessage).where(ConversationMessage.lead_id == lead_id)).all()
        assert len(messages) == 1 and messages[0].status == "queued"


def test_signed_inbound_stop_is_deduplicated_and_blocks_send(scenario, monkeypatch):
    client, sessions, lead_id, conn_id, sid, token = scenario
    path = f"/api/v1/communications/twilio/{conn_id}/inbound"
    payload = {"AccountSid":sid, "MessageSid":"SM" + "2" * 32, "From":"+12025550101", "To":"+12025550102", "Body":"STOP"}
    assert client.post(path, data=payload).status_code == 403
    signature = RequestValidator(token).compute_signature("https://leadlift.example" + path, payload)
    for _ in range(2):
        result = client.post(path, data=payload, headers={"X-Twilio-Signature":signature})
        assert result.status_code == 200, result.text
    with sessions() as db:
        assert len(db.scalars(select(SmsOptOut)).all()) == 1
        assert len(db.scalars(select(ConversationMessage).where(ConversationMessage.lead_id == lead_id)).all()) == 1
    response = client.post(f"/api/v1/communications/leads/{lead_id}/messages", json={
        "request_key":"request-key-1234567890", "channel":"sms", "body":"Test", "subject":"",
    })
    assert response.status_code == 409


def test_twilio_delivery_status_does_not_go_backwards(scenario):
    client, sessions, lead_id, conn_id, sid, token = scenario
    path = f"/api/v1/communications/twilio/{conn_id}/status"
    for state in ("delivered", "sent"):
        data = {"AccountSid":sid, "MessageSid":"SM" + "3" * 32, "MessageStatus":state}
        signature = RequestValidator(token).compute_signature("https://leadlift.example" + path, data)
        result = client.post(path, data=data, headers={"X-Twilio-Signature":signature})
        assert result.status_code == 204, result.text
    with sessions() as db:
        assert db.scalar(select(TwilioDeliveryStatus)).status == "delivered"


def test_provider_timeout_does_not_resend_on_retry(scenario, monkeypatch):
    client, sessions, lead_id, _, _, _ = scenario
    calls = []
    def interrupted(*args):
        calls.append(1)
        raise communications.DeliveryUnknown("timeout")
    monkeypatch.setattr(communications, "_send_sms", interrupted)
    payload = {"request_key":"request-key-1234567890", "channel":"sms", "body":"Hello", "subject":""}
    first = client.post(f"/api/v1/communications/leads/{lead_id}/messages", json=payload)
    assert first.status_code == 502
    second = client.post(f"/api/v1/communications/leads/{lead_id}/messages", json=payload)
    assert second.status_code == 200 and second.json()["status"] == "unknown"
    assert calls == [1]


def test_ai_sends_text_only_when_explicitly_enabled(scenario, monkeypatch):
    from app.services import sms_transport
    from app.services.ai_rep import claim_due_ai_rep_task, process_ai_rep_task, start_ai_rep
    client, sessions, lead_id, conn_id, sid, token = scenario
    response = client.patch("/api/v1/outreach/ai-rep/settings", json={"sandbox_mode": False})
    assert response.status_code == 409

    assert client.post("/api/v1/communications/twilio", json={
        "account_sid": sid, "auth_token": token, "sender_phone": "+12025550102", "ai_enabled": True,
    }).status_code == 200
    assert client.patch("/api/v1/outreach/ai-rep/settings", json={"sandbox_mode": False}).status_code == 200
    calls = []
    monkeypatch.setattr(sms_transport, "_send_sms", lambda connection, lead, body: calls.append(body) or {
        "sid":"SM" + "4" * 32, "status":"queued",
    })

    class DecisionProvider:
        def complete_json(self, system, user):
            return {"action":"send", "channel":"sms", "message":"Hello!", "reason":"Follow up", "wait_minutes":1440, "confidence":90}

    with sessions() as db:
        lead = db.get(Lead, lead_id)
        start_ai_rep(db, lead)
        task = claim_due_ai_rep_task(db)
        assert task is not None
        process_ai_rep_task(db, task, provider=DecisionProvider())
        db.refresh(task)
        assert task.status == "completed"
        message = db.scalar(select(ConversationMessage).where(ConversationMessage.lead_id == lead.id))
        assert message.channel == "sms" and message.status == "queued"
        assert calls == ["Hello!"]


def test_manual_email_uses_connected_provider(scenario, monkeypatch):
    from app.models import EmailConnection
    client, sessions, lead_id, _, _, _ = scenario
    with sessions() as db:
        lead = db.get(Lead, lead_id)
        db.add(EmailConnection(organization_id=lead.organization_id, provider="postmark",
            sender_email="owner@example.com", active=True, selected=True, credentials_encrypted="test"))
        db.commit()
    def send(db, *, connection, lead, conversation_message, subject):
        assert subject == "Hello"
        conversation_message.status = "sent"
        conversation_message.provider_message_id = "email-id"
        db.commit()
        return conversation_message
    monkeypatch.setattr(communications, "send_live_email", send)
    result = client.post(f"/api/v1/communications/leads/{lead_id}/messages", json={
        "request_key":"email-request-123456789", "channel":"email", "body":"Good morning", "subject":"Hello",
    })
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "sent"


def test_twilio_transport_constructs_authenticated_request(scenario, monkeypatch):
    from app.services import sms_transport
    client, sessions, lead_id, _, sid, token = scenario
    captured = {}
    monkeypatch.setattr(sms_transport, "settings", replace(sms_transport.settings, app_base_url="https://leadlift.example"))

    class FakeClient:
        def __init__(self, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def post(self, url, **kwargs):
            captured.update({"url":url, **kwargs})
            return httpx.Response(201, json={"sid":"SM" + "5" * 32, "status":"queued"})

    monkeypatch.setattr(sms_transport.httpx, "Client", FakeClient)
    with sessions() as db:
        connection = db.scalar(select(TwilioConnection))
        lead = db.get(Lead, lead_id)
        result = sms_transport._send_sms(connection, lead, "Test")
    assert result["status"] == "queued"
    assert captured["auth"] == (sid, token)
    assert captured["data"]["To"] == "+12025550101"
    assert captured["data"]["StatusCallback"].endswith("/status")


def test_inbound_reply_reschedules_only_active_ai(scenario):
    import json
    from app.models import OutreachTask
    from app.services.ai_rep import start_ai_rep
    client, sessions, lead_id, conn_id, sid, token = scenario
    with sessions() as db:
        lead = db.get(Lead, lead_id)
        start_ai_rep(db, lead)
    path = f"/api/v1/communications/twilio/{conn_id}/inbound"
    payload = {"AccountSid":sid, "MessageSid":"SM" + "6" * 32, "From":"+12025550101", "To":"+12025550102", "Body":"Can you send details?"}
    signature = RequestValidator(token).compute_signature("https://leadlift.example" + path, payload)
    assert client.post(path, data=payload, headers={"X-Twilio-Signature":signature}).status_code == 200
    with sessions() as db:
        tasks = db.scalars(select(OutreachTask).where(OutreachTask.lead_id == lead_id, OutreachTask.status == "ai_queued")).all()
        assert len(tasks) == 1
        assert json.loads(tasks[0].prompt_json)["trigger_text"] == "Can you send details?"


def configure_voicemail(scenario, test_phone="+12025550101"):
    client, _, lead_id, _, account_sid, _ = scenario
    response = client.post("/api/v1/communications/twilio", json={
        "account_sid": account_sid, "sender_phone": "+12025550102",
        "voicemail_test_phone": test_phone,
        "voicemail_audio_url": "https://audio.example/greeting.mp3?version=1&clip=test",
    })
    assert response.status_code == 200, response.text
    assert "auth_token" not in response.json()
    return f"/api/v1/communications/leads/{lead_id}/voicemail"


def voice_event(scenario, message_id, event, signed=True, **fields):
    client, _, _, connection_id, account_sid, token = scenario
    path = f"/api/v1/communications/twilio/{connection_id}/voicemail/{message_id}/{event}"
    payload = {"AccountSid": account_sid, "CallSid": "CA" + "1" * 32,
               "From": "+12025550102", "To": "+12025550101", **fields}
    signature = RequestValidator(token).compute_signature("https://leadlift.example" + path, payload)
    return client.post(path, data=payload, headers={"X-Twilio-Signature": signature} if signed else {})


def test_voicemail_only_calls_configured_number_and_requires_https(scenario, monkeypatch):
    client, _, _, _, _, _ = scenario
    monkeypatch.setattr(communications, "queue_voicemail", lambda *args: pytest.fail("Call should be blocked"))
    path = configure_voicemail(scenario, "+12025550100")
    payload = {"request_key": "voice-request-1234567890"}
    assert client.post(path, json=payload).status_code == 409
    configure_voicemail(scenario)
    monkeypatch.setattr(communications, "settings", replace(communications.settings, app_base_url="http://localhost:8000"))
    assert client.post(path, json=payload).status_code == 409


def test_voicemail_provider_request_and_signed_playback(scenario, monkeypatch):
    from app.services import voice_transport
    from app.services.ai_rep import _last_outbound, _outbound_count_7d, conversation_payload

    client, sessions, lead_id, _, account_sid, token = scenario
    path = configure_voicemail(scenario)
    captured = []

    class FakeClient:
        def __init__(self, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def post(self, url, **kwargs):
            captured.append((url, kwargs))
            return httpx.Response(201, json={"sid": "CA" + "1" * 32, "status": "queued"})

    monkeypatch.setattr(voice_transport.httpx, "Client", FakeClient)
    payload = {"request_key": "voice-request-1234567890"}
    first = client.post(path, json=payload)
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "queued"
    assert client.post(path, json=payload).json() == first.json()
    assert len(captured) == 1
    url, request = captured[0]
    assert url.endswith(f"/Accounts/{account_sid}/Calls.json")
    assert request["auth"] == (account_sid, token)
    assert request["data"]["To"] == "+12025550101"
    assert request["data"]["MachineDetection"] == "DetectMessageEnd"

    message_id = first.json()["id"]
    assert request["data"]["Url"].endswith(f"/{message_id}/answer")
    assert request["data"]["StatusCallback"].endswith(f"/{message_id}/status")
    assert voice_event(scenario, message_id, "answer", signed=False, AnsweredBy="machine_end_beep").status_code == 403
    assert voice_event(scenario, message_id, "answer", To="+12025550103", AnsweredBy="machine_end_beep").status_code == 404
    response = voice_event(scenario, message_id, "answer", AnsweredBy="machine_end_beep")
    assert response.status_code == 200, response.text
    twiml = fromstring(response.content)
    assert twiml.findtext("Play") == "https://audio.example/greeting.mp3?version=1&clip=test"
    assert twiml.findtext("Redirect").endswith(f"/{message_id}/played")

    assert voice_event(scenario, message_id, "status", CallStatus="completed").status_code == 204
    assert client.post(path, json=payload).json()["status"] == "playback_unconfirmed"
    assert voice_event(scenario, message_id, "played").status_code == 200
    assert voice_event(scenario, message_id, "status", CallStatus="completed").status_code == 204
    assert client.post(path, json=payload).json()["status"] == "playback_finished"
    assert len(captured) == 1
    with sessions() as db:
        assert _outbound_count_7d(db, lead_id) == 0
        assert _last_outbound(db, lead_id) is None
        assert conversation_payload(db, db.get(Lead, lead_id))[0]["status"] == "playback_finished"


@pytest.mark.parametrize(("answered_by", "status"), [("human", "human_answered"), ("unknown", "voicemail_not_detected")])
def test_early_answer_callback_survives_twilio_response(scenario, monkeypatch, answered_by, status):
    client, _, _, _, _, _ = scenario
    path = configure_voicemail(scenario)

    def queue_with_early_answer(connection, token, phone, callback_url):
        message_id = callback_url.split("/")[-1]
        response = voice_event(scenario, message_id, "answer", AnsweredBy=answered_by)
        assert response.status_code == 200, response.text
        assert [verb.tag for verb in fromstring(response.content)] == ["Hangup"]
        return "CA" + "1" * 32

    monkeypatch.setattr(communications, "queue_voicemail", queue_with_early_answer)
    response = client.post(path, json={"request_key": "voice-request-1234567890"})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == status


def test_voicemail_timeout_does_not_place_a_second_call(scenario, monkeypatch):
    client, _, _, _, _, _ = scenario
    path = configure_voicemail(scenario)
    placed = []

    def timeout(*args):
        placed.append(True)
        raise communications.DeliveryUnknown("timed out")

    monkeypatch.setattr(communications, "queue_voicemail", timeout)
    payload = {"request_key": "voice-request-1234567890"}
    assert client.post(path, json=payload).status_code == 502
    assert client.post(path, json=payload).json()["status"] == "unknown"
    assert placed == [True]


def test_voicemail_readiness_checks_configuration_without_sending(scenario, monkeypatch):
    client, sessions, lead_id, _, _, _ = scenario
    monkeypatch.setattr(communications, "queue_voicemail", lambda *args: pytest.fail("Readiness must not call Twilio"))
    url = f"/api/v1/communications/leads/{lead_id}/voicemail/readiness"

    def detail(ready):
        response = client.get(url)
        assert response.status_code == 200
        assert response.json()["ready"] is ready
        assert set(response.json()) == {"ready", "detail"}
        return response.json()["detail"]

    assert "recording and test number" in detail(False)
    configure_voicemail(scenario, "+12025550100")
    assert "configured voicemail test number" in detail(False)
    configure_voicemail(scenario)
    assert "No call was placed" in detail(True)
    assert TestClient(app).get(url).status_code in {401, 403}
    assert client.get(url.replace(lead_id, "missing")).status_code == 404

    with sessions() as db:
        org_id = db.get(Lead, lead_id).organization_id
        db.add(SmsOptOut(organization_id=org_id, phone="+12025550101"))
        db.commit()
    assert "opted out" in detail(False)
    with sessions() as db:
        assert db.scalars(select(ConversationMessage)).all() == []


@pytest.mark.parametrize("origin", [
    "https://localhost", "https://127.0.0.1", "https://[::1]", "https://192.168.1.10",
    "https://leadlift.local", "https://host.example:bad", "https://leadlift.example/callback",
    "https://leadlift.example?mode=test", "http://leadlift.example",
])
def test_voicemail_readiness_and_call_both_reject_bad_origins(scenario, monkeypatch, origin):
    client, _, _, _, _, _ = scenario
    path = configure_voicemail(scenario)
    monkeypatch.setattr(communications, "settings", replace(communications.settings, app_base_url=origin))
    monkeypatch.setattr(communications, "queue_voicemail", lambda *args: pytest.fail("Call should be blocked"))
    ready = client.get(path + "/readiness")
    send = client.post(path, json={"request_key": "voice-request-1234567890"})
    assert ready.status_code == 200 and not ready.json()["ready"]
    assert send.status_code == 409 and send.json()["detail"] == ready.json()["detail"]
