"""Bijlagen bij taken: toevoegen bij een nieuwe of bestaande taak, openen of downloaden, verwijderen, en mee weg met de taak.

De databasetests draaien alleen met TEST_DATABASE_URL.
Draaien in een eigen proces: python -m pytest tests/test_taak_bijlagen.py (zie tests/alles.sh).
"""
import datetime as dt
import os
from urllib.parse import unquote_plus

os.environ.setdefault("DATABASE_URL", os.environ.get("TEST_DATABASE_URL", "postgresql://niemand@localhost/niets"))
os.environ.pop("POLITIEK_DATABASE_URL", None)
os.environ.pop("ZEROHERO_DATABASE_URL", None)
os.environ["PROXY_GEHEIM"] = "test-geheim"
os.environ["BUURMANITOR_PLANNER"] = "0"
os.environ["PORTAL_HOST"] = "buurmanitor.neighbour.nu"
os.environ["KLUIS_SLEUTEL"] = "x5uAUzkCJN3hNJmsXBi9zLvb2Bw7l2X1z0hYwW9U6Ck="
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-test")

import pytest

from app.taken import bijlagen

DB = bool(os.environ.get("TEST_DATABASE_URL"))
KOP = {"Remote-User": "martijn", "X-Proxy-Geheim": "test-geheim"}
FORM = KOP | {"Origin": "https://buurmanitor.neighbour.nu"}
PDF = b"%PDF-1.4\n% test\n"


def test_namen_en_soorten():
    assert bijlagen.schone_naam("C:\\Users\\m\\Offerte jan.PDF") == "Offerte jan.PDF"
    assert bijlagen.schone_naam("../../etc/passwd") == "passwd"
    assert bijlagen.schone_naam('a<b>:"c"?.txt') == "abc.txt" and bijlagen.schone_naam("") == "bestand"
    assert bijlagen.soort("Offerte.PDF") == "application/pdf" and bijlagen.soort("x.html", "text/html") == "text/html"
    assert bijlagen.soort("zonder", "") == "application/octet-stream"
    assert bijlagen.grootte_tekst(1500) == "1 kB" and bijlagen.grootte_tekst(3 * 1024 * 1024 + 200000) == "3,2 MB"
    k = bijlagen.koppen("offerte jan.pdf", "application/pdf")
    assert k["Content-Disposition"] == "inline; filename*=UTF-8''offerte%20jan.pdf" and "Content-Security-Policy" not in k
    k = bijlagen.koppen("pagina.html", "text/html")
    assert k["Content-Disposition"].startswith("attachment;") and "sandbox" in k["Content-Security-Policy"]
    assert bijlagen.melding(2, ["groot.zip (groter dan 25 MB)"]) == "2 bijlagen toegevoegd; niet toegevoegd: groot.zip (groter dan 25 MB)"
    assert bijlagen.melding(0, []) == ""


@pytest.fixture(scope="module")
def klant():
    if not DB:
        pytest.skip("geen TEST_DATABASE_URL")
    from fastapi.testclient import TestClient  # pylint: disable=import-outside-toplevel

    from app import main  # pylint: disable=import-outside-toplevel
    with TestClient(main.app) as k:
        from app.kern import db  # pylint: disable=import-outside-toplevel
        with db.pool.connection() as c:
            c.execute("DELETE FROM takenbord")
            c.execute("INSERT INTO instellingen (sleutel, waarde) VALUES ('taken_vorm', 'uit') ON CONFLICT (sleutel) DO UPDATE SET waarde = 'uit'")
        yield k


def _melding(r):
    return unquote_plus(r.headers["location"])


