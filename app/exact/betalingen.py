"""Betalingen zonder factuur: bankregels die in Exact nog niet verwerkt zijn, naast de openstaande facturen gelegd.

Zoals Petra doet: per betaling (uitgaand en ontvangen) kijken of er een factuur tegenover staat.
- Staat er in Exact een openstaande factuur met hetzelfde bedrag (en liefst dezelfde naam): dan hoeft alleen de
  bankregel nog afgeletterd te worden. Dat kan niet via de API; Martijn doet het in Exact (Financieel > Bank en kas >
  Afschriften > Af te handelen), of Exact doet het zelf bij de volgende import.
- Staat er niets tegenover: 'factuur ontbreekt'. Martijn uploadt de factuur bij die betaling; die gaat dan door de
  gewone stroom van stukken (uitlezen, voorstel, vragen, akkoord, boeken), met de betaling als extra controle.
- Is er geen factuur nodig (bankkosten, belasting, eigen rekening, salaris), dan zet Martijn hem op 'geen factuur nodig'.
"""
import datetime as dt
import re
from decimal import Decimal

from ..kern import config
from . import api, btw, ophalen
from . import voorstel as vs

GEEN_FACTUUR = re.compile(r"belastingdienst|salaris|neighbour holding|m\.?\s?j\.?\s?h\.? buurman|settlement payout|spaarrekening|"
                          r"\brente\b|transactiekosten|transactierapportage|teruggaaf", re.IGNORECASE)
CENT = Decimal("0.01")

# Vaste redenen waarom een betaling geen factuur nodig heeft, met wat er in Exact nog mee moet gebeuren.
REDENEN = {
    "geen_bon": ("Geen bon of factuur beschikbaar", "Boeken als kosten zonder btw-aftrek."),
    "prive": ("Privé-uitgave", "Boeken op de rekening-courant."),
    "belasting": ("Belasting (btw, loonheffing, vennootschapsbelasting)", "Boeken op de belastingrekening (toewijzingsregel)."),
    "salaris": ("Salaris of voorschot salaris", "Boeken op de tussenrekening nettolonen (toewijzingsregel)."),
    "eigen_rekening": ("Overboeking tussen eigen rekeningen of de rekening-courant", "Boeken op de rekening-courant of de andere rekening."),
    "bankkosten": ("Bankkosten of rente", "Boeken op bankkosten of rente (toewijzingsregel)."),
    "psp": ("Uitbetaling van Mollie of Stripe (omzet al geboekt)", "Afletteren tegen de tussenrekening van Mollie of Stripe."),
    "terugbetaling": ("Terugbetaling of creditering", "Afletteren tegen de oorspronkelijke factuur."),
    "anders": ("Anders (zie toelichting)", ""),
}
REDEN_HINTS = [
    ("belasting", re.compile(r"belastingdienst", re.IGNORECASE)),
    ("salaris", re.compile(r"salaris|nettoloon|loon\b", re.IGNORECASE)),
    ("eigen_rekening", re.compile(r"neighbour holding|m\.?\s?j\.?\s?h\.? buurman|spaarrekening|hypotheek", re.IGNORECASE)),
    ("bankkosten", re.compile(r"transactiekosten|transactierapportage|\brente\b|kosten betaalrekening", re.IGNORECASE)),
    ("psp", re.compile(r"settlement payout|stichting mollie payments", re.IGNORECASE)),
]


def reden_voorstel(r):
    """De meest waarschijnlijke vaste reden bij een bankregel, of ''. Pure functie."""
    tekst = f"{r.get('relatie_naam') or ''} {r.get('omschrijving') or ''}"
    return next((code for code, patroon in REDEN_HINTS if patroon.search(tekst)), "")


# ---------------------------------------------------------------- welke maanden: alles waarvan de btw nog niet is ingediend

AANGIFTE_IN_BANK = re.compile(r"\bOB\.?\s?(" + "|".join(btw.MAANDEN) + r")\.?\s?(\d{2})\b", re.IGNORECASE)


