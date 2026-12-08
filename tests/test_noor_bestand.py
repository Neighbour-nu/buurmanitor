"""Taken uit een bestand: Noor leest een Word-, PDF-, Excel- of ander bestand en zet taken klaar als voorstel.

Claude is nagebootst. De schermtest draait alleen met TEST_DATABASE_URL.
Draaien in een eigen proces: python -m pytest tests/test_noor_bestand.py (zie tests/alles.sh).
"""
import io
import os

os.environ.setdefault("DATABASE_URL", os.environ.get("TEST_DATABASE_URL", "postgresql://niemand@localhost/niets"))
os.environ.pop("POLITIEK_DATABASE_URL", None)
os.environ.pop("ZEROHERO_DATABASE_URL", None)
os.environ["PROXY_GEHEIM"] = "test-geheim"
os.environ["BUURMANITOR_PLANNER"] = "0"
os.environ["PORTAL_HOST"] = "buurmanitor.neighbour.nu"
os.environ["KLUIS_SLEUTEL"] = "x5uAUzkCJN3hNJmsXBi9zLvb2Bw7l2X1z0hYwW9U6Ck="

import pytest  # noqa: E402

from app.kern import bestanden  # noqa: E402
from app.taken import web  # noqa: E402

DB = bool(os.environ.get("TEST_DATABASE_URL"))
KOP = {"Remote-User": "martijn", "X-Proxy-Geheim": "test-geheim"}
FORM = KOP | {"Origin": "https://buurmanitor.neighbour.nu"}


def _docx(*alineas):
    import docx  # pylint: disable=import-outside-toplevel
    d = docx.Document()
    for a in alineas:
        d.add_paragraph(a)
    t = d.add_table(rows=1, cols=2)
    t.rows[0].cells[0].text, t.rows[0].cells[1].text = "Actie", "Martijn: offerte opvragen"
    uit = io.BytesIO()
    d.save(uit)
    return uit.getvalue()


def _xlsx():
    from openpyxl import Workbook  # pylint: disable=import-outside-toplevel
    wb = Workbook()
    wb.active.append(["Actie", "Wie", "Wanneer"])
    wb.active.append(["Begroting nalezen", "Martijn", "15-12-2026"])
    uit = io.BytesIO()
    wb.save(uit)
    return uit.getvalue()


def test_tekst_uit_bestanden():
    assert "Notulen overleg" in bestanden.tekst_uit("verslag.docx", _docx("Notulen overleg"))
    assert "Martijn: offerte opvragen" in bestanden.tekst_uit("verslag.docx", _docx("x"))
    assert "Begroting nalezen | Martijn | 15-12-2026" in bestanden.tekst_uit("acties.XLSX", _xlsx())
    assert bestanden.tekst_uit("lijst.csv", "naam;wat\nMartijn;bellen".encode("cp1252")) == "naam;wat\nMartijn;bellen"
    mail = b"From: Griffie <g@helmond.nl>\nSubject: Stukken\nContent-Type: text/plain; charset=utf-8\n\nGraag voor vrijdag reageren."
    t = bestanden.tekst_uit("mail.eml", mail)
    assert "Subject: Stukken" in t and "voor vrijdag reageren" in t
    assert bestanden.tekst_uit("oud.doc", b"x") == ""
    assert not bestanden.heeft_tekst("[pagina 1]\n\n[pagina 2]\n") and bestanden.heeft_tekst("[pagina 1]\nOfferte opvragen bij de leverancier")


def test_bestanden_lezen():
    bijlage, regel, fout = web.bestanden_lezen([("verslag.docx", _docx("Notulen overleg")), ("oud.doc", b"x"), ("foto.jpg", b"x"),
                                                ("scan.pdf", b"kapot")])
    assert bijlage.startswith('<bestand naam="verslag.docx">\nNotulen overleg') and bijlage.endswith("</bestand>")
    assert regel == "📎 verslag.docx"
    assert "oud.doc: dit oude formaat" in fout and "foto.jpg: dit soort bestand" in fout and "scan.pdf: dit bestand kon ik niet openen" in fout
    lang = ("Een heel lange regel tekst. " * 5000).encode()
    bijlage, regel, _ = web.bestanden_lezen([("a.txt", lang), ("b.txt", lang), ("c.txt", b"nog meer tekst hier, ruim twintig tekens")])
    assert regel == "📎 a.txt (alleen het begin)" and "[afgekapt" in bijlage and len(bijlage) < web.BIJLAGE_MAX + 200


@pytest.fixture(scope="module")
def klant():
    if not DB:
        pytest.skip("geen TEST_DATABASE_URL")
    from fastapi.testclient import TestClient  # pylint: disable=import-outside-toplevel
    from app import main  # pylint: disable=import-outside-toplevel
    with TestClient(main.app) as k:
        yield k


