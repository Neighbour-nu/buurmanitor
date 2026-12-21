"""Betalingen zonder factuur: bankregels die in Exact nog niet verwerkt zijn, naast de openstaande facturen gelegd.

Zoals Petra doet: per betaling (uitgaand en ontvangen) kijken of er een factuur tegenover staat.
- Staat er in Exact een openstaande factuur met hetzelfde bedrag (en liefst dezelfde naam): dan hoeft alleen de
  bankregel nog afgeletterd te worden. Dat kan niet via de API; Martijn doet het in Exact (Financieel > Bank en kas >
  Afschriften > Af te handelen), of Exact doet het zelf bij de volgende import.
- Staat er niets tegenover: 'factuur ontbreekt'. Martijn uploadt de factuur bij die betaling; die gaat dan door de
  gewone stroom van stukken (uitlezen, voorstel, vragen, akkoord, boeken), met de betaling als extra controle.
- Is er geen factuur nodig (bankkosten, belasting, eigen rekening, salaris), dan zet Martijn hem op 'geen factuur nodig'.
"""
import re
from decimal import Decimal

from . import ophalen
from . import voorstel as vs

GEEN_FACTUUR = re.compile(r"belastingdienst|salaris|neighbour holding|m\.?\s?j\.?\s?h\.? buurman|settlement payout|spaarrekening|"
                          r"\brente\b|transactiekosten|transactierapportage|teruggaaf", re.IGNORECASE)
CENT = Decimal("0.01")


def _woorden(t):
    return {w for w in vs.naam_sleutel(t).split() if len(w) >= 3}


def _open_posten(c, soort):
    return [r["gegevens"] for r in c.execute("SELECT gegevens FROM exact_stam WHERE soort = %s", (soort,))]


def koppel(r, posten):
    """De openstaande factuur bij deze bankregel, of None. Op bedrag; bij meer kandidaten op naam of factuurnummer.
    Pure functie. Geeft (factuur, hoe) met hoe 'naam' of 'bedrag'."""
    bedrag = abs(Decimal(str(r["bedrag"] or 0)))
    tekst = f"{r.get('relatie_naam') or ''} {r.get('omschrijving') or ''}"
    woorden = _woorden(tekst)
    kandidaten = [p for p in posten if p.get("YourRef") is not None
                  and abs(abs(Decimal(str(p.get("Amount") or 0))) - bedrag) <= CENT]
    for p in kandidaten:
        ref = str(p.get("YourRef") or "").strip()
        if (woorden & _woorden(p.get("AccountName"))) or (len(ref) >= 4 and ref.casefold() in tekst.casefold()):
            return p, "naam"
    if len(kandidaten) == 1:
        return kandidaten[0], "bedrag"
    return None, None


def overzicht(c, start):
    """{'ontbreekt': [...], 'afletteren': [...], 'geen': [...]} voor bankregels vanaf start."""
    regels = [dict(r) for r in ophalen.bank_open(c) if r["datum"] >= start and r["bedrag"]]
    afgedaan = {str(r["regel"]): r for r in c.execute("SELECT * FROM adm_bank")}
    stukken = {}
    for s in c.execute("""SELECT id, ref, status, exact_boekstuk, gelezen->'tegenpartij'->>'naam' AS naam FROM adm_stukken
                          WHERE ref LIKE 'bank:%%' AND status <> 'genegeerd' ORDER BY id"""):
        stukken[s["ref"].removeprefix("bank:")] = s
    inkoop, verkoop = _open_posten(c, "open_inkoop"), _open_posten(c, "open_verkoop")
    uit = {"ontbreekt": [], "afletteren": [], "geen": []}
    for r in regels:
        rid = str(r["id"])
        r["richting"] = "uit" if r["bedrag"] < 0 else "in"
        r["betaald"] = abs(r["bedrag"])
        r["stuk"] = stukken.get(rid)
        r["hint"] = bool(GEEN_FACTUUR.search(f"{r.get('relatie_naam') or ''} {r.get('omschrijving') or ''}"))
        if rid in afgedaan:
            r["notitie"] = afgedaan[rid]["notitie"]
            uit["geen"].append(r)
            continue
        if r["stuk"] and r["stuk"]["status"] in ("geboekt", "controle"):
            r["factuur"], r["hoe"] = None, "stuk"
            uit["afletteren"].append(r)
            continue
        factuur, hoe = koppel(r, inkoop if r["richting"] == "uit" else verkoop)
        if factuur and not r["stuk"]:
            r["factuur"], r["hoe"] = factuur, hoe
            uit["afletteren"].append(r)
        else:
            uit["ontbreekt"].append(r)
    uit["ontbreekt"].sort(key=lambda r: (r["hint"], r["stuk"] is not None, -r["datum"].toordinal()))
    return uit


def betaling(c, regel_id):
    """Eén open bankregel (voor het uploaden van de factuur erbij)."""
    return next((dict(r) for r in ophalen.bank_open(c) if str(r["id"]) == str(regel_id)), None)


def notitie(r):
    """Wat Buurmanitor bij het uitlezen meekrijgt over de betaling. Pure functie."""
    richting = "betaald aan" if r["bedrag"] < 0 else "ontvangen van"
    return (f"Hoort bij de betaling van {r['datum']:%d-%m-%Y}: € {abs(r['bedrag']):.2f} {richting} {r.get('relatie_naam') or 'onbekend'}"
            f" ({(r.get('omschrijving') or '')[:120]}). Deze factuur is dus al betaald.")[:500]


def controles(r, g):
    """Klopt de factuur bij de betaling? Waarschuwingen als zinnen. Pure functie (r: bankregel, g: gelezen gegevens)."""
    uit = []
    betaald = abs(Decimal(str(r["bedrag"])))
    if g.get("totaal") is not None and abs(Decimal(str(g["totaal"])) - betaald) > CENT:
        uit.append(f"Het totaal op de factuur ({g['totaal']}) is niet gelijk aan de betaling ({betaald:.2f}).")
    verwacht = "inkoop" if r["bedrag"] < 0 else "verkoop"
    if g.get("soort") in ("inkoop", "verkoop") and g["soort"] != verwacht and not g.get("creditnota"):
        uit.append(f"De betaling is {'uitgaand' if verwacht == 'inkoop' else 'ontvangen'}, maar dit lijkt een {g['soort']}factuur.")
    return uit


def betaling_info(c, regel_id):
    """De bankregel bij een stuk, ook als hij intussen verwerkt is: datum, dagboek, bedrag, tegenpartij, omschrijving."""
    try:
        r = c.execute("""SELECT r.*, s.gegevens->>'Description' AS dagboek_naam FROM exact_regels r
                         LEFT JOIN exact_stam s ON s.soort = 'dagboek' AND s.sleutel = r.dagboek WHERE r.id = %s::uuid""",
                      (regel_id,)).fetchone()
    except Exception:  # noqa: BLE001 (geen geldige verwijzing)
        return None
    if not r:
        return None
    r = dict(r)
    r["richting"] = "uit" if (r["bedrag"] or 0) < 0 else "in"
    r["betaald"] = abs(r["bedrag"] or 0)
    r["open"] = betaling(c, regel_id) is not None
    return r
