"""Show the latest deployment-scoped internal alerts without printing recipients."""
from sqlalchemy import select

from app.config import settings
from app.db import SessionLocal
from app.models import TeamAlert


def main() -> None:
    if not settings.team_alert_org_id:
        raise SystemExit("Set TEAM_ALERT_ORG_ID to inspect its alert history.")
    with SessionLocal() as db:
        rows = db.scalars(select(TeamAlert).where(
            TeamAlert.organization_id == settings.team_alert_org_id
        ).order_by(TeamAlert.created_at.desc(), TeamAlert.id.desc()).limit(25)).all()
        if not rows:
            print("No internal alerts for this organization.")
        for row in rows:
            print(row.created_at.isoformat(), row.event, row.channel, row.status, row.outcome or "")


if __name__ == "__main__":
    main()