def ingediend_uit_bank(c):
    """Maanden waarvan een teruggaaf of betaling met 'OB.<MND>.<JJ>' in de bank staat: die aangifte is gedaan."""
    uit = set()
    for r in c.execute(r"""SELECT omschrijving FROM exact_regels WHERE omschrijving ~* 'OB\.?\s?[A-Z]{3}\.?\s?[0-9]{2}'
                          AND datum >= now() - interval '15 months'"""):
        m = AANGIFTE_IN_BANK.search(r["omschrijving"] or "")
        if m:
            uit.add((2000 + int(m.group(2)), btw.MAANDEN.index(m.group(1).upper()) + 1))
    return uit


def _volgende(jaar, maand):
    return (jaar + (maand == 12), maand % 12 + 1)


def periode(c, vandaag=None):
    """Vanaf welke maand Buurmanitor betalingen zonder factuur toont: de eerste maand waarvan de btw-aangifte nog niet
    is ingediend. Wat is ingediend: wat Martijn aanvinkte, en wat aan een teruggaaf of betaling in de bank te zien is.
    Is er nog niets bekend, dan geldt de termijn: de aangifte over een maand moet eind de maand erna binnen zijn.
    Geeft {start, laatst (jaar, maand) of None, bron, maanden (namen)}."""
    vandaag = vandaag or dt.datetime.now(config.TZ).date()
    handmatig = {(r["jaar"], r["maand"]) for r in c.execute("SELECT jaar, maand FROM adm_btw_ingediend")}
    bank = ingediend_uit_bank(c)
    kandidaten = [(m, "aangevinkt") for m in handmatig] + [(m, "gezien in de bank") for m in bank]
    if kandidaten:
        laatst, bron = max(kandidaten)
    else:
        j, m = vandaag.year, vandaag.month - 2
        if m < 1:
            j, m = j - 1, m + 12
        laatst, bron = (j, m), "aangenomen op de termijn (eind van de maand erna)"
    j, m = _volgende(*laatst)
    start = dt.date(j, m, 1)
    maanden, (jj, mm) = [], (j, m)
    while dt.date(jj, mm, 1) <= vandaag:
        maanden.append(f"{btw.MAANDNAMEN[mm - 1]} {jj}")
        jj, mm = _volgende(jj, mm)
    return {"start": start, "laatst": laatst, "laatst_naam": f"{btw.MAANDNAMEN[laatst[1] - 1]} {laatst[0]}", "bron": bron,
            "maanden": maanden, "volgende": (j, m), "volgende_naam": f"{btw.MAANDNAMEN[m - 1]} {j}", "handmatig": laatst in handmatig}


def _woorden(t):
    return {w for w in vs.naam_sleutel(t).split() if len(w) >= 3}


def _open_posten(c, soort):
    """Openstaande facturen (geen losse betalingen): alleen posten uit een inkoop- of verkoopdagboek."""
    dagboeken = {k for k, i in btw.stam(c, "dagboek").items() if btw._int(i.get("Type")) == (22 if soort == "open_inkoop" else 20)}  # pylint: disable=protected-access
    rijen = [r["gegevens"] for r in c.execute("SELECT gegevens FROM exact_stam WHERE soort = %s", (soort,))]
    if not dagboeken:
        return [p for p in rijen if p.get("YourRef") is not None]
    return [p for p in rijen if str(p.get("JournalCode") or "").strip() in dagboeken]


def factuurnummer(p):
    """Het nummer om een openstaande post aan te herkennen: bij verkoop het factuurnummer, anders uw ref. Pure functie."""
    return str(p.get("InvoiceNumber") or "").strip() or str(p.get("YourRef") or "").strip() or str(p.get("EntryNumber") or "")


def kandidaat_facturen(r, posten, aantal=8):
    """Openstaande facturen om uit te kiezen bij een betaling: eerst met hetzelfde bedrag of dezelfde naam. Pure functie."""
    bedrag = abs(Decimal(str(r["bedrag"] or 0)))
    woorden = _woorden(f"{r.get('relatie_naam') or ''} {r.get('omschrijving') or ''}")
    tekst = f"{r.get('omschrijving') or ''}".casefold()

    def score(p):
        verschil = abs(abs(Decimal(str(p.get("Amount") or 0))) - bedrag)
        nr = factuurnummer(p)
        return (0 if verschil <= CENT else 1, 0 if (woorden & _woorden(p.get("AccountName"))) or (len(nr) >= 4 and nr.casefold() in tekst) else 1,
                verschil)
    return sorted(posten, key=score)[:aantal]


