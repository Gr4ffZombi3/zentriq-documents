# ruff: noqa: F811  (Fixtures werden aus anderen Testmodulen importiert)
"""Sicherheitshaertung 12/2026: Trusted Hosts, Proxy-Header, CSP (Report-Only), Sitzungsdauer, Login-Drosselung
je Konto, Missbrauchsschutz der oeffentlichen Terminbuchung. Fiktive Daten."""

import logging
from datetime import timedelta

from app.extensions import db as _db
from app.models.user_session import UserSession
from config import TestingConfig
from tests.test_booking_links import _csrf
from tests.test_customer_notes import office  # noqa: F401
from tests.test_office_booking import _enable, _next, setup  # noqa: F401
from tests.test_permissions_security import PASSWORD, login, world  # noqa: F401


def _prod_like_app(**extra):
    from app import create_app

    class C(TestingConfig):
        TESTING = False
        PUBLIC_URL = "https://www.zentriq.test"

    for key, value in extra.items():
        setattr(C, key, value)
    app = create_app(C)
    with app.app_context():
        _db.create_all()
    return app


# --- Hosts und Proxy-Header ---------------------------------------------------------------------------------------

def test_unknown_host_header_is_rejected(monkeypatch):
    monkeypatch.delenv("TRUSTED_HOSTS", raising=False)
    app = _prod_like_app()
    client = app.test_client()
    assert client.get("/auth/login", headers={"Host": "www.zentriq.test"}).status_code == 200
    assert client.get("/auth/login", headers={"Host": "zentriq.test"}).status_code == 200
    assert client.get("/auth/login", headers={"Host": "127.0.0.1:8000"}).status_code == 200  # Pruefung nach Deploy
    assert client.get("/auth/login", headers={"Host": "angreifer.example"}).status_code == 400


def test_forwarded_host_from_client_is_ignored(app):
    seen = {}

    @app.get("/_host_probe")
    def _probe():  # pragma: no cover - nur Testroute
        from flask import request

        seen["host"] = request.host
        return "ok"

    app.test_client().get("/_host_probe", headers={"Host": "www.zentriq.test", "X-Forwarded-Host": "angreifer.example"})
    assert seen["host"] == "www.zentriq.test"


# --- Sicherheitsheader und CSP ---------------------------------------------------------------------------------------

def test_csp_is_report_only_and_strict_about_sources(app):
    resp = app.test_client().get("/auth/login")
    policy = resp.headers.get("Content-Security-Policy-Report-Only", "")
    assert "Content-Security-Policy" not in resp.headers  # noch nicht erzwungen
    for part in ("default-src 'self'", "object-src 'none'", "frame-ancestors 'self'", "base-uri 'self'",
                 "form-action 'self'", "report-uri /csp-report"):
        assert part in policy
    assert resp.headers["Cross-Origin-Opener-Policy"] == "same-origin"
    assert resp.headers["X-Frame-Options"] == "SAMEORIGIN"


def test_csp_can_be_enforced(app):
    app.config["CSP_ENFORCE"] = True
    resp = app.test_client().get("/auth/login")
    assert "default-src 'self'" in resp.headers["Content-Security-Policy"]


def test_csp_report_logs_without_query_or_content(app, caplog):
    report = {"csp-report": {"document-uri": "https://www.zentriq.test/kunden/5?suche=Erika+Muster",
                             "effective-directive": "script-src-elem", "blocked-uri": "https://cdn.fremd.example/x.js?k=1"}}
    with caplog.at_level(logging.WARNING):
        resp = app.test_client().post("/csp-report", json=report)
    assert resp.status_code == 204
    line = " ".join(r.getMessage() for r in caplog.records if "csp_violation" in r.getMessage())
    assert "directive=script-src-elem" in line and "blocked=https://cdn.fremd.example" in line and "page=/kunden/5" in line
    assert "Erika" not in line and "k=1" not in line


