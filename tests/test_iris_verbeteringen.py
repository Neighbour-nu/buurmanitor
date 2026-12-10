"""Dubbele voorstellen tegenhouden, het mailverkeer per afzender of domein, doorlopende herhalende taken en de lijst met
mogelijk dubbele taken op het bord.

De databasetests draaien alleen met TEST_DATABASE_URL.
Draaien in een eigen proces: python -m pytest tests/test_iris_verbeteringen.py (zie tests/alles.sh).
"""
import datetime as dt
import json
import os

os.environ.setdefault("DATABASE_URL", os.environ.get("TEST_DATABASE_URL", "postgresql://niemand@localhost/niets"))
os.environ.pop("POLITIEK_DATABASE_URL", None)
os.environ.pop("ZEROHERO_DATABASE_URL", None)
os.environ["PROXY_GEHEIM"] = "test-geheim"
os.environ["BUURMANITOR_PLANNER"] = "0"
os.environ["PORTAL_HOST"] = "buurmanitor.neighbour.nu"
os.environ["KLUIS_SLEUTEL"] = "x5uAUzkCJN3hNJmsXBi9zLvb2Bw7l2X1z0hYwW9U6Ck="
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-test")

import pytest

from app import dubbel
from app.bram import verkeer
from app.kern import config
from app.taken import reeksen

TZ = config.TZ
DB = bool(os.environ.get("TEST_DATABASE_URL"))
KOP = {"Remote-User": "martijn", "X-Proxy-Geheim": "test-geheim"}
FORM = KOP | {"Origin": "https://buurmanitor.neighbour.nu"}


# ---------------------------------------------------------------- zonder database

def test_lijkt():
    assert dubbel.norm("📋 Terugkoppeling aan Stijn: amendementen (10-12-2026)!") == "terugkoppeling aan stijn amendementen"
    assert dubbel.lijkt("Terugkoppeling aan Stijn over amendementen", "terugkoppeling aan Stijn over de amendementen")
    assert dubbel.lijkt("Uren schrijven", "uren schrijven 11-12")
    assert not dubbel.lijkt("Factuur Upper Spire sturen", "Raadsvragen versturen")
    assert not dubbel.lijkt("", "")
    lang = "Bel Stijn over de amendementen tarieven, het urenplafond en de formulering tijdig in de verordening."
    assert dubbel.lijkt("Stijn bellen", "Terugkoppeling Stijn", lang, lang.replace("Bel", "Bellen met"))


def test_zeef():
    gezien = {"Raadsvragen versturen": "'Raadsvragen versturen' staat al op het bord: taak #7 ('Raadsvragen versturen')"}
    lijst = [{"titel": "Raadsvragen versturen"}, {"titel": "Factuur sturen"}, {"titel": "factuur sturen"}]
    houden, al = dubbel.zeef(lijst, lambda v: gezien.get(v["titel"]), lambda v: v["titel"])
    assert houden == [{"titel": "Factuur sturen"}]
    assert al == [gezien["Raadsvragen versturen"], "'factuur sturen' stond twee keer in mijn antwoord"]
    assert dubbel.erbij("Klaar.", al).startswith("Klaar.\n\nNiet opnieuw voorgesteld, want dit bestaat al:\n- 'Raadsvragen")
    assert dubbel.erbij("Klaar.", []) == "Klaar."


def test_dubbele_taken():
    taken = [{"id": 226, "titel": "Terugkoppeling Stijn amendementen", "beschrijving": "tarieven, urenplafond, tijdig", "status": "gepland"},
             {"id": 229, "titel": "Terugkoppeling Stijn amendementen", "beschrijving": "tarieven, urenplafond, tijdig", "status": "actief"},
             {"id": 230, "titel": "Terugkoppeling Stijn amendementen", "beschrijving": "", "status": "afgerond"},
             {"id": 301, "titel": "Uren schrijven ARAG", "beschrijving": "", "status": "gepland", "reeks_id": 4},
             {"id": 302, "titel": "Uren schrijven ARAG", "beschrijving": "", "status": "gepland", "reeks_id": 4},
             {"id": 180, "titel": "Salarissen en BTW betalen", "beschrijving": "", "status": "gepland"},
             {"id": 185, "titel": "Salarissen en btw betalen", "beschrijving": "", "status": "nieuw"},
             {"id": 400, "titel": "Iets anders", "beschrijving": "", "status": "nieuw"}]
    assert [[t["id"] for t in g] for g in dubbel.dubbele_taken(taken)] == [[180, 185], [226, 229]]


