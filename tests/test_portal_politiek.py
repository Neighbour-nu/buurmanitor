"""Werkruimte Politiek (Promonitor) onder /politiek in Buurmanitor: alle schermen, links en doorverwijzingen.

Draait alleen met twee lege, wegwerpbare databases:
  TEST_DATABASE_URL (Buurmanitor) en TEST_POLITIEK_DATABASE_URL (Politiek).
Draaien in een eigen proces: python -m pytest tests/test_portal_politiek.py (zie tests/alles.sh).
"""
import os
import re

BM, POL = os.environ.get("TEST_DATABASE_URL"), os.environ.get("TEST_POLITIEK_DATABASE_URL")
if BM and POL:
    os.environ["DATABASE_URL"] = BM
    os.environ["POLITIEK_DATABASE_URL"] = POL
os.environ.pop("ZEROHERO_DATABASE_URL", None)
os.environ["PROXY_GEHEIM"] = "test-geheim"
os.environ["BUURMANITOR_PLANNER"] = "0"
os.environ["POLITIEK_PLANNER"] = "0"
os.environ["PORTAL_HOST"] = "buurmanitor.neighbour.nu"

import pytest  # noqa: E402

pytestmark = pytest.mark.skipif(not (BM and POL), reason="geen TEST_DATABASE_URL en TEST_POLITIEK_DATABASE_URL")

KOP = {"Remote-User": "martijn", "X-Proxy-Geheim": "test-geheim"}
FORMULIER = KOP | {"Origin": "https://buurmanitor.neighbour.nu"}
SCHERMEN = ["/", "/inbox", "/agenda", "/bijdragen", "/vragen", "/concepten", "/fractie", "/acties", "/whaller",
            "/dossiers", "/dashboard", "/adviseur", "/instellingen", "/sjablonen", "/filter", "/briefing", "/stemadvies",
            "/begroting", "/bewaking"]
LINK = re.compile(r'\b(?:href|action|src|formaction)="(/[^"]*)"|fetch\(\s*[\'"](/[^\'"]*)')


@pytest.fixture(scope="module")
def klant():
    from fastapi.testclient import TestClient  # pylint: disable=import-outside-toplevel
    from app import main  # pylint: disable=import-outside-toplevel
    assert main.politiek is not None, "Politiek is niet gekoppeld"
    with TestClient(main.app) as k:
        yield k


def test_alle_schermen_en_links(klant):
    fout = []
    for scherm in SCHERMEN:
        r = klant.get("/politiek" + scherm, headers=KOP)
        assert r.status_code == 200, (scherm, r.status_code, r.text[:300])
        for m in LINK.finditer(r.text):
            pad = m.group(1) or m.group(2)
            if not pad.startswith("//") and not pad.startswith("/politiek"):
                fout.append((scherm, pad))
    assert not fout, f"links zonder /politiek: {fout[:10]}"


def test_huisstijl_en_logo(klant):
    r = klant.get("/politiek/static/style.css", headers=KOP)
    assert r.status_code == 200 and "#2563B8" in r.text
    pagina = klant.get("/politiek/", headers=KOP).text
    assert "BUURMANITOR" in pagina and "/politiek/static/logo.svg" in pagina
    assert "fonts.googleapis" not in pagina and "unpkg.com" not in pagina