def test_taken_uit_een_bestand(klant, monkeypatch):
    from app.kern import claude, db  # pylint: disable=import-outside-toplevel
    gevraagd = []

    def nep(c, persona, systeem, berichten, model=None, max_tokens=2000, timeout=120, inspanning="low"):
        gevraagd.append((systeem, berichten, max_tokens))
        return ('Dit is een actielijst van het overleg; ik vond twee taken voor jou.\n'
                '<taak>{"titel": "Offerte opvragen", "beschrijving": "Uit verslag.docx, tabel Actie", "prio": "hoog", "status": "nieuw", "einddatum": "2026-12-15"}</taak>\n'
                '<taak>{"titel": "Begroting nalezen", "beschrijving": "Uit verslag.docx", "prio": "middel", "status": "nieuw"}</taak>')
    monkeypatch.setattr(claude, "gesprek", nep)
    with db.pool.connection() as c:
        c.execute("DELETE FROM taak_voorstellen")
        c.execute("DELETE FROM takenbord WHERE titel IN ('Offerte opvragen', 'Begroting nalezen')")
    assert "📎 Taken uit een bestand" in klant.get("/taken", headers=KOP).text
    assert 'enctype="multipart/form-data"' in klant.get("/taken?praat=1&g=0", headers=KOP).text
    # zonder vraag, alleen een bestand: Noor haalt de taken eruit
    r = klant.post("/taken/gesprek/vraag", headers=FORM, data={"vraag": "", "gesprek": ""},
                   files={"bestand": ("verslag.docx", _docx("Notulen overleg"), "application/octet-stream")})
    assert r.status_code == 200
    systeem, berichten, max_tokens = gevraagd[-1]
    assert "# Taken uit een bestand" in systeem and max_tokens == 5000
    assert berichten[-1]["content"].startswith(web.STANDAARD_VRAAG + "\n\n📎 verslag.docx\n\n<bestand naam=\"verslag.docx\">")
    with db.pool.connection() as c:
        m = c.execute("SELECT * FROM gesprek_berichten WHERE rol = 'user' ORDER BY id DESC LIMIT 1").fetchone()
        g = c.execute("SELECT * FROM gesprekken WHERE id = %s", (m["gesprek_id"],)).fetchone()
    assert m["tekst"] == web.STANDAARD_VRAAG + "\n\n📎 verslag.docx" and "Martijn: offerte opvragen" in m["bijlage"]
    assert g["titel"] == "Taken uit verslag.docx"
    assert "Notulen overleg" not in r.text and "📎 verslag.docx" in r.text  # de inhoud staat niet in het gesprek op het scherm
    assert "2 open voorstellen" in r.text and "Alles uitvoeren" in r.text
    # een vervolgvraag: het bestand gaat weer mee
    klant.post("/taken/gesprek/vraag", headers=FORM, data={"vraag": "Zijn er nog meer?", "gesprek": str(g["id"])})
    assert "<bestand naam=\"verslag.docx\">" in gevraagd[-1][1][0]["content"] and gevraagd[-1][1][-1]["content"] == "Zijn er nog meer?"
    # alles in één keer uitvoeren
    with db.pool.connection() as c:
        c.execute("UPDATE taak_voorstellen SET status = 'afgewezen' WHERE gesprek_id = %s AND id > (SELECT min(id) + 1 FROM taak_voorstellen WHERE gesprek_id = %s)",
                  (g["id"], g["id"]))
    r = klant.post(f"/taken/voorstellen/{g['id']}/alle", headers=FORM)
    assert "2 voorstellen uitgevoerd" in r.text
    with db.pool.connection() as c:
        taken = {t["titel"]: t for t in c.execute("SELECT * FROM takenbord WHERE titel IN ('Offerte opvragen', 'Begroting nalezen')").fetchall()}
    assert set(taken) == {"Offerte opvragen", "Begroting nalezen"} and taken["Offerte opvragen"]["prio"] == "hoog"
    assert "Er stonden geen open voorstellen meer." in klant.post(f"/taken/voorstellen/{g['id']}/alle", headers=FORM).text
    # een onleesbaar bestand: een duidelijke melding, geen vraag aan Noor
    n = len(gevraagd)
    r = klant.post("/taken/gesprek/vraag", headers=FORM, data={"vraag": ""}, files={"bestand": ("oud.doc", b"x", "application/msword")})
    assert "dit oude formaat kan ik niet lezen" in r.text and len(gevraagd) == n
    assert klant.post(f"/taken/voorstellen/{g['id']}/alle", headers=KOP).status_code == 403
