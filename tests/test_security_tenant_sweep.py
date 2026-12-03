# ruff: noqa: F811  (Fixtures werden aus anderen Testmodulen importiert)
"""Mandantentrennung als Rundum-Pruefung: In Buero A wird fuer JEDES mandantengebundene Modell automatisch ein
Datensatz mit einer Markierung angelegt. Benutzer aus Buero B (Admin und Mitarbeiter) rufen anschliessend jede
Route mit Zahlen-Parameter mit allen IDs aus Buero A auf (GET und POST, manipulierte IDs).

Erwartung (Standard: verweigern):
- keine Antwort enthaelt die Markierung aus Buero A,
- kein Datensatz aus Buero A wurde durch die POST-Anfragen geaendert oder geloescht.

Neue Modelle und Routen werden automatisch mitgeprueft."""

import re
from datetime import date, datetime

import pytest
import sqlalchemy as sa

from app.extensions import db as _db
from app.tenancy import TenantScopedMixin, bypass_tenant_scope, use_tenant_id
from tests.test_permissions_security import login, world  # noqa: F401

MARK = "GEHEIMA7"
SKIP_RULE_PREFIXES = ("/static", "/auth/logout")


def _value(column, model_name, ids):
    t = column.type
    name = column.name
    if column.foreign_keys:
        target = next(iter(column.foreign_keys)).column.table.name
        return ids.get(target)
    if isinstance(t, sa.Enum):
        enum_class = getattr(t, "enum_class", None)
        return list(enum_class)[0] if enum_class else t.enums[0]
    if isinstance(t, sa.Boolean):
        return False
    if isinstance(t, sa.DateTime):
        return datetime(2026, 12, 1, 9, 0)
    if isinstance(t, sa.Date):
        return date(2026, 12, 1)
    if isinstance(t, (sa.Integer, sa.Numeric, sa.Float)):
        return 1
    if isinstance(t, sa.JSON):
        return {"x": MARK}
    if isinstance(t, (sa.LargeBinary,)):
        return b"x"
    if isinstance(t, (sa.String, sa.Text)):
        length = getattr(t, "length", None) or 200
        text = f"{MARK}{model_name[:6]}{name[:8]}"
        if "email" in name:
            text = f"{MARK.lower()}{model_name[:6].lower()}@example.com"
        return text[:length]
    return None


def _scoped_models():
    models = [m.class_ for m in _db.Model.registry.mappers if issubclass(m.class_, TenantScopedMixin)]
    order = {t.name: i for i, t in enumerate(_db.metadata.sorted_tables)}
    return sorted(models, key=lambda m: order.get(m.__table__.name, 0))


def _seed_tenant_a(world):
    """Je Modell ein Datensatz in Buero A; Modelle, die sich generisch nicht anlegen lassen, werden uebersprungen."""
    ids = {"tenants": world.tenant_a.id, "users": world.admin_a_id}
    created = []
    with use_tenant_id(world.tenant_a.id):
        for model in _scoped_models():
            row = model()
            for column in model.__table__.columns:
                if column.primary_key and column.autoincrement in (True, "auto"):
                    continue
                if column.name == "tenant_id":
                    setattr(row, column.key, world.tenant_a.id)
                    continue
                if column.default is not None or column.server_default is not None:
                    if not isinstance(column.type, (sa.String, sa.Text)):
                        continue
                value = _value(column, model.__name__, ids)
                if value is None and not column.nullable:
                    break
                if value is not None:
                    setattr(row, column.key, value)
            else:
                try:
                    with _db.session.begin_nested():
                        _db.session.add(row)
                        _db.session.flush()
                except Exception:  # noqa: BLE001 - nicht generisch anlegbar (Constraint o. Ae.)
                    continue
                ids.setdefault(model.__table__.name, row.id)
                created.append((model, row.id))
        _db.session.commit()
    return created


def _snapshot(created):
    out = {}
    with bypass_tenant_scope():
        for model, pk in created:
            row = _db.session.get(model, pk)
            out[(model.__name__, pk)] = None if row is None else tuple(
                (c.key, repr(getattr(row, c.key))) for c in model.__table__.columns
            )
    _db.session.expire_all()
    return out


def _urls(app, ids):
    for rule in app.url_map.iter_rules():
        if rule.rule.startswith(SKIP_RULE_PREFIXES):
            continue
        int_args = [a for a in rule.arguments if "Integer" in type(rule._converters[a]).__name__]
        if not int_args or len(int_args) != len(rule.arguments):
            continue
        for value in ids:
            url = rule.rule
            for a in rule.arguments:
                url = re.sub(r"<[^>]*\b%s>" % a, str(value), url)
            yield rule, url


@pytest.fixture()
def seeded(app, db, world):
    app.config["PROPAGATE_EXCEPTIONS"] = False
    created = _seed_tenant_a(world)
    assert len(created) >= 25, f"zu wenige Modelle angelegt: {len(created)}"
    return created


@pytest.mark.parametrize("who", ["admin-b@example.com", "bob@example.com"])
def test_other_office_never_reads_tenant_a_data_by_id(app, world, seeded, who):
    ids = sorted({pk for _, pk in seeded} | {world.doc_a_id, world.admin_a_id, world.dennis_id})
    client = login(app, who)
    leaks = []
    for rule, url in _urls(app, ids):
        if "GET" not in rule.methods:
            continue
        resp = client.get(url)
        if MARK in resp.get_data(as_text=True) or MARK.lower() in resp.get_data(as_text=True):
            leaks.append(f"{resp.status_code} GET {url} ({rule.endpoint})")
    assert not leaks, "Fremde Daten sichtbar:\n" + "\n".join(leaks)


def test_other_office_cannot_change_tenant_a_data_by_id(app, world, seeded):
    ids = sorted({pk for _, pk in seeded} | {world.doc_a_id, world.admin_a_id, world.dennis_id})
    before = _snapshot(seeded)
    client = login(app, "admin-b@example.com")
    leaks = []
    for rule, url in _urls(app, ids):
        if "POST" not in rule.methods:
            continue
        resp = client.post(url, data={"name": "x", "title": "x", "text": "x", "status": "done"})
        if MARK in resp.get_data(as_text=True):
            leaks.append(f"{resp.status_code} POST {url} ({rule.endpoint})")
    after = _snapshot(seeded)
    changed = [key for key in before if before[key] != after[key]]
    assert not leaks, "Fremde Daten in Antwort:\n" + "\n".join(leaks)
    assert not changed, f"Datensaetze aus Buero A veraendert/geloescht: {changed}"
