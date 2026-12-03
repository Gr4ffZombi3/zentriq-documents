"""Rollenbasierte Zugriffskontrolle (serverseitig, nicht nur im Menue).

Default-Deny je Rolle: EMPLOYEE und SUPER_ADMIN erreichen ausschliesslich die unten
freigegebenen Blueprints/Endpunkte. Jeder andere Endpunkt - auch per direkter URL, HTMX-
oder JSON-Aufruf - endet mit 403. Neue Blueprints sind damit automatisch nur fuer
OFFICE_ADMINs erreichbar, solange sie hier nicht ausdruecklich freigegeben werden.

- Alle Rollen: ZentriqAI-Chat (eigene Gespraeche).
- EMPLOYEE: Uebersicht, eigene Zeiterfassung, eigene Eintraege der Leipziger Liste, Memo,
  globale Suche (nur eigene Vorgaenge), KI-Assistent, Werkzeuge, eigenes Konto.
- OFFICE_ADMIN: alle Fachbereiche des eigenen Mandanten (Mandantentrennung: app/tenancy.py),
  aber nie die Plattformverwaltung.
- SUPER_ADMIN: ausschliesslich Plattformverwaltung (Bueros, Benutzer), ZentriqAI und eigenes Konto -
  KEINE fachlichen Buerodaten (Leipziger Liste, Memo, Zeiterfassung, Dokumente ...).
"""

from functools import wraps

from flask import abort, current_app, redirect, request, url_for
from flask_login import current_user

# Fuer jeden angemeldeten Benutzer erreichbar (Anmeldung, eigenes Konto, 2FA-Einrichtung).
# "pwa": Manifest, Service Worker und Offline-Seite (ohne Benutzerdaten).
# "public_booking": Kunden-Buchungsseite (Token-Link, ohne Anmeldung) - auch angemeldet erreichbar.
COMMON_ALLOWED_BLUEPRINTS = frozenset({"auth", "pwa", "public_booking"})
COMMON_ALLOWED_ENDPOINTS = frozenset(
    {
        "static",
        "favicon",
        "csp_report",
        "portal.home",
        "settings.index",
        "settings.profile",
        "settings.security",
        "settings.revoke_other_sessions",
    }
)

# Blueprints, die Mitarbeiter vollstaendig erreichen duerfen (Admin-Unterseiten der
# Zeiterfassung sind dort zusaetzlich per @admin_required abgesichert).
# "intake": Universal-Upload (Mitarbeiter: nur Sprachnachrichten, Listen-Import bleibt
# ueber /upload Buero-Admins vorbehalten).
# "assistant": KI-Assistent - sendet nur den vom Benutzer eingegebenen Text, speichert nichts.
# "tools": Werkzeuge (Dokument anonymisieren laeuft lokal, speichert und uebertraegt nichts).
# "zentriq": ZentriqAI-Chat (eigene Gespraeche; Werkzeuge pruefen die Rechte je Endpunkt erneut).
#   Dazu gehoeren die gemeinsamen Kundennotizen/offenen Rueckrufe des Bueros (/zentriq/api/kunden,
#   /zentriq/api/rueckrufe) - ohne Kundenliste/-akte freizugeben; SUPER_ADMIN dort gesperrt.
# calendar/huk: die Views pruefen zusaetzlich selbst auf Buero-Mitgliedschaft.
# "rechner": Status des eigenen Rechners (Hybrid-KI) und eigene Auftraege; Zugaenge nur Buero-Admin.
# "workspace": Schnellsuche, eigene Entwuerfe/Ansichten/Startansicht, "Was ist neu?" (nur eigene
#   Daten; Pflege der Buero-Eintraege per @admin_required).
EMPLOYEE_ALLOWED_BLUEPRINTS = frozenset(
    {"timetracking", "intake", "assistant", "tools", "zentriq", "calendar", "huk", "settlements", "workspace", "rechner"}
)
# "leipziger.index" zeigt Mitarbeitern ausschliesslich die ueber ihre eigene Vermittlernummer
# zugeordneten Vorgaenge. Memo (dashboard.*) speichert ein Transkript nur bei Zuordnung zu einem
# Kunden; Kundenabgleich und -anlage bleiben im eigenen Mandanten.
EMPLOYEE_ALLOWED_ENDPOINTS = frozenset(
    {
        "portal.overview",
        "leipziger.index",
        "dashboard.index",
        "dashboard.transcribe",
        "dashboard.transcription_status",
        "dashboard.upload_diagnosis",
        "dashboard.match",
        # Memo einem Kunden zuordnen bzw. daraus anlegen (nur eigenes Buero, ohne Kundenakte).
        "dashboard.assign",
        "dashboard.create_customer",
        # Globale Suche: Mitarbeiter finden nur Vorgaenge ihrer eigenen Vermittlernummer
        # (app/services/global_search.py).
        "search.search",
        # Kundenakten des eigenen Bueros LESEN (Liste und Akte; Tenant-Filter -> fremdes Buero 404).
        # Bearbeiten bleibt bei customer_create.can_edit, Dubletten/Zusammenfuehren bei @admin_required.
        "customers.list_customers",
        "customers.detail",
        # Kunde anlegen (Maske) - wie im Assistenten fuer alle Buero-Mitglieder.
        "customers.new",
        "customers.new_detect",
        "customers.new_check",
    }
)

