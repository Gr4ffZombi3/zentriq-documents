"""Content Security Policy (CSP) - zunaechst nur im Report-Only-Modus.

Der Browser blockiert dabei nichts, meldet aber Verstoesse an /csp-report. Die Meldungen landen ohne
Inhalte im Log (nur Richtlinie, Herkunft der blockierten Quelle und Pfad ohne Abfrageparameter), damit
vor dem Scharfschalten (CSP_ENFORCE=true) sichtbar wird, was die Richtlinie brechen wuerde.

Hinweise zur Richtlinie: Alpine.js (Standard-Build) braucht 'unsafe-eval'; die Seiten enthalten viele
Inline-Skripte/-Stile ('unsafe-inline'). Beides soll spaeter durch Nonces/CSP-Build ersetzt werden.
Externe Quellen gibt es keine (alle Bibliotheken liegen unter /static/vendor)."""

from __future__ import annotations

from urllib.parse import urlsplit

from flask import current_app, request

CSP_POLICY = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self' 'unsafe-inline' 'unsafe-eval'",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data: blob:",
        "font-src 'self'",
        "connect-src 'self'",
        "media-src 'self' blob:",
        "worker-src 'self'",
        "manifest-src 'self'",
        "frame-src 'self' blob:",
        "frame-ancestors 'self'",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
    ]
)


def apply(response) -> None:
    if not current_app.config.get("CSP_ENABLED", True):
        return
    policy = CSP_POLICY + "; report-uri /csp-report"
    header = "Content-Security-Policy" if current_app.config.get("CSP_ENFORCE") else "Content-Security-Policy-Report-Only"
    response.headers.setdefault(header, policy)


def _origin(value: str) -> str:
    value = (value or "")[:300]
    if value in ("inline", "eval", "self", "data", "blob", "wasm-eval", "trusted-types-policy"):
        return value
    parts = urlsplit(value)
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else (parts.scheme or "-")


def report_view():
    """Nimmt CSP-Berichte an (ohne Anmeldung, gedrosselt) und schreibt eine knappe Logzeile."""
    from app.services import rate_limit

    if request.content_length and request.content_length > 16_384:
        return "", 413
    if not rate_limit.hit("csp-report", request.remote_addr or "-", 60, 600):
        return "", 204
    data = request.get_json(force=True, silent=True) or {}
    reports = data if isinstance(data, list) else [data.get("csp-report") or data.get("body") or data]
    for item in reports[:5]:
        if not isinstance(item, dict):
            continue
        body = item.get("body") if isinstance(item.get("body"), dict) else item
        directive = str(body.get("effective-directive") or body.get("effectiveDirective")
                        or body.get("violated-directive") or "-")[:60]
        blocked = _origin(str(body.get("blocked-uri") or body.get("blockedURL") or ""))
        page = urlsplit(str(body.get("document-uri") or body.get("documentURL") or "")).path[:120] or "-"
        current_app.logger.warning("security.csp_violation directive=%s blocked=%s page=%s", directive, blocked, page)
    return "", 204
