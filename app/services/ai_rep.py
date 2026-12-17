from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.models import (
    AIRepDecision,
    AIRepSettings,
    ConversationMessage,
    Lead,
    LeadActivity,
    LeadLifecycle,
    MessageAttempt,
    OutreachEnrollment,
    OutreachTask,
    SmsOptOut,
    TwilioConnection,
    TwilioDeliveryStatus,
)
from app.services.leadops import ensure_lead_state, record_activity
from app.services.provider import GroqProvider, ProviderError
from app.services.profiles import active_profile_for_org, profile_payload


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def get_or_create_settings(db: Session, organization_id: str) -> AIRepSettings:
    row = db.scalar(
        select(AIRepSettings).where(AIRepSettings.organization_id == organization_id)
    )
    if row:
        return row
    row = AIRepSettings(
        organization_id=organization_id,
        enabled=True,
        sandbox_mode=True,
        tone="concise, helpful, professional",
        min_contact_gap_hours=12,
        max_contacts_per_7_days=5,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _safe_payload(raw: str) -> dict:
    try:
        value = json.loads(raw or "{}")
    except Exception:
        return {}
    return value if isinstance(value, dict) else {}


def _available_channels(lead: Lead) -> list[str]:
    channels: list[str] = []
    if (lead.email or "").strip():
        channels.append("email")
    if (lead.phone or "").strip():
        channels.append("sms")
    return channels


def _configured_channels(db: Session, lead: Lead, sandbox_mode: bool) -> list[str]:
    available = _available_channels(lead)
    if sandbox_mode:
        return available
    from app.services.email_transport import active_email_connection
    from app.services.sms_transport import normalize_phone

    result = []
    if "email" in available and active_email_connection(db, lead.organization_id):
        result.append("email")
    number = normalize_phone(lead.phone)
    sms = db.scalar(select(TwilioConnection.id).where(
        TwilioConnection.organization_id == lead.organization_id,
        TwilioConnection.active.is_(True), TwilioConnection.ai_enabled.is_(True),
    ))
    opted_out = db.scalar(select(SmsOptOut.id).where(
        SmsOptOut.organization_id == lead.organization_id, SmsOptOut.phone == number,
    )) if number else None
    if number and sms and not opted_out:
        result.append("sms")
    return result


def _recent_messages(
    db: Session, lead_id: str, limit: int = 20, *, include_voicemail_tests: bool = False,
) -> list[ConversationMessage]:
    query = select(ConversationMessage).where(ConversationMessage.lead_id == lead_id)
    if not include_voicemail_tests:
        query = query.where(ConversationMessage.channel != "voicemail")
    rows = list(db.scalars(query.order_by(ConversationMessage.created_at.desc()).limit(limit)).all())
    rows.reverse()
    return rows


def conversation_payload(db: Session, lead: Lead, limit: int = 50) -> list[dict]:
    rows = _recent_messages(db, lead.id, limit=limit, include_voicemail_tests=True)
    sms_ids = [row.provider_message_id for row in rows if row.channel == "sms" and row.provider_message_id]
    delivery = {}
    if sms_ids:
        events = db.execute(select(TwilioDeliveryStatus.provider_message_id, TwilioDeliveryStatus.status)
            .join(TwilioConnection, TwilioConnection.id == TwilioDeliveryStatus.connection_id)
            .where(TwilioConnection.organization_id == lead.organization_id,
                   TwilioDeliveryStatus.provider_message_id.in_(sms_ids))).all()
        delivery = dict(events)
    return [
        {
            "id": row.id,
            "direction": row.direction,
            "channel": row.channel,
            "body": row.body,
            "status": delivery.get(row.provider_message_id, row.status) if row.direction == "outbound" else row.status,
            "sandbox": row.sandbox,
            "created_at": row.created_at,
        }
        for row in rows
    ]


def _context_for_model(db: Session, lead: Lead, trigger: str, trigger_text: str = "") -> dict:
    settings = get_or_create_settings(db, lead.organization_id)
    profile = active_profile_for_org(db, lead.organization_id)
    qualification_rules = profile_payload(profile) if profile else {}
    _, lifecycle = ensure_lead_state(db, lead)
    messages = _recent_messages(db, lead.id, limit=16)
    activities = list(
        db.scalars(
            select(LeadActivity)
            .where(LeadActivity.lead_id == lead.id, LeadActivity.channel.is_distinct_from("voicemail"))
            .order_by(LeadActivity.created_at.desc())
            .limit(12)
        ).all()
    )
    return {
        "trigger": trigger,
        "trigger_text": trigger_text,
        "company_context": settings.company_context,
        "qualification_context": qualification_rules,
        "tone": settings.tone,
        "lead": {
            "id": lead.id,
            "name": lead.name,
            "company": lead.company,
            "email": lead.email,
            "phone": lead.phone,
            "source": lead.source,
            "notes": lead.notes,
            "attributes": _safe_payload(lead.payload_json),
            "qualification_score": lead.score,
            "qualification_status": lead.status,
            "qualification_reason": lead.reason,
            "recommended_next_action": lead.next_action,
        },
        "lifecycle": {
            "stage": lifecycle.stage,
            "automation_state": lifecycle.automation_state,
            "handoff_reason": lifecycle.handoff_reason,
            "last_contact_at": lifecycle.last_contact_at.isoformat() if lifecycle.last_contact_at else None,
            "next_followup_at": lifecycle.next_followup_at.isoformat() if lifecycle.next_followup_at else None,
        },
        "available_channels": _configured_channels(db, lead, settings.sandbox_mode),
        "conversation": [
            {
                "direction": m.direction,
                "channel": m.channel,
                "body": m.body,
                "created_at": m.created_at.isoformat(),
            }
            for m in messages
        ],
        "recent_activity": [
            {
                "kind": a.kind,
                "channel": a.channel,
                "summary": a.summary,
                "created_at": a.created_at.isoformat(),
            }
            for a in activities
        ],
    }


SYSTEM_PROMPT = """You are LeadLift's AI inside-sales representative. Your job is to work each lead logically from context and behavior, not by blindly following a fixed sequence.

Choose exactly one next action:
- send: send one concise message on an available channel
- wait: intentionally wait before reassessing
- handoff: pause automation and send the lead to a human
- stop: stop automated outreach

Rules:
1. Never invent prices, services, policies, availability, guarantees, prior conversations, or business facts.
2. Use only the supplied company context, lead record, conversation, and activity.
3. If the lead shows clear buying intent, requests a human, or asks a material question that cannot be answered from supplied context, choose handoff.
4. If the lead opts out or asks not to be contacted, choose stop.
5. Respect what the lead says about timing. A future-timing objection usually means wait, not repeated outreach.
6. Do not claim an email was opened, a site was visited, or any event occurred unless it appears in the context.
7. Prefer email for a cold first touch when email exists. SMS may be used when phone exists and the context makes it reasonable.
8. Keep outbound copy natural, short, specific to known context, and free of fake urgency.
9. For a reply, reason from the actual reply and the full history. Do not force a handoff merely because any reply exists.
10. Return JSON only.

JSON schema:
{
  "action": "send|wait|handoff|stop",
  "channel": "email|sms|null",
  "subject": "email subject when channel is email, otherwise empty string",
  "message": "outbound message body or empty string",
  "reason": "short internal explanation",
  "wait_minutes": 0,
  "confidence": 0
}
confidence must be an integer from 0 to 100. wait_minutes is the time before the next reassessment and should be realistic for the context.
"""


def _normalize_decision(raw: dict, lead: Lead, available_channels: list[str] | None = None) -> dict:
    action = str(raw.get("action") or "wait").strip().lower()
    if action not in {"send", "wait", "handoff", "stop"}:
        action = "wait"
    channel = str(raw.get("channel") or "").strip().lower() or None
    if channel not in {"email", "sms"}:
        channel = None
    subject = str(raw.get("subject") or "").strip()
    subject = re.sub(r"[\r\n]+", " ", subject)[:300]
    message = str(raw.get("message") or "").strip()
    reason = str(raw.get("reason") or "AI rep chose to reassess later.").strip()[:4000]
    try:
        wait_minutes = int(raw.get("wait_minutes") or 0)
    except (TypeError, ValueError):
        wait_minutes = 0
    wait_minutes = max(0, min(wait_minutes, 60 * 24 * 30))
    try:
        confidence = int(raw.get("confidence") or 0)
    except (TypeError, ValueError):
        confidence = 0
    confidence = max(0, min(confidence, 100))

    available = _available_channels(lead) if available_channels is None else available_channels
    if action == "send":
        if channel not in available:
            channel = available[0] if available else None
        if not channel or not message:
            action = "wait" if available else "handoff"
            reason = "No usable destination or outbound message was available."
            message = ""
    return {
        "action": action,
        "channel": channel,
        "subject": subject,
        "message": message,
        "reason": reason,
        "wait_minutes": wait_minutes,
        "confidence": confidence,
    }


_OPTOUT = re.compile(
    r"\b(unsubscribe|stop(?:\s+contacting|\s+texting|\s+messaging)?|do not contact|don't contact|remove me|opt[\s-]?out)\b",
    re.I,
)
_HUMAN = re.compile(r"\b(human|person|representative|sales rep|someone call|call me)\b", re.I)
_BUYING = re.compile(
    r"\b(ready to (?:buy|move forward|start|sign)|let'?s (?:do it|move forward|start)|"
    r"send (?:the )?(?:contract|agreement|invoice)|how (?:do|can) i pay|i want to buy)\b",
    re.I,
)


def deterministic_reply_decision(text: str) -> dict | None:
    clean = (text or "").strip()
    if not clean:
        return None
    if _OPTOUT.search(clean):
        return {
            "action": "stop",
            "channel": None,
            "message": "",
            "reason": "Lead opted out of further automated contact.",
            "wait_minutes": 0,
            "confidence": 100,
        }
    if _HUMAN.search(clean):
        return {
            "action": "handoff",
            "channel": None,
            "message": "",
            "reason": "Lead requested a human conversation.",
            "wait_minutes": 0,
            "confidence": 100,
        }
    if _BUYING.search(clean):
        return {
            "action": "handoff",
            "channel": None,
            "message": "",
            "reason": "Lead expressed clear buying intent.",
            "wait_minutes": 0,
            "confidence": 98,
        }
    return None


def _outbound_count_7d(db: Session, lead_id: str) -> int:
    cutoff = utcnow() - timedelta(days=7)
    return int(
        db.scalar(
            select(func.count(ConversationMessage.id)).where(
                ConversationMessage.lead_id == lead_id,
                ConversationMessage.direction == "outbound",
                ConversationMessage.channel != "voicemail",
                ConversationMessage.created_at >= cutoff,
            )
        )
        or 0
    )


def _last_outbound(db: Session, lead_id: str) -> ConversationMessage | None:
    return db.scalar(
        select(ConversationMessage)
        .where(
            ConversationMessage.lead_id == lead_id,
            ConversationMessage.direction == "outbound",
            ConversationMessage.channel != "voicemail",
        )
        .order_by(ConversationMessage.created_at.desc())
        .limit(1)
    )


def _pause_legacy_sequence_work(db: Session, lead_id: str) -> None:
    """Ensure the V7 reasoning loop is the only automation working the lead."""
    enrollments = list(
        db.scalars(
            select(OutreachEnrollment).where(
                OutreachEnrollment.lead_id == lead_id,
                OutreachEnrollment.status == "active",
            )
        ).all()
    )
    for enrollment in enrollments:
        enrollment.status = "paused"

    tasks = list(
        db.scalars(
            select(OutreachTask).where(
                OutreachTask.lead_id == lead_id,
                OutreachTask.channel != "task",
                OutreachTask.status.in_(("queued", "approved")),
            )
        ).all()
    )
    for task in tasks:
        task.status = "paused"


def _cancel_pending_ai_tasks(db: Session, lead_id: str, *, excluding_task_id: str | None = None) -> None:
    rows = list(
        db.scalars(
            select(OutreachTask).where(
                OutreachTask.lead_id == lead_id,
                OutreachTask.channel == "task",
                OutreachTask.status == "ai_queued",
            )
        ).all()
    )
    for row in rows:
        if excluding_task_id and row.id == excluding_task_id:
            continue
        row.status = "paused"


def schedule_ai_reassessment(
    db: Session,
    lead: Lead,
    *,
    trigger: str = "timer",
    due_at: datetime | None = None,
    trigger_text: str = "",
    replace_pending: bool = False,
) -> OutreachTask:
    if replace_pending:
        _cancel_pending_ai_tasks(db, lead.id)
    existing = db.scalar(
        select(OutreachTask).where(
            OutreachTask.lead_id == lead.id,
            OutreachTask.channel == "task",
            OutreachTask.status == "ai_queued",
        ).order_by(OutreachTask.due_at.asc()).limit(1)
    )
    if existing and not replace_pending:
        return existing
    task = OutreachTask(
        organization_id=lead.organization_id,
        enrollment_id=None,
        lead_id=lead.id,
        step_id=None,
        channel="task",
        status="ai_queued",
        approval_required=False,
        due_at=due_at or utcnow(),
        prompt_json=json.dumps({"ai_rep": True, "trigger": trigger, "trigger_text": trigger_text}),
    )
    db.add(task)
    _, lifecycle = ensure_lead_state(db, lead)
    lifecycle.next_followup_at = task.due_at
    db.commit()
    db.refresh(task)
    return task


def start_ai_rep(db: Session, lead: Lead) -> OutreachTask | None:
    settings = get_or_create_settings(db, lead.organization_id)
    _, lifecycle = ensure_lead_state(db, lead)
    if not settings.enabled:
        lifecycle.automation_state = "disabled"
        db.commit()
        return None
    if lead.status == "Hot":
        from app.services.outreach import pause_for_handoff

        pause_for_handoff(db, lead, "Lead qualified as Hot", notify_team=False)
        lifecycle = db.scalar(select(LeadLifecycle).where(LeadLifecycle.lead_id == lead.id))
        if lifecycle:
            lifecycle.stage = "hot"
            db.commit()
        return None
    if lifecycle.stage in {"won", "lost", "disqualified", "hot", "handoff"}:
        return None
    _pause_legacy_sequence_work(db, lead.id)
    lifecycle.stage = "nurturing"
    lifecycle.automation_state = "active"
    lifecycle.handoff_reason = None
    record_activity(db, lead, "ai_rep.started", "AI Sales Rep started")
    db.commit()
    return schedule_ai_reassessment(db, lead, trigger="start", replace_pending=True)


def pause_ai_rep(db: Session, lead: Lead, reason: str = "Paused by user") -> None:
    _, lifecycle = ensure_lead_state(db, lead)
    lifecycle.automation_state = "paused"
    lifecycle.next_followup_at = None
    _pause_legacy_sequence_work(db, lead.id)
    _cancel_pending_ai_tasks(db, lead.id)
    record_activity(db, lead, "ai_rep.paused", reason)
    db.commit()


def resume_ai_rep(db: Session, lead: Lead) -> OutreachTask:
    _, lifecycle = ensure_lead_state(db, lead)
    if lifecycle.stage in {"won", "lost", "disqualified"}:
        raise ValueError(f"Cannot resume AI Rep while lead stage is {lifecycle.stage}.")
    lifecycle.stage = "nurturing"
    lifecycle.automation_state = "active"
    lifecycle.handoff_reason = None
    record_activity(db, lead, "ai_rep.resumed", "AI Sales Rep resumed")
    db.commit()
    return schedule_ai_reassessment(db, lead, trigger="resume", replace_pending=True)


def add_simulated_reply(
    db: Session,
    lead: Lead,
    *,
    text: str,
    channel: str,
) -> tuple[ConversationMessage, OutreachTask]:
    body = (text or "").strip()
    if not body:
        raise ValueError("Reply text is required.")
    if channel not in {"email", "sms"}:
        raise ValueError("Channel must be email or sms.")
    message = ConversationMessage(
        organization_id=lead.organization_id,
        lead_id=lead.id,
        direction="inbound",
        channel=channel,
        body=body,
        status="received",
        sandbox=True,
    )
    db.add(message)
    _, lifecycle = ensure_lead_state(db, lead)
    lifecycle.automation_state = "active"
    if lifecycle.stage not in {"won", "lost", "disqualified"}:
        lifecycle.stage = "nurturing"
    record_activity(
        db,
        lead,
        "ai_rep.reply_received",
        f"Sandbox {channel.upper()} reply received",
        channel=channel,
        payload={"text": body, "sandbox": True},
    )
    db.commit()
    db.refresh(message)
    task = schedule_ai_reassessment(
        db,
        lead,
        trigger="reply",
        trigger_text=body,
        replace_pending=True,
    )
    return message, task


def claim_due_ai_rep_task(db: Session) -> OutreachTask | None:
    now = utcnow()
    stmt = (
        select(OutreachTask)
        .where(
            OutreachTask.channel == "task",
            OutreachTask.status == "ai_queued",
            OutreachTask.approval_required.is_(False),
            OutreachTask.due_at <= now,
        )
        .order_by(OutreachTask.due_at.asc(), OutreachTask.created_at.asc())
        .limit(1)
    )
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)
    task = db.scalar(stmt)
    if not task:
        return None
    claimed = db.execute(update(OutreachTask).where(
        OutreachTask.id == task.id, OutreachTask.status == "ai_queued",
        OutreachTask.approval_required.is_(False), OutreachTask.due_at <= now,
    ).values(status="claimed", claimed_at=now, attempt_count=OutreachTask.attempt_count + 1).execution_options(synchronize_session=False))
    db.commit()
    if claimed.rowcount != 1:
        return None
    db.refresh(task)
    return task


