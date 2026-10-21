# LeadLift v0.7.0

## Goal

V7 turns LeadLift's outreach core from a fixed cadence into a behavior-driven AI inside-sales loop. The release is deliberately sandbox-first: it exercises qualification, reasoning, scheduling, conversation memory, deterministic safety rules, and human handoff without contacting real people.

## AI Sales Rep

New `app/services/ai_rep.py` provides the V7 decision engine.

Each reasoning checkpoint receives the lead record, qualification result, lifecycle state, approved company context, qualification rules, recent activity, and recent conversation. The model must choose one action:

- `send`
- `wait`
- `handoff`
- `stop`

The model does not directly control safety-critical behavior. Deterministic rules override it for opt-outs, explicit human requests, clear buying intent, seven-day contact caps, minimum contact gaps, disabled/paused automation, and terminal lifecycle stages.

The V7 loop is:

`observe -> reason -> act -> wait -> reassess`

There is no requirement that the next action match a fixed sequence position.

## New persistence

V7 adds three tables. Existing V6.3 tables are not altered.

- `ai_rep_settings` — per-organization sandbox/guardrail configuration.
- `conversation_messages` — inbound/outbound conversation memory.
- `ai_rep_decisions` — auditable next-best-action decisions.

`Base.metadata.create_all()` can create these missing tables in an existing local SQLite database. Production deployments should still move to Alembic before onboarding customers.

## Worker behavior

The existing Python worker now processes both qualification jobs and AI Sales Rep reasoning tasks. One of each may run per pass so a large import does not starve follow-up decisions.

Warm/Cold leads now enter the V7 reasoning loop after qualification. Hot leads go directly to human handoff.

Starting the V7 AI Rep pauses any legacy fixed-sequence work for that lead so two automation systems cannot work the same contact at once.

## Sandbox behavior

V7 intentionally locks live delivery.

Outbound AI messages are persisted as `simulated` conversation messages. A user can feed simulated email/SMS replies from the dashboard. Replies are treated as new behavioral events and immediately schedule a new reasoning checkpoint.

Attempts to disable sandbox mode through the V7 settings API return a conflict until a verified live transport is implemented.

## Lead Inbox

The dashboard adds:

- row checkboxes;
- select all;
- bulk AI Rep start;
- bulk requalification;
- bulk assignment for Manager/Admin;
- bulk delete for Manager/Admin;
- owner and AI state columns;
- next-follow-up visibility;
- server-side sorting by created date, score, status, source, name, owner, last contact, and next follow-up.

## AI Sales Rep dashboard

The former technical AI Outreach screen is now end-user oriented:

- sandbox status;
- active lead / queued decision / handoff / simulated-message metrics;
- approved company context;
- tone;
- minimum proactive contact gap;
- seven-day contact cap;
- lead-level start/pause/resume;
- simulated reply testing;
- conversation viewer;
- auditable reasoning history with action, reason, and confidence;
- human handoffs;
- upcoming reasoning checkpoints.

The legacy sequence and external-agent APIs remain available for compatibility but are no longer the primary user experience.

## Tests

V7 adds service-level coverage for:

- behavior-driven outbound decision creation;
- sandbox message persistence;
- future reassessment scheduling;
- deterministic buying-intent handoff;
- deterministic opt-out stop;
- Hot-lead direct handoff.

The complete repository test suite passes with 40 tests.