def test_csp_report_reachable_for_logged_in_employee(app, world):
    assert login(app, "dennis@example.com").post("/csp-report", json={}).status_code == 204


# --- Sitzungen ----------------------------------------------------------------------------------------------------

def test_session_ends_after_absolute_lifetime_even_when_active(app, world):
    client = login(app, "dennis@example.com")
    assert client.get("/zeiterfassung").status_code == 200
    from app.tenancy import bypass_tenant_scope

    with bypass_tenant_scope():
        record = UserSession.query.filter_by(user_id=world.dennis_id, revoked_at=None).one()
        record.created_at -= timedelta(hours=13)
        _db.session.commit()
    resp = client.get("/zeiterfassung")
    assert resp.status_code == 302 and "/auth/login" in resp.headers["Location"]


def test_session_without_server_token_is_rejected(app, world):
    from app.tenancy import bypass_tenant_scope

    with bypass_tenant_scope():
        from app.models import User

        version = _db.session.get(User, world.dennis_id).auth_version or 0
    client = app.test_client()
    with client.session_transaction() as sess:  # gueltiges Format, aber ohne serverseitiges Sitzungs-Token
        sess["_user_id"] = f"{world.dennis_id}:{version}"
        sess["_fresh"] = True
    resp = client.get("/zeiterfassung")
    assert resp.status_code == 302 and "/auth/login" in resp.headers["Location"]


def test_logout_invalidates_copied_session_cookie(app, world):
    client = login(app, "dennis@example.com")
    with client.session_transaction() as sess:
        stolen = dict(sess)
    client.post("/auth/logout")
    thief = app.test_client()
    with thief.session_transaction() as sess:
        sess.update(stolen)
    assert thief.get("/zeiterfassung").status_code == 302


# --- Login ----------------------------------------------------------------------------------------------------------

def test_login_throttled_per_account_across_ips(app, world):
    for i in range(app.config["LOGIN_MAX_FAILURES_PER_ACCOUNT"]):
        app.test_client().post("/auth/login", data={"login_type": "email", "identifier": "dennis@example.com", "password": "falsch"},
                               environ_base={"REMOTE_ADDR": f"10.0.0.{i + 1}"})
    resp = app.test_client().post("/auth/login", data={"login_type": "email", "identifier": "Dennis@example.com", "password": PASSWORD},
                                  environ_base={"REMOTE_ADDR": "10.0.1.1"})
    assert resp.status_code == 429  # auch mit richtigem Passwort bis zum Ende des Zeitfensters
    # anderes Konto bleibt unberuehrt
    assert app.test_client().post("/auth/login", data={"login_type": "email", "identifier": "laura@example.com", "password": PASSWORD},
                                  environ_base={"REMOTE_ADDR": "10.0.1.1"}).status_code == 302


def test_login_error_message_is_identical_for_unknown_and_wrong_password(app, world):
    unknown = app.test_client().post("/auth/login", data={"login_type": "email", "identifier": "niemand@example.com", "password": "x"})
    wrong = app.test_client().post("/auth/login", data={"login_type": "email", "identifier": "dennis@example.com", "password": "x"})
    assert unknown.status_code == wrong.status_code == 200
    assert "Anmeldedaten sind falsch." in unknown.get_data(as_text=True)
    assert "Anmeldedaten sind falsch." in wrong.get_data(as_text=True)


# --- Oeffentliche Terminbuchung ---------------------------------------------------------------------------------

def _booking_post(client, slot, ip, **extra):
    page = client.get("/termin/heller", environ_base={"REMOTE_ADDR": ip}).get_data(as_text=True)
    data = {"concern": "kfz", "mode": "telefon", "slot": slot, "name": "Erika Probe", "phone": "0171 1234567",
            "submission": _csrf(page), **extra}
    return client.post("/termin/heller", data=data, environ_base={"REMOTE_ADDR": ip})