def _task_trigger(task: OutreachTask) -> tuple[str, str]:
    data = _safe_payload(task.prompt_json)
    return str(data.get("trigger") or "timer"), str(data.get("trigger_text") or "")


def _mark_task(db: Session, task: OutreachTask, status: str, *, result: dict | None = None, error: str | None = None) -> None:
    task.status = status
    task.completed_at = utcnow()
    task.result_json = json.dumps(result or {})
    task.last_error = error
    db.commit()


def _record_decision(db: Session, lead: Lead, trigger: str, decision: dict, raw: dict) -> AIRepDecision:
    row = AIRepDecision(
        organization_id=lead.organization_id,
        lead_id=lead.id,
        trigger=trigger,
        action=decision["action"],
        channel=decision.get("channel"),
        reason=decision.get("reason", ""),
        message_body=decision.get("message", ""),
        wait_minutes=decision.get("wait_minutes"),
        confidence=decision.get("confidence"),
        raw_json=json.dumps(raw or {}),
    )
    db.add(row)
    db.flush()
    return row


def process_ai_rep_task(db: Session, task: OutreachTask, *, provider=None) -> AIRepDecision | None:
    lead = db.get(Lead, task.lead_id)
    if not lead:
        _mark_task(db, task, "failed", error="Lead no longer exists.")
        return None

    settings = get_or_create_settings(db, lead.organization_id)
    _, lifecycle = ensure_lead_state(db, lead)
    trigger, trigger_text = _task_trigger(task)

    if not settings.enabled:
        lifecycle.automation_state = "disabled"
        lifecycle.next_followup_at = None
        _mark_task(db, task, "skipped", error="AI Sales Rep is disabled for this organization.")
        return None
    if lifecycle.automation_state in {"paused", "disabled", "completed"}:
        lifecycle.next_followup_at = None
        _mark_task(db, task, "skipped", error=f"Automation is {lifecycle.automation_state}.")
        return None
    if lifecycle.stage in {"won", "lost", "disqualified"}:
        lifecycle.automation_state = "completed"
        lifecycle.next_followup_at = None
        _mark_task(db, task, "skipped", error=f"Lead lifecycle is {lifecycle.stage}.")
        return None

    # Deterministic safety rules always override the model.
    direct = deterministic_reply_decision(trigger_text) if trigger == "reply" else None
    if direct is None and trigger != "reply":
        if _outbound_count_7d(db, lead.id) >= settings.max_contacts_per_7_days:
            direct = {
                "action": "wait",
                "channel": None,
                "message": "",
                "reason": "Seven-day contact cap reached.",
                "wait_minutes": 24 * 60,
                "confidence": 100,
            }
        else:
            last = _last_outbound(db, lead.id)
            if last:
                # SQLite may return a naive datetime even for timezone=True columns.
                last_dt = last.created_at
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
                remaining = timedelta(hours=settings.min_contact_gap_hours) - (utcnow() - last_dt)
                if remaining.total_seconds() > 0:
                    direct = {
                        "action": "wait",
                        "channel": None,
                        "message": "",
                        "reason": "Minimum contact gap is still active.",
                        "wait_minutes": max(15, int(remaining.total_seconds() // 60) + 1),
                        "confidence": 100,
                    }

    raw: dict
    if direct is not None:
        raw = dict(direct)
        decision = _normalize_decision(raw, lead, _configured_channels(db, lead, settings.sandbox_mode))
    else:
        provider = provider or GroqProvider()
        context = _context_for_model(db, lead, trigger, trigger_text)
        try:
            raw = provider.complete_json(SYSTEM_PROMPT, json.dumps(context, default=str))
            decision = _normalize_decision(raw, lead, context["available_channels"])
        except ProviderError as exc:
            record_activity(
                db,
                lead,
                "ai_rep.error",
                "AI Sales Rep could not make a decision",
                payload={"error": str(exc)},
            )
            db.commit()
            _mark_task(db, task, "failed", error=str(exc))
            return None

    row = _record_decision(db, lead, trigger, decision, raw)
    action = decision["action"]
    now = utcnow()

    if action == "handoff":
        from app.services.outreach import pause_for_handoff

        if "buying intent" in decision["reason"].lower():
            lead.status = "Hot"
        _mark_task(db, task, "completed", result={"decision_id": row.id, **decision})
        pause_for_handoff(db, lead, decision["reason"], channel=decision.get("channel"), reply_text=trigger_text or None)
        return row

    if action == "stop":
        lifecycle.automation_state = "disabled"
        lifecycle.next_followup_at = None
        _pause_legacy_sequence_work(db, lead.id)
        _cancel_pending_ai_tasks(db, lead.id, excluding_task_id=task.id)
        record_activity(db, lead, "ai_rep.stopped", decision["reason"])
        _mark_task(db, task, "completed", result={"decision_id": row.id, **decision})
        return row

    if action == "send":
        wait_minutes = max(
            decision.get("wait_minutes") or 24 * 60,
            settings.min_contact_gap_hours * 60,
        )

        if settings.sandbox_mode:
            message = ConversationMessage(
                organization_id=lead.organization_id,
                lead_id=lead.id,
                direction="outbound",
                channel=decision["channel"],
                body=decision["message"],
                status="simulated",
                sandbox=True,
            )
            db.add(message)
            lifecycle.last_contact_at = now
            record_activity(
                db,
                lead,
                "ai_rep.message_simulated",
                f"AI Sales Rep simulated {decision['channel'].upper()} outreach",
                channel=decision["channel"],
                payload={"text": decision["message"], "reason": decision["reason"], "sandbox": True},
            )
            db.flush()
            due = now + timedelta(minutes=wait_minutes)
            lifecycle.next_followup_at = due
            _mark_task(db, task, "completed", result={"decision_id": row.id, "message_id": message.id, **decision})
            schedule_ai_reassessment(db, lead, trigger="timer", due_at=due, replace_pending=True)
            return row

        if decision["channel"] == "sms":
            from app.services.email_transport import EmailTransportError
            from app.services.sms_transport import DeliveryRejected, DeliveryUnknown, _send_sms, normalize_phone

            connection = db.scalar(select(TwilioConnection).where(
                TwilioConnection.organization_id == lead.organization_id,
                TwilioConnection.active.is_(True),
                TwilioConnection.ai_enabled.is_(True),
            ))
            number = normalize_phone(lead.phone)
            if not connection or not number:
                _mark_task(db, task, "failed", error="AI texting must be enabled and the lead needs a valid phone number.")
                return row
            opted_out = db.scalar(select(SmsOptOut.id).where(
                SmsOptOut.organization_id == lead.organization_id, SmsOptOut.phone == number,
            ))
            if opted_out:
                lifecycle.automation_state = "paused"
                lifecycle.next_followup_at = None
                _mark_task(db, task, "skipped", error="This number has opted out of SMS.")
                return row

            request_key = f"ai-{task.id}"
            previous = db.scalar(select(MessageAttempt).where(
                MessageAttempt.organization_id == lead.organization_id, MessageAttempt.request_key == request_key,
            ))
            if previous:
                _mark_task(db, task, "failed", error="A previous SMS attempt exists. Review its delivery status.")
                return row
            message = ConversationMessage(organization_id=lead.organization_id, lead_id=lead.id,
                direction="outbound", channel="sms", body=decision["message"], status="sending", sandbox=False)
            db.add(message)
            db.flush()
            db.add(MessageAttempt(organization_id=lead.organization_id, request_key=request_key,
                payload_hash=hashlib.sha256(decision["message"].encode()).hexdigest(), message_id=message.id))
            db.commit()
            try:
                result = _send_sms(connection, lead, decision["message"])
                message.provider_message_id = result["sid"]
                message.status = result["status"]
            except (DeliveryRejected, DeliveryUnknown, EmailTransportError) as exc:
                message.status = "failed" if isinstance(exc, DeliveryRejected) else "unknown"
                _mark_task(db, task, "failed", result={"decision_id": row.id, "message_id": message.id},
                    error="SMS delivery failed or could not be confirmed. Review the conversation before retrying.")
                return row
            lifecycle.last_contact_at = now
            due = now + timedelta(minutes=wait_minutes)
            lifecycle.next_followup_at = due
            record_activity(db, lead, "sms.sent", "AI Sales Rep sent text", channel="sms",
                payload={"message_id": message.id, "reason": decision["reason"]})
            _mark_task(db, task, "completed", result={"decision_id": row.id, "message_id": message.id, **decision})
            schedule_ai_reassessment(db, lead, trigger="timer", due_at=due, replace_pending=True)
            return row

        from app.services.email_transport import (
            EmailTransportError,
            active_email_connection,
            create_pending_draft,
            normalize_subject,
            send_live_email,
            should_require_approval,
        )

        connection = active_email_connection(db, lead.organization_id)
        if not connection:
            _mark_task(db, task, "failed", error="No active email connection is configured.")
            return row

        subject = normalize_subject(decision.get("subject"))
        if should_require_approval(connection, trigger):
            message, draft = create_pending_draft(
                db,
                lead=lead,
                decision_id=row.id,
                subject=subject,
                body=decision["message"],
                wait_minutes=wait_minutes,
            )
            _mark_task(
                db,
                task,
                "completed",
                result={
                    "decision_id": row.id,
                    "message_id": message.id,
                    "draft_id": draft.id,
                    "approval_required": True,
                    **decision,
                },
            )
            return row

        message = ConversationMessage(
            organization_id=lead.organization_id,
            lead_id=lead.id,
            direction="outbound",
            channel="email",
            body=decision["message"],
            status="sending",
            sandbox=False,
        )
        db.add(message)
        db.commit()
        db.refresh(message)
        try:
            send_live_email(
                db,
                connection=connection,
                lead=lead,
                conversation_message=message,
                subject=subject,
            )
        except EmailTransportError as exc:
            message.status = "failed"
            connection.last_error = str(exc)
            record_activity(
                db,
                lead,
                "email.failed",
                "AI email delivery failed",
                channel="email",
                payload={"error": str(exc), "message_id": message.id},
            )
            db.commit()
            _mark_task(db, task, "failed", result={"decision_id": row.id, "message_id": message.id}, error=str(exc))
            return row

        lifecycle.last_contact_at = now
        due = now + timedelta(minutes=wait_minutes)
        lifecycle.next_followup_at = due
        record_activity(
            db,
            lead,
            "email.sent",
            "AI Sales Rep sent email",
            channel="email",
            payload={
                "text": decision["message"],
                "subject": subject,
                "reason": decision["reason"],
                "provider": connection.provider,
                "message_id": message.id,
            },
        )
        _mark_task(
            db,
            task,
            "completed",
            result={"decision_id": row.id, "message_id": message.id, "provider_message_id": message.provider_message_id, **decision},
        )
        schedule_ai_reassessment(db, lead, trigger="timer", due_at=due, replace_pending=True)
        return row

    # wait
    wait_minutes = decision.get("wait_minutes") or 24 * 60
    wait_minutes = max(15, min(wait_minutes, 60 * 24 * 30))
    due = now + timedelta(minutes=wait_minutes)
    lifecycle.next_followup_at = due
    record_activity(
        db,
        lead,
        "ai_rep.waiting",
        decision["reason"],
        payload={"wait_minutes": wait_minutes},
    )
    _mark_task(db, task, "completed", result={"decision_id": row.id, **decision})
    schedule_ai_reassessment(db, lead, trigger="timer", due_at=due, replace_pending=True)
    return row


def ai_rep_status(db: Session, organization_id: str) -> dict:
    settings = get_or_create_settings(db, organization_id)
    active = int(
        db.scalar(
            select(func.count(LeadLifecycle.id)).where(
                LeadLifecycle.organization_id == organization_id,
                LeadLifecycle.automation_state == "active",
            )
        )
        or 0
    )
    paused = int(
        db.scalar(
            select(func.count(LeadLifecycle.id)).where(
                LeadLifecycle.organization_id == organization_id,
                LeadLifecycle.automation_state == "paused",
            )
        )
        or 0
    )
    queued = int(
        db.scalar(
            select(func.count(OutreachTask.id)).where(
                OutreachTask.organization_id == organization_id,
                OutreachTask.channel == "task",
                OutreachTask.status == "ai_queued",
            )
        )
        or 0
    )
    handoffs = int(
        db.scalar(
            select(func.count(LeadLifecycle.id)).where(
                LeadLifecycle.organization_id == organization_id,
                LeadLifecycle.handoff_reason.is_not(None),
                LeadLifecycle.automation_state == "paused",
            )
        )
        or 0
    )
    simulated_messages = int(
        db.scalar(
            select(func.count(ConversationMessage.id)).where(
                ConversationMessage.organization_id == organization_id,
                ConversationMessage.direction == "outbound",
                ConversationMessage.sandbox.is_(True),
            )
        )
        or 0
    )
    return {
        "enabled": settings.enabled,
        "sandbox_mode": settings.sandbox_mode,
        "active_leads": active,
        "paused_leads": paused,
        "queued_decisions": queued,
        "handoffs": handoffs,
        "simulated_messages": simulated_messages,
    }
