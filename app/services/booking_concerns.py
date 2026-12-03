"""Anliegen, Dauer und Terminart fuer die oeffentliche Terminbuchung (Buero-Link /termin/<adresse> und
allgemeine Buchungslinks) - ohne Anmeldung, ohne KI.

Der Kunde waehlt zuerst, worum es geht:
- "kfz": Kfz-Versicherung - immer 30 Minuten.
- "mehr": Weitere Versicherungen oder mehrere Themen - 30, 45 oder 60 Minuten, Themen sind Pflicht.
und ob er angerufen werden oder ins Buero kommen moechte ("telefon" / "vor_ort").

Alles wird serverseitig erneut geprueft (parse_request): manipulierte Formulardaten (z. B. Kfz mit
60 Minuten, unbekannte Dauer, fehlende Themen, Telefontermin ohne Telefonnummer) werden abgelehnt -
die Seite ist nur eine Bedienhilfe."""

from __future__ import annotations

import re
from dataclasses import dataclass

CONCERNS: dict[str, dict] = {
    "kfz": {"label": "Kfz-Versicherung", "minutes": (30,)},
    "mehr": {"label": "Weitere Versicherungen oder mehrere Themen", "minutes": (30, 45, 60)},
}
DURATIONS = tuple(sorted({m for c in CONCERNS.values() for m in c["minutes"]}))  # (30, 45, 60)
MODES = {"telefon": "Telefontermin", "vor_ort": "Termin vor Ort"}
TOPICS_MAX = 500
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", re.I)
_PHONE = re.compile(r"^[+()0-9 /-]{6,30}$")


class RequestError(Exception):
    """Ungueltige Auswahl; field nennt das betroffene Feld fuer die Fehleranzeige."""

    def __init__(self, message: str, field: str = "form"):
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class BookingRequest:
    concern: str
    minutes: int
    mode: str
    topics: str
    contact: dict

    @property
    def concern_label(self) -> str:
        return CONCERNS[self.concern]["label"]

    @property
    def mode_label(self) -> str:
        return MODES.get(self.mode, "")


def concern_label(key: str | None) -> str | None:
    return CONCERNS[key]["label"] if key in CONCERNS else None


def allowed_minutes(concern: str | None) -> tuple[int, ...]:
    return CONCERNS[concern]["minutes"] if concern in CONCERNS else ()


def parse_request(form, *, fixed_mode: str | None = None, needs_contact: bool = True) -> BookingRequest:
    """Formular -> gepruefte Anfrage. fixed_mode: vom Buero fest vorgegebene Terminart (Link mit Terminart)."""
    concern = (form.get("concern") or "").strip()
    if concern not in CONCERNS:
        raise RequestError("Bitte wählen Sie aus, worum es bei Ihrem Termin geht.", "concern")
    raw = (form.get("minutes") or "").strip()
    if concern == "kfz" and not raw:
        raw = "30"  # Kfz hat nur eine Dauer - das Feld wird dafuer nicht angezeigt
    try:
        minutes = int(raw or 0)
    except (TypeError, ValueError):
        minutes = 0
    if minutes not in CONCERNS[concern]["minutes"]:
        if concern == "kfz":
            raise RequestError("Für Fragen rund um Ihre Kfz-Versicherung planen wir 30 Minuten ein.", "minutes")
        raise RequestError("Bitte wählen Sie eine Dauer von 30, 45 oder 60 Minuten.", "minutes")
    topics = " ".join((form.get("topics") or "").split())[:TOPICS_MAX] if concern == "mehr" else ""
    if concern == "mehr" and len(topics) < 3:
        raise RequestError("Bitte nennen Sie kurz, welche Themen Sie besprechen möchten.", "topics")
    mode = fixed_mode or (form.get("mode") or "").strip()
    if mode not in MODES and mode != fixed_mode:
        raise RequestError("Bitte wählen Sie, ob Sie einen Telefontermin oder einen Termin vor Ort möchten.", "mode")
    contact = clean_contact(form, phone_required=mode == "telefon") if needs_contact else {}
    return BookingRequest(concern, minutes, mode, topics, contact)


def clean_contact(form, *, phone_required: bool) -> dict:
    """Gleiche Regeln wie bisher (Name + Telefon oder E-Mail), beim Telefontermin ist die Nummer Pflicht."""
    name = " ".join((form.get("name") or "").split())[:120]
    phone = " ".join((form.get("phone") or "").split())[:30]
    email = (form.get("email") or "").strip()[:255]
    if len(name) < 2:
        raise RequestError("Bitte Ihren Namen angeben.", "name")
    if phone_required and not phone:
        raise RequestError("Für einen Telefontermin benötigen wir Ihre Telefonnummer.", "phone")
    if not phone and not email:
        raise RequestError("Bitte eine Telefonnummer oder E-Mail-Adresse angeben, damit wir Sie erreichen können.", "phone")
    if phone and not _PHONE.match(phone):
        raise RequestError("Bitte eine gültige Telefonnummer angeben.", "phone")
    if email and not _EMAIL.match(email):
        raise RequestError("Bitte eine gültige E-Mail-Adresse angeben.", "email")
    return {"name": name, "phone": phone, "email": email}


def event_fields(req: BookingRequest, *, who: str, address: str, source: str) -> dict:
    """Kalenderdaten: Titel zeigt sofort Terminart + Anliegen, Ort = Anschrift bzw. Rueckrufnummer."""
    contact = req.contact or {}
    if req.mode == "telefon":
        location = f"Rückruf: {contact.get('phone')}" if contact.get("phone") else None
    elif req.mode == "vor_ort":
        location = " ".join((address or "").split())[:255] or None
    else:
        location = None
    prefix = {"telefon": "Telefon", "vor_ort": "Vor Ort"}.get(req.mode, "")
    title = f"{prefix}: {req.concern_label} – {who}" if prefix else f"{req.concern_label} – {who}"
    lines = [f"Gebucht über {source} (ohne Anmeldung).", f"Anliegen: {req.concern_label} ({req.minutes} Minuten)"]
    if req.topics:
        lines.append(f"Themen: {req.topics}")
    if req.mode in MODES:
        lines.append(f"Terminart: {req.mode_label}" + (" – bitte zur vereinbarten Zeit anrufen" if req.mode == "telefon" else ""))
    if contact:
        lines.append("Kontakt: " + ", ".join(v for v in (contact.get("name"), contact.get("phone"), contact.get("email")) if v))
    return {"title": title[:200], "location_kind": req.mode if req.mode in ("telefon", "vor_ort", "video") else "",
            "location": location or "", "note": "\n".join(lines),
            "extra": {"booking_concern": req.concern, "booking_topics": req.topics or None}}
