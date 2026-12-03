import logging
import secrets
import time
from datetime import datetime, timedelta, timezone

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    g,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_login import current_user, login_required, login_user, logout_user
from flask_wtf.csrf import generate_csrf

from app.auth.forms import AccessRequestForm, ForgotPasswordForm, LoginForm, ResetPasswordForm, TwoFactorForm
from app.extensions import db
from app.models import AccessRequest, User
from app.models.audit_log import AuditEventType, AuditLog
from app.services import idempotency, rate_limit, trusted_browsers, user_sessions, welcome, workspace
from app.services import two_factor as two_factor_service
from app.services.account_state import account_login_block_reason
from app.services.audit import log_audit_event
from app.services.password_reset import (
    is_ip_reset_rate_limited,
    is_password_reset_available,
    is_reset_rate_limited,
    missing_reset_settings,
    verify_reset_token,
)
from app.services.system_errors import record_system_error
from app.services.user_admin import find_user_by_vermittlernummer
from app.tasks.auth_tasks import send_password_reset_email
from app.tenancy import bypass_tenant_scope, set_current_tenant_id, use_tenant_id

logger = logging.getLogger(__name__)

auth_bp = Blueprint("auth", __name__, url_prefix="/auth")

PENDING_2FA_KEY = "_pending_2fa"

BLOCKED_LOGIN_MESSAGES = {
    "inactive": "Dieses Konto ist deaktiviert.",
    "deleted": "Dieses Konto ist deaktiviert.",
    "tenant_suspended": "Dieses Büro ist deaktiviert. Bitte wenden Sie sich an den Betreiber.",
}

RESET_REQUESTED_MESSAGE = (
    "Wenn für diese E-Mail-Adresse ein Konto existiert, wurde eine Nachricht zum "
    "Zurücksetzen des Passworts versendet."
)


def _is_login_rate_limited() -> bool:
    """Brute-Force-Schutz pro Client-IP anhand der fehlgeschlagenen Anmeldungen."""
    window = timedelta(minutes=current_app.config["LOGIN_FAILURE_WINDOW_MINUTES"])
    since = datetime.now(timezone.utc) - window
    failures = AuditLog.query.filter(
        AuditLog.ip_address == request.remote_addr,
        AuditLog.event_type.in_((AuditEventType.LOGIN_FAILED, AuditEventType.TWO_FACTOR_FAILED)),
        AuditLog.created_at >= since,
    ).count()
    return failures >= current_app.config["LOGIN_MAX_FAILURES_PER_IP"]


security_log = logging.getLogger("zentriq.security")


def _login_alerts(user: User) -> list[str]:
    """Auffaelligkeiten einer erfolgreichen Anmeldung (fuer Audit-Log und Sicherheitslog, ohne Inhalte):
    - after_failures: zuvor mehrere Fehlversuche fuer dieses Konto im Zeitfenster,
    - new_ip_admin: Admin-Konto meldet sich von einer IP an, die in 30 Tagen nicht vorkam."""
    alerts = []
    now = datetime.now(timezone.utc)
    window = now - timedelta(minutes=current_app.config["LOGIN_FAILURE_WINDOW_MINUTES"])
    failures = AuditLog.query.filter(
        AuditLog.event_type.in_((AuditEventType.LOGIN_FAILED, AuditEventType.TWO_FACTOR_FAILED)),
        AuditLog.created_at >= window,
        (AuditLog.actor_user_id == user.id) | (db.func.lower(AuditLog.actor_email_snapshot) == (user.email or "").lower()),
    ).count()
    if failures >= 5:
        alerts.append("after_failures")
    if user.is_office_admin or user.is_super_admin:
        seen = AuditLog.query.filter(
            AuditLog.event_type == AuditEventType.LOGIN_SUCCESS, AuditLog.actor_user_id == user.id,
            AuditLog.created_at >= now - timedelta(days=30),
        )
        if seen.count() and not seen.filter(AuditLog.ip_address == request.remote_addr).count():
            alerts.append("new_ip_admin")
    return alerts


_DUMMY_HASH: list[str] = []


def _dummy_password_check(password: str) -> bool:
    from werkzeug.security import check_password_hash, generate_password_hash

    if not _DUMMY_HASH:
        _DUMMY_HASH.append(generate_password_hash(secrets.token_urlsafe(16), method="scrypt"))
    check_password_hash(_DUMMY_HASH[0], password or "")
    return False


