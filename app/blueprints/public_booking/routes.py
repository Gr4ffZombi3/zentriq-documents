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
from datetime import timedelta

from flask import Blueprint, make_response, redirect, render_template, request, session, url_for

from app.extensions import db
from app.models import User
from app.services import booking_links as bl
from app.services import rate_limit
from app.services.timetracking.clock import to_local
from app.tenancy import use_tenant_id

public_booking_bp = Blueprint("public_booking", __name__, url_prefix="/termin")
WEEKDAYS = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]


BOOKING_LIMIT_MESSAGE = ("Von Ihrem Anschluss wurden in kurzer Zeit sehr viele Buchungsversuche gesendet. Bitte versuchen "
                         "Sie es später erneut oder wenden Sie sich direkt an das Büro.")


@public_booking_bp.before_request
def _limit_posts():
    """Schutz gegen massenhafte Buchungen/Spam: Absendeversuche je IP und Zeitfenster begrenzen (GET bleibt frei).
    Ausgefuellte Falle (Feld "website", fuer Menschen unsichtbar) wird ohne Wirkung abgewiesen."""
    if request.method != "POST":
        return None
    from flask import current_app

    cfg, ip = current_app.config, request.remote_addr or "-"
    if not (rate_limit.hit("booking-post-10m", ip, cfg.get("BOOKING_POSTS_PER_IP_PER_10MIN", 20), 600)
            and rate_limit.hit("booking-post-day", ip, cfg.get("BOOKING_POSTS_PER_IP_PER_DAY", 80), 86400)):
        current_app.logger.warning("security.booking_rate_limited endpoint=%s", request.endpoint)
        return _notice("Bitte später erneut versuchen", BOOKING_LIMIT_MESSAGE, 429)
    if request.form.get("website"):
        current_app.logger.warning("security.booking_honeypot endpoint=%s", request.endpoint)
        return _notice("Anfrage nicht möglich", "Die Anfrage konnte nicht verarbeitet werden.", 400)
    return None


def _booking_allowed() -> bool:
    from flask import current_app

    return rate_limit.peek("booking-ok-day", request.remote_addr or "-",
                           current_app.config.get("BOOKINGS_PER_IP_PER_DAY", 6), 86400)


