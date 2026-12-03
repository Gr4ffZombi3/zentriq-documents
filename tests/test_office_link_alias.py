# ruff: noqa: F811  (Fixtures werden aus anderen Testmodulen importiert)
"""Buero-Link: bereits verschickte (fruehere) Adressen funktionieren weiter, Bestaetigung ohne Sitzungs-Cookie.
Fiktive Daten; jeder Kunde ist ein frischer Test-Client ohne Anmeldung und ohne Cookies."""

import re

from app.extensions import db as _db
from app.models import CalendarEvent, OfficeBookingAlias, OfficeBookingPage
from app.tenancy import bypass_tenant_scope
from tests.test_booking_links import _csrf
from tests.test_customer_notes import office  # noqa: F401
from tests.test_office_booking import _enable, _next, setup  # noqa: F401
from tests.test_permissions_security import login, world  # noqa: F401


def _slots(html, day):
    return re.findall(rf'name="slot" value="({day.isoformat()}T[0-9:]+)"', html)


def _book(client, slug, slot_index=0, name="Kunde Eins", follow=False):
    page = client.get(f"/termin/{slug}", follow_redirects=True)
    html = page.get_data(as_text=True)
    slot = _slots(html, _next(1))[slot_index]
    target = page.request.path  # nach evtl. Weiterleitung die aktuelle Adresse
    r = client.post(target, data={"concern": "kfz", "mode": "vor_ort", "slot": slot, "name": name, "phone": "0171 1234567", "email": "kunde@example.test",
                                  "submission": _csrf(html)})
    return r, slot


def _rename(admin, slug):
    r = admin.post("/kalender/buchungslinks/buero/adresse", data={"slug": slug})
    assert r.status_code == 302


def test_old_address_redirects_for_anonymous_customer_and_books_into_right_calendar(app, setup):
    admin = _enable(app, setup)
    _rename(admin, "huk-heller")
    customer = app.test_client()  # wie aus einer E-Mail geoeffnet: keine Cookies, kein Login
    r = customer.get("/termin/heller")
    assert r.status_code == 302 and r.headers["Location"].endswith("/termin/huk-heller")
    assert r.headers["Cache-Control"] == "no-store"
    assert customer.get("/termin/heller?utm=mail").headers["Location"].endswith("/termin/huk-heller?utm=mail")
    page = customer.get("/termin/heller", follow_redirects=True)
    assert page.status_code == 200 and "Agentur Heller" in page.get_data(as_text=True) and "Abmelden" not in page.get_data(as_text=True)
    booked, slot = _book(customer, "heller")
    assert booked.status_code == 303 and "/termin/huk-heller?gebucht=" in booked.headers["Location"]
    with bypass_tenant_scope():
        event = CalendarEvent.query.filter(CalendarEvent.client_ref.like("ob-%")).one()
        assert event.assignee_user_id == setup.laura_id and event.tenant_id == setup.tenant_a.id
    # zweite, unabhaengige Sitzung ueber denselben alten Link: gebuchte Zeit ist weg, anderer Termin buchbar
    second = app.test_client()
    html = second.get("/termin/heller", follow_redirects=True).get_data(as_text=True)
    assert slot not in _slots(html, _next(1))
    again, slot2 = _book(second, "heller", name="Kundin Zwei")
    assert again.status_code == 303 and slot2 != slot
    with bypass_tenant_scope():
        assert CalendarEvent.query.filter(CalendarEvent.client_ref.like("ob-%")).count() == 2


def test_post_to_old_address_keeps_method_and_unknown_address_is_404(app, setup):
    admin = _enable(app, setup)
    _rename(admin, "huk-heller")
    r = app.test_client().post("/termin/heller", data={"slot": "x"})
    assert r.status_code == 307 and r.headers["Location"].endswith("/termin/huk-heller")
    assert app.test_client().get("/termin/gibt-es-nicht").status_code == 404


