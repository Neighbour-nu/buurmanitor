"""Afletteren via de koppeling: voorlopig alleen een proef die LEEST.

De REST-API van Exact kan niet afletteren. De oudere XML-koppeling heeft wel het onderwerp MatchSets (sets van boekingen die tegen elkaar zijn
weggestreept). Deze proef vraagt voor een paar leveranciers de bestaande sets op (docs/XMLDownload.aspx, een GET) en kijkt of Buurmanitor ze
herkent in zijn eigen boekingen. Er wordt niets naar Exact geschreven. Lukt lezen, dan is schrijven (XMLUpload.aspx) nog niet bewezen: dat is stap 2.
"""
import datetime as dt
import json
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from decimal import Decimal, InvalidOperation

from . import api, betalingen, btw, stukken

XML_LEZEN = api.START + "/docs/XMLDownload.aspx"
MAX_XML = 20_000_000
PROBEREN = 3  # zoveel leveranciers, tot er een set gevonden is
SLEUTEL = "adm_matchsets"


class ProefFout(Exception):
    """Waarom de proef niet lukte, met uitslag 'dicht' (geen toegang) of 'onbekend'."""

    def __init__(self, uitslag, tekst):
        super().__init__(tekst)
        self.uitslag = uitslag


def _ophalen(c, relatie_code):
    """De XML met de sets van deze relatie. Een GET; het token gaat bij een doorverwijzing niet mee."""
    url = XML_LEZEN + "?" + urllib.parse.urlencode({"Topic": "MatchSets", "_Division_": api.divisie(c), "Params_AccountCode": relatie_code})
    verzoek = urllib.request.Request(url, headers={"User-Agent": api.AGENT, "Accept": "application/xml, text/xml"}, method="GET")
    verzoek.add_unredirected_header("Authorization", "Bearer " + api.toegang(c))
    api._wacht_op_beurt()  # pylint: disable=protected-access
    try:
        _, _, ruw = api._open(verzoek, 90)  # pylint: disable=protected-access
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise ProefFout("dicht", f"Exact laat Buurmanitor niet bij de XML-koppeling (fout {e.code}).") from e
        raise ProefFout("onbekend", f"Exact gaf fout {e.code}.") from e
    except (urllib.error.URLError, TimeoutError) as e:
        raise ProefFout("onbekend", f"Exact is nu niet bereikbaar ({getattr(e, 'reason', e)}).") from e
    return ruw


def lees_xml(ruw):
    """(sets, meldingen) uit het antwoord. Een set: {rekening, relatie, regels: [{jaar, periode, dagboek, boekstuk, bedrag}]}. Pure functie."""
    begin = ruw[:2000].lstrip(b"\xef\xbb\xbf \r\n\t").lower()
    if begin.startswith(b"<!doctype html") or b"<html" in begin:
        raise ProefFout("dicht", "Exact stuurde een webpagina (waarschijnlijk het inlogscherm) in plaats van gegevens. De XML-koppeling accepteert onze toegang dus niet.")
    if len(ruw) > MAX_XML or b"<!DOCTYPE" in ruw or b"<!ENTITY" in ruw:
        raise ProefFout("onbekend", "Exact stuurde een antwoord dat ik niet lees.")
    try:
        wortel = ET.fromstring(ruw)
    except ET.ParseError as e:
        raise ProefFout("onbekend", "Het antwoord van Exact is geen geldige XML.") from e

    def naam(e):
        return e.tag.rsplit("}", 1)[-1].lower() if isinstance(e.tag, str) else ""

    def code(e, wat):
        return next((str(k.get("code") or "").strip() for k in e if naam(k) == wat), "")

    def getal(t):
        try:
            return int(str(t).strip())
        except ValueError:
            return 0
    if naam(wortel) != "eexact":
        raise ProefFout("onbekend", "Exact stuurde andere XML dan verwacht.")
    sets = []
    for s in (e for e in wortel.iter() if naam(e) == "matchset"):
        regels = []
        for r in (e for e in s.iter() if naam(e) == "matchline"):
            try:
                bedrag = Decimal(str(r.get("amountdc") or "0"))
            except InvalidOperation:
                bedrag = None
            regels.append({"jaar": getal(r.get("finyear")), "periode": getal(r.get("finperiod")), "dagboek": str(r.get("journal") or "").strip(),
                           "boekstuk": getal(r.get("entry")), "bedrag": bedrag})
        sets.append({"rekening": code(s, "glaccount"), "relatie": code(s, "account"), "regels": regels})
    meldingen = [" ".join(" ".join(m.itertext()).split())[:300] for m in wortel.iter() if naam(m) == "message"]
    return sets, [m for m in meldingen if m]


