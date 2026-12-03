"""Oeffentliche Buchungsseite fuer persoenliche Buchungslinks - ohne Anmeldung, ohne KI.

Der Link berechtigt ausschliesslich zu: freie Zeiten dieser Freigabe sehen, einen Termin buchen.
Die Seite bekommt nur public_view() und die freien Uhrzeiten (keine IDs, keine Kalender-/Kunden-
daten). Antworten werden nicht zwischengespeichert, nicht indexiert, ohne Referrer.

Adresse: /termin/buchen/<token>. Vorschlagslinks (kind "proposal") erlauben genau eine Buchung; allgemeine
Links (kind "open") bleiben nach jeder Buchung gueltig und zeigen live die freien Zeiten aus dem Kalender. Fruehere Links /termin/<token> bleiben gueltig und leiten weiter.
Allgemeiner Buchungslink je Buero: /termin/<adresse> (app/services/office_booking.py) - bleibt nach
einer Buchung gueltig; Adressen sind hoechstens 40 Zeichen, Tokens 43 - keine Verwechslung.
Nur POST bucht - Oeffnen der Seite oder Abruf der Linkvorschau (WhatsApp & Co.) verbraucht nichts."""

import secrets
from collections import OrderedDict

from flask import Blueprint, make_response, redirect, render_template, request, session, url_for

from app.services import booking_links as bl
from app.services.timetracking.clock import to_local
from app.tenancy import use_tenant_id

public_booking_bp = Blueprint("public_booking", __name__, url_prefix="/termin")
WEEKDAYS = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]


def _page(template: str, status: int = 200, **ctx):
    response = make_response(render_template(template, **ctx), status)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    response.headers["Referrer-Policy"] = "same-origin"  # Flask-WTF prueft bei HTTPS den Referer
    return response


def _notice(title: str, text: str, status: int = 200, view: dict | None = None):
    return _page("public_booking/notice.html", status, title=title, text=text, view=view)


def _confirm_by_mail(tenant_id: int, event_id, contact: dict, title: str) -> None:
    """Bestaetigungs-E-Mail einplanen. Ein Fehler hier darf die Buchung nie rueckgaengig machen."""
    from flask import current_app

    from app.services import booking_confirmation

    try:
        booking_confirmation.queue(tenant_id, event_id, contact, title)
    except Exception:
        current_app.logger.exception("booking_confirmation.queue_failed event=%s", event_id)
        from app.services.system_errors import record_system_error

        record_system_error("mail", "Buchungsbestaetigung: queue", location="Buchungsbestätigung", tenant_id=tenant_id)


CONFIRM_SALT = "zentriq-booking-confirmed-v1"
CONFIRM_MAX_AGE = 60 * 60 * 24 * 60  # 60 Tage: auch spaeter aus der E-Mail-App/dem Verlauf wieder aufrufbar


def _confirm_token(tenant_id: int, event_id) -> str:
    """Bestaetigungsadresse ohne Sitzungs-Cookie: signiert (nicht faelschbar), enthaelt nur Buero- und Termin-ID."""
    from flask import current_app
    from itsdangerous import URLSafeTimedSerializer

    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt=CONFIRM_SALT).dumps([int(tenant_id), int(event_id)])


def _confirmed_from_token(value: str | None, tenant_id: int, assignee_id: int | None = None) -> dict | None:
    """Bestaetigung aus der signierten Adresse - nur Datum/Uhrzeit des Termins, keine Kontaktdaten.
    None bei ungueltiger/abgelaufener Signatur, fremdem Buero oder unbekanntem Termin."""
    from flask import current_app
    from itsdangerous import BadData, URLSafeTimedSerializer

    from app.models import CalendarEvent

    if not value or value == "1" or len(value) > 200:
        return None
    try:
        tid, event_id = URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt=CONFIRM_SALT).loads(value, max_age=CONFIRM_MAX_AGE)
    except (BadData, ValueError, TypeError):
        return None
    if tid != tenant_id:
        return None
    event = CalendarEvent.query.filter(CalendarEvent.id == event_id).first()
    if event is None or (assignee_id is not None and event.assignee_user_id != assignee_id):
        return None
    local = to_local(event.starts_at)
    return {"day": f"{WEEKDAYS[local.weekday()]}, {local.strftime('%d.%m.%Y')}", "time": local.strftime("%H:%M"), "email": "",
            "cancelled": event.status != "scheduled"}


def _ok_key(link) -> str:
    return "bl_ok_" + link.token_hash[:16]


