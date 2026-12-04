# ruff: noqa: F811  (Fixtures werden aus anderen Testmodulen importiert)
"""Startseite "Heute" und Kundenliste: Termine von heute, offene Rueckrufe, Rechte und Mandantentrennung. Fiktive Daten."""

from datetime import time, timedelta

from app.extensions import db as _db
from app.models import CalendarEvent, Customer
from app.models.customer_note import CustomerContact
from app.services.timetracking.clock import local_to_utc_naive, local_today
from app.tenancy import bypass_tenant_scope
from tests.test_permissions_security import login, world  # noqa: F401


def _event(user, title, start, end, day=None, customer=None):
    day = day or local_today()
    return CalendarEvent(tenant_id=user.tenant_id, title=title, assignee_user_id=user.id, created_by_user_id=user.id,
                         starts_at=local_to_utc_naive(day, start), ends_at=local_to_utc_naive(day, end), status="scheduled",
                         customer_id=customer.id if customer else None)


def _seed(world):
    with bypass_tenant_scope():
        erika = Customer(tenant_id=world.tenant_a.id, name="Erika Heute")
        fremd = Customer(tenant_id=world.tenant_b.id, name="Fremdkunde Bueroeb")
        _db.session.add_all([erika, fremd])
        _db.session.flush()
        _db.session.add_all([
            _event(world.dennis, "Beratung Dennis", time(9, 0), time(9, 30), customer=erika),
            _event(world.laura, "Beratung Laura", time(11, 0), time(11, 45)),
            _event(world.dennis, "Morgen-Termin", time(9, 0), time(9, 30), day=local_today() + timedelta(days=1)),
            _event(world.admin_b, "Termin Buero B", time(10, 0), time(10, 30), customer=fremd),
            CustomerContact(tenant_id=world.tenant_a.id, customer_id=erika.id, topic="Rückruf wegen Hausrat", status="open",
                            outcome="not_reached", created_by_user_id=world.dennis_id, updated_by_user_id=world.dennis_id),
            CustomerContact(tenant_id=world.tenant_b.id, customer_id=fremd.id, topic="Fremder Rückruf", status="open",
                            outcome="not_reached", created_by_user_id=world.admin_b_id, updated_by_user_id=world.admin_b_id),
        ])
        _db.session.commit()
        return erika.id


def test_office_admin_sees_all_appointments_of_today_and_callbacks(app, world):
    erika_id = _seed(world)
    html = login(app, "admin-a@example.com").get("/uebersicht").get_data(as_text=True)
    assert "Termine heute im Büro" in html
    assert "Beratung Dennis" in html and "Beratung Laura" in html
    assert "Morgen-Termin" not in html                       # nur heute
    assert f"/customers/{erika_id}" in html and "Erika Heute" in html
    assert "Rückruf wegen Hausrat" in html and "Offene Rückrufe" in html
    assert "Termin Buero B" not in html and "Fremdkunde" not in html and "Fremder Rückruf" not in html


def test_employee_sees_only_own_appointments(app, world):
    _seed(world)
    html = login(app, "dennis@example.com").get("/uebersicht").get_data(as_text=True)
    assert "Meine Termine heute" in html
    assert "Beratung Dennis" in html and "Beratung Laura" not in html
    assert "Termin Buero B" not in html


def test_empty_day_shows_next_appointment(app, world):
    with bypass_tenant_scope():
        _db.session.add(_event(world.laura, "Jahresgespräch", time(10, 0), time(11, 0), day=local_today() + timedelta(days=2)))
        _db.session.commit()
    html = login(app, "laura@example.com").get("/uebersicht").get_data(as_text=True)
    assert "Heute stehen keine Termine an." in html
    assert "Nächster Termin: Jahresgespräch" in html
    assert "Keine offenen Rückrufe." in html


def test_customer_list_search_returns_result_region_without_open_column(app, world):
    _seed(world)
    resp = login(app, "admin-a@example.com").get("/customers?q=Erika", headers={"X-Zentriq-Fetch": "1", "Accept": "text/html"})
    html = resp.get_data(as_text=True)
    assert resp.status_code == 200 and 'data-cust-results' in html and "Erika Heute" in html
    assert ">Öffnen</a>" not in html
    assert "Fremdkunde Bueroeb" not in login(app, "admin-a@example.com").get("/customers?q=Fremdkunde").get_data(as_text=True)


def test_customer_detail_hides_zero_kpis_and_jargon(app, world):
    erika_id = _seed(world)
    html = login(app, "admin-a@example.com").get(f"/customers/{erika_id}").get_data(as_text=True)
    assert "cust-kpis" not in html                     # nur Nullen -> keine Kennzahlenleiste
    for jargon in ("Timeline-Ereignisse", "Dokumentverknüpfungen", "Stabile Zuordnung", "bewusst schlank", "Akte auf einen Blick"):
        assert jargon not in html
    assert "Geburtsdatum und PLZ fehlen" in html
