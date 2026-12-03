import pytest

from app import create_app
from app.extensions import db as _db
from app.tenancy import set_current_tenant_id
from config import TestingConfig


@pytest.fixture()
def app(tmp_path):
    application = create_app(TestingConfig)
    application.config["UPLOAD_FOLDER"] = str(tmp_path / "uploads")
    application.config["TRANSCRIPTION_TMP_DIR"] = str(tmp_path / "memo-tmp")
    application.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{tmp_path / 'test.db'}"
    with application.app_context():
        _db.create_all()
        yield application
        _db.session.remove()
        _db.drop_all()


@pytest.fixture()
def app_file_db(tmp_path):
    """Wie app, aber mit SQLite-DATEI und eigener Verbindung je Thread. Die normale app-Fixture setzt die
    Datei-URL erst nach create_app - die Engine ist dann schon ":memory:" mit EINER geteilten Verbindung
    (StaticPool). Fuer Tests mit gleichzeitigen Anfragen (Threads) fuehrt das zu Zufallsfehlern
    (IndexError im Ergebnis, leere Abfragen). Module mit solchen Tests ueberschreiben app damit."""

    class FileDbConfig(TestingConfig):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmp_path / 'threads.db'}"
        SQLALCHEMY_ENGINE_OPTIONS = {"connect_args": {"timeout": 30}}

    application = create_app(FileDbConfig)
    application.config["UPLOAD_FOLDER"] = str(tmp_path / "uploads")
    application.config["TRANSCRIPTION_TMP_DIR"] = str(tmp_path / "memo-tmp")
    with application.app_context():
        _db.create_all()
        yield application
        _db.session.remove()
        _db.drop_all()


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def db(app):
    return _db


@pytest.fixture(autouse=True)
def tenant(app, db):
    """Erstellt einen Tenant und setzt den Tenant-Kontext fuer die Dauer des Tests, damit
    Tests direkte DB-Zugriffe machen koennen, ohne sich erst einzuloggen. Ohne dies
    schlaegt jede Query gegen ein TenantScopedMixin-Modell mit MissingTenantContextError
    fehl - das ist beabsichtigt (fail-closed) und der Beweis, dass die Mandantensperre
    tatsaechlich greift. Fuer Requests ueber den Test-Client wird der Tenant-Kontext
    stattdessen durch den Login (siehe auth_client-Fixture) via user_loader gesetzt."""
    from app.models import Tenant

    default_tenant = Tenant(name="Default Tenant", slug="default")
    db.session.add(default_tenant)
    db.session.commit()
    set_current_tenant_id(default_tenant.id)
    yield default_tenant
    set_current_tenant_id(None)


@pytest.fixture()
def user(db, tenant):
    from app.models import User, UserRole

    # Admin: entspricht den bestehenden Konten, die per Migration auf ADMIN gesetzt werden.
    test_user = User(
        tenant_id=tenant.id,
        email="test@example.com",
        vermittlernummer="VM-1001",
        is_active=True,
        role=UserRole.OFFICE_ADMIN,
    )
    test_user.set_password("testpassword123")
    db.session.add(test_user)
    db.session.commit()
    return test_user


@pytest.fixture()
def auth_client(client, user):
    """Test-Client, der bereits eingeloggt ist - fuer Requests gegen @login_required-Routen."""
    client.post(
        "/auth/login",
        data={"login_type": "email", "identifier": user.email, "password": "testpassword123"},
        follow_redirects=True,
    )
    return client


@pytest.fixture()
def employee(db, tenant):
    from app.models import User, UserRole

    employee_user = User(tenant_id=tenant.id, email="mitarbeiter@example.com", is_active=True, role=UserRole.EMPLOYEE)
    employee_user.set_password("mitarbeiterpass123")
    db.session.add(employee_user)
    db.session.commit()
    return employee_user


@pytest.fixture()
def employee_client(app, employee):
    """Eigener Test-Client, eingeloggt als MITARBEITER."""
    employee_test_client = app.test_client()
    employee_test_client.post(
        "/auth/login",
        data={"login_type": "email", "identifier": employee.email, "password": "mitarbeiterpass123"},
        follow_redirects=False,
    )
    return employee_test_client


@pytest.fixture(autouse=True)
def mock_ocr(monkeypatch):
    """Ersetzt Tesseract-OCR durch einen deterministischen Fake, damit Tests ohne echte
    Tesseract-Installation und ohne OpenAI-API-Aufrufe laufen."""

    def fake_ocr_image(image):
        return "Erkannter Testtext aus Tesseract.", 96.0

    monkeypatch.setattr("app.services.ocr.tesseract_ocr.ocr_image", fake_ocr_image)


@pytest.fixture(autouse=True)
def mock_llm_extraction(monkeypatch):
    """Ersetzt den OpenAI-Extraktionsaufruf durch einen deterministischen Fake, damit Tests
    ohne echten API-Key laufen. Einzelne Tests koennen dies ueberschreiben."""
    from app.models.enums import DocType
    from app.services.llm.schemas import DocumentExtraction, ExtractedCustomer

    def fake_extract_document_data(raw_text):
        return DocumentExtraction(
            doc_type=DocType.RECHNUNG,
            customer=ExtractedCustomer(name="Max Mustermann", city="Köln", postal_code="50667"),
            insurer="Testversicherung AG",
            products=["Kfz-Haftpflicht"],
        )

    monkeypatch.setattr(
        "app.services.llm.extraction.extract_document_data", fake_extract_document_data
    )
    monkeypatch.setattr(
        "app.tasks.document_tasks.extract_document_data", fake_extract_document_data
    )


def next_workday(days_ahead: int = 2):
    """Naechster Werktag (Mo-Fr) fruehestens in `days_ahead` Tagen. Buchungstests duerfen nicht vom
    heutigen Wochentag abhaengen: am Wochenende lehnt Zentriq Termine korrekt ab (kein Arbeitstag)."""
    from datetime import timedelta

    from app.services.timetracking.clock import local_today

    day = local_today() + timedelta(days=days_ahead)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day