def _complete_login(user: User, details: dict | None = None):
    session.pop(PENDING_2FA_KEY, None)
    set_current_tenant_id(user.tenant_id)
    # Gleitende Sitzung (PERMANENT_SESSION_LIFETIME seit der letzten Anfrage) statt eines
    # Cookies, das beim Schliessen des Browsers/der App verfaellt - sonst verlangt jeder
    # Neustart des Browsers am selben Arbeitstag erneut Passwort und 2FA.
    session.permanent = True
    login_user(user)
    user_sessions.start_session(user)
    user.last_login_at = datetime.now(timezone.utc)
    # Erster erfolgreicher Login des Kalendertags: Tagesbegruessung faellig (app/services/workspace.py).
    workspace.record_login(user)
    db.session.commit()
    alerts = _login_alerts(user)
    if alerts:
        details = {**(details or {}), "alerts": alerts}
        security_log.warning("security.alert login user_id=%s tenant_id=%s alerts=%s", user.id, user.tenant_id, ",".join(alerts))
    log_audit_event(AuditEventType.LOGIN_SUCCESS, tenant_id=user.tenant_id, user=user, details=details)
    # Direkt zur Startseite der Rolle (vorher Umweg ueber "/" = eine Weiterleitung mehr pro Login).
    from app.navigation import home_endpoint_for

    return redirect(url_for(home_endpoint_for(user)))


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("portal.home"))

    form = LoginForm()
    if form.validate_on_submit():
        login_type = form.login_type.data
        identifier = form.identifier.data.strip()

        if _is_login_rate_limited():
            security_log.warning("security.alert login_rate_limited_ip")
            flash("Zu viele fehlgeschlagene Anmeldeversuche. Bitte versuchen Sie es später erneut.", "error")
            return render_template("auth/login.html", form=form), 429

        with bypass_tenant_scope():
            if login_type == "vermittlernummer":
                user = find_user_by_vermittlernummer(identifier)
            else:
                user = User.query.filter_by(email=identifier.lower()).first()

        account_key = f"{login_type}:{identifier.lower()}"
        if not rate_limit.peek("login-account", account_key, current_app.config["LOGIN_MAX_FAILURES_PER_ACCOUNT"],
                               current_app.config["LOGIN_FAILURE_WINDOW_MINUTES"] * 60):
            log_audit_event(AuditEventType.LOGIN_FAILED, actor_email=identifier if login_type == "email" else None,
                            details={"reason": "account_throttled", "login_type": login_type})
            flash("Zu viele fehlgeschlagene Anmeldeversuche. Bitte versuchen Sie es später erneut.", "error")
            return render_template("auth/login.html", form=form), 429

        # Gleiche Rechenzeit mit und ohne existierendes Konto (sonst verraet die Antwortzeit, ob es die
        # Adresse/Vermittlernummer gibt).
        password_ok = user.check_password(form.password.data) if user is not None else _dummy_password_check(form.password.data)
        if user is None or not password_ok:
            rate_limit.hit("login-account", account_key, current_app.config["LOGIN_MAX_FAILURES_PER_ACCOUNT"],
                           current_app.config["LOGIN_FAILURE_WINDOW_MINUTES"] * 60)
            log_audit_event(
                AuditEventType.LOGIN_FAILED,
                actor_email=identifier if login_type == "email" else None,
                details={"reason": "invalid_credentials", "login_type": login_type},
            )
            flash("Anmeldedaten sind falsch.", "error")
            return render_template("auth/login.html", form=form)

        block_reason = account_login_block_reason(user)
        if block_reason is not None:
            log_audit_event(
                AuditEventType.LOGIN_FAILED, tenant_id=user.tenant_id, user=user, details={"reason": block_reason}
            )
            flash(BLOCKED_LOGIN_MESSAGES[block_reason], "error")
            return render_template("auth/login.html", form=form)

        if user.two_factor_enabled:
            # Vertrauter Browser (gueltiges, nicht widerrufenes Token dieses Benutzers): kein
            # erneuter Code. Gesperrte 2FA (zu viele Fehlversuche) wird nie uebersprungen.
            with use_tenant_id(user.tenant_id):
                trusted = None if two_factor_service.is_locked(user) else trusted_browsers.trusted_record(user)
                if trusted is not None:
                    trusted_browsers.mark_used(trusted)
                    return _complete_login(user, details={"two_factor": "trusted_browser"})
            # Passwort korrekt, aber noch NICHT angemeldet: erst nach gueltigem zweiten Faktor.
            session[PENDING_2FA_KEY] = {"uid": user.id, "v": user.auth_version or 0, "ts": int(time.time())}
            return redirect(url_for("auth.two_factor"))

        return _complete_login(user)

    return render_template("auth/login.html", form=form)