def _count_booking() -> None:
    from flask import current_app

    rate_limit.hit("booking-ok-day", request.remote_addr or "-", current_app.config.get("BOOKINGS_PER_IP_PER_DAY", 6), 86400)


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
    from app.services.booking_concerns import MODES, concern_label

    local, end = to_local(event.starts_at), to_local(event.ends_at)
    mode = event.location_kind or ""
    # Bewusst ohne Telefonnummer, E-Mail und Themen: die Adresse kann weitergegeben werden.
    return {"day": f"{WEEKDAYS[local.weekday()]}, {local.strftime('%d.%m.%Y')}", "time": local.strftime("%H:%M"),
            "end": end.strftime("%H:%M"), "minutes": int((event.ends_at - event.starts_at).total_seconds() // 60),
            "concern": concern_label(event.booking_concern), "mode": MODES.get(mode) or ("Videotermin" if mode == "video" else ""),
            "mode_key": mode, "email": "", "phone": "", "cancelled": event.status != "scheduled"}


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
        if bl.is_open(link):
            return _flow(view, kind="link", ref=link, ok_key=_ok_key(link), again_url=url_for("public_booking.page", token=token),
                         self_url=url_for("public_booking.page", token=token))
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
                return redirect(url_for("public_booking.page", token=token), 303)
        free = bl.free_times(link)
        if not free:
            return _notice("Keine freien Zeiten", "Alle freigegebenen Zeiten sind inzwischen vergeben. Bitte wenden Sie sich an das Büro.", 200, view)
        return _page("public_booking/page.html", 409 if error else 200, view=view, days=_grouped(free), error=error,
                     contact=contact, selected=request.form.get("slot") if error else None, submission=secrets.token_urlsafe(16),
                     returning=bool(request.args.get("gebucht")) and not error)


# --- Allgemeiner Buchungslink des Bueros ------------------------------------------------------------


def _day_items(day_times) -> list[dict]:
    return [{"label": f"{WEEKDAYS[day.weekday()]}, {day.strftime('%d.%m.%Y')}", "iso": day.isoformat(), "wd": day.isoweekday(),
             "num": day.day, "month": day.month, "short": f"{WEEKDAYS[day.weekday()][:2]}, {day.strftime('%d.%m.')}",
             "items": [_label(t) for t in times]} for day, times in day_times]


def _durations(kind: str, ref) -> dict[int, list[dict]]:
    """Freie Zeiten je moeglicher Dauer (30/45/60) - je Dauer muss die gesamte Zeitspanne frei sein.
    Ein Durchgang, Kalendertermine werden nur einmal geladen."""
    from app.services import booking_concerns as bc
    from app.services import office_booking as ob
    from app.services.availability import bookable_days_multi, settings

    s = settings()
    if kind == "office":
        assignee = db.session.get(User, ref.assignee_user_id) if ref.assignee_user_id else None
        horizon = min(int(ref.horizon_days or 21), ob.MAX_HORIZON)
    else:
        assignee = ref.assignee
        horizon = int(s.horizon_days or 14) if s else 14
    if assignee is None:
        return {m: [] for m in bc.DURATIONS}
    found = bookable_days_multi(assignee, bc.DURATIONS, horizon, s=s)
    return {m: _day_items(found[m]) for m in bc.DURATIONS}


def _fixed_mode(kind: str, ref) -> str | None:
    """Allgemeiner Link mit fest vorgegebener Terminart (z. B. nur Telefon) - sonst waehlt der Kunde."""
    if kind == "link" and (ref.location_kind or "") in ("telefon", "vor_ort", "video"):
        return ref.location_kind
    return None


def _flow(view: dict, *, kind: str, ref, ok_key: str, again_url: str, self_url: str):
    """Neuer Ablauf (Buero-Link und allgemeine Buchungslinks): Anliegen -> Dauer -> Terminart -> Tag/Uhrzeit ->
    Kontakt -> Zusammenfassung. Alle Angaben werden serverseitig erneut geprueft (booking_concerns.parse_request),
    die Buchung prueft unter der Kalendersperre die gesamte Zeitspanne."""
    from app.services import booking_concerns as bc
    from app.services import office_booking as ob

    tenant_id = ref.tenant_id
    if request.method == "GET" and request.args.get("gebucht"):
        # Bestaetigung auch ohne Sitzungs-Cookie (E-Mail-App, anderer Browser, spaeter erneut geoeffnet): die Adresse
        # ist signiert. Die Sitzung liefert zusaetzlich Kontakt-/Themenangaben fuer die eigene Ansicht.
        mine = session.get(ok_key)
        when = (mine if mine and request.args.get("gebucht") in ("1", mine.get("ref")) else None) \
            or _confirmed_from_token(request.args.get("gebucht"), tenant_id, ref.assignee_user_id)
        if when:
            return _page("public_booking/confirmed.html", view=view, when=when, again_url=again_url)
    if kind == "office" and not ob.usable(ref):
        return _notice("Online-Buchung nicht verfügbar", "Über diesen Link können derzeit keine Termine gebucht werden. Bitte wenden Sie sich direkt an das Büro.", 200, view)
    fixed_mode = _fixed_mode(kind, ref)
    needs_contact = view.get("needs_contact", True)
    form = request.form if request.method == "POST" else {}
    error, error_field, selected = None, None, None
    if request.method == "POST":
        selected = form.get("slot") or ""
        if not _booking_allowed():
            return _notice("Bitte später erneut versuchen", BOOKING_LIMIT_MESSAGE, 429, view)
        try:
            req = bc.parse_request(form, fixed_mode=fixed_mode, needs_contact=needs_contact)
            if kind == "office":
                booked = ob.book(ref.id, tenant_id, selected, req, form.get("submission"))
            else:
                booked = bl.book(ref.id, tenant_id, selected, {}, form.get("submission"), req=req)
        except bc.RequestError as exc:
            error, error_field = str(exc), exc.field
        except (ob.BookingError, bl.LinkError) as exc:
            if exc.code == "gone":
                return _notice("Online-Buchung nicht verfügbar", str(exc), 410, view)
            error, error_field = str(exc), "slot"
            if exc.code == "taken":
                selected = None  # Auswahl wurde aktualisiert - die alte Zeit gibt es nicht mehr
        else:
            if booked.created:
                _count_booking()
                _confirm_by_mail(tenant_id, booked.event_id, req.contact, req.concern_label)
            start, end = to_local(booked.start), to_local(booked.start + timedelta(minutes=req.minutes))
            confirm_ref = _confirm_token(tenant_id, booked.event_id) if booked.event_id else "1"
            session[ok_key] = {"ref": confirm_ref,
                "day": f"{WEEKDAYS[start.weekday()]}, {start.strftime('%d.%m.%Y')}", "time": start.strftime("%H:%M"),
                "end": end.strftime("%H:%M"), "minutes": req.minutes, "concern": req.concern_label, "topics": req.topics,
                "mode": bc.MODES.get(req.mode) or ("Videotermin" if req.mode == "video" else ""), "mode_key": req.mode,
                "phone": req.contact.get("phone") or "", "email": req.contact.get("email") or "",
            }
            return redirect(self_url + "?gebucht=" + confirm_ref, 303)
    durations = _durations(kind, ref)
    return _page("public_booking/flow.html", 409 if error else 200, view=view, durations=durations,
                 has_free=any(d["items"] for days in durations.values() for d in days), concerns=bc.CONCERNS, modes=bc.MODES,
                 fixed_mode=fixed_mode, needs_contact=needs_contact, form=form, error=error, error_field=error_field,
                 selected=selected, submission=secrets.token_urlsafe(16), returning=bool(request.args.get("gebucht")) and not error)


def _office(page):
    from app.services import office_booking as ob

    with use_tenant_id(page.tenant_id):
        view = ob.public_view(page)
        url = url_for("public_booking.legacy", token=page.slug)
        return _flow(view, kind="office", ref=page, ok_key=f"ob_ok_{page.id}", again_url=url, self_url=url)