def _label(start_utc) -> dict:
    local = to_local(start_utc)
    return {"value": local.strftime("%Y-%m-%dT%H:%M"), "time": local.strftime("%H:%M"),
            "day": f"{WEEKDAYS[local.weekday()]}, {local.strftime('%d.%m.%Y')}"}


def _grouped(times) -> "OrderedDict[str, list]":
    days: OrderedDict[str, list] = OrderedDict()
    for t in times:
        item = _label(t)
        days.setdefault(item["day"], []).append(item)
    return days


@public_booking_bp.get("/logo/<rev>.png")
def logo(rev):
    """Buerologo fuer Buchungsseite und Linkvorschau - oeffentlich, Adresse = Inhalts-Kennung."""
    from flask import abort

    from app.models.office_settings import OfficeSettings
    from app.tenancy import bypass_tenant_scope

    if len(rev) != 16 or any(ch not in "0123456789abcdef" for ch in rev):
        abort(404)
    with bypass_tenant_scope():
        record = OfficeSettings.query.filter(OfficeSettings.logo_rev == rev).first()
        data = record.logo_png if record is not None else None
    if not data:
        abort(404)
    response = make_response(data)
    response.headers["Content-Type"] = "image/png"
    response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return response


@public_booking_bp.route("/<token>", methods=["GET", "POST"])
def legacy(token):
    """Allgemeiner Buchungslink des Bueros (/termin/<adresse>) bzw. bereits verschickte persoenliche Links
    (/termin/<token>) bis zu ihrem Ablauf."""
    from app.services import office_booking as ob

    page = ob.find(token)
    if page is not None:
        return _office(page)
    moved = ob.find_alias(token)
    if moved is not None:
        # Fruehere Adresse (z. B. noch in der E-Mail-Signatur): auf die aktuelle Adresse weiterleiten.
        # 302 statt 301, damit Browser die Weiterleitung nicht dauerhaft speichern (Adresse kann wieder wechseln).
        target = url_for("public_booking.legacy", token=moved.slug)
        if request.query_string:
            target += "?" + request.query_string.decode("latin-1")
        response = redirect(target, 307 if request.method == "POST" else 302)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "same-origin"
        return response
    if request.method == "POST" or bl.find(token) is None:
        return _handle(token)
    response = redirect(url_for("public_booking.page", token=token), 301)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "same-origin"  # Flask-WTF prueft bei HTTPS den Referer
    return response


@public_booking_bp.route("/buchen/<token>", methods=["GET", "POST"])
def page(token):
    return _handle(token)


def _handle(token):
    link = bl.find(token)
    if link is None:
        return _notice("Link ungültig", "Dieser Buchungslink ist nicht gültig. Bitte wenden Sie sich an das Büro.", 404)
    with use_tenant_id(link.tenant_id):
        view = bl.public_view(link)
        confirmed = session.get(_ok_key(link))
        if bl.is_open(link):
            # Allgemeiner Link: Bestaetigung nur direkt nach der eigenen Buchung - wer die URL erneut oeffnet
            # (auch derselbe Browser), sieht wieder die aktuell freien Zeiten.
            if request.method == "GET" and request.args.get("gebucht"):
                when = (confirmed if request.args.get("gebucht") in ("1", confirmed and confirmed.get("ref")) and confirmed else None) \
                    or _confirmed_from_token(request.args.get("gebucht"), link.tenant_id, link.assignee_user_id)
                if when:
                    return _page("public_booking/confirmed.html", view=view, when=when,
                                 again_url=url_for("public_booking.page", token=token))
        elif confirmed and (request.method == "GET" or bl.status(link) == "used"):
            return _page("public_booking/confirmed.html", view=view, when=confirmed)
        state = bl.status(link)
        if state == "revoked" or state == "expired":
            return _notice("Link abgelaufen", "Dieser Buchungslink ist abgelaufen oder wurde zurückgezogen. Bitte wenden Sie sich an das Büro.", 410, view)
        if state == "used":
            return _notice("Bereits gebucht", "Über diesen Link wurde bereits ein Termin gebucht. Für Änderungen wenden Sie sich bitte an das Büro.", 200, view)
        error, contact = None, {}
        if request.method == "POST":
            form = request.form
            contact_input = {"name": form.get("name"), "phone": form.get("phone"), "email": form.get("email")}
            try:
                contact = bl.clean_contact(link, **contact_input)
                booked = bl.book(link.id, link.tenant_id, form.get("slot") or "", contact, form.get("submission"))
            except bl.LinkError as exc:
                if exc.code == "gone":
                    return _notice("Link abgelaufen", str(exc), 410, view)
                if exc.code == "used":
                    return _notice("Bereits gebucht", str(exc), 200, view)
                error, contact = str(exc), contact_input
            else:
                if booked.created:  # erst nach dem gespeicherten Termin; Doppelklick/Neuladen: created=False
                    _confirm_by_mail(link.tenant_id, booked.event_id, contact, link.title)
                local = to_local(booked.start)
                ref = _confirm_token(link.tenant_id, booked.event_id) if booked.event_id else "1"
                session[_ok_key(link)] = {"day": f"{WEEKDAYS[local.weekday()]}, {local.strftime('%d.%m.%Y')}", "time": local.strftime("%H:%M"),
                                          "email": (contact or {}).get("email") or "", "ref": ref}
                if bl.is_open(link):
                    return redirect(url_for("public_booking.page", token=token, gebucht=ref), 303)
                return redirect(url_for("public_booking.page", token=token), 303)
        free = bl.free_times(link)
        if not free:
            text = ("Derzeit sind keine freien Termine verfügbar. Bitte versuchen Sie es später erneut oder wenden Sie sich an das Büro."
                    if bl.is_open(link) else "Alle freigegebenen Zeiten sind inzwischen vergeben. Bitte wenden Sie sich an das Büro.")
            return _notice("Keine freien Zeiten", text, 200, view)
        return _page("public_booking/page.html", 409 if error else 200, view=view, days=_grouped(free), error=error,
                     contact=contact, selected=request.form.get("slot") if error else None, submission=secrets.token_urlsafe(16),
                     returning=bool(request.args.get("gebucht")) and not error)