def koppel(r, posten):
    """De openstaande factuur bij deze bankregel, of None. Op bedrag; bij meer kandidaten op naam of factuurnummer.
    Pure functie. Geeft (factuur, hoe) met hoe 'naam' of 'bedrag'."""
    bedrag = abs(Decimal(str(r["bedrag"] or 0)))
    tekst = f"{r.get('relatie_naam') or ''} {r.get('omschrijving') or ''}"
    woorden = _woorden(tekst)
    kandidaten = [p for p in posten if abs(abs(Decimal(str(p.get("Amount") or 0))) - bedrag) <= CENT]
    for p in kandidaten:
        ref = factuurnummer(p)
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
    nee = {(r["ref"], r["hid"]) for r in c.execute("SELECT ref, hid FROM adm_debiteur_nee WHERE bron = 'bank'")}
    from . import declaratie  # pylint: disable=import-outside-toplevel  (declaratie gebruikt deze module)
    declaraties = c.execute("SELECT id, nummer, totaal, boekstuk FROM adm_declaratie WHERE status IN ('geboekt', 'controle')").fetchall()
    uit = {"ontbreekt": [], "afletteren": [], "geen": []}
    for r in regels:
        rid = str(r["id"])
        r["richting"] = "uit" if r["bedrag"] < 0 else "in"
        r["betaald"] = abs(r["bedrag"])
        r["stuk"] = stukken.get(rid)
        r["hint"] = bool(GEEN_FACTUUR.search(f"{r.get('relatie_naam') or ''} {r.get('omschrijving') or ''}"))
        r["reden_voorstel"] = reden_voorstel(r)
        if rid in afgedaan and afgedaan[rid]["status"] == "factuur" and afgedaan[rid]["factuur"]:
            r["factuur"], r["hoe"] = afgedaan[rid]["factuur"], "gekozen"
            r["deel"] = abs(abs(Decimal(str(r["factuur"].get("Amount") or 0))) - r["betaald"]) > CENT
            uit["afletteren"].append(r)
            continue
        if rid in afgedaan:
            r["notitie"] = afgedaan[rid]["notitie"]
            r["reden"] = afgedaan[rid]["reden"]
            uit["geen"].append(r)
            continue
        if r["stuk"] and r["stuk"]["status"] in ("geboekt", "controle"):
            r["factuur"], r["hoe"] = None, "stuk"
            uit["afletteren"].append(r)
            continue
        r["declaraties"] = declaratie.uitbetaling(r, declaraties)
        if r["declaraties"]:
            r["factuur"], r["hoe"] = None, "declaratie"
            uit["afletteren"].append(r)
            continue
        posten = inkoop if r["richting"] == "uit" else [p for p in verkoop if (rid, str(p.get("HID"))) not in nee]
        factuur, hoe = koppel(r, posten)
        if factuur and not r["stuk"]:
            r["factuur"], r["hoe"] = factuur, hoe
            uit["afletteren"].append(r)
        else:
            r["exact_facturen"] = [] if r["stuk"] else kandidaat_facturen(r, posten)
            uit["ontbreekt"].append(r)
    uit["ontbreekt"].sort(key=lambda r: (r["hint"], r["stuk"] is not None, -r["datum"].toordinal()))
    uit["geen"].sort(key=lambda r: (r.get("reden") or "zzz", -r["datum"].toordinal()))
    return uit


def betaling(c, regel_id):
    """Eén open bankregel (voor het uploaden van de factuur erbij)."""
    return next(iter(ophalen.bank_open(c, regel_id)), None)