def _pending_two_factor_user() -> User | None:
    pending = session.get(PENDING_2FA_KEY)
    if not isinstance(pending, dict):
        return None
    max_age = current_app.config["TWO_FACTOR_PENDING_MAX_AGE_SECONDS"]
    if not isinstance(pending.get("ts"), int) or time.time() - pending["ts"] > max_age:
        session.pop(PENDING_2FA_KEY, None)
        return None
    with bypass_tenant_scope():
        user = db.session.get(User, pending.get("uid"))
        if user is None or (user.auth_version or 0) != pending.get("v") or not user.two_factor_enabled:
            session.pop(PENDING_2FA_KEY, None)
            return None
        if account_login_block_reason(user) is not None:
            session.pop(PENDING_2FA_KEY, None)
            return None
    return user


@auth_bp.route("/2fa", methods=["GET", "POST"])
def two_factor():
    if current_user.is_authenticated:
        return redirect(url_for("portal.home"))
    user = _pending_two_factor_user()
    if user is None:
        flash("Bitte melde dich erneut an.", "error")
        return redirect(url_for("auth.login"))

    form = TwoFactorForm()
    if form.validate_on_submit():
        with use_tenant_id(user.tenant_id):
            if two_factor_service.is_locked(user):
                flash("Zu viele ungültige Codes. Bitte versuche es später erneut.", "error")
                return render_template("auth/two_factor.html", form=form), 429
            if two_factor_service.verify_second_factor(user, form.code.data, "login"):
                trust = bool(form.trust_browser.data)
                response = make_response(_complete_login(user, details={"two_factor": True, "trust_browser": trust}))
                if trust:
                    trusted_browsers.trust_this_browser(user, response)
                return response
        flash("Der Code ist ungültig.", "error")

    return render_template("auth/two_factor.html", form=form, trust_days=trusted_browsers.trust_days())


@auth_bp.after_app_request
def _mark_known_browser(response):
    """Browser als bekannt markieren (nur fuer die Startseite, app/services/welcome.py): wer die
    Anmeldung oeffnet oder angemeldet ist, landet beim naechsten Aufruf von "/" nicht mehr auf
    der Willkommensseite.

    Nur den bereits geladenen Benutzer (g._login_user) ansehen, nie current_user: das wuerde hier
    den User-Loader ausserhalb des Mandanten-Kontexts ausloesen (z. B. nach der 2FA-Anmeldung ->
    MissingTenantContextError -> HTTP 500)."""
    user = g.get("_login_user")
    if request.endpoint in ("auth.login", "auth.two_factor") or (user is not None and user.is_authenticated):
        welcome.mark_browser(response)
    return response


ACCESS_REQUEST_TITLES = {"buero": "Neues Büro einrichten", "demo": "Demo anfragen"}
ACCESS_REQUESTS_PER_IP_PER_HOUR = 5


@auth_bp.route("/anfrage/<any(buero, demo):kind>", methods=["GET", "POST"])
def access_request(kind):
    """Anfrage fuer ein neues Buero bzw. eine Demo. Es gibt keine Selbstregistrierung und keine
    oeffentliche Demo; die Anfrage landet unter Plattform -> Anfragen (nur SUPER_ADMIN)."""
    form = AccessRequestForm()
    if form.validate_on_submit():
        since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
        recent = AccessRequest.query.filter(
            AccessRequest.ip_address == request.remote_addr, AccessRequest.created_at >= since
        ).count()
        if recent >= ACCESS_REQUESTS_PER_IP_PER_HOUR:
            flash("Es wurden bereits mehrere Anfragen gesendet. Bitte versuchen Sie es später erneut.", "error")
            return render_template("auth/access_request.html", form=form, kind=kind, title=ACCESS_REQUEST_TITLES[kind]), 429
        if not form.website.data:
            db.session.add(
                AccessRequest(
                    kind=kind,
                    office_name=form.office_name.data,
                    contact_name=form.contact_name.data,
                    email=form.email.data.lower(),
                    phone=form.phone.data or None,
                    message=form.message.data or None,
                    ip_address=request.remote_addr,
                )
            )
            db.session.commit()
        return redirect(url_for("auth.access_request", kind=kind, gesendet=1))
    return render_template(
        "auth/access_request.html",
        form=form,
        kind=kind,
        title=ACCESS_REQUEST_TITLES[kind],
        sent=request.method == "GET" and request.args.get("gesendet") == "1",
    )


@auth_bp.app_context_processor
def _inject_password_reset_available():
    return {"password_reset_available": is_password_reset_available()}