def test_doorverwijzing_krijgt_voorvoegsel(klant):
    r = klant.post("/politiek/inbox/alles-gezien", headers=FORMULIER, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/politiek/inbox")


def test_formulier_van_andere_site_geweigerd(klant):
    r = klant.post("/politiek/inbox/alles-gezien", headers=KOP | {"Origin": "https://promonitor.neighbour.nu.kwaad.nl"},
                   follow_redirects=False)
    assert r.status_code == 403


def test_word_downloads_ongewijzigd(klant):
    r = klant.get("/politiek/sjablonen/motie/leeg", headers=KOP)
    assert r.status_code == 200 and r.content[:2] == b"PK"  # een .docx is een zip


def test_portal_zelf_werkt_nog(klant):
    for pad in ["/", "/iris", "/meldingen", "/gezondheid"]:
        r = klant.get(pad, headers=KOP)
        assert r.status_code == 200, pad
    assert 'href="/politiek"' in klant.get("/", headers=KOP).text


def test_vera_leest_politiek_nieuws(klant):
    """Vera laat het gewogen politieke nieuws uit Promonitor zien (alleen lezen) en klikt door naar de bron."""
    from app.politiek import main as pm  # pylint: disable=import-outside-toplevel
    with pm.pool.connection() as c:
        c.execute("DELETE FROM stukken WHERE extern_id LIKE 'nieuws-vera-%'")
        sid = c.execute("""INSERT INTO stukken (bron, extern_id, soort, titel, datum, document_url, context, bronnaam, score, reden, onderwerp, actie)
                           VALUES ('nieuws', 'nieuws-vera-1', 'nieuws', 'College schrapt sportsubsidie', current_date, 'https://www.ed.nl/vera1',
                                   'Het college wil bezuinigen op sport.', 'ED Helmond', 84, 'Raakt het dossier sportaccommodaties.', 'sportsubsidie', 'vragen')
                           RETURNING id""").fetchone()["id"]
        c.execute("""INSERT INTO stukken (bron, extern_id, soort, titel, datum, document_url, bronnaam, score, status)
                     VALUES ('nieuws', 'nieuws-vera-2', 'nieuws', 'Genegeerd bericht', current_date, 'https://www.ed.nl/vera2', 'ED', 90, 'genegeerd')""")
    pagina = klant.get("/vera?soort=politiek", headers=KOP).text
    assert "College schrapt sportsubsidie" in pagina and "Raakt het dossier sportaccommodaties." in pagina and "vragen overwegen" in pagina
    assert "Genegeerd bericht" not in pagina and "Promonitor draait hier nog niet" not in pagina
    assert "College schrapt sportsubsidie" in klant.get("/vera", headers=KOP).text.split('class="nuitgelicht"')[1]
    r = klant.get(f"/vera/lees/politiek/{sid}", headers=KOP, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "https://www.ed.nl/vera1"
    with pm.pool.connection() as c:
        assert not c.execute("SELECT gezien FROM stukken WHERE id = %s", (sid,)).fetchone()["gezien"]  # Promonitor blijft ongemoeid
        c.execute("DELETE FROM stukken WHERE extern_id LIKE 'nieuws-vera-%'")



def test_whaller_indeling_uit_pdf(klant, monkeypatch):
    """De PDF met woordvoerders inlezen bij de commissieavond: voorstel, bevestigen, daarna vast."""
    import datetime as dt  # pylint: disable=import-outside-toplevel
    from app.politiek import main as pol, notubiz  # pylint: disable=import-outside-toplevel
    start = dt.datetime(2026, 11, 10, 19, 0)

    def punt(o, sectie="Adviserend", tijd=""):
        return {"onderwerp": o, "standaard": False, "sectie": sectie, "diepte": 0, "tijd": tijd, "portefeuillehouder": ""}
    avond = {"id": 1, "naam": "Commissieavond", "start": start, "url": "https://helmond.notubiz.nl/x", "commissies": [
        {"naam": "Commissie A", "plek": "Raadzaal", "agenda": [
            {**punt("Opening en mededelingen", ""), "standaard": True},
            punt("Afsluiten grondexploitatie Cacaofabriek e.o.", tijd="19.05-19.50"),
            punt("Aanpak evenementen locatieprofielen Helmond Centrum", "Opinierend", "20.00-21.15"),
            punt("GREX Nieuw Brandevoort", "Technische informatiebijeenkomst", "21.25-22.25")]},
        {"naam": "Commissie B", "plek": "Commissiekamer", "agenda": [
            punt("Bestedingsplan Wonen", tijd="19.05-19.50"),
            punt("Aanvraag krediet tbv aankoop voormalige politiekantoor", tijd="20.00-20.45"),
            punt("Vaststelling Omgevingsplanwijziging Burgemeester Krollaan 101", tijd="20.45-21.15")]}]}
    monkeypatch.setattr(notubiz, "evenementen", lambda van, tot: [
        {"id": 1, "soort": "commissie", "type": "assembly", "naam": "Commissieavond", "start": start, "plek": "", "url": ""}])
    monkeypatch.setattr(notubiz, "commissieavond", lambda nummer: avond)
    pol.uitvoeren("DELETE FROM whaller_invoer WHERE sleutel = 'commissie:2026-11-10'")
    pol.uitvoeren("DELETE FROM toewijzingen WHERE datum = '2026-11-10'")
    week = "/politiek/whaller?week=2026-11-09"
    assert 'action="/politiek/whaller/indeling"' in klant.get(week, headers=KOP).text

    with open(os.path.join(os.path.dirname(__file__), "politiek", "fixtures", "indeling_commissie_10-11-2026.pdf"), "rb") as f:
        r = klant.post("/politiek/whaller/indeling", headers=FORMULIER, data={"datum": "2026-11-10", "week": "2026-11-09"},
                       files={"bestand": ("Commissieavond_10-11-2026_indeling.pdf", f, "application/pdf")}, follow_redirects=False)
    assert r.status_code == 303 and "6+agendapunten+met+woordvoerders" in r.headers["location"], r.headers["location"]
    pagina = klant.get(week, headers=KOP).text
    assert pagina.count("uit de PDF:") == 6 and "uit de PDF: Niek en Petra" in pagina and "Bevestigen en opslaan" in pagina
    assert "Ook in de PDF: Sanae Voorzitter; Deliana met vakantie" in pagina
    assert "Afsluiten grondexploitatie Cacaofabriek e.o. - (19.05-19.50 uur) | @n.engbers &amp; @PetraVerdonk" in pagina
    assert "Bestedingsplan Wonen - (19.05-19.50 uur) | @martijn_buurman &amp; @StijnvanHoek" in pagina
    # Bevestigen = het formulier met de (ingevulde) keuzes opslaan.
    velden = {"soort": "commissie", "datum": "2026-11-10", "week": "2026-11-09"}
    for i, (o, wv, erbij) in enumerate((("Afsluiten grondexploitatie Cacaofabriek e.o.", "n.engbers", "PetraVerdonk"),
                                       ("Bestedingsplan Wonen", "martijn_buurman", "StijnvanHoek")), 1):
        velden |= {f"onderwerp_{i}": o, f"wv_{i}": wv, f"erbij_{i}": erbij}
    klant.post("/politiek/whaller/toewijzingen", headers=FORMULIER, data=velden)
    pagina = klant.get(week, headers=KOP).text
    assert "Bevestigen en opslaan" not in pagina and pagina.count("✓ zoals in de PDF") == 2 and "zijn bevestigd" in pagina
    # Na bevestigen stuurt de PDF niet meer bij (hier zijn er bewust maar twee opgeslagen).
    assert pagina.count("uit de PDF:") == 0
    # Een PDF zonder namen of geen PDF: nette melding.
    r = klant.post("/politiek/whaller/indeling", headers=FORMULIER, data={"datum": "2026-11-10", "week": "2026-11-09"},
                   files={"bestand": ("x.pdf", b"geen pdf", "application/pdf")}, follow_redirects=False)
    assert "fout=Dat+is+geen+PDF" in r.headers["location"]
    klant.post("/politiek/whaller/indeling/weg", headers=FORMULIER, data={"sleutel": "commissie:2026-11-10", "week": "2026-11-09"})
    assert "📄" not in klant.get(week, headers=KOP).text


def test_herschrijven_met_bijlage(klant, monkeypatch):
    """Bij 'Wat moet er anders?' een bijlage meegeven: de tekst gaat mee naar Claude, ook bij een volgende versie."""
    from psycopg.types.json import Jsonb  # pylint: disable=import-outside-toplevel
    from app.politiek import main as pol, schrijven  # pylint: disable=import-outside-toplevel
    gestart = []
    monkeypatch.setattr(schrijven, "start", lambda pool, cid: gestart.append(cid))
    k = pol.q1("""INSERT INTO concepten (soort, titel, bron, invoer, status, tekst) VALUES ('bijdrage', 'Parkeren', %s, %s, 'klaar', 'Versie een.')
                  RETURNING id""", (Jsonb({}), Jsonb({"aanwijzingen": "Schrijf een bijdrage."})))["id"]
    assert 'enctype="multipart/form-data"' in klant.get(f"/politiek/concepten/{k}", headers=KOP).text
    r = klant.post(f"/politiek/concepten/{k}/herschrijf", headers=FORMULIER, follow_redirects=False,
                   data={"aanwijzingen": "Verwerk de cijfers uit de bijlage."},
                   files=[("bijlagen", ("cijfers.txt", "Bezetting garage 92 procent in 2026.".encode(), "text/plain"))])
    nieuw = int(r.headers["location"].rsplit("/", 1)[-1])
    invoer = pol.q1("SELECT invoer FROM concepten WHERE id = %s", (nieuw,))["invoer"]
    assert gestart == [nieuw] and invoer["bijlagen"] == [{"naam": "cijfers.txt", "tekst": "Bezetting garage 92 procent in 2026."}]
    assert invoer["vorige"] == "Versie een." and invoer["aanwijzingen"] == "Verwerk de cijfers uit de bijlage."
    # Alleen een bijlage, zonder aanwijzing, mag ook; een volgende versie zonder upload houdt de bijlage.
    pol.uitvoeren("UPDATE concepten SET status = 'klaar', tekst = 'Versie twee.' WHERE id = %s", (nieuw,))
    assert "cijfers.txt" in klant.get(f"/politiek/concepten/{nieuw}", headers=KOP).text
    r = klant.post(f"/politiek/concepten/{nieuw}/herschrijf", headers=FORMULIER, follow_redirects=False, data={"aanwijzingen": "Korter."})
    derde = int(r.headers["location"].rsplit("/", 1)[-1])
    assert pol.q1("SELECT invoer FROM concepten WHERE id = %s", (derde,))["invoer"]["bijlagen"][0]["naam"] == "cijfers.txt"
    # Niets meegegeven, of een bestand dat niet te lezen is: terug met uitleg.
    r = klant.post(f"/politiek/concepten/{k}/herschrijf", headers=FORMULIER, follow_redirects=False, data={"aanwijzingen": ""})
    assert "bijlage+toe" in r.headers["location"]
    r = klant.post(f"/politiek/concepten/{k}/herschrijf", headers=FORMULIER, follow_redirects=False, data={"aanwijzingen": "x"},
                   files=[("bijlagen", ("tekening.dwg", b"\x00\x01", "application/octet-stream"))])
    assert "kon+niet+worden+gelezen" in r.headers["location"] and "Dit bestandstype" in klant.get(r.headers["location"], headers=KOP).text
    r = klant.post(f"/politiek/concepten/{k}/herschrijf", headers=FORMULIER, follow_redirects=False, data={"aanwijzingen": "x"},
                   files=[("bijlagen", ("kapot.jpg", b"\xff\xd8", "image/jpeg"))])
    assert "geen+afbeelding+die+ik+kan+openen" in r.headers["location"]
    # De opdracht aan Claude: de bijlage staat erin.
    gevraagd = []
    monkeypatch.setattr(schrijven.claude, "vraag", lambda c, rol, systeem, tekst, *a, **kw: gevraagd.append(tekst) or "Nieuwe tekst.")
    with pol.pool.connection() as c:
        schrijven.maak_concept(c, nieuw)
    assert "Bijlage die Martijn meegaf bij de aanwijzingen: cijfers.txt" in gevraagd[0] and "92 procent" in gevraagd[0]
    pol.uitvoeren("DELETE FROM concepten WHERE id IN (%s, %s, %s)", (k, nieuw, derde))


def test_herschrijven_met_schermafbeelding(klant, monkeypatch):
    """Een schermafbeelding als bijlage: Claude leest hem uit (verkleind tot JPEG), de tekst gaat mee bij het herschrijven."""
    import io  # pylint: disable=import-outside-toplevel
    from PIL import Image  # pylint: disable=import-outside-toplevel
    from psycopg.types.json import Jsonb  # pylint: disable=import-outside-toplevel
    from app.politiek import main as pol, schrijven  # pylint: disable=import-outside-toplevel
    monkeypatch.setattr(schrijven, "start", lambda pool, cid: None)
    gezien = []

    def vraag(c, rol, systeem, inhoud, model, **kw):
        gezien.append(inhoud)
        return "Bezetting parkeergarage: 92 procent — in 2026."
    monkeypatch.setattr(schrijven.claude, "vraag", vraag)
    beeld = io.BytesIO()
    Image.new("RGBA", (3000, 1500), (255, 0, 0, 128)).save(beeld, "PNG")
    k = pol.q1("""INSERT INTO concepten (soort, titel, bron, invoer, status, tekst) VALUES ('bijdrage', 'Parkeren', %s, %s, 'klaar', 'Versie een.')
                  RETURNING id""", (Jsonb({}), Jsonb({})))["id"]
    assert "Cmd-V of Ctrl-V" in klant.get(f"/politiek/concepten/{k}", headers=KOP).text
    r = klant.post(f"/politiek/concepten/{k}/herschrijf", headers=FORMULIER, follow_redirects=False, data={"aanwijzingen": ""},
                   files=[("bijlagen", ("schermafbeelding 06.40.12.png", beeld.getvalue(), "image/png"))])
    nieuw = int(r.headers["location"].rsplit("/", 1)[-1])
    b = pol.q1("SELECT invoer FROM concepten WHERE id = %s", (nieuw,))["invoer"]["bijlagen"][0]
    assert b["naam"] == "schermafbeelding 06.40.12.png" and b["tekst"] == "(Uitgelezen uit de afbeelding)\nBezetting parkeergarage: 92 procent, in 2026."
    blok = gezien[0][0]
    assert blok["type"] == "image" and blok["source"]["media_type"] == "image/jpeg"
    klein = Image.open(io.BytesIO(__import__("base64").b64decode(blok["source"]["data"])))
    assert max(klein.size) == 1800 and klein.mode == "RGB"
    pol.uitvoeren("DELETE FROM concepten WHERE id IN (%s, %s)", (k, nieuw))


def test_agendapunt_verwijderen_en_terugzetten(klant, monkeypatch):
    import datetime as dt  # pylint: disable=import-outside-toplevel
    from app.politiek import main as pol, notubiz  # pylint: disable=import-outside-toplevel
    start = dt.datetime(2026, 12, 1, 19, 0)

    def punt(o, tijd=""):
        return {"onderwerp": o, "standaard": False, "sectie": "Adviserend", "diepte": 0, "tijd": tijd, "portefeuillehouder": ""}
    avond = {"id": 2, "naam": "Commissieavond", "start": start, "url": "https://helmond.notubiz.nl/y", "commissies": [
        {"naam": "Commissie A", "plek": "Raadzaal", "agenda": [punt("Bestedingsplan Wonen", "19.05-19.50"),
                                                               punt("10 minuten t.b.v. uitloop agendapunt en wissel commissieleden")]}]}
    monkeypatch.setattr(notubiz, "evenementen", lambda van, tot: [
        {"id": 2, "soort": "commissie", "type": "assembly", "naam": "Commissieavond", "start": start, "plek": "", "url": ""}])
    monkeypatch.setattr(notubiz, "commissieavond", lambda nummer: avond)
    pol.uitvoeren("DELETE FROM agenda_verborgen")
    week = "/politiek/whaller?week=2026-11-30"
    pagina = klant.get(week, headers=KOP).text
    assert "10 minuten t.b.v. uitloop" in pagina and 'action="/politiek/agenda/verbergen"' in pagina
    r = klant.post("/politiek/agenda/verbergen", headers=FORMULIER, follow_redirects=False, data={
        "onderwerp": "10 minuten t.b.v. uitloop agendapunt en wissel commissieleden", "soort": "commissie",
        "datum": "2026-12-01", "terug": "whaller", "bereik": "overal"})
    assert r.status_code == 303 and r.headers["location"].startswith("/politiek/whaller?week=2026-12-01")
    pagina = klant.get(week, headers=KOP).text
    assert "Verwijderde agendapunten (1)" in pagina and "bij elke vergadering" in pagina
    assert "uitloop agendapunt en wissel commissieleden - " not in pagina and "| @?" not in pagina.split("Bestedingsplan Wonen")[-1][:60]
    assert "10 minuten t.b.v. uitloop" not in klant.get("/politiek/agenda?wie=alle", headers=KOP).text.split("Verwijderde agendapunten")[0]
    rid = pol.q1("SELECT id FROM agenda_verborgen")["id"]
    r = klant.post(f"/politiek/agenda/verborgen/{rid}/terug", headers=FORMULIER, data={"terug": "agenda", "wie": "alle"}, follow_redirects=True)
    assert "staat weer op de agenda" in r.text and "Verwijderde agendapunten" not in r.text
    assert klant.post("/politiek/agenda/verbergen", headers=FORMULIER, data={"onderwerp": "x", "soort": "raad", "datum": "nee",
                                                                             "bereik": "hier"}).status_code == 400


def test_spraakknop(klant):
    """De microfoonknop: het script komt mee op de pagina's en /spraak bestaat in deze werkruimte."""
    pagina = klant.get("/politiek/", headers=KOP).text
    assert '<script src="/politiek/spraak.js" defer></script>' in pagina
    assert "var AAN = " in klant.get("/politiek/spraak.js", headers=KOP).text
    r = klant.post("/politiek/spraak", headers=FORMULIER, files={"bestand": ("spraak", b"x", "audio/webm")})
    assert r.status_code == 400 and "Spraak staat uit" in r.json()["detail"]  # in de test is er geen sleutel
