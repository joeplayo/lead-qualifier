from __future__ import annotations

import logging
import time
from uuid import uuid4
from datetime import timedelta

from sqlalchemy import delete

from app.config import settings
from app.db import Base, SessionLocal, engine
from app.models import Organization, WorkerHeartbeat, utcnow
from app.services.notifications import send_hot_lead_notification
from app.services.team_alerts import dispatch_one_team_alert
from app.services.queue import claim_next_job, process_qualification_job, recover_stale_jobs
from app.services.outreach import maybe_autopilot_after_qualification
from app.services.ai_rep import claim_due_ai_rep_task, process_ai_rep_task
from app.services.email_transport import poll_due_gmail_connections

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("leadlift.worker")
worker_id = str(uuid4())
last_heartbeat = 0.0


def run_once() -> bool:
    global last_heartbeat
    with SessionLocal() as db:
        if time.monotonic() - last_heartbeat >= 15:
            heartbeat = db.get(WorkerHeartbeat, worker_id)
            if heartbeat is None:
                heartbeat = WorkerHeartbeat(id=worker_id, last_seen_at=utcnow())
                db.add(heartbeat)
            else:
                heartbeat.last_seen_at = utcnow()
            db.execute(delete(WorkerHeartbeat).where(WorkerHeartbeat.last_seen_at < utcnow() - timedelta(days=7)))
            db.commit()
            last_heartbeat = time.monotonic()
        recover_stale_jobs(db)
        worked = False

        # Process at most one qualification and one AI-rep decision per pass so
        # a large import cannot starve follow-up decisions (and vice versa).
        job = claim_next_job(db)
        if job:
            worked = True
            job_id = job.id
            log.info("processing qualification job %s attempt %s/%s", job.id, job.attempts, job.max_attempts)
            lead = process_qualification_job(db, job)
            if lead:
                org = db.get(Organization, lead.organization_id)
                maybe_autopilot_after_qualification(db, lead)
                paid_alerts = bool(org and org.plan in {"starter", "growth"} and org.subscription_status in {"active", "trialing"})
                delivered = send_hot_lead_notification(db, org, lead) if org and lead.status == "Hot" and paid_alerts else False
                log.info(
                    "qualified lead %s as %s (%s/10)%s",
                    lead.id,
                    lead.status,
                    lead.score,
                    " and sent hot-lead webhook" if delivered else "",
                )
            else:
                db.refresh(job)
                log.warning("job %s ended as %s: %s", job_id, job.status, job.last_error or "retry scheduled")

        gmail_received = poll_due_gmail_connections(db)
        if gmail_received:
            worked = True
            log.info("processed %s inbound Gmail message(s)", gmail_received)

        ai_task = claim_due_ai_rep_task(db)
        if ai_task:
            worked = True
            decision = process_ai_rep_task(db, ai_task)
            if decision:
                log.info(
                    "AI Sales Rep %s for lead %s%s",
                    decision.action,
                    ai_task.lead_id,
                    f" via {decision.channel}" if decision.channel else "",
                )
            else:
                db.refresh(ai_task)
                log.warning("AI Sales Rep task %s ended as %s: %s", ai_task.id, ai_task.status, ai_task.last_error or "no decision")

        if dispatch_one_team_alert(db):
            worked = True

        return worked


def main():
    Base.metadata.create_all(bind=engine)
    log.info("LeadLift worker started")
    while True:
        worked = run_once()
        if not worked:
            time.sleep(settings.worker_poll_seconds)


if __name__ == "__main__":
    main()