@auth_bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if current_user.is_authenticated:
        return redirect(url_for("portal.home"))

    form = ForgotPasswordForm()
    if request.method == "GET" and not form.email.data:
        # Vom Login uebernommene Adresse vorbelegen (nur Anzeige, keine Pruefung).
        form.email.data = (request.args.get("email") or "").strip()[:255]
    if form.validate_on_submit():
        if not is_password_reset_available():
            # Einstieg bleibt sichtbar; ohne SMTP_HOST/MAIL_FROM/PUBLIC_URL wird nichts versendet.
            # Antwort identisch zum Normalfall, damit sich keine Konten ermitteln lassen.
            missing = ", ".join(missing_reset_settings())
            logger.error(
                "Passwort-Reset angefordert, aber Mailversand ist nicht konfiguriert - nichts versendet. "
                "Fehlende Einstellungen: %s",
                missing,
            )
            record_system_error("mail", "Reset-Mail nicht konfiguriert", location=f"Passwort vergessen ({missing})")
            flash(RESET_REQUESTED_MESSAGE, "success")
            return redirect(url_for("auth.login"))
        email = form.email.data.lower().strip()
        with bypass_tenant_scope():
            user = User.query.filter_by(email=email).first()

        # Antwort ist fuer existierende, unbekannte, deaktivierte und gedrosselte Konten
        # identisch, damit sich keine Konten per Reset-Formular ermitteln lassen.
        if is_ip_reset_rate_limited(request.remote_addr):
            logger.warning("Passwort-Reset fuer IP %s gedrosselt.", request.remote_addr)
        elif user is None or account_login_block_reason(user) is not None:
            # Auch unbekannte Adressen zaehlen fuer die IP-Drosselung (ohne Kontobezug).
            log_audit_event(AuditEventType.PASSWORD_RESET_REQUESTED, details={"matched": False})
        elif not user.two_factor_enabled:
            # Reset per E-Mail nur mit eingerichteter 2FA - die Identitaet muss zusaetzlich
            # bestaetigt werden koennen. Kein Versand, aber identische Antwort.
            logger.warning("Passwort-Reset fuer User %s nicht versendet: keine 2FA eingerichtet.", user.id)
            with use_tenant_id(user.tenant_id):
                log_audit_event(
                    AuditEventType.PASSWORD_RESET_REQUESTED,
                    tenant_id=user.tenant_id,
                    user=user,
                    details={"sent": False, "reason": "two_factor_missing"},
                )
        elif not is_reset_rate_limited(user):
            user_id, tenant_id = user.id, user.tenant_id
            with use_tenant_id(tenant_id):
                log_audit_event(AuditEventType.PASSWORD_RESET_REQUESTED, tenant_id=tenant_id, user=user)
            try:
                send_password_reset_email.delay(user_id)
            except Exception:
                logger.exception("Passwort-Reset-Mail fuer User %s konnte nicht eingeplant werden.", user_id)

        flash(RESET_REQUESTED_MESSAGE, "success")
        return redirect(url_for("auth.login"))

    return render_template("auth/forgot_password.html", form=form)


@auth_bp.route("/reset-password", methods=["GET", "POST"])
def reset_password():
    if not is_password_reset_available():
        abort(404)
    if current_user.is_authenticated:
        return redirect(url_for("portal.home"))

    # Das Token kommt nur per POST-Body (aus dem URL-Fragment), nie ueber Pfad oder Query-String.
    form = ResetPasswordForm()
    if form.is_submitted():
        user = verify_reset_token(form.token.data)
        if user is None:
            flash("Der Link ist ungültig oder abgelaufen. Bitte fordere einen neuen an.", "error")
            return redirect(url_for("auth.forgot_password"))
        if not user.two_factor_enabled:
            # Ohne zweiten Faktor ist die Identitaet nicht ausreichend bestaetigt.
            flash(
                "Für dieses Konto ist keine Zwei-Faktor-Authentifizierung eingerichtet. Bitte wende "
                "dich an den Administrator deines Büros, um ein neues Passwort zu erhalten.",
                "error",
            )
            return redirect(url_for("auth.login"))

    if form.validate_on_submit():
        with use_tenant_id(user.tenant_id):
            if two_factor_service.is_locked(user):
                flash("Zu viele ungültige Codes. Bitte versuche es später erneut.", "error")
            elif not two_factor_service.verify_second_factor(user, form.code.data, "password_reset"):
                flash("Der Bestätigungscode ist ungültig.", "error")
            else:
                user.set_password(form.password.data)
                # Beendet alle bestehenden Sessions; das Token ist durch den neuen Passwort-
                # Hash ebenfalls sofort verbraucht.
                user.invalidate_sessions()
                db.session.commit()
                log_audit_event(AuditEventType.PASSWORD_RESET_COMPLETED, tenant_id=user.tenant_id, user=user)
                flash("Dein Passwort wurde geändert. Du kannst dich jetzt anmelden.", "success")
                return redirect(url_for("auth.login"))

    response = make_response(render_template("auth/reset_password.html", form=form))
    # Seite verarbeitet ein Token: nicht an Dritte weitergeben und nicht zwischenspeichern.
    response.headers["Referrer-Policy"] = "same-origin"  # Flask-WTF prueft bei HTTPS den Referer
    response.headers["Cache-Control"] = "no-store"
    return response


