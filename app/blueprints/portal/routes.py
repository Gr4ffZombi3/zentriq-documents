"""Startseite: "/" leitet rollenabhaengig weiter; /uebersicht ist die persoenliche Uebersicht
fuer Buero-Rollen (SUPER_ADMIN erreicht sie nicht - Rollen-Hook in app/auth/permissions.py)."""

from datetime import time, timedelta

from flask import Blueprint, abort, current_app, redirect, render_template, url_for
from flask_login import current_user, login_required

from app.models import CorrectionRequestStatus, TimeCorrectionRequest, User
from app.navigation import home_endpoint_for
from app.services import leipziger_todo, welcome
from app.services.timetracking import service as time_service
from app.services.timetracking.calc import week_bounds
from app.services.timetracking.clock import local_today, to_local, utcnow_naive
from app.services.user_admin import office_members_query
from app.utils.vermittlernummer import vermittlernummer_key

portal_bp = Blueprint("portal", __name__)


@portal_bp.route("/")
def home():
    if current_user.is_authenticated:
        return redirect(url_for(home_endpoint_for(current_user)))
    # Erster Desktop-Besuch: Willkommensseite; bekannter Browser und Handy: wie bisher Anmeldung.
    if welcome.should_show_welcome():
        return render_template("auth/welcome.html")
    return current_app.login_manager.unauthorized()


AGENDA_LIMIT = 8
CALLBACK_PREVIEW = 5


def _today_agenda(today, now) -> dict:
    """Termine von heute fuer die Startseite: Mitarbeiter sehen ihre eigenen, Buero-Admins alle des Bueros.
    Ohne Termine heute: der naechste Termin als Ausblick. Eine Abfrage je Teil, keine Kalenderdaten fremder Bueros
    (Mandantenfilter)."""
    from app.services import calendar as cal
    from app.services.timetracking.clock import local_to_utc_naive

    start = local_to_utc_naive(today, time.min)
    end = start + timedelta(days=1)
    mine_only = not current_user.is_office_admin
    events = cal.events_between(start, end, assignee_ids=[current_user.id] if mine_only else None, include_cancelled=False)
    items = []
    for event in events:
        local_start, local_end = to_local(event.starts_at), to_local(event.ends_at)
        items.append({
            "id": event.id,
            "time": local_start.strftime("%H:%M"),
            "end": local_end.strftime("%H:%M"),
            "title": event.title,
            "customer": {"id": event.customer.id, "name": event.customer.name} if event.customer is not None else None,
            "assignee": None if mine_only else cal.member_name(event.assignee),
            "location": cal.LOCATION_KINDS.get(event.location_kind or ""),
            "past": event.ends_at <= now,
            "current": event.starts_at <= now < event.ends_at,
        })
    upcoming = None
    if not items:
        nxt = cal.upcoming(limit=1, assignee_id=current_user.id if mine_only else None)
        if nxt:
            ev_start = to_local(nxt[0].starts_at)
            upcoming = {"title": nxt[0].title, "day": ev_start.date(), "time": ev_start.strftime("%H:%M")}
    remaining = sum(1 for item in items if not item["past"])
    return {"events": items[:AGENDA_LIMIT], "more": max(0, len(items) - AGENDA_LIMIT), "total": len(items),
            "remaining": remaining, "mine_only": mine_only, "upcoming": upcoming}


def _open_callbacks():
    from app.services import customer_notes

    return customer_notes.open_callbacks(limit=CALLBACK_PREVIEW), customer_notes.open_callback_count()


def _greeting(now) -> str:
    hour = to_local(now).hour
    if hour < 11:
        return "Guten Morgen"
    if hour < 18:
        return "Guten Tag"
    return "Guten Abend"


def _first_name(user) -> str:
    """Vorname aus dem Anzeigenamen - nie aus E-Mail-Adresse oder technischem Benutzernamen.
    Ohne verwertbaren Namen lautet die Begruessung nur "Guten Abend"."""
    profile = user.employee_profile
    name = (profile.display_name or "").strip() if profile is not None else ""
    if not name or "@" in name:
        return ""
    return name.split()[0]


@portal_bp.get("/uebersicht")
@login_required
def overview():
    if current_user.is_super_admin:
        abort(403)
    now = utcnow_naive()
    today = local_today(now)
    own_key = vermittlernummer_key(current_user.vermittlernummer)

    state = time_service.get_stamp_state(current_user.id, now)
    week = time_service.summarize_user_period(current_user, *week_bounds(today), now=now)
    today_summary = next(item for item in week.days if item.day == today)

    documents = leipziger_todo.list_documents()
    entries = leipziger_todo.load_entries(documents[0]) if documents else []
    own_todo = sum(1 for e in leipziger_todo.visible_entries(entries, own_key, all_brokers=False) if e.is_todo)

    # Buero-Admins: eine kompakte Zeile zum Buero - keine Statistiken, kein Aktivitaeten-Feed.
    office = None
    if current_user.is_office_admin:
        members = office_members_query().filter(User.is_active.is_(True)).all()
        rows = time_service.build_team_overview(members, now)
        office = {
            "todo_total": sum(1 for e in entries if e.is_todo),
            "members": len(members),
            "present": sum(1 for row in rows if row.state == "in"),
            "on_break": sum(1 for row in rows if row.state == "break"),
            "pending_requests": TimeCorrectionRequest.query.filter_by(status=CorrectionRequestStatus.PENDING).count(),
        }

    agenda = _today_agenda(today, now)
    callbacks, callback_total = _open_callbacks()

    return render_template(
        "portal/overview.html",
        agenda=agenda,
        callbacks=callbacks,
        callback_total=callback_total,
        greeting=_greeting(now),
        first_name=_first_name(current_user),
        today=today,
        own_todo=own_todo,
        has_own_number=own_key is not None,
        has_list=bool(documents),
        state=state,
        today_summary=today_summary,
        office=office,
    )
