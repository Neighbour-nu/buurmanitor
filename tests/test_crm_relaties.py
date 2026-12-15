"""CRM-relaties: contactpersonen en organisaties veel-op-veel, en verrijken met wat online te vinden is (als voorstel).
Claude (met zoeken op het web) is nagebootst. De databasetests draaien alleen met TEST_DATABASE_URL.
Draaien in een eigen proces: python -m pytest tests/test_crm_relaties.py (zie tests/alles.sh).
"""
import json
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

import pytest  # noqa: E402

from app.crm import verrijken  # noqa: E402

DB = bool(os.environ.get("TEST_DATABASE_URL"))
KOP = {"Remote-User": "martijn", "X-Proxy-Geheim": "test-geheim"}
FORM = KOP | {"Origin": "https://buurmanitor.neighbour.nu"}


def _antwoord(lijst):
    return "Ik vond een paar dingen.\n<verrijking>" + json.dumps(lijst) + "</verrijking>"


def test_uit_antwoord_controleert():
    lijst = [{"veld": "linkedin", "waarde": "http://nl.linkedin.com/in/jan-jansen/", "bron": "https://www.google.com/x", "zekerheid": "hoog"},
             {"veld": "linkedin", "waarde": "https://www.linkedin.com/in/jan-jansen"},          # dubbel
             {"veld": "instagram", "waarde": "https://www.facebook.com/jan"},                  # verkeerd domein
             {"veld": "website", "waarde": "https://www.instagram.com/jan"},                  # sociaal profiel is geen website
             {"veld": "website", "waarde": "https://janjansen.nl/"},
             {"veld": "huisadres", "waarde": "Dorpsstraat 1"},                                 # mag nooit
             {"veld": "functie", "waarde": "  Teamleider   Inkoop "},
             {"veld": "organisatie", "waarde": "Upper Spire", "zekerheid": "middel", "toelichting": "zelfde domein"},
             {"veld": "omschrijving", "waarde": "x" * 500},                                    # niet voor een contact
             "onzin"]
    uit = verrijken.uit_antwoord(_antwoord(lijst), "contact")
    assert [(v["veld"], v["waarde"]) for v in uit] == [("linkedin", "https://www.linkedin.com/in/jan-jansen"), ("website", "https://janjansen.nl"),
                                                       ("functie", "Teamleider Inkoop"), ("organisatie", "Upper Spire")]
    assert uit[0]["zekerheid"] == "hoog" and uit[3]["zekerheid"] == "middel" and uit[3]["toelichting"] == "zelfde domein"
    org = verrijken.uit_antwoord(_antwoord([{"veld": "omschrijving", "waarde": "y" * 500}, {"veld": "functie", "waarde": "x"},
                                            {"veld": "youtube", "waarde": "https://www.youtube.com/@club"}]), "organisatie")
    assert [(v["veld"], len(v["waarde"])) for v in org] == [("omschrijving", 300), ("youtube", 29)]
    assert verrijken.uit_antwoord("geen blok", "contact") == [] and verrijken.uit_antwoord("<verrijking>{kapot</verrijking>", "contact") == []
    assert verrijken.schone_url("javascript:alert(1)") == "" and verrijken.schone_url("https://a.nl/x y") == ""
    assert verrijken.canoniek("x", "https://twitter.com/jan?lang=nl") == "https://www.x.com/jan"
    assert verrijken.canoniek("facebook", "https://m.facebook.com/club/") == "https://www.facebook.com/club"
    assert verrijken.gelijk("linkedin", "https://linkedin.com/in/jan", "https://nl.linkedin.com/in/jan/") and verrijken.gelijk("plaats", "Zeist ", "zeist")


def test_vraag():
    v = verrijken.vraag_contact({"naam": "Jan Jansen", "email": "jan@upperspire.com", "functie": "", "profielen": {"linkedin": "https://l"}},
                                [{"naam": "Upper Spire", "domein": "upperspire.com"}, {"naam": "KNVB", "domein": ""}])
    assert v == ("Contactpersoon: Jan Jansen\nMaildomein: upperspire.com\nOrganisaties (bekend): Upper Spire (upperspire.com), KNVB\n"
                 "Al bekend (niet opnieuw zoeken): linkedin https://l")