def al_als_kosten(c, regel_id):
    """De kostenrekening(en) waarop deze bankbetaling in Exact al direct geboekt is, als [(code, naam)]. Komt er dan ook nog een
    factuur in het inkoopboek, dan staan de kosten er twee keer."""
    gg = vs.Gegevens(c)
    r = next(iter(ophalen.bank_regels(c, regel_id)), None)
    if any(str(gg.rekeningen.get(k, {}).get("Type")) == "22" for k in (r or {}).get("tegen") or []):
        return []  # gesplitst: de factuur via crediteuren en de rest (fooi) op kosten, dus niet dubbel
    return [(k, gg.rekening_naam(k)) for k in (r or {}).get("tegen") or [] if gg.is_resultaat(k)
            and gg.rekeningen[k].get("BalanceType") != "B" and not any(w in gg.rekening_naam(k).casefold() for w in ophalen.ONBESTEMD)]


def dubbel_geboekt(c):
    """Kosten die waarschijnlijk twee keer in Exact staan: de bankbetaling staat direct op een kostenrekening, en er is ook een
    factuur geboekt. Twee manieren om dat te zien: Buurmanitor boekte de factuur bij die betaling, of er staat nog een
    inkoopfactuur open met hetzelfde bedrag en dezelfde naam, met een factuurdatum op of voor de betaling.
    Wat Martijn op 'Is niet dubbel' heeft gezet, komt niet terug."""
    nee = {(r["regel"], r["boekstuk"]) for r in c.execute("SELECT regel, boekstuk FROM adm_niet_dubbel")}
    uit = []
    for s in c.execute("""SELECT id, ref, exact_boekstuk, gelezen->'tegenpartij'->>'naam' AS naam, gelezen->>'factuurnummer' AS nummer
                          FROM adm_stukken WHERE ref LIKE 'bank:%%' AND status IN ('geboekt', 'controle') ORDER BY id DESC""").fetchall():
        regel = s["ref"].removeprefix("bank:")
        if (regel, str(s["exact_boekstuk"])) in nee:
            continue
        rekeningen = al_als_kosten(c, regel)
        if rekeningen:
            r = next(iter(ophalen.bank_regels(c, regel)))
            uit.append(dict(s, regel=regel, rekeningen=rekeningen, datum=r["datum"], bedrag=abs(r["bedrag"]), bank_boekstuk=r["boekstuk"]))
    gezien = {u["regel"] for u in uit} | {str(u["exact_boekstuk"]) for u in uit}
    posten = [p for p in _open_posten(c, "open_inkoop") if str(p.get("EntryNumber")) not in gezien]
    if not posten:
        return uit
    for r in ophalen.bank_regels(c):
        if not r["bedrag"] or r["bedrag"] > 0 or str(r["id"]) in gezien:
            continue
        for p in open_bij_kosten(r, posten):
            nr = str(p.get("EntryNumber"))
            if nr in gezien or (str(r["id"]), nr) in nee:
                continue
            rekeningen = al_als_kosten(c, str(r["id"]))
            if rekeningen:
                stuk = c.execute("SELECT id FROM adm_stukken WHERE exact_boekstuk::text = %s ORDER BY id DESC LIMIT 1", (nr,)).fetchone()
                uit.append({"id": stuk["id"] if stuk else None, "naam": p.get("AccountName"), "nummer": factuurnummer(p), "exact_boekstuk": nr,
                            "regel": str(r["id"]), "rekeningen": rekeningen, "datum": r["datum"], "bedrag": abs(r["bedrag"]),
                            "bank_boekstuk": r["boekstuk"]})
                gezien.add(nr)
            break
    return uit


def open_bij_kosten(r, posten):
    """Openstaande inkoopfacturen die bij deze betaling lijken te horen: zelfde bedrag, zelfde naam, en betaald op of na de
    factuurdatum (hooguit 120 dagen later). Pure functie."""
    bedrag, woorden = abs(Decimal(str(r["bedrag"]))), _woorden(f"{r.get('relatie_naam') or ''} {r.get('omschrijving') or ''}")
    uit = []
    for p in posten:
        datum = api.datum(p.get("InvoiceDate"))
        if (abs(abs(Decimal(str(p.get("Amount") or 0))) - bedrag) <= CENT and woorden & _woorden(p.get("AccountName"))
                and datum and 0 <= (r["datum"] - datum.date()).days <= 120):
            uit.append(p)
    return uit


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
    r["kosten"] = al_als_kosten(c, regel_id)
    return r
