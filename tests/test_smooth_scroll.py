# ruff: noqa: F811  (Fixtures werden aus anderen Testmodulen importiert)
"""Weiches Scrollen (Lenis) nur auf den oeffentlichen Buchungsseiten, nie in internen Bereichen."""

from pathlib import Path

from tests.test_customer_notes import office  # noqa: F401
from tests.test_office_booking import _enable, setup  # noqa: F401
from tests.test_permissions_security import login, world  # noqa: F401

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"


def test_public_booking_page_loads_lenis_once_with_nested_scroll_marked(app, setup):
    _enable(app, setup)
    html = app.test_client().get("/termin/heller").get_data(as_text=True)
    assert html.count('src="/static/vendor/lenis-1.3.27.min.js"') == 1
    assert html.count('src="/static/js/smooth-scroll.js') == 1
    assert '<aside class="aside" data-scroll-nested>' in html
    # Sprungziele laufen ueber den gemeinsamen Helfer (Lenis bzw. "Bewegung reduzieren")
    assert 'behavior: "smooth"' not in html.split("function zqScrollTo", 1)[1].split("</script>", 1)[1]


def test_internal_pages_do_not_load_lenis(app, setup):
    client = login(app, "laura@example.com")
    for url in ("/kalender/buchungslinks", "/kalender/"):
        html = client.get(url, follow_redirects=True).get_data(as_text=True)
        assert "lenis" not in html.lower(), url


def test_vendor_file_and_module_present():
    lib = (STATIC / "vendor" / "lenis-1.3.27.min.js").read_text()
    assert "1.3.27" in lib[:80] and "sourceMappingURL" not in lib
    js = (STATIC / "js" / "smooth-scroll.js").read_text()
    assert "if (window.ZentriqScroll) return;" in js       # keine zweite Instanz
    assert "prefers-reduced-motion: reduce" in js          # Bewegung reduzieren
    assert "autoRaf: false" in js                          # eigene Schleife nur bei Bewegung