def test_zoeken_op_het_web_laat_claude_verder_gaan(monkeypatch):
    """Een lange zoektocht stopt met pause_turn: dan gaat het gesprek verder tot er een antwoord is."""
    from app.kern import claude  # pylint: disable=import-outside-toplevel
    rondes = [{"stop_reason": "pause_turn", "content": [{"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "x"}}]},
              {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Klaar "}, {"type": "text", "text": "<verrijking>[]</verrijking>"}]}]
    gezien = []
    monkeypatch.setattr(claude, "verbruik_maand", lambda c: (0, 0))
    monkeypatch.setattr(claude, "_verstuur", lambda c, persona, systeem, berichten, model, ruimte, timeout, inspanning, hulpmiddelen=None:
                        gezien.append((len(berichten), hulpmiddelen)) or rondes[len(gezien) - 1])
    assert claude.gesprek(None, "iris", "s", [{"role": "user", "content": "zoek"}], hulpmiddelen=[claude.WEBZOEKEN]) == "Klaar <verrijking>[]</verrijking>"
    assert gezien == [(1, [claude.WEBZOEKEN]), (2, [claude.WEBZOEKEN])]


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
            c.execute("DELETE FROM crm_kansen")
            c.execute("DELETE FROM crm_projecten")
            c.execute("DELETE FROM crm_contacten")
            c.execute("DELETE FROM crm_organisaties")
            c.execute("DELETE FROM instellingen WHERE sleutel = 'crm_verrijken_per_dag'")
        yield k


def _c():
    from app.kern import db  # pylint: disable=import-outside-toplevel
    return db.pool.connection()


def _loc(r):
    return unquote_plus(r.headers["location"])


def test_veel_op_veel(klant):
    with _c() as c:
        us = c.execute("INSERT INTO crm_organisaties (naam, domein) VALUES ('Upper Spire', 'upperspire.com') RETURNING id").fetchone()["id"]
        jan = c.execute("INSERT INTO crm_contacten (naam, email, organisatie_id, mails) VALUES ('Jan Jansen', 'jan@upperspire.com', %s, 4) RETURNING id",
                        (us,)).fetchone()["id"]
        # De hoofdorganisatie staat via de trigger ook in de koppeltabel.
        assert c.execute("SELECT count(*) AS n FROM crm_contact_organisaties WHERE contact_id = %s AND organisatie_id = %s", (jan, us)).fetchone()["n"] == 1
    # Jan werkt ook bij de KNVB (nieuw).
    r = klant.post(f"/crm/contact/{jan}/organisatie", headers=FORM, follow_redirects=False, data={"organisatie": "KNVB", "functie": "Keeperstrainer"})
    assert "Gekoppeld" in _loc(r)
    with _c() as c:
        knvb = c.execute("SELECT id FROM crm_organisaties WHERE naam = 'KNVB'").fetchone()["id"]
    pagina = klant.get(f"/crm/contact/{jan}", headers=KOP).text
    assert f'href="/crm/organisatie/{us}">Upper Spire</a>' in pagina and f'href="/crm/organisatie/{knvb}">KNVB</a>' in pagina
    assert "Keeperstrainer" in pagina and '<span class="label">hoofd</span>' in pagina and "Zoek online" in pagina
    lijst = klant.get("/crm/relaties", headers=KOP).text
    assert "Upper Spire</a>, <a" in lijst and "Contactpersonen (1)" in lijst and "Organisaties (2)" in lijst
    orgs = klant.get("/crm/relaties?soort=organisaties", headers=KOP).text
    assert f'href="/crm/organisatie/{knvb}">KNVB</a>' in orgs and "Nieuwe organisatie" in orgs
    assert "Jan Jansen" in klant.get(f"/crm/organisatie/{knvb}", headers=KOP).text
    # Bij de KNVB nog een contactpersoon, op mailadres (nieuw contact).
    r = klant.post(f"/crm/organisatie/{knvb}/contact", headers=FORM, follow_redirects=False, data={"contact": "piet@knvb.nl", "functie": "Coördinator"})
    assert "gekoppeld" in _loc(r)
    with _c() as c:
        piet = c.execute("SELECT * FROM crm_contacten WHERE email = 'piet@knvb.nl'").fetchone()
        assert piet["organisatie_id"] == knvb
        assert c.execute("SELECT functie FROM crm_contact_organisaties WHERE contact_id = %s", (piet["id"],)).fetchone()["functie"] == "Coördinator"
    # De hoofdorganisatie ontkoppelen: de andere wordt hoofd; de organisatie zelf blijft bestaan.
    klant.post(f"/crm/contact/{jan}/organisatie/{us}/weg", headers=FORM)
    with _c() as c:
        assert c.execute("SELECT organisatie_id FROM crm_contacten WHERE id = %s", (jan,)).fetchone()["organisatie_id"] == knvb
        assert c.execute("SELECT 1 FROM crm_organisaties WHERE id = %s", (us,)).fetchone()
    # Profiellinks met de hand; een rare link wordt genegeerd.
    klant.post(f"/crm/contact/{jan}", headers=FORM, data={"naam": "Jan Jansen", "email": "jan@upperspire.com",
                                                          "profiel_linkedin": "linkedin.com/in/jan", "profiel_x": "javascript:x"})
    with _c() as c:
        p = c.execute("SELECT profielen, organisatie_id FROM crm_contacten WHERE id = %s", (jan,)).fetchone()
    assert p["profielen"] == {"linkedin": "https://www.linkedin.com/in/jan"} and p["organisatie_id"] == knvb  # leeg veld: hoofd blijft


def test_verrijken_als_voorstel(klant):
    from app.kern import claude  # pylint: disable=import-outside-toplevel
    with _c() as c:
        jan = c.execute("SELECT id FROM crm_contacten WHERE naam = 'Jan Jansen'").fetchone()["id"]
        c.execute("UPDATE crm_contacten SET profielen = '{\"x\": \"https://www.x.com/jan\"}' WHERE id = %s", (jan,))
        gevraagd = []

        def nep(c_, persona, systeem, berichten, max_tokens=0, timeout=0, hulpmiddelen=None):
            gevraagd.append((persona, berichten[0]["content"], hulpmiddelen))
            return _antwoord([{"veld": "linkedin", "waarde": "https://www.linkedin.com/in/jan-jansen-keeper", "bron": "https://www.linkedin.com/in/jan-jansen-keeper",
                               "zekerheid": "hoog", "toelichting": "zelfde naam en KNVB"},
                              {"veld": "x", "waarde": "https://twitter.com/jan_jansen"},          # er staat al een X-profiel
                              {"veld": "organisatie", "waarde": "KNVB"},                           # al gekoppeld
                              {"veld": "organisatie", "waarde": "Keepersschool Zuid"},
                              {"veld": "instagram", "waarde": "https://www.instagram.com/jan.keeper"}])
        assert verrijken.verrijk(c, "contact", jan, nep) == 3
        assert gevraagd[0][0] == "iris" and gevraagd[0][2] == [claude.WEBZOEKEN] and "Contactpersoon: Jan Jansen" in gevraagd[0][1]
        assert verrijken.verrijk(c, "contact", jan, nep) == 0  # al voorgesteld: niet nog eens
        v = {x["veld"] + x["waarde"]: x["id"] for x in verrijken.open_voorstellen(c, "contact", jan)}
    pagina = klant.get(f"/crm/contact/{jan}", headers=KOP).text
    assert "Gevonden online" in pagina and "jan-jansen-keeper" in pagina and "zelfde naam en KNVB" in pagina and "Klopt niet" in pagina
    assert "🔎 3" in klant.get("/crm/relaties", headers=KOP).text
    r = klant.post(f"/crm/verrijking/{v['linkedinhttps://www.linkedin.com/in/jan-jansen-keeper']}/overnemen", headers=FORM, follow_redirects=False)
    assert "LinkedIn overgenomen" in _loc(r)
    klant.post(f"/crm/verrijking/{v['organisatieKeepersschool Zuid']}/overnemen", headers=FORM)
    klant.post(f"/crm/verrijking/{v['instagramhttps://www.instagram.com/jan.keeper']}/afwijzen", headers=FORM)
    with _c() as c:
        p = c.execute("SELECT profielen FROM crm_contacten WHERE id = %s", (jan,)).fetchone()["profielen"]
        assert p["linkedin"] == "https://www.linkedin.com/in/jan-jansen-keeper" and "instagram" not in p
        assert c.execute("""SELECT 1 FROM crm_contact_organisaties k JOIN crm_organisaties o ON o.id = k.organisatie_id
                            WHERE k.contact_id = %s AND o.naam = 'Keepersschool Zuid'""", (jan,)).fetchone()
        assert verrijken.verrijk(c, "contact", jan, nep) == 0  # afgewezen komt niet terug
        assert verrijken.open_voorstellen(c, "contact", jan) == []

        def stuk(*a, **k):
            raise claude.ClaudeFout("Zoeken op het web staat uit voor deze organisatie.")
        verrijken.verrijk(c, "contact", jan, stuk)
        assert c.execute("SELECT verrijk_fout FROM crm_contacten WHERE id = %s", (jan,)).fetchone()["verrijk_fout"].startswith("Zoeken op het web")
        # Organisatie: omschrijving, plaats en website.
        knvb = c.execute("SELECT id FROM crm_organisaties WHERE naam = 'KNVB'").fetchone()["id"]
        assert verrijken.verrijk(c, "organisatie", knvb, lambda *a, **k: _antwoord([
            {"veld": "website", "waarde": "https://www.knvb.nl"}, {"veld": "plaats", "waarde": "Zeist"},
            {"veld": "omschrijving", "waarde": "De Nederlandse voetbalbond."}])) == 3
        for x in verrijken.open_voorstellen(c, "organisatie", knvb):
            verrijken.overnemen(c, x["id"])
        o = c.execute("SELECT website, plaats, omschrijving FROM crm_organisaties WHERE id = %s", (knvb,)).fetchone()
    assert (o["website"], o["plaats"], o["omschrijving"]) == ("https://www.knvb.nl", "Zeist", "De Nederlandse voetbalbond.")
    assert "De Nederlandse voetbalbond." in klant.get(f"/crm/organisatie/{knvb}", headers=KOP).text


def test_automatisch_alleen_zakelijk(klant, monkeypatch):
    with _c() as c:
        c.execute("UPDATE crm_contacten SET verrijkt = NULL")
        c.execute("UPDATE crm_organisaties SET verrijkt = NULL")
        prive = c.execute("INSERT INTO crm_contacten (naam, email) VALUES ('Buurvrouw', 'buur@gmail.com') RETURNING id").fetchone()["id"]
        weg = c.execute("INSERT INTO crm_contacten (naam, email, verborgen) VALUES ('Robot', 'x@bedrijf.nl', true) RETURNING id").fetchone()["id"]
        rij = [(x["soort"], x["id"]) for x in verrijken.wachtrij(c, 50)]
        assert ("contact", prive) not in rij and ("contact", weg) not in rij
        assert {s for s, _ in rij} == {"contact", "organisatie"}
        gedaan = []
        monkeypatch.setattr(verrijken, "verrijk", lambda c_, soort, rid, gesprek=None: gedaan.append((soort, rid)) or 1)
        assert verrijken.taak_verrijken(c) == "3 nieuwe voorstellen" and len(gedaan) == 3  # hooguit drie per uur
        c.execute("INSERT INTO instellingen (sleutel, waarde) VALUES ('crm_verrijken_per_dag', '0') ON CONFLICT (sleutel) DO UPDATE SET waarde = '0'")
        assert verrijken.taak_verrijken(c).startswith("vandaag al")
    r = klant.post("/crm/verrijken/instellen", headers=FORM, follow_redirects=False, data={"per_dag": "7"})
    assert "hooguit 7 per dag" in _loc(r) and 'value="7"' in klant.get("/crm/instellingen", headers=KOP).text
    # De knop 'Zoek online' zet het op de achtergrond.
    gestart = []
    monkeypatch.setattr(verrijken, "op_achtergrond", lambda pool, soort, rid: gestart.append((soort, rid)))
    r = klant.post(f"/crm/verrijk/contact/{prive}", headers=FORM, follow_redirects=False)
    assert gestart == [("contact", prive)] and "zoekt online" in _loc(r)
    assert klant.post(f"/crm/verrijk/iets/{prive}", headers=FORM).status_code == 404


# ---------------------------------------------------------------- samenvoegen

def test_sleutel():
    from app.crm import samenvoegen  # pylint: disable=import-outside-toplevel
    assert samenvoegen.sleutel("Upper Spire B.V.") == samenvoegen.sleutel("upperspire") == "upperspire"
    assert samenvoegen.sleutel("Stichting Keepersschool Zuid") == "keepersschoolzuid"
    assert samenvoegen.sleutel("José  Müller") == "josemuller"


def test_contacten_samenvoegen(klant):
    from app.crm import relaties  # pylint: disable=import-outside-toplevel
    with _c() as c:
        us = c.execute("INSERT INTO crm_organisaties (naam, domein) VALUES ('Spire Test', 'spiretest.nl') RETURNING id").fetchone()["id"]
        bond = c.execute("INSERT INTO crm_organisaties (naam) VALUES ('Bond Test') RETURNING id").fetchone()["id"]
        a = c.execute("""INSERT INTO crm_contacten (naam, email, organisatie_id, mails, profielen, notitie)
                         VALUES ('Karel de Groot', 'karel@spiretest.nl', %s, 5, '{"linkedin": "https://www.linkedin.com/in/karel"}', 'Eerste')
                         RETURNING id""", (us,)).fetchone()["id"]
        b = c.execute("""INSERT INTO crm_contacten (naam, email, organisatie_id, mails, functie, profielen, notitie)
                         VALUES ('Karel de  Groot', 'karel.groot@gmail.com', %s, 3, 'Trainer',
                                 '{"linkedin": "https://www.linkedin.com/in/ander", "instagram": "https://www.instagram.com/karel"}', 'Tweede')
                         RETURNING id""", (bond,)).fetchone()["id"]
        c.execute("UPDATE crm_contact_organisaties SET functie = 'Keeperstrainer' WHERE contact_id = %s", (b,))
        act = c.execute("SELECT code FROM crm_activiteiten LIMIT 1").fetchone()["code"]
        kans = c.execute("INSERT INTO crm_kansen (titel, activiteit, fase, contact_id) VALUES ('Clinic', %s, %s, %s) RETURNING id",
                         (act, __import__("app.crm.model", fromlist=["x"]).eerste_fase(act), b)).fetchone()["id"]
        c.execute("INSERT INTO crm_verrijkingen (contact_id, veld, waarde) VALUES (%s, 'x', 'https://www.x.com/karel')", (b,))
    lijst = klant.get("/crm/relaties", headers=KOP).text
    assert "Mogelijk dubbel" in lijst and f"/crm/samenvoegen?soort=contact&houden={a}&weg={b}" in lijst.replace("&amp;", "&")
    pagina = klant.get(f"/crm/contact/{a}", headers=KOP).text
    assert f"Karel de  Groot &lt;karel.groot@gmail.com&gt; #{b}" in pagina
    voorbeeld = klant.get(f"/crm/samenvoegen?soort=contact&houden={a}&met=Karel+de+Groot+%23{b}", headers=KOP).text
    assert "Gaat erin op" in voorbeeld and "karel.groot@gmail.com" in voorbeeld and "1 kansen" in voorbeeld and "Omdraaien" in voorbeeld
    r = klant.post("/crm/samenvoegen", headers=FORM, follow_redirects=False, data={"soort": "contact", "houden": str(a), "weg": str(b)})
    assert r.headers["location"].startswith(f"/crm/contact/{a}") and "is samengevoegd met" in _loc(r)
    with _c() as c:
        assert not c.execute("SELECT 1 FROM crm_contacten WHERE id = %s", (b,)).fetchone()
        p = c.execute("SELECT * FROM crm_contacten WHERE id = %s", (a,)).fetchone()
        assert p["functie"] == "Trainer" and p["mails"] == 8 and p["andere_emails"] == ["karel.groot@gmail.com"]
        assert p["profielen"] == {"linkedin": "https://www.linkedin.com/in/karel", "instagram": "https://www.instagram.com/karel"}
        assert p["notitie"] == "Eerste\n\nTweede" and p["organisatie_id"] == us
        assert {(r["organisatie_id"], r["functie"]) for r in c.execute(
            "SELECT organisatie_id, functie FROM crm_contact_organisaties WHERE contact_id = %s", (a,)).fetchall()} == {(us, ""), (bond, "Keeperstrainer")}
        assert c.execute("SELECT contact_id FROM crm_kansen WHERE id = %s", (kans,)).fetchone()["contact_id"] == a
        assert c.execute("SELECT count(*) AS n FROM crm_verrijkingen WHERE contact_id = %s", (a,)).fetchone()["n"] == 1
        # Nieuwe mail van het oude adres komt bij het contact dat je hield.
        assert relaties.contact_voor_adres(c, "Karel.Groot@gmail.com")["id"] == a
    assert klant.post("/crm/samenvoegen", headers=FORM, follow_redirects=False,
                      data={"soort": "contact", "houden": str(a), "weg": str(a)}).headers["location"].startswith("/crm/relaties?fout=")
    assert "Kies uit de lijst" in _loc(klant.get(f"/crm/samenvoegen?soort=contact&houden={a}&met=Karel", headers=KOP, follow_redirects=False))


def test_organisaties_samenvoegen(klant):
    from app.crm import relaties  # pylint: disable=import-outside-toplevel
    with _c() as c:
        h = c.execute("INSERT INTO crm_organisaties (naam, domein) VALUES ('Doelpunt Test', 'doelpunttest.nl') RETURNING id").fetchone()["id"]
        w = c.execute("""INSERT INTO crm_organisaties (naam, domein, plaats, omschrijving, profielen)
                         VALUES ('DoelpuntTest B.V.', 'doelpunt-test.com', 'Eindhoven', 'Keepershandschoenen',
                                 '{"instagram": "https://www.instagram.com/doelpunt"}') RETURNING id""").fetchone()["id"]
        p1 = c.execute("INSERT INTO crm_contacten (naam, email, organisatie_id) VALUES ('Ans Doel', 'ans@doelpunttest.nl', %s) RETURNING id", (h,)).fetchone()["id"]
        p2 = c.execute("INSERT INTO crm_contacten (naam, email, organisatie_id) VALUES ('Bas Doel', 'bas@doelpunt-test.com', %s) RETURNING id", (w,)).fetchone()["id"]
        c.execute("INSERT INTO crm_contact_organisaties (contact_id, organisatie_id) VALUES (%s, %s)", (p1, w))  # Ans bij beide
    orgs = klant.get("/crm/relaties?soort=organisaties", headers=KOP).text
    assert f"/crm/samenvoegen?soort=organisatie&houden={h}&weg={w}" in orgs.replace("&amp;", "&")
    klant.post("/crm/samenvoegen", headers=FORM, data={"soort": "organisatie", "houden": str(h), "weg": str(w)})
    with _c() as c:
        assert not c.execute("SELECT 1 FROM crm_organisaties WHERE id = %s", (w,)).fetchone()
        o = c.execute("SELECT * FROM crm_organisaties WHERE id = %s", (h,)).fetchone()
        assert (o["plaats"], o["omschrijving"], o["andere_domeinen"]) == ("Eindhoven", "Keepershandschoenen", ["doelpunt-test.com"])
        assert o["profielen"] == {"instagram": "https://www.instagram.com/doelpunt"}
        assert c.execute("SELECT organisatie_id FROM crm_contacten WHERE id = %s", (p2,)).fetchone()["organisatie_id"] == h
        assert sorted(r["contact_id"] for r in c.execute("SELECT contact_id FROM crm_contact_organisaties WHERE organisatie_id = %s",
                                                         (h,)).fetchall()) == sorted([p1, p2])
        # Een nieuw adres op het oude domein komt bij de organisatie die je hield.
        assert relaties.contact_voor_adres(c, "cees@doelpunt-test.com")["organisatie_id"] == h
    pagina = klant.get(f"/crm/organisatie/{h}", headers=KOP).text
    assert "Ook bekend onder: doelpunt-test.com" in pagina and "Is dit dezelfde organisatie als" in pagina