def test_old_address_is_reserved_switching_back_works_without_loop(app, setup):
    admin = _enable(app, setup)
    _rename(admin, "huk-heller")
    with bypass_tenant_scope():
        assert [a.slug for a in OfficeBookingAlias.query.all()] == ["heller"]
    # anderes Buero kann die fruehere Adresse nicht uebernehmen
    with bypass_tenant_scope():
        _db.session.add(OfficeBookingPage(tenant_id=setup.tenant_b.id, slug="buero-b", title="X", minutes=30, horizon_days=7))
        _db.session.commit()
    from app.services import office_booking as ob
    with bypass_tenant_scope():
        page_b = OfficeBookingPage.query.filter_by(slug="buero-b").one()
        try:
            ob._checked_slug("heller", page_b)
            raise AssertionError("fremdes Buero durfte die fruehere Adresse uebernehmen")
        except ob.BookingError:
            pass
    # zurueck auf die alte Adresse: keine Weiterleitungsschleife, die neue leitet nun zurueck
    _rename(admin, "heller")
    client = app.test_client()
    assert client.get("/termin/heller").status_code == 200
    assert client.get("/termin/huk-heller").headers["Location"].endswith("/termin/heller")
    with bypass_tenant_scope():
        assert [a.slug for a in OfficeBookingAlias.query.all()] == ["huk-heller"]


def test_admin_forwards_already_sent_address_and_removes_it_employee_cannot(app, setup):
    admin = _enable(app, setup)
    laura = login(app, "laura@example.com")
    assert laura.post("/kalender/buchungslinks/buero/weiterleitung", data={"slug": "alt"}).status_code == 403
    r = admin.post("/kalender/buchungslinks/buero/weiterleitung", data={"slug": "https://www.zentriq.test/termin/heller-kdb-alt/"})
    assert r.status_code == 302
    html = admin.get("/kalender/buchungslinks").get_data(as_text=True)
    assert 'data-bl-alias="heller-kdb-alt"' in html and "leitet jetzt auf den aktuellen Link weiter" in html
    assert app.test_client().get("/termin/heller-kdb-alt").headers["Location"].endswith("/termin/heller")
    # aktuelle Adresse und vergebene Adressen werden abgelehnt
    admin.post("/kalender/buchungslinks/buero/weiterleitung", data={"slug": "heller"})
    with bypass_tenant_scope():
        assert OfficeBookingAlias.query.count() == 1
        alias = OfficeBookingAlias.query.one()
    assert laura.post(f"/kalender/buchungslinks/buero/weiterleitung/{alias.id}/entfernen").status_code == 403
    admin.post(f"/kalender/buchungslinks/buero/weiterleitung/{alias.id}/entfernen")
    assert app.test_client().get("/termin/heller-kdb-alt").status_code == 404


def test_settings_page_slug_change_also_keeps_old_address(app, setup):
    _enable(app, setup)
    _enable(app, setup, slug="neue-adresse")
    assert app.test_client().get("/termin/heller").headers["Location"].endswith("/termin/neue-adresse")


def test_confirmation_without_cookie_after_reload_or_return_from_mail_app(app, setup):
    _enable(app, setup)
    customer = app.test_client()
    booked, slot = _book(customer, "heller")
    location = booked.headers["Location"]
    assert "Ihr Termin ist gebucht" in customer.get(location).get_data(as_text=True)
    assert "Ihr Termin ist gebucht" in customer.get(location).get_data(as_text=True)  # Neuladen
    # spaeter in der E-Mail-App / anderem Browser ohne Sitzung geoeffnet
    other = app.test_client()
    html = other.get(location).get_data(as_text=True)
    day = _next(1).strftime("%d.%m.%Y")
    assert "Ihr Termin ist gebucht" in html and day in html and slot[11:] in html
    assert "kunde@example.test" not in html and "0171" not in html  # keine Kontaktdaten aus der Adresse
    # manipulierte Adresse: keine Bestaetigung, sondern die Buchungsseite mit Hinweis
    html = other.get(location[:-3] + "xyz").get_data(as_text=True)
    assert "Ihr Termin ist gebucht" not in html and "data-booking-returning" in html
    html = other.get("/termin/heller?gebucht=1").get_data(as_text=True)  # alter Link ohne Sitzung
    assert "Ihr Termin ist gebucht" not in html and "data-booking-returning" in html
    # Termin vom Buero abgesagt: die Bestaetigung sagt das
    with bypass_tenant_scope():
        event = CalendarEvent.query.filter(CalendarEvent.client_ref.like("ob-%")).one()
        event.status = "cancelled"
        _db.session.commit()
    assert "abgesagt oder verschoben" in other.get(location).get_data(as_text=True)