@auth_bp.route("/logout", methods=["POST"])
@login_required
def logout():
    """Beendet die Sitzung. Ein ausdruecklich vertrauter Browser bleibt vertraut - ausser bei
    "Abmelden und diesem Browser nicht mehr vertrauen" (forget_browser=1)."""
    forget = request.form.get("forget_browser") == "1"
    user = current_user._get_current_object()
    # Laufende Zeiterfassung: "Ausstempeln und abmelden" meldet erst nach erfolgreichem
    # Ausstempeln ab; "Abmelden und Zeit weiterlaufen lassen" laesst die Buchung unveraendert.
    clock_note, farewell_seconds = _logout_time_tracking(user, request.form.get("stempel"))
    if clock_note is False:
        return redirect(_logout_back())
    log_audit_event(AuditEventType.LOGOUT, tenant_id=user.tenant_id, user=user, details={"forget_browser": True} if forget else None)
    response = make_response(redirect(url_for("auth.login")))
    if forget:
        trusted_browsers.forget_this_browser(user, response)
    user_sessions.end_current_session(user.id)
    logout_user()
    session.pop(PENDING_2FA_KEY, None)
    message = "Du wurdest abgemeldet. Dieser Browser ist nicht mehr vertraut." if forget else "Du wurdest abgemeldet."
    flash(f"{clock_note} {message}" if clock_note else message, "success")
    if farewell_seconds is not None:
        workspace.remember_farewell(user, farewell_seconds)
    return response


def _logout_back() -> str:
    target = request.referrer or ""
    host = request.host_url.rstrip("/")
    if target.startswith(host + "/"):
        return target[len(host):]
    return url_for("portal.home")


def _logout_time_tracking(user, choice: str | None):
    """-> (Hinweis | None | False, Tagesnettozeit nach dem Ausstempeln | None). False = nicht
    abmelden (Ausstempeln fehlgeschlagen, Fehlermeldung ist gesetzt)."""
    if not (user.is_office_admin or user.is_employee):
        return None, None
    from app.services.timetracking import service as tt
    from app.services.timetracking.clock import local_today, to_local, utcnow_naive

    now = utcnow_naive()
    state = tt.get_stamp_state(user.id, now)
    if state.status == "out":
        # Inzwischen anderswo ausgestempelt: das Ziel ist erreicht, nur Bescheid geben.
        return ("Du warst bereits ausgestempelt." if choice == "aus" else None), None
    if choice == "aus":
        try:
            tt.clock_out(user)
        except tt.TimeTrackingError as exc:
            db.session.rollback()
            flash(f"Ausstempeln nicht möglich: {exc} Du bist weiterhin angemeldet.", "error")
            return False, None
        log_audit_event(AuditEventType.TIME_CLOCK_OUT, user=user)
        today = local_today()
        net = tt.summarize_user_period(user, today, today).net_seconds
        return f"Du bist ausgestempelt (heute erfasst: {workspace.format_worked(net)}).", net
    since = to_local(state.open_session.started_at).strftime("%H:%M")
    return f"Deine Zeiterfassung läuft weiter (seit {since} Uhr).", None


@auth_bp.get("/sitzung")
def session_state():
    """Fuer js/session-guard.js: Ist die Anmeldung noch gueltig, und welches CSRF-Token gilt?

    Wird nur bei Bedarf abgefragt (Fehler beim Speichern, Rueckkehr in den Tab), nicht im Takt.
    Liefert ohne Anmeldung kein Token fuer fremde Daten, nur den Status."""
    response = jsonify(
        {
            "authenticated": bool(current_user.is_authenticated),
            "user_id": current_user.id if current_user.is_authenticated else None,
            "csrf_token": generate_csrf(),
        }
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@auth_bp.get("/aktion/<key>")
@login_required
def action_state(key):
    """Wurde eine Aktion mit diesem Idempotenz-Schluessel bereits gespeichert?
    Nur fuer den eigenen Benutzer (app/services/idempotency.py)."""
    response = jsonify(idempotency.status_for(current_user.id, key))
    response.headers["Cache-Control"] = "no-store"
    return response