def test_doorlopend_formulier_en_patroon():
    v, fout = reeksen.uit_formulier({"titel": "Uren schrijven ARAG", "soort": "week", "dagen": ["ma", "di", "wo", "do", "vr"],
                                     "begindatum": "2026-12-10", "doorlopend": "1", "starttijd": "09:00"}, dt.date(2026, 12, 10))
    assert not fout and v["doorlopend"] and v["eindtijd"] == dt.time(17, 0) and v["starttijd"] is None
    assert reeksen.beschrijf(v) == "elke werkdag, klaar om 17.00, vanaf 10-12-2026; één taak tegelijk, niet in de agenda"
    v, _ = reeksen.uit_formulier({"titel": "x", "soort": "week", "dagen": ["ma"], "begindatum": "2026-12-10"}, dt.date(2026, 12, 10))
    assert v["doorlopend"] is False


def test_zoekterm_en_past():
    assert verkeer.zoekterm("ivprofessional.nl") == "ivprofessional.nl"
    assert verkeer.zoekterm("@IVprofessional.nl") == "ivprofessional.nl"
    assert verkeer.zoekterm("https://www.ivprofessional.nl/contact") == "ivprofessional.nl"
    assert verkeer.zoekterm("Jan de Vries <Jan@IVprofessional.nl>") == "jan@ivprofessional.nl"
    assert verkeer.zoekterm("Jan") == "" and verkeer.zoekterm("") == ""
    assert verkeer.past("jan@ivprofessional.nl", "ivprofessional.nl") and verkeer.past("x@mail.ivprofessional.nl", "ivprofessional.nl")
    assert not verkeer.past("jan@notivprofessional.nl", "ivprofessional.nl")
    assert verkeer.past("Jan@ivprofessional.nl", "jan@ivprofessional.nl") and not verkeer.past("piet@ivprofessional.nl", "jan@ivprofessional.nl")


def _b(dag, uur, eigen, draad="d1", onderwerp="Offerte workshop", frag="tekst", van="jan@ivprofessional.nl"):
    return {"ontvangen": dt.datetime(2026, 12, dag, uur, 0, tzinfo=TZ), "eigen": eigen, "draad": draad, "onderwerp": onderwerp,
            "fragment": frag, "van_naam": "" if eigen else "Jan", "van_adres": "m@neighbour.nu" if eigen else van,
            "aan": van if eigen else "m@neighbour.nu", "account": "Werk"}


def test_verkeer_tekst():
    t = verkeer.tekst("ivprofessional.nl", [_b(3, 14, False, frag="Kun je de offerte  sturen?"), _b(4, 9, True, frag="Hierbij de offerte"),
                                            _b(9, 10, False, draad="d2", onderwerp="Uitnodiging")], ["Privé: kon niet zoeken (x)"])
    assert t.startswith("Mailverkeer met ivprofessional.nl, de afgelopen 6 weken")
    assert "3 berichten in 2 gesprekken" in t
    assert t.index("Onderwerp: Uitnodiging") < t.index("Onderwerp: Offerte workshop")  # nieuwste gesprek eerst
    assert "- 03-12 14.00 van Jan <jan@ivprofessional.nl>: Kun je de offerte sturen?" in t
    assert "- 04-12 09.00 Martijn aan jan@ivprofessional.nl: Hierbij de offerte" in t
    assert "Laatste bericht: van Martijn (04-12), dus hij heeft al gereageerd." in t
    assert "Laatste bericht: van Jan (09-12); Martijn heeft hier (nog) niet op gereageerd." in t
    assert "(Let op: Privé: kon niet zoeken (x))" in t
    assert verkeer.tekst("", [], []).startswith("Geef een mailadres")
    assert "- geen berichten gevonden" in verkeer.tekst("x.nl", [], [])


