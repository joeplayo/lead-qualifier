from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import admin, auth
from app.db import Base, get_db
from app.models import Membership, Organization, User
from app.security import _principal_from_session, create_session, hash_api_key, hash_password, new_org_api_key, verify_password
from app.services import billing, superuser
from app.services.profiles import active_profile_for_org
from app.services.superuser import ensure_local_superuser


def memory_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


@pytest.fixture
def bootstrap_settings(monkeypatch):
    configured = replace(
        superuser.settings,
        database_url="sqlite://",
        bootstrap_superuser_enabled=True,
        bootstrap_superuser_username="test-admin",
        bootstrap_superuser_password="test-only-admin-password",
    )
    monkeypatch.setattr(superuser, "settings", configured)
    return configured


@pytest.fixture
def admin_console(bootstrap_settings):
    with memory_session() as db:
        ensure_local_superuser(db)
        db.commit()
        sessions = sessionmaker(bind=db.bind)

        def test_db():
            with sessions() as session:
                yield session

        app = FastAPI()
        app.include_router(admin.router, prefix="/api/v1")
        app.include_router(auth.router, prefix="/api/v1")
        app.dependency_overrides[get_db] = test_db
        with TestClient(app, base_url="https://testserver") as client:
            login = client.post("/api/v1/auth/login", json={
                "email": bootstrap_settings.bootstrap_superuser_username,
                "password": bootstrap_settings.bootstrap_superuser_password,
            })
            assert login.status_code == 200
            yield client, db


def test_no_implicit_admin_without_opt_in(monkeypatch, bootstrap_settings):
    monkeypatch.setattr(
        superuser, "settings", replace(bootstrap_settings, bootstrap_superuser_enabled=False)
    )
    db = memory_session()

    assert ensure_local_superuser(db) is None
    assert db.scalar(select(User)) is None
    assert ensure_local_superuser(db, force=True) is not None


def test_no_admin_without_a_password_even_when_forced(monkeypatch, bootstrap_settings):
    monkeypatch.setattr(
        superuser, "settings", replace(bootstrap_settings, bootstrap_superuser_password=None)
    )
    db = memory_session()

    assert ensure_local_superuser(db) is None
    assert ensure_local_superuser(db, force=True) is None
    assert db.scalar(select(User)) is None


def test_local_superuser_bootstrap_is_idempotent(bootstrap_settings):
    settings = bootstrap_settings

    db = memory_session()
    first = ensure_local_superuser(db)
    second = ensure_local_superuser(db)

    assert first is not None
    assert second is not None
    assert first.id == second.id
    assert first.email == settings.bootstrap_superuser_username
    assert verify_password(settings.bootstrap_superuser_password, first.password_hash)

    memberships = list(
        db.scalars(select(Membership).where(Membership.user_id == first.id)).all()
    )
    assert len(memberships) == 1
    assert memberships[0].role == "superuser"


def test_superuser_can_target_any_organization(bootstrap_settings):
    db = memory_session()
    admin = ensure_local_superuser(db)
    customer = Organization(
        name="Customer",
        industry="custom",
        api_key_hash=hash_api_key(new_org_api_key()),
    )
    db.add(customer)
    db.commit()
    db.refresh(customer)

    token = create_session(db, admin)
    principal = _principal_from_session(db, token, customer.id)

    assert principal is not None
    assert principal.organization.id == customer.id
    assert principal.user.id == admin.id
    assert principal.role == "superuser"


def test_regular_user_cannot_target_unrelated_organization():
    db = memory_session()
    own = Organization(name="Own", industry="custom", api_key_hash=hash_api_key(new_org_api_key()))
    other = Organization(name="Other", industry="custom", api_key_hash=hash_api_key(new_org_api_key()))
    user = User(email="owner@example.com", password_hash=hash_password("a-very-good-password"))
    db.add_all([own, other, user])
    db.flush()
    db.add(Membership(user_id=user.id, organization_id=own.id, role="owner"))
    db.commit()

    token = create_session(db, user)
    assert _principal_from_session(db, token, other.id) is None


def test_admin_creates_username_only_account_in_existing_workspace(admin_console):
    client, db = admin_console
    organization = Organization(name="Customer", industry="custom", api_key_hash=hash_api_key(new_org_api_key()))
    db.add(organization)
    db.flush()
    organization_id = organization.id
    db.commit()

    password = "test-keith-password"
    created = client.post("/api/v1/admin/users", json={
        "organization_id": organization_id, "login": "  KeITh  ", "password": password,
    })
    assert created.status_code == 201
    assert created.json()["login"] == "keith"
    assert created.json()["role"] == "user"
    assert password not in created.text

    signed_in = client.post("/api/v1/auth/login", json={"email": "keith", "password": password})
    assert signed_in.status_code == 200
    assert signed_in.json()["organization_id"] == organization_id
    forbidden = client.post("/api/v1/admin/users", json={"login": "someone", "password": password})
    assert forbidden.status_code == 403


def test_admin_creates_first_workspace_and_rejects_duplicate_login(admin_console):
    client, db = admin_console
    payload = {"login": "jo", "password": "test-only-password"}

    created = client.post("/api/v1/admin/users", json=payload)
    assert created.status_code == 201
    account = created.json()
    assert account["role"] == "admin"
    assert account["organization_name"] == "jo"
    assert client.post("/api/v1/admin/users", json=payload).status_code == 409
    assert len(db.scalars(select(Organization).where(Organization.name == "jo")).all()) == 1
    assert active_profile_for_org(db, account["organization_id"]) is not None
    db.rollback()

    signed_in = client.post("/api/v1/auth/login", json={"email": "jo", "password": payload["password"]})
    assert signed_in.status_code == 200
    assert signed_in.json()["organization_id"] == account["organization_id"]


@pytest.mark.parametrize(("login", "expected_email"), [("keith", None), ("keith@example.com", "keith@example.com")])
def test_stripe_checkout_prefills_email_when_login_is_an_email(monkeypatch, login, expected_email):
    monkeypatch.setattr(billing, "settings", replace(
        billing.settings, stripe_secret_key="test-only-key", stripe_price_starter="price_test",
    ))

    def checkout_response(url, *, data, **kwargs):
        assert data.get("customer_email") == expected_email
        return httpx.Response(200, json={"url": "https://checkout.example.com/test"})

    monkeypatch.setattr(billing.httpx, "post", checkout_response)
    org = Organization(id="test-workspace")
    assert billing.create_checkout(org, login, "starter") == "https://checkout.example.com/test"


def test_admin_ui_and_dashboard_superuser_link_present():
    base = Path(__file__).parents[1] / "app"
    admin_html = (base / "admin_static" / "index.html").read_text()
    dashboard_html = (base / "static" / "index.html").read_text()

    assert "Superuser access" in admin_html
    assert "/api/v1/admin/overview" in admin_html
    assert 'id="adminNav"' in dashboard_html
    assert "X-Organization-ID" in dashboard_html
