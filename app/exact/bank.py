"""Nieuwe betalingen eerder zien.

De bank wordt door Exact uitgelezen, niet door Buurmanitor. De knop 'Ophalen' in Exact is geen functie van de API: het is een script in
het ingelogde scherm van Exact (gezien op 25-12-2026). Buurmanitor kan hem dus niet zelf indrukken; daarvoor zou hij Martijns wachtwoord
en tweede stap moeten bewaren, en dat doen we niet. Wat wel kan, met alleen leesrechten:
- overdag elk uur kijken wat Exact van de bank heeft binnengehaald (naast de volledige ronde van 's nachts);
- na de knop 'Ophalen in Exact': een kwartier lang elke minuut kijken, tot de nieuwe betalingen er zijn.
"""
import datetime as dt
import threading
import time

from ..kern import config, db, planner
from . import api, ophalen

TAAK = "administratie_bank"
VAN, TOT = 7, 22  # overdag, in hele uren
RONDES, WACHT = 15, 60  # meekijken: aantal keer, en seconden ertussen
_slot = threading.Lock()
_mee = {"tot": None}

BANKREGELS = """SELECT count(*) AS n, max(r.datum) AS nieuwste FROM exact_regels r JOIN exact_stam s ON s.soort = 'dagboek' AND s.sleutel = r.dagboek
                WHERE s.gegevens->>'Type' IN ('12', '16') AND r.regel > 0 AND r.rekening <> '' AND r.rekening = btrim(s.gegevens->>'GLAccountCode')"""


def kijk(c):
    """Nieuwe boekingen en de openstaande posten uit Exact halen. Geeft (aantal nieuwe bankregels, tekst). Leest alleen."""
    k = api.koppeling(c)
    if not (k and k["geheim"] and k["divisie"] and api.ingesteld()):
        return 0, "Exact is nog niet gekoppeld"
    voor = c.execute(BANKREGELS).fetchone()["n"]
    try:
        nieuw, _ = ophalen.boekingen(c)
        ophalen.stamgegevens(c, {"open_inkoop", "open_verkoop"})
    except api.ExactFout as e:
        if isinstance(e, api.OpnieuwKoppelen):
            c.execute("UPDATE exact_koppeling SET fout = %s WHERE id = 1", (str(e),))
        return 0, f"Exact: {e}"
    c.execute("UPDATE exact_koppeling SET fout = NULL, opgehaald = now() WHERE id = 1")
    erbij = max(c.execute(BANKREGELS).fetchone()["n"] - voor, 0)
    return erbij, f"{erbij} nieuwe bankregels, {nieuw} boekingsregels nieuw of gewijzigd"


@planner.taak(TAAK, elke=dt.timedelta(hours=1))
def ronde(c):
    uur = dt.datetime.now(config.TZ).hour
    return kijk(c)[1] if VAN <= uur < TOT else "'s nachts niet"


def _meekijken():
    gevonden = False
    try:
        for _ in range(RONDES):
            time.sleep(WACHT)
            uit = []

            def werk(c, uit=uit):
                uit.append(kijk(c))
                return uit[0][1]
            planner.draai(db.achtergrond, TAAK, forceer=True, functie=werk)
            if gevonden:  # nog één keer na de eerste vondst: Exact boekt soms in delen
                break
            gevonden = bool(uit and uit[0][0])
    finally:
        with _slot:
            _mee["tot"] = None


def meekijken():
    """Start het meekijken, tenzij het al loopt."""
    with _slot:
        if _mee["tot"]:
            return False
        _mee["tot"] = dt.datetime.now(config.TZ) + dt.timedelta(seconds=RONDES * WACHT)
    threading.Thread(target=_meekijken, daemon=True, name="bank-meekijken").start()
    return True


def stand(c):
    """Voor op het scherm: tot wanneer Buurmanitor meekijkt, wanneer hij het laatst keek en de datum van de nieuwste betaling."""
    k = api.koppeling(c)
    return {"gekoppeld": bool(k and k["divisie"]), "tot": _mee["tot"], "gekeken": k["opgehaald"] if k else None,
            "nieuwste": c.execute(BANKREGELS).fetchone()["nieuwste"]}


def exact_adres(divisie):
    """Het beginscherm van Exact, waar de knop 'Ophalen' bij de bankrekening staat."""
    return f"{api.START}/docs/MenuPortal.aspx?_Division_={int(divisie)}"