def test_bijlagen_toevoegen_openen_en_verwijderen(klant, monkeypatch):
    from app.kern import db  # pylint: disable=import-outside-toplevel
    from app.taken import noor  # pylint: disable=import-outside-toplevel
    r = klant.post("/taken/nieuw", headers=FORM, follow_redirects=False,
                   data={"titel": "Offerte Jan beoordelen", "prio": "middel", "status": "nieuw"},
                   files=[("bijlage", ("Offerte Jan.pdf", PDF, "application/pdf")), ("bijlage", ("aantekening.html", b"<script>x</script>", "text/html"))])
    assert "2 bijlagen toegevoegd" in _melding(r), _melding(r)
    with db.pool.connection() as c:
        tid = c.execute("SELECT id FROM takenbord WHERE titel = 'Offerte Jan beoordelen'").fetchone()["id"]
        rij = c.execute("SELECT * FROM taak_bestanden WHERE taak_id = %s ORDER BY id", (tid,)).fetchall()
    assert [(x["naam"], x["type"], x["grootte"]) for x in rij] == [("Offerte Jan.pdf", "application/pdf", len(PDF)),
                                                                    ("aantekening.html", "text/html", 18)]
    # Op de kaart en in het formulier.
    bord = klant.get("/taken", headers=KOP).text
    assert f'href="/taken/bijlage/{rij[0]["id"]}/Offerte%20Jan.pdf"' in bord
    formulier = klant.get(f"/taken?bewerk={tid}", headers=KOP).text
    assert 'enctype="multipart/form-data"' in formulier and f'formaction="/taken/bijlage/{rij[1]["id"]}/weg"' in formulier
    assert 'name="bijlage" multiple' in formulier and "1 kB" in formulier
    # Openen: pdf in de browser, html als download (nooit uitgevoerd).
    pdf = klant.get(f"/taken/bijlage/{rij[0]['id']}/Offerte%20Jan.pdf", headers=KOP)
    assert pdf.status_code == 200 and pdf.content == PDF and pdf.headers["content-type"] == "application/pdf"
    assert pdf.headers["content-disposition"].startswith("inline;")
    html = klant.get(f"/taken/bijlage/{rij[1]['id']}/x", headers=KOP)
    assert html.headers["content-disposition"].startswith("attachment;") and html.headers["x-content-type-options"] == "nosniff"
    assert klant.get("/taken/bijlage/999999/x", headers=KOP).status_code == 404
    # Noor ziet de namen.
    with db.pool.connection() as c:
        assert "bijlagen: Offerte Jan.pdf, aantekening.html" in noor.taken_tekst(noor.open_taken(c), dt.date.today())
    # Erbij bij een bestaande taak; te groot wordt overgeslagen en gemeld.
    monkeypatch.setattr(bijlagen, "MAX_BESTAND", 100)
    r = klant.post(f"/taken/{tid}", headers=FORM, follow_redirects=False,
                   data={"titel": "Offerte Jan beoordelen", "prio": "middel", "status": "nieuw"},
                   files=[("bijlage", ("foto.jpg", b"j" * 50, "image/jpeg")), ("bijlage", ("groot.zip", b"z" * 500, "application/zip"))])
    assert r.headers["location"].startswith(f"/taken?bewerk={tid}")
    assert "1 bijlage toegevoegd; niet toegevoegd: groot.zip (groter dan 25 MB)" in _melding(r)
    # Opslaan zonder bestand laat de bijlagen staan.
    r = klant.post(f"/taken/{tid}", headers=FORM, follow_redirects=False, data={"titel": "Offerte Jan beoordelen", "prio": "hoog", "status": "nieuw"})
    assert "bijlage" not in _melding(r)
    # Eén verwijderen.
    r = klant.post(f"/taken/bijlage/{rij[1]['id']}/weg", headers=FORM, follow_redirects=False)
    assert "Bijlage 'aantekening.html' verwijderd" in _melding(r)
    with db.pool.connection() as c:
        assert [x["naam"] for x in c.execute("SELECT naam FROM taak_bestanden WHERE taak_id = %s ORDER BY id", (tid,)).fetchall()] \
            == ["Offerte Jan.pdf", "foto.jpg"]
    # Met de taak gaan de bijlagen mee.
    klant.post(f"/taken/{tid}/weg", headers=FORM)
    with db.pool.connection() as c:
        assert c.execute("SELECT count(*) AS n FROM taak_bestanden WHERE taak_id = %s", (tid,)).fetchone()["n"] == 0


def test_zonder_herkomst_geweigerd(klant):
    r = klant.post("/taken/bijlage/1/weg", headers=KOP, follow_redirects=False)
    assert r.status_code in (400, 403)