def test_gmail_en_outlook_zoeken(monkeypatch):
    from app.bram import bronnen  # pylint: disable=import-outside-toplevel
    gevraagd = []

    def nep_gmail(tok, pad):
        gevraagd.append(pad)
        return {"messages": [{"id": "a"}, {"id": "b"}]}
    monkeypatch.setattr(bronnen, "_gmail", nep_gmail)
    monkeypatch.setattr(bronnen, "gmail_bericht", lambda tok, mid, account: {
        "extern_id": mid, "van_adres": "jan@ivprofessional.nl" if mid == "a" else "M@neighbour.nu", "labels": ["INBOX"] if mid == "a" else ["SENT"]})
    lijst = verkeer.gmail("tok", "m@neighbour.nu", "ivprofessional.nl", 42)
    assert [b["eigen"] for b in lijst] == [False, True]
    assert "%7Bfrom%3Aivprofessional.nl+to%3Aivprofessional.nl+cc%3Aivprofessional.nl%7D+newer_than%3A42d" in gevraagd[0]
    nu = dt.datetime(2026, 12, 10, 12, tzinfo=dt.timezone.utc)

    def nep_graph(tok, pad, koppen=None):
        assert "participants%3Aivprofessional.nl" in pad and koppen == {"ConsistencyLevel": "eventual"}
        return {"value": [{"id": "1", "subject": "Oud", "receivedDateTime": "2026-09-01T10:00:00Z", "from": {"emailAddress": {"address": "jan@ivprofessional.nl"}}},
                          {"id": "2", "subject": "Nieuw", "receivedDateTime": "2026-12-08T10:00:00Z", "from": {"emailAddress": {"address": "m@upperspire.nl"}},
                           "toRecipients": [{"emailAddress": {"address": "jan@ivprofessional.nl"}}]}]}
    monkeypatch.setattr(bronnen, "_graph", nep_graph)
    lijst = verkeer.outlook("tok", "m@upperspire.nl", "ivprofessional.nl", 42, nu)
    assert [(b["onderwerp"], b["eigen"]) for b in lijst] == [("Nieuw", True)]


# ---------------------------------------------------------------- met database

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
            c.execute("DELETE FROM takenreeksen")
            c.execute("DELETE FROM taak_voorstellen")
            c.execute("DELETE FROM crm_voorstellen")
            c.execute("INSERT INTO instellingen (sleutel, waarde) VALUES ('taken_vorm', 'uit') ON CONFLICT (sleutel) DO UPDATE SET waarde = 'uit'")
        yield k


def _werkdag_vanaf(d):
    while d.weekday() >= 5:
        d += dt.timedelta(days=1)
    return d