def kandidaten(c):
    """[(code, naam)] van leveranciers waarbij de meeste facturen al afgeletterd moeten zijn: veel boekingen, niets meer open."""
    inkoop = [k for k, i in btw.stam(c, "dagboek").items() if btw._int(i.get("Type")) == 22]  # pylint: disable=protected-access
    met_open = {str(p.get("AccountCode") or "").strip() for p in betalingen._open_posten(c, "open_inkoop")}  # pylint: disable=protected-access
    rijen = c.execute("""SELECT trim(relatie_code) AS code, max(relatie_naam) AS naam, count(DISTINCT entry_id) AS n FROM exact_regels
                         WHERE dagboek = ANY(%s) AND trim(relatie_code) <> '' GROUP BY 1 ORDER BY n DESC, 1 LIMIT 40""", (inkoop,)).fetchall()
    return [(r["code"], r["naam"]) for r in sorted(rijen, key=lambda r: r["code"] in met_open)][:PROBEREN]


def _herkend(c, sets):
    """(aantal regels, hoeveel daarvan ook in onze eigen boekingen staan)."""
    regels = [r for s in sets for r in s["regels"]][:500]
    bekend = {(r["dagboek"], r["boekstuk"]) for r in c.execute("SELECT DISTINCT trim(dagboek) AS dagboek, boekstuk FROM exact_regels WHERE boekstuk = ANY(%s)",
                                                               ([r["boekstuk"] for r in regels],))}
    return len(regels), sum((r["dagboek"], r["boekstuk"]) in bekend for r in regels)


def proef(c):
    """Voert de proef uit en bewaart de uitslag: 'werkt', 'leeg', 'dicht' of 'onbekend'. Schrijft niets naar Exact."""
    uit = {"moment": dt.datetime.now(dt.timezone.utc).isoformat(), "uitslag": "leeg", "tekst": "", "bekeken": [], "voorbeeld": None}
    lijst = kandidaten(c)
    try:
        if not lijst:
            raise ProefFout("onbekend", "Er zijn nog geen inkoopboekingen opgehaald om mee te proberen.")
        for code, naam in lijst:
            sets, meldingen = lees_xml(_ophalen(c, code))
            uit["bekeken"].append(naam)
            vol = [s for s in sets if len(s["regels"]) > 1]
            if vol:
                n, raak = _herkend(c, vol)
                sluit = sum(sum((r["bedrag"] or 0 for r in s["regels"]), Decimal(0)) == 0 for s in vol)
                uit |= {"uitslag": "werkt", "tekst": f"{len(vol)} afgeletterde sets van {naam} gelezen. {sluit} daarvan komen precies op nul uit, en {raak} van de {n} boekingen "
                                                     "herkent Buurmanitor.", "voorbeeld": vol[-1]}
                break
            if meldingen:
                uit["tekst"] = "Exact meldt: " + "; ".join(meldingen[:3])
        else:
            uit["tekst"] = uit["tekst"] or f"Exact geeft netjes antwoord, maar zonder afgeletterde sets (bekeken: {', '.join(uit['bekeken'])})."
    except ProefFout as e:
        uit |= {"uitslag": e.uitslag, "tekst": str(e)}
    except api.ExactFout as e:
        uit |= {"uitslag": "onbekend", "tekst": str(e)}
    c.execute("INSERT INTO instellingen (sleutel, waarde) VALUES (%s, %s) ON CONFLICT (sleutel) DO UPDATE SET waarde = EXCLUDED.waarde",
              (SLEUTEL, json.dumps(uit, default=str)))
    stukken.log(c, None, f"proef afletteren (alleen lezen): {uit['uitslag']}. {uit['tekst']}", "martijn")
    return uit


def stand(c):
    """De laatste uitslag voor op het scherm, of None."""
    r = c.execute("SELECT waarde FROM instellingen WHERE sleutel = %s", (SLEUTEL,)).fetchone()
    if not r:
        return None
    uit = json.loads(r["waarde"])
    uit["moment"] = dt.datetime.fromisoformat(uit["moment"])
    return uit
