
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import leads as leads_api
from app.db import Base
from app.models import (
    Lead,
    LeadAssignment,
    LeadLifecycle,
    Membership,
    MembershipHierarchy,
    Organization,
    User,
)
from app.schemas import LeadUpdate
from app.security import Principal, hash_password


def memory_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def make_user(db, email: str):
    user = User(email=email, password_hash=hash_password("password-123"))
    db.add(user)
    db.flush()
    return user


def test_admin_can_override_lead_and_operational_fields():
    db = memory_session()
    org = Organization(name="Manage Co", industry="custom", api_key_hash="a" * 64)
    db.add(org)
    db.flush()

    admin = make_user(db, "admin@example.com")
    rep = make_user(db, "rep@example.com")
    db.add_all([
        Membership(user_id=admin.id, organization_id=org.id, role="admin"),
        Membership(user_id=rep.id, organization_id=org.id, role="user"),
    ])

    lead = Lead(
        organization_id=org.id,
        name="Old Name",
        email="old@example.com",
        score=5,
        status="Warm",
    )
    db.add(lead)
    db.flush()
    db.add(LeadAssignment(
        organization_id=org.id,
        lead_id=lead.id,
        owner_user_id=rep.id,
        assigned_by_user_id=admin.id,
    ))
    db.add(LeadLifecycle(
        organization_id=org.id,
        lead_id=lead.id,
        stage="new",
        automation_state="eligible",
    ))
    db.commit()

    principal = Principal(
        organization=org,
        user=admin,
        role="admin",
        auth_type="session",
    )
    followup = datetime(2026, 9, 12, 14, 30, tzinfo=timezone.utc)
    result = leads_api.update_lead(
        lead.id,
        LeadUpdate(
            name="Updated Name",
            company="Updated Co",
            score=10,
            status="Hot",
            next_action="Call now",
            reason="Explicit buying intent",
            owner_user_id=rep.id,
            stage="hot",
            automation_state="paused",
            handoff_reason="Human follow-up requested",
            next_followup_at=followup,
            attributes={"crm_id": "abc-123"},
        ),
        principal=principal,
        db=db,
    )

    assert result.name == "Updated Name"
    assert result.company == "Updated Co"
    assert result.score == 10
    assert result.status == "Hot"
    assert result.next_action == "Call now"
    assert result.reason == "Explicit buying intent"
    assert result.attributes == {"crm_id": "abc-123"}

    lifecycle = db.scalar(select(LeadLifecycle).where(LeadLifecycle.lead_id == lead.id))
    assignment = db.scalar(select(LeadAssignment).where(LeadAssignment.lead_id == lead.id))
    assert lifecycle.stage == "hot"
    assert lifecycle.automation_state == "paused"
    assert lifecycle.handoff_reason == "Human follow-up requested"
    assert lifecycle.next_followup_at.replace(tzinfo=timezone.utc) == followup
    assert assignment.owner_user_id == rep.id


def test_manager_can_edit_visible_descendant_lead_but_regular_user_cannot():
    db = memory_session()
    org = Organization(name="Hierarchy Co", industry="custom", api_key_hash="b" * 64)
    db.add(org)
    db.flush()

    manager = make_user(db, "manager@example.com")
    rep = make_user(db, "rep@example.com")
    manager_membership = Membership(
        user_id=manager.id,
        organization_id=org.id,
        role="manager",
    )
    rep_membership = Membership(
        user_id=rep.id,
        organization_id=org.id,
        role="user",
    )
    db.add_all([manager_membership, rep_membership])
    db.flush()
    db.add(MembershipHierarchy(
        organization_id=org.id,
        parent_membership_id=manager_membership.id,
        child_membership_id=rep_membership.id,
    ))

    lead = Lead(
        organization_id=org.id,
        name="Managed Lead",
        email="lead@example.com",
    )
    db.add(lead)
    db.flush()
    db.add(LeadAssignment(
        organization_id=org.id,
        lead_id=lead.id,
        owner_user_id=rep.id,
        assigned_by_user_id=manager.id,
    ))
    db.commit()

    manager_principal = Principal(
        organization=org,
        user=manager,
        role="manager",
        auth_type="session",
    )
    updated = leads_api.update_lead(
        lead.id,
        LeadUpdate(status="Hot", score=9),
        principal=manager_principal,
        db=db,
    )
    assert updated.status == "Hot"
    assert updated.score == 9

    rep_principal = Principal(
        organization=org,
        user=rep,
        role="user",
        auth_type="session",
    )
    with pytest.raises(HTTPException) as exc:
        leads_api.update_lead(
            lead.id,
            LeadUpdate(notes="Trying to override manually"),
            principal=rep_principal,
            db=db,
        )
    assert exc.value.status_code == 403


def test_manager_cannot_reassign_outside_reporting_tree():
    db = memory_session()
    org = Organization(name="Tree Co", industry="custom", api_key_hash="c" * 64)
    db.add(org)
    db.flush()

    manager = make_user(db, "manager@example.com")
    own_rep = make_user(db, "own@example.com")
    other_rep = make_user(db, "other@example.com")
    manager_membership = Membership(user_id=manager.id, organization_id=org.id, role="manager")
    own_membership = Membership(user_id=own_rep.id, organization_id=org.id, role="user")
    other_membership = Membership(user_id=other_rep.id, organization_id=org.id, role="user")
    db.add_all([manager_membership, own_membership, other_membership])
    db.flush()
    db.add(MembershipHierarchy(
        organization_id=org.id,
        parent_membership_id=manager_membership.id,
        child_membership_id=own_membership.id,
    ))

    lead = Lead(organization_id=org.id, name="Assigned", email="assigned@example.com")
    db.add(lead)
    db.flush()
    db.add(LeadAssignment(
        organization_id=org.id,
        lead_id=lead.id,
        owner_user_id=own_rep.id,
    ))
    db.commit()

    principal = Principal(
        organization=org,
        user=manager,
        role="manager",
        auth_type="session",
    )
    with pytest.raises(HTTPException) as exc:
        leads_api.update_lead(
            lead.id,
            LeadUpdate(owner_user_id=other_rep.id),
            principal=principal,
            db=db,
        )
    assert exc.value.status_code == 403


def test_inbox_rows_are_fully_clickable_and_management_fields_exist():
    html = (Path(__file__).parents[1] / "app" / "static" / "index.html").read_text()
    assert 'class="lead-row" data-lead=' in html
    assert "row.onclick=()=>openLead(row.dataset.lead)" in html
    assert "row.onkeydown=e=>" in html
    assert 'id="editLeadScore"' in html
    assert 'id="editLeadStatus"' in html
    assert 'id="editLeadOwner"' in html
    assert 'id="editLeadStage"' in html
    assert 'id="editLeadAutomation"' in html
    assert 'id="editLeadNextFollowup"' in html
    assert 'id="editLeadAttributes"' in html
