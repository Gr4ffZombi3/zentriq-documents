# ruff: noqa: F811  (Fixtures werden aus anderen Testmodulen importiert)
"""Oeffentliche Terminbuchung: Anliegen, Dauer, Terminart (Buero-Link /termin/heller). Fiktive Daten.

Buero A wie in test_office_booking: Laura, Buerozeiten Mo/Di/Do/Fr 09:00-12:00, kein Puffer."""

import threading
from datetime import date, time

import pytest

from app.extensions import db as _db
from app.models import CalendarEvent, TimeAbsence, User
from app.models.office_settings import OfficeSettings
from app.services import booking_concerns as bc
from app.services.availability import closed_days
from app.tenancy import bypass_tenant_scope, use_tenant_id
from tests.test_booking_links import _csrf, picker_slots
from tests.test_customer_notes import office  # noqa: F401
from tests.test_office_booking import _enable, _event, _next, setup  # noqa: F401
from tests.test_permissions_security import login, world  # noqa: F401

ADDRESS = "Lindenallee 5, 50667 Köln"


@pytest.fixture()
def app(app_file_db):  # gleichzeitige Anfragen: eigene DB-Verbindung je Thread (siehe conftest)
    return app_file_db


def _ready(app, setup):
    _enable(app, setup)
    with bypass_tenant_scope():
        s = OfficeSettings.query.filter_by(tenant_id=setup.tenant_a.id).one()
        s.address = ADDRESS
        _db.session.commit()


def _post(client, slot, **fields):
    page = client.get("/termin/heller").get_data(as_text=True)
    data = {"concern": "kfz", "mode": "vor_ort", "slot": slot, "name": "Erika Probe", "phone": "0171 1234567",
            "submission": _csrf(page), **fields}
    return client.post("/termin/heller", data={k: v for k, v in data.items() if v is not None})


def _events():
    with bypass_tenant_scope():
        return CalendarEvent.query.filter(CalendarEvent.client_ref.like("ob-%")).order_by(CalendarEvent.id).all()