# --- Allgemeiner Buchungslink des Bueros ------------------------------------------------------------


def _office_days(page):
    from app.services import office_booking as ob

    out = []
    for day, times in ob.days(page):
        out.append({"label": f"{WEEKDAYS[day.weekday()]}, {day.strftime('%d.%m.%Y')}", "items": [_label(t) for t in times]})
    return out


def _office(page):
    from app.services import office_booking as ob

    with use_tenant_id(page.tenant_id):
        view = ob.public_view(page)
        key = f"ob_ok_{page.id}"
        again_url = url_for("public_booking.legacy", token=page.slug)
        if request.method == "GET" and request.args.get("gebucht"):
            # Bestaetigung auch ohne Sitzungs-Cookie (E-Mail-App, anderer Browser, spaeter erneut geoeffnet):
            # die Adresse ist signiert. Die Sitzung liefert zusaetzlich die E-Mail-Adresse fuer den Hinweis.
            mine = session.get(key)
            when = (mine if mine and request.args.get("gebucht") in ("1", mine.get("ref")) else None) \
                or _confirmed_from_token(request.args.get("gebucht"), page.tenant_id, page.assignee_user_id)
            if when:
                return _page("public_booking/confirmed.html", view=view, when=when, again_url=again_url)
        if not ob.usable(page):
            return _notice("Online-Buchung nicht verfügbar", "Über diesen Link können derzeit keine Termine gebucht werden. Bitte wenden Sie sich direkt an das Büro.", 200, view)
        error, contact, selected = None, {}, None
        if request.method == "POST":
            form = request.form
            contact = {"name": form.get("name"), "phone": form.get("phone"), "email": form.get("email")}
            selected = form.get("slot") or ""
            try:
                cleaned = ob.clean_contact(**contact)
                booked = ob.book(page.id, page.tenant_id, selected, cleaned, form.get("submission"))
            except ob.BookingError as exc:
                error = str(exc)
                if exc.code == "taken":
                    selected = None  # Auswahl wurde aktualisiert - die alte Zeit gibt es nicht mehr
            else:
                if booked.created:
                    _confirm_by_mail(page.tenant_id, booked.event_id, cleaned, page.title)
                local = to_local(booked.start)
                ref = _confirm_token(page.tenant_id, booked.event_id) if booked.event_id else "1"
                session[key] = {"day": f"{WEEKDAYS[local.weekday()]}, {local.strftime('%d.%m.%Y')}", "time": local.strftime("%H:%M"),
                                "email": cleaned.get("email") or "", "ref": ref}
                return redirect(url_for("public_booking.legacy", token=page.slug, gebucht=ref), 303)
        days = _office_days(page)
        return _page("public_booking/office.html", 409 if error else 200, view=view, days=days, error=error, contact=contact,
                     selected=selected, submission=secrets.token_urlsafe(16), has_free=any(d["items"] for d in days),
                     returning=bool(request.args.get("gebucht")) and not error)