def test_doorlopende_taak(klant):
    from app.kern import db  # pylint: disable=import-outside-toplevel
    vandaag = dt.datetime.now(TZ).date()
    eerder = vandaag - dt.timedelta(days=7)  # een week terug: die keer is gemist
    werkdagen = ["ma", "di", "wo", "do", "vr"]
    with db.pool.connection() as c:
        velden, _ = reeksen.uit_formulier({"titel": "Uren schrijven ARAG", "beschrijving": "Alleen de uren van ARAG.", "prio": "middel",
                                           "soort": "week", "dagen": werkdagen, "begindatum": eerder.isoformat(), "doorlopend": "1"}, eerder)
        rid, n = reeksen.opslaan(c, velden, None, _werkdag_vanaf(eerder))
        assert n == 1
        assert reeksen.aanvullen(c, rid) == 0  # er staat er al één (te laat): geen stapel
        rijen = c.execute("SELECT * FROM takenbord WHERE reeks_id = %s", (rid,)).fetchall()
        assert len(rijen) == 1 and rijen[0]["einddatum"] == _werkdag_vanaf(eerder) and rijen[0]["eindtijd"] == dt.time(17, 0)
        assert rijen[0]["zonder_agenda"] and rijen[0]["agenda_extern"] == "" and rijen[0]["prio"] == "middel"
    pagina = klant.get("/taken", headers=KOP).text
    assert pagina.count("🔁 </span>Uren schrijven ARAG") == 1 and "te laat" in pagina
    assert "één taak tegelijk, niet in de agenda" in pagina
    # Afvinken: de volgende komt meteen, vanaf vandaag (de gemiste dagen komen niet alsnog).
    klant.post(f"/taken/{rijen[0]['id']}/status", headers=FORM, data={"status": "afgerond"})
    with db.pool.connection() as c:
        open_ = c.execute("SELECT * FROM takenbord WHERE reeks_id = %s AND status <> 'afgerond'", (rid,)).fetchall()
    assert len(open_) == 1 and open_[0]["einddatum"] == _werkdag_vanaf(vandaag)
    klant.post(f"/taken/{open_[0]['id']}/status", headers=FORM, data={"status": "afgerond"})
    with db.pool.connection() as c:
        open2 = c.execute("SELECT * FROM takenbord WHERE reeks_id = %s AND status <> 'afgerond'", (rid,)).fetchall()
        assert len(open2) == 1 and open2[0]["einddatum"] == _werkdag_vanaf(_werkdag_vanaf(vandaag) + dt.timedelta(days=1))
        # Zelf weghalen: komt niet terug, de volgende keer wel.
        c.execute("DELETE FROM takenbord WHERE id = %s", (open2[0]["id"],))
        assert reeksen.aanvullen(c, rid) == 1
        assert c.execute("SELECT einddatum FROM takenbord WHERE reeks_id = %s AND status <> 'afgerond'", (rid,)).fetchone()["einddatum"] \
            > open2[0]["einddatum"]


def test_bestaande_reeks_omzetten_en_maandelijks(klant):
    """Een gewone reeks met een stapel taken wordt doorlopend: de open taken gaan weg, er komt er één voor terug."""
    from app.kern import db  # pylint: disable=import-outside-toplevel
    vandaag = dt.datetime.now(TZ).date()
    with db.pool.connection() as c:
        velden, _ = reeksen.uit_formulier({"titel": "Uren schrijven", "soort": "week", "dagen": ["ma", "di", "wo", "do", "vr"],
                                           "begindatum": vandaag.isoformat()}, vandaag)
        rid, n = reeksen.opslaan(c, velden, None, vandaag)
        assert n > 30
        c.execute("UPDATE takenbord SET startdatum = %s, einddatum = %s WHERE id = (SELECT min(id) FROM takenbord WHERE reeks_id = %s)",
                  (vandaag - dt.timedelta(days=3), vandaag - dt.timedelta(days=3), rid))  # ook een gemiste van eerder
    r = klant.post(f"/taken/reeks/{rid}", headers=FORM, follow_redirects=False, data={
        "titel": "Uren schrijven ARAG", "beschrijving": "Alleen de uren van ARAG.", "prio": "middel", "status": "gepland", "soort": "week",
        "dagen": ["ma", "di", "wo", "do", "vr"], "interval": "1", "begindatum": vandaag.isoformat(), "doorlopend": "1"})
    assert "steeds+%C3%A9%C3%A9n+taak" in r.headers["location"], r.headers["location"]
    with db.pool.connection() as c:
        rijen = c.execute("SELECT * FROM takenbord WHERE reeks_id = %s", (rid,)).fetchall()
        assert len(rijen) == 1 and rijen[0]["titel"] == "Uren schrijven ARAG" and rijen[0]["einddatum"] == _werkdag_vanaf(vandaag)
        # Maandelijks op de 25e: na het afvinken de 25e van de volgende maand.
        velden, _ = reeksen.uit_formulier({"titel": "Salarissen, loonaangiftes, facturen en BTW betalen", "soort": "maand",
                                           "begindatum": "2026-11-25", "doorlopend": "1", "prio": "hoog"}, vandaag)
        mid, _ = reeksen.opslaan(c, velden, None, dt.date(2026, 11, 20))
        t = c.execute("SELECT * FROM takenbord WHERE reeks_id = %s", (mid,)).fetchone()
        assert t["einddatum"] == dt.date(2026, 11, 25)
        c.execute("UPDATE takenbord SET status = 'afgerond', afgerond = now() WHERE id = %s", (t["id"],))
        assert reeksen.na_afronden(c, t["id"]) == 1
        assert c.execute("SELECT einddatum FROM takenbord WHERE reeks_id = %s AND status <> 'afgerond'", (mid,)).fetchone()["einddatum"] \
            == next(d for d in (dt.date(2026, 12, 25), dt.date(2027, 1, 25), dt.date(2027, 2, 25)) if d >= vandaag)