def _minutes(event):
    return int((event.ends_at - event.starts_at).total_seconds() // 60)


def test_page_starts_with_concern_and_offers_both_modes(app, setup):
    _ready(app, setup)
    html = app.test_client().get("/termin/heller").get_data(as_text=True)
    assert html.index("Worum geht es bei Ihrem Termin?") < html.index("Wie möchten Sie beraten werden?") < html.index("Tag und Uhrzeit wählen")
    assert "Für Fragen rund um Ihre Kfz-Versicherung planen wir 30 Minuten ein." in html
    assert 'value="telefon"' in html and 'value="vor_ort"' in html and ADDRESS in html
    assert "Welche Themen möchten Sie besprechen?" in html
    assert all(f'data-picker data-minutes="{m}"' in html for m in (30, 45, 60))
    assert "Laura" not in html and "color-scheme: light" in html


def test_kfz_books_30_minutes_with_office_address(app, setup):
    _ready(app, setup)
    monday = _next(1).isoformat()
    r = _post(app.test_client(), f"{monday}T09:00", mode="vor_ort")
    assert r.status_code == 303, r.get_data(as_text=True)[:300]
    (event,) = _events()
    assert _minutes(event) == 30 and event.booking_concern == "kfz" and event.booking_topics is None
    assert event.location_kind == "vor_ort" and event.location == ADDRESS
    assert event.title == "Vor Ort: Kfz-Versicherung – Erika Probe"
    assert "Anliegen: Kfz-Versicherung (30 Minuten)" in event.note and "Terminart: Termin vor Ort" in event.note


def test_more_topics_book_45_and_60_minutes(app, setup):
    _ready(app, setup)
    tuesday, thursday = _next(2).isoformat(), _next(4).isoformat()
    client = app.test_client()
    assert _post(client, f"{tuesday}T09:00", concern="mehr", minutes="45", topics="Hausrat und Haftpflicht").status_code == 303
    assert _post(app.test_client(), f"{thursday}T10:00", concern="mehr", minutes="60", topics="Altersvorsorge, Berufsunfähigkeit",
                 mode="telefon").status_code == 303
    first, second = _events()
    assert _minutes(first) == 45 and first.booking_concern == "mehr" and first.booking_topics == "Hausrat und Haftpflicht"
    assert _minutes(second) == 60 and second.location_kind == "telefon" and second.location == "Rückruf: 0171 1234567"
    assert second.title.startswith("Telefon: Weitere Versicherungen oder mehrere Themen")
    assert "Themen: Altersvorsorge, Berufsunfähigkeit" in second.note
    admin = login(app, "admin-a@example.com")
    events = admin.get(f"/kalender/api/termine?von={thursday}&bis={thursday}").get_json()["events"]
    mine = [e for e in events if e["id"] == second.id][0]
    assert mine["concern_label"] == "Weitere Versicherungen oder mehrere Themen" and mine["topics"] == "Altersvorsorge, Berufsunfähigkeit"
    assert mine["location_label"] == "Telefon"


def test_manipulated_form_data_is_rejected(app, setup):
    _ready(app, setup)
    slot = f"{_next(1).isoformat()}T09:00"
    cases = [
        ({"concern": "kfz", "minutes": "60"}, "30 Minuten"),       # Kfz darf nie laenger werden
        ({"concern": "kfz", "minutes": "45"}, "30 Minuten"),
        ({"concern": "mehr", "minutes": "90", "topics": "Hausrat"}, "30, 45 oder 60"),
        ({"concern": "mehr", "minutes": "45", "topics": ""}, "Themen"),
        ({"concern": "sonstwas"}, "worum es"),
        ({"mode": "video"}, "Telefontermin oder einen Termin vor Ort"),
        ({"mode": None}, "Telefontermin oder einen Termin vor Ort"),
        ({"mode": "telefon", "phone": ""}, "Telefonnummer"),
    ]
    for fields, text in cases:
        r = _post(app.test_client(), slot, **fields)
        body = r.get_data(as_text=True)
        assert r.status_code == 409 and text in body, (fields, body[:200])
    assert _events() == []
    with bypass_tenant_scope(), app.app_context():
        assert bc.allowed_minutes("kfz") == (30,) and bc.allowed_minutes("mehr") == (30, 45, 60)


def test_free_30_minute_gap_is_not_offered_for_60_and_cannot_be_booked(app, setup):
    _ready(app, setup)
    monday = _next(1)
    with bypass_tenant_scope():
        laura = User.query.filter_by(email="laura@example.com").one()
        _db.session.add(_event(monday, time(9, 0), time(10, 0), "Intern", laura))
        _db.session.add(_event(monday, time(10, 30), time(12, 0), "Intern", laura))  # frei nur 10:00-10:30
        _db.session.commit()
    html = app.test_client().get("/termin/heller").get_data(as_text=True)
    gap = f"{monday.isoformat()}T10:00"
    assert gap in picker_slots(html, 30) and gap not in picker_slots(html, 45) and gap not in picker_slots(html, 60)
    r = _post(app.test_client(), gap, concern="mehr", minutes="60", topics="Hausrat und Wohngebäude")
    assert r.status_code == 409 and "nicht mehr frei" in r.get_data(as_text=True)
    assert _events() == []
    assert _post(app.test_client(), gap).status_code == 303 and _minutes(_events()[0]) == 30


def test_two_simultaneous_overlapping_bookings_store_exactly_one(app, setup):
    _ready(app, setup)
    friday = _next(5).isoformat()
    clients = [app.test_client(), app.test_client()]
    pages = [c.get("/termin/heller").get_data(as_text=True) for c in clients]
    forms = [  # 09:00-10:00 und 09:30-10:00 ueberschneiden sich
        {"concern": "mehr", "minutes": "60", "topics": "Mehrere Verträge", "slot": f"{friday}T09:00"},
        {"concern": "kfz", "slot": f"{friday}T09:30"},
    ]
    results, barrier = [None, None], threading.Barrier(2)

    def go(i):
        barrier.wait()
        data = {"mode": "vor_ort", "name": f"Kunde {i}", "phone": "0171 1234567", "submission": _csrf(pages[i]), **forms[i]}
        results[i] = clients[i].post("/termin/heller", data=data).status_code

    threads = [threading.Thread(target=go, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert sorted(results) == [303, 409], results
    assert len(_events()) == 1


def test_link_stays_usable_for_next_customer(app, setup):
    _ready(app, setup)
    monday = _next(1).isoformat()
    first = app.test_client()
    r = _post(first, f"{monday}T09:00")
    assert r.status_code == 303
    confirmed = first.get(r.headers["Location"]).get_data(as_text=True)
    assert "Ihr Termin ist gebucht" in confirmed and "Kfz-Versicherung" in confirmed and ADDRESS in confirmed and "09:30 Uhr" in confirmed
    other = app.test_client()
    html = other.get("/termin/heller").get_data(as_text=True)
    assert f"{monday}T09:00" not in picker_slots(html, 30) and "Worum geht es" in html
    assert _post(other, f"{monday}T10:00", name="Zweiter Kunde", mode="telefon").status_code == 303
    assert [e.title.split(" – ")[1] for e in _events()] == ["Erika Probe", "Zweiter Kunde"]


def test_vacation_and_holidays_block_whole_days(app, setup):
    _ready(app, setup)
    monday = _next(1)
    with bypass_tenant_scope():
        laura = User.query.filter_by(email="laura@example.com").one()
        _db.session.add(TimeAbsence(tenant_id=setup.tenant_a.id, user_id=laura.id, kind="vacation", start_date=monday, end_date=monday,
                                    created_by_user_id=setup.admin_a_id))
        _db.session.commit()
    html = app.test_client().get("/termin/heller").get_data(as_text=True)
    assert not any(s.startswith(monday.isoformat()) for s in picker_slots(html, 30))
    assert any(s.startswith(_next(2).isoformat()) for s in picker_slots(html, 30))
    with app.app_context(), use_tenant_id(setup.tenant_a.id), bypass_tenant_scope():
        laura = User.query.filter_by(email="laura@example.com").one()
        closed = closed_days(laura, date(2026, 12, 24), date(2026, 12, 27))
    assert date(2026, 12, 25) in closed and date(2026, 12, 26) in closed and date(2026, 12, 24) not in closed