# "zentriq": ZentriqAI-Chat (ohne Buero-Werkzeuge - der SUPER_ADMIN hat keine Buerodaten).
# "zentriq_admin": KI-Anbieter, Modelle, Kostengrenzen.
SUPER_ADMIN_ALLOWED_BLUEPRINTS = frozenset({"platform", "zentriq", "zentriq_admin"})
SUPER_ADMIN_ALLOWED_ENDPOINTS = frozenset()

# Nur fuer SUPER_ADMIN - auch ein OFFICE_ADMIN erreicht diese nie.
SUPER_ADMIN_ONLY_BLUEPRINTS = frozenset({"platform", "zentriq_admin"})

# Waehrend die 2FA-Einrichtung erzwungen wird, sind nur diese Endpunkte erreichbar.
TWO_FACTOR_SETUP_ENDPOINTS = frozenset(
    {"static", "favicon", "settings.security", "auth.logout", "pwa.manifest", "pwa.service_worker", "pwa.offline"}
)


def _is_common(endpoint: str | None, blueprint: str | None) -> bool:
    return blueprint in COMMON_ALLOWED_BLUEPRINTS or endpoint in COMMON_ALLOWED_ENDPOINTS


def is_endpoint_allowed_for_employee(endpoint: str | None, blueprint: str | None) -> bool:
    if endpoint is None:
        # Kein Routing-Treffer -> Flask liefert ohnehin 404.
        return True
    return (
        _is_common(endpoint, blueprint)
        or blueprint in EMPLOYEE_ALLOWED_BLUEPRINTS
        or endpoint in EMPLOYEE_ALLOWED_ENDPOINTS
    )


def is_endpoint_allowed_for_super_admin(endpoint: str | None, blueprint: str | None) -> bool:
    if endpoint is None:
        return True
    return (
        _is_common(endpoint, blueprint)
        or blueprint in SUPER_ADMIN_ALLOWED_BLUEPRINTS
        or endpoint in SUPER_ADMIN_ALLOWED_ENDPOINTS
    )


def is_endpoint_allowed_for_office_admin(endpoint: str | None, blueprint: str | None) -> bool:
    if endpoint is None:
        return True
    return blueprint not in SUPER_ADMIN_ONLY_BLUEPRINTS


def is_endpoint_allowed(user, endpoint: str | None, blueprint: str | None) -> bool:
    if user.is_super_admin:
        return is_endpoint_allowed_for_super_admin(endpoint, blueprint)
    if user.is_office_admin:
        return is_endpoint_allowed_for_office_admin(endpoint, blueprint)
    if user.is_employee:
        return is_endpoint_allowed_for_employee(endpoint, blueprint)
    return False


def enforce_role_access():
    """before_request-Hook: erzwingt 2FA-Einrichtung und die Bereichsfreigaben je Rolle."""
    if not current_user.is_authenticated:
        return None
    endpoint = request.endpoint
    if (
        current_app.config.get("TWO_FACTOR_ENFORCED")
        and not current_user.two_factor_enabled
        and endpoint is not None
        and endpoint not in TWO_FACTOR_SETUP_ENDPOINTS
    ):
        if request.method == "GET" and not request.headers.get("HX-Request"):
            return redirect(url_for("settings.security"))
        abort(403)
    if not is_endpoint_allowed(current_user, endpoint, request.blueprint):
        abort(403)
    return None


def admin_required(view):
    """Explizite Absicherung einzelner Buero-Admin-Views (z. B. innerhalb der Zeiterfassung,
    die Mitarbeitern grundsaetzlich offensteht). SUPER_ADMIN ist hier bewusst ausgeschlossen."""

    @wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user.is_authenticated:
            abort(401)
        if not current_user.is_office_admin:
            abort(403)
        return view(*args, **kwargs)

    return wrapped


office_admin_required = admin_required


def super_admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user.is_authenticated:
            abort(401)
        if not current_user.is_super_admin:
            abort(403)
        return view(*args, **kwargs)

    return wrapped