def test_dubbele_voorstellen_en_lijst(klant):
    from app.kern import db  # pylint: disable=import-outside-toplevel
    from app.taken import web  # pylint: disable=import-outside-toplevel
    with db.pool.connection() as c:
        stijn = {"titel": "Terugkoppeling aan Stijn over amendementen", "beschrijving": "tarieven, urenplafond en 'tijdig'", "prio": "middel"}
        a, b = web.nieuw(c, stijn), web.nieuw(c, stijn)
        g = c.execute("INSERT INTO gesprekken (persona, titel) VALUES ('noor', 't') RETURNING id").fetchone()["id"]
        c.execute("INSERT INTO taak_voorstellen (gesprek_id, soort, gegevens) VALUES (%s, 'nieuw', %s)",
                  (g, json.dumps({"titel": "Raadsvragen versturen", "prio": "hoog"})))
        assert dubbel.taak(c, {"soort": "nieuw", "taak_id": None, "gegevens": {"titel": "terugkoppeling aan Stijn over de amendementen"}}) \
            .startswith("'terugkoppeling aan Stijn over de amendementen' staat al op het bord: taak #")
        assert "staat al open als voorstel #" in dubbel.taak(c, {"soort": "nieuw", "taak_id": None, "gegevens": {"titel": "Raadsvragen versturen."}})
        assert dubbel.taak(c, {"soort": "nieuw", "taak_id": None, "gegevens": {"titel": "Begroting lezen"}}) is None
        # Wijzigen: staat al zo, of dezelfde wijziging staat al open.
        assert dubbel.taak(c, {"soort": "wijzig", "taak_id": a, "gegevens": {"prio": "middel"}}) == \
            f"taak #{a} ('Terugkoppeling aan Stijn over amendementen') staat al zo"
        c.execute("INSERT INTO taak_voorstellen (gesprek_id, soort, taak_id, gegevens) VALUES (%s, 'wijzig', %s, %s)",
                  (g, a, json.dumps({"status": "afgerond"})))
        assert "dezelfde wijziging van taak" in dubbel.taak(c, {"soort": "wijzig", "taak_id": a, "gegevens": {"status": "afgerond"}})
        assert dubbel.taak(c, {"soort": "wijzig", "taak_id": a, "gegevens": {"status": "actief"}}) is None
        # Kansen en projecten.
        c.execute("INSERT INTO crm_voorstellen (gesprek_id, gegevens) VALUES (%s, %s)", (g, json.dumps({"wat": "kans", "titel": "Workshop IV-professional"})))
        assert "staat al open als voorstel" in dubbel.crm(c, {"titel": "workshop IV professional"})
        assert dubbel.crm(c, {"titel": "Lezing keepersclub"}) is None
        lijst = dubbel.open_tekst(c)
    assert lijst.startswith("# Openstaande voorstellen") and "nieuwe taak 'Raadsvragen versturen'" in lijst
    assert f"wijzig taak #{a} ('Terugkoppeling aan Stijn over amendementen'): status afgerond" in lijst
    assert "CRM-voorstel #" in lijst and "kans 'Workshop IV-professional'" in lijst
    pagina = klant.get("/taken", headers=KOP).text
    assert "Mogelijk dubbele taken" in pagina and f"#{a} Terugkoppeling" in pagina and f"#{b} Terugkoppeling" in pagina