def test_booking_page_has_hidden_honeypot(app, setup):
    _enable(app, setup)
    html = app.test_client().get("/termin/heller").get_data(as_text=True)
    assert 'name="website" tabindex="-1"' in html


def test_booking_honeypot_is_rejected_without_booking(app, setup):
    _enable(app, setup)
    resp = _booking_post(app.test_client(), "2099-01-01T09:00", "10.1.0.1", website="http://spam.example")
    assert resp.status_code == 400


def test_booking_posts_are_rate_limited_per_ip(app, setup):
    _enable(app, setup)
    app.config["BOOKING_POSTS_PER_IP_PER_10MIN"] = 3
    statuses = [_booking_post(app.test_client(), "ungueltig", "10.2.0.1").status_code for _ in range(4)]
    assert statuses[:3] == [409, 409, 409] and statuses[3] == 429
    # andere IP bucht weiter
    assert _booking_post(app.test_client(), "ungueltig", "10.2.0.2").status_code == 409


def test_successful_bookings_per_ip_are_capped(app, setup):
    _enable(app, setup)
    app.config["BOOKINGS_PER_IP_PER_DAY"] = 1
    from tests.test_booking_links import picker_slots

    client = app.test_client()
    slots = picker_slots(client.get("/termin/heller").get_data(as_text=True))
    first = _booking_post(client, slots[0], "10.3.0.1")
    assert first.status_code == 303
    second = _booking_post(app.test_client(), slots[1], "10.3.0.1")
    assert second.status_code == 429
    assert _booking_post(app.test_client(), slots[1], "10.3.0.2").status_code == 303


# --- Sicherheitswarnungen -------------------------------------------------------------------------------------------

def test_login_after_many_failures_is_flagged(app, world, caplog):
    from app.models import AuditLog
    from app.models.audit_log import AuditEventType
    from app.tenancy import bypass_tenant_scope

    for i in range(5):
        app.test_client().post("/auth/login", data={"login_type": "email", "identifier": "Dennis@example.com", "password": "falsch"},
                               environ_base={"REMOTE_ADDR": f"10.9.0.{i + 1}"})
    with caplog.at_level(logging.WARNING, logger="zentriq.security"):
        login(app, "dennis@example.com")
    assert any("security.alert login" in r.getMessage() and "after_failures" in r.getMessage() for r in caplog.records)
    assert "falsch" not in caplog.text and "dennis@example.com" not in caplog.text  # keine Passwoerter/Adressen im Log
    with bypass_tenant_scope():
        last = AuditLog.query.filter_by(event_type=AuditEventType.LOGIN_SUCCESS).order_by(AuditLog.id.desc()).first()
    assert last.details["alerts"] == ["after_failures"]


def test_admin_login_from_new_ip_is_flagged(app, world, caplog):
    app.test_client().post("/auth/login", data={"login_type": "email", "identifier": "admin-a@example.com", "password": PASSWORD},
                           environ_base={"REMOTE_ADDR": "10.8.0.1"})
    with caplog.at_level(logging.WARNING, logger="zentriq.security"):
        app.test_client().post("/auth/login", data={"login_type": "email", "identifier": "admin-a@example.com", "password": PASSWORD},
                               environ_base={"REMOTE_ADDR": "10.8.0.1"})
        assert "new_ip_admin" not in caplog.text
        app.test_client().post("/auth/login", data={"login_type": "email", "identifier": "admin-a@example.com", "password": PASSWORD},
                               environ_base={"REMOTE_ADDR": "203.0.113.9"})
    assert "new_ip_admin" in caplog.text


def test_pages_of_logged_in_users_are_not_cached(app, world):
    client = login(app, "dennis@example.com")
    assert client.get("/zeiterfassung").headers.get("Cache-Control") == "no-store"
    anon = app.test_client().get("/auth/login")
    assert anon.headers.get("Cache-Control") != "no-store"  # oeffentliche Seiten unveraendert
