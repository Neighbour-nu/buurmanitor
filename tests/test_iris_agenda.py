"""Iris leest alle agenda's mee (alleen lezen): zeven dagen, per afspraak agenda, kleur en van wie, de stand van elke
agenda, en zelf zoeken op titel of datum via een hulpmiddel. Clara blijft de agenda's beheren.

De databasetests draaien alleen met TEST_DATABASE_URL.
Draaien in een eigen proces: python -m pytest tests/test_iris_agenda.py (zie tests/alles.sh).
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

from app.clara import overzicht
from app.kern import config

TZ = config.TZ
DB = bool(os.environ.get("TEST_DATABASE_URL"))


def test_kleuren():
    assert overzicht.is_geel("#F6BF26") and overzicht.is_geel("#e4c441") and overzicht.is_geel("#FAD165")
    assert not overzicht.is_geel("#F09300") and not overzicht.is_geel("#616161") and not overzicht.is_geel("#039BE5")
    assert not overzicht.is_geel("") and not overzicht.is_geel("geel")
    assert overzicht.kleurnaam("#f6bf26") == "banaan" and overzicht.kleurnaam("") == "geen kleur" and overzicht.kleurnaam("#123456") == "#123456"


def test_regel():
    a = {"titel": "Tandarts", "start": dt.datetime(2026, 12, 11, 9, 0, tzinfo=TZ), "eind": dt.datetime(2026, 12, 11, 9, 30, tzinfo=TZ),
         "heledag": False, "agenda": "Privé", "kleurnaam": "pauw", "van": "Martijn", "locatie": "Helmond"}
    assert overzicht.regel(a) == "- 09.00-09.30 Tandarts, Helmond [agenda: Privé; kleur: pauw; van Martijn]"
    b = a | {"heledag": True, "start": dt.datetime(2026, 12, 12, tzinfo=TZ), "eind": dt.datetime(2026, 12, 14, tzinfo=TZ), "locatie": "",
             "van": "Brigit", "kleurnaam": "banaan"}
    assert overzicht.regel(b) == "- hele dag t/m zo 13-12 Tandarts [agenda: Privé; kleur: banaan; van Brigit]"


def test_hulpmiddelen_lus(monkeypatch):
    """claude.gesprek voert een hulpmiddel uit en gaat dan verder met de uitslag."""
    from app.kern import claude  # pylint: disable=import-outside-toplevel
    verzonden = []
    antwoorden = [
        {"stop_reason": "tool_use", "content": [{"type": "text", "text": "Even kijken."},
                                                 {"type": "tool_use", "id": "t1", "name": "agenda_zoeken", "input": {"tekst": "tandarts"}}]},
        {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Je tandarts is vrijdag om 09.00."}]}]
    monkeypatch.setattr(claude, "verbruik_maand", lambda c: (0, 0))
    monkeypatch.setattr(claude, "_verstuur", lambda c, persona, systeem, berichten, model, ruimte, timeout, inspanning, hulpmiddelen=None:
                        verzonden.append((json.loads(json.dumps(berichten)), hulpmiddelen)) or antwoorden[len(verzonden) - 1])
    gedaan = []
    tekst = claude.gesprek(None, "iris", "s", [{"role": "user", "content": "Wanneer moet ik naar de tandarts?"}],
                           hulpmiddelen=[overzicht.HULPMIDDEL], uitvoeren=lambda naam, invoer: gedaan.append((naam, invoer)) or "vr 11-12 09.00 Tandarts")
    assert tekst == "Je tandarts is vrijdag om 09.00." and gedaan == [("agenda_zoeken", {"tekst": "tandarts"})]
    assert verzonden[1][0][-1] == {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "vr 11-12 09.00 Tandarts"}]}
    assert verzonden[0][1][0]["name"] == "agenda_zoeken"


@pytest.fixture(scope="module")
def agendas():
    if not DB:
        pytest.skip("geen TEST_DATABASE_URL")
    from fastapi.testclient import TestClient  # pylint: disable=import-outside-toplevel

    from app import (
        main,
    )
    from app.kern import db  # pylint: disable=import-outside-toplevel
    with TestClient(main.app):
        yield from _vul(db)


def _vul(db):
    nu = dt.datetime.now(TZ).replace(hour=7, minute=0, second=0, microsecond=0)
    dag = nu.replace(hour=0)
    with db.pool.connection() as c:
        c.execute("DELETE FROM agenda_koppelingen WHERE naam IN ('Privé-test', 'Raad-test')")
        prive = c.execute("""INSERT INTO agenda_koppelingen (soort, naam, account, domein, schrijven, agendas, laatst, gelukt)
                             VALUES ('google', 'Privé-test', 'm@neighbour.nu', 'prive', true, %s, %s, %s) RETURNING id""",
                          (json.dumps([{"id": "primary", "naam": "Martijn", "primair": True, "aan": True, "kleur": "#039BE5"},
                                       {"id": "brigit", "naam": "Brigit", "aan": True, "kleur": "#F6BF26", "bezet": False}]),
                           nu - dt.timedelta(minutes=5), nu - dt.timedelta(minutes=5))).fetchone()["id"]
        raad = c.execute("""INSERT INTO agenda_koppelingen (soort, naam, domein, actief, laatst, gelukt, fout)
                            VALUES ('raad', 'Raad-test', 'politiek', false, %s, %s, 'Notubiz gaf fout 503') RETURNING id""",
                         (nu - dt.timedelta(minutes=10), nu - dt.timedelta(days=2))).fetchone()["id"]
        for kid, agenda, eid, titel, d, uur, kleur in (
                (prive, "primary", "a1", "Tandarts", 1, 9, ""), (prive, "brigit", "a2", "Yoga Brigit", 2, 19, ""),
                (prive, "primary", "a3", "Lunch met Jeanette", 3, 12, "#F6BF26"), (prive, "primary", "a4", "Verre afspraak", 40, 10, ""),
                (raad, "raad", "r1", "Commissie Sociaal Domein", 4, 19, "")):
            c.execute("""INSERT INTO agenda_items (koppeling_id, agenda_id, extern_id, titel, start, eind, kleur, antwoord)
                         VALUES (%s, %s, %s, %s, %s, %s, %s, 'geen')""",
                      (kid, agenda, eid, titel, dag + dt.timedelta(days=d, hours=uur), dag + dt.timedelta(days=d, hours=uur + 1), kleur))
        yield c, nu
        c.execute("DELETE FROM agenda_koppelingen WHERE id IN (%s, %s)", (prive, raad))


def test_overzicht_voor_iris(agendas):
    c, nu = agendas
    t = overzicht.tekst(c, nu)
    assert "jij kunt ze alleen lezen, niet aanmaken, wijzigen of verwijderen" in t
    assert f"- Privé-test: opgehaald {overzicht.WEEKDAG[nu.weekday()]} {nu - dt.timedelta(minutes=5):%d-%m %H.%M}" in t
    assert "- Raad-test: opgehaald" in t and "mislukte: Notubiz gaf fout 503. Deze gegevens kunnen verouderd zijn" in t
    assert "Tandarts [agenda: Privé-test · Martijn; kleur: pauw; van Martijn]" in t
    assert "Yoga Brigit [agenda: Privé-test · Brigit; kleur: banaan; van Brigit]" in t
    assert "Lunch met Jeanette [agenda: Privé-test · Martijn; kleur: banaan; van Brigit]" in t  # eigen gele kleur: van Brigit
    assert "Commissie Sociaal Domein [agenda: Raad-test" in t  # de raadsagenda, ook als hij niet in de week staat
    assert "Verre afspraak" not in t and t.count("(vandaag)") == 1 and "(morgen)" in t


def test_zoeken(agendas):
    c, nu = agendas
    r = overzicht.zoeken(c, "verre", nu=nu)
    assert r.startswith("1 afspraken gevonden") and "Verre afspraak" in r  # buiten de zeven dagen, wel gevonden
    dag = (nu + dt.timedelta(days=4)).date().isoformat()
    r = overzicht.zoeken(c, "", dag, dag, nu=nu)
    assert "Commissie Sociaal Domein" in r and "Tandarts" not in r
    assert overzicht.zoeken(c, "kapper", nu=nu).startswith("Geen afspraken gevonden met 'kapper'")
    assert overzicht.zoeken(c, "", "morgen", nu=nu) == "Geef datums als JJJJ-MM-DD."
    doe = overzicht.uitvoeren(c)
    assert "Tandarts" in doe("agenda_zoeken", {"tekst": "tandarts"}) and doe("iets_anders", {}).startswith("Onbekend")


def test_alleen_lezen():
    """Het overzicht schrijft niets: geen INSERT, UPDATE of DELETE en geen aanroep van Clara's schrijffuncties."""
    import inspect  # pylint: disable=import-outside-toplevel
    bron = inspect.getsource(overzicht)
    for woord in ("INSERT", "UPDATE ", "DELETE", "google_maak", "google_wijzig", "verwijder(", "synchroniseer("):
        assert woord not in bron, woord