def test_iris_en_noor_houden_dubbele_tegen(klant, monkeypatch):
    from app import iris, standup  # pylint: disable=import-outside-toplevel
    from app.kern import claude, db  # pylint: disable=import-outside-toplevel
    from app.taken import noor  # pylint: disable=import-outside-toplevel
    gezien = {}

    def nep(c, persona, systeem, berichten, model=None, max_tokens=2000, timeout=120, inspanning="low", hulpmiddelen=None, uitvoeren=None):
        gezien[persona] = (systeem, [h["name"] for h in hulpmiddelen or []], uitvoeren)
        return ('Ik zet het klaar.\n<taak>{"titel": "Terugkoppeling aan Stijn over amendementen"}</taak>\n'
                '<taak>{"titel": "Nieuwe taak die er nog niet is"}</taak>')
    monkeypatch.setattr(claude, "gesprek", nep)
    with db.pool.connection() as c:
        c.execute("DELETE FROM standups")
        g = c.execute("INSERT INTO gesprekken (persona, titel) VALUES ('noor', 'n') RETURNING id").fetchone()["id"]
        c.execute("INSERT INTO gesprek_berichten (gesprek_id, rol, tekst) VALUES (%s, 'user', 'Zet Stijn op het bord')", (g,))
        tekst = noor.antwoord(c, g)
        titels = [x["gegevens"]["titel"] for x in c.execute("SELECT gegevens FROM taak_voorstellen WHERE gesprek_id = %s", (g,)).fetchall()]
        assert titels == ["Nieuwe taak die er nog niet is"]
        assert "Niet opnieuw voorgesteld, want dit bestaat al:\n- 'Terugkoppeling aan Stijn over amendementen' staat al op het bord" in tekst
        s = standup.openen(c)
        n = c.execute("SELECT count(*) AS n FROM taak_voorstellen WHERE gesprek_id = %s", (s["gesprek_id"],)).fetchone()["n"]
        assert n == 0  # beide bestaan al (de tweede als open voorstel van Noor)
    systeem, namen, doe = gezien["iris"]
    assert namen == ["agenda_zoeken", "mailverkeer"] and "# Openstaande voorstellen" in systeem
    monkeypatch.setattr(verkeer, "uitvoeren", lambda c, invoer: f"verkeer met {invoer['wie']}")
    with db.pool.connection() as c:
        _, doe = iris.hulpmiddelen(c)
        assert doe("mailverkeer", {"wie": "ivprofessional.nl"}) == "verkeer met ivprofessional.nl"
        assert "afspraken gevonden" in doe("agenda_zoeken", {"tekst": "zzz"}) or "Geen afspraken" in doe("agenda_zoeken", {"tekst": "zzz"})


def test_verwijderknop_op_de_kaart(klant):
    from app.kern import db  # pylint: disable=import-outside-toplevel
    from app.taken import web  # pylint: disable=import-outside-toplevel
    vandaag = dt.datetime.now(TZ).date()
    with db.pool.connection() as c:
        tid = web.nieuw(c, {"titel": "Weg ermee", "beschrijving": "", "prio": "laag"})
        velden, _ = reeksen.uit_formulier({"titel": "Dagelijks iets", "soort": "week", "dagen": ["ma", "di", "wo", "do", "vr", "za", "zo"],
                                           "begindatum": vandaag.isoformat(), "doorlopend": "1"}, vandaag)
        rid, _ = reeksen.opslaan(c, velden, None, vandaag)
        eerste = c.execute("SELECT id, einddatum FROM takenbord WHERE reeks_id = %s", (rid,)).fetchone()
    pagina = klant.get("/taken", headers=KOP).text
    assert f'formaction="/taken/{tid}/weg" title="Taak verwijderen"' in pagina and "Weg ermee verwijderen" in pagina
    r = klant.post(f"/taken/{tid}/weg", headers=FORM, follow_redirects=False)
    assert "verwijderd" in r.headers["location"]
    klant.post(f"/taken/{eerste['id']}/weg", headers=FORM)
    with db.pool.connection() as c:
        assert not c.execute("SELECT 1 FROM takenbord WHERE id IN (%s, %s)", (tid, eerste["id"])).fetchone()
        nu = c.execute("SELECT einddatum FROM takenbord WHERE reeks_id = %s", (rid,)).fetchall()
    assert [x["einddatum"] for x in nu] == [eerste["einddatum"] + dt.timedelta(days=1)]  # meteen de volgende, niet dezelfde dag
