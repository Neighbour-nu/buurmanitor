"""De btw-aangifte van een maand, precies zoals Martijn hem invult bij Mijn Belastingdienst Zakelijk.

- Basis: de boekingen van die boekperiode in Exact (btw.berekenen).
- Extra: correcties op eerdere maanden (na het indienen is er nog iets geboekt of gewijzigd) en eigen regels, zoals privégebruik auto
  in december. Een correctie van hooguit 1.000 euro btw mag in de eerstvolgende aangifte; daarboven moet een suppletie.
- Afronden op hele euro's, in eigen voordeel: omzet en verschuldigde btw naar beneden, voorbelasting naar boven.
- Na het indienen wordt bewaard wat er is ingevuld. Daartegen worden latere wijzigingen in Exact afgezet.
"""
import calendar
import datetime as dt
import json
import math
from decimal import Decimal

from . import betalingen, btw, ophalen, stripe, stripe_boeken, stukken

NUL = Decimal(0)
SUPPLETIE = Decimal(1000)
# (rubriek, kop, naam op het formulier, heeft een btw-kolom)
VELDEN = [
    ("1a", "1. Prestaties binnenland", "Leveringen/diensten belast met hoog tarief (21%)", True),
    ("1b", "1. Prestaties binnenland", "Leveringen/diensten belast met laag tarief (9%)", True),
    ("1c", "1. Prestaties binnenland", "Leveringen/diensten belast met overige tarieven, behalve 0%", True),
    ("1d", "1. Prestaties binnenland", "Privégebruik", True),
    ("1e", "1. Prestaties binnenland", "Leveringen/diensten belast met 0% of niet bij u belast", False),
    ("2a", "2. Verleggingsregelingen binnenland", "Leveringen/diensten waarbij de btw naar u is verlegd", True),
    ("3a", "3. Prestaties naar of in het buitenland", "Leveringen naar landen buiten de EU", False),
    ("3b", "3. Prestaties naar of in het buitenland", "Leveringen naar of diensten in landen binnen de EU", False),
    ("3c", "3. Prestaties naar of in het buitenland", "Installatie/afstandsverkopen binnen de EU", False),
    ("4a", "4. Prestaties vanuit het buitenland aan u verricht", "Leveringen/diensten uit landen buiten de EU", True),
    ("4b", "4. Prestaties vanuit het buitenland aan u verricht", "Leveringen/diensten uit landen binnen de EU", True),
]
RUBRIEKEN = [v[0] for v in VELDEN] + ["5b"]
MET_BTW = {v[0] for v in VELDEN if v[3]} | {"5b"}
NAMEN = {v[0]: v[2] for v in VELDEN} | {"5b": "Voorbelasting"}


class AangifteFout(Exception):
    """Fout met een uitleg voor op het scherm."""


def geld(x):
    return f"{x:.2f}".replace(".", ",")


def naam(jaar, maand):
    return f"{btw.MAANDNAMEN[maand - 1]} {jaar}"


def _vorige(jaar, maand):
    return (jaar - (maand == 1), maand - 1 or 12)


def leeg():
    return {r: {"omzet": NUL, "btw": NUL} for r in RUBRIEKEN}


def afronden(cijfers):
    """Hele euro's in eigen voordeel. Pure functie."""
    uit = {}
    for r in RUBRIEKEN:
        c = cijfers.get(r) or {}
        omzet, bedrag = Decimal(str(c.get("omzet") or 0)), Decimal(str(c.get("btw") or 0))
        uit[r] = {"omzet": 0 if r == "5b" else math.floor(omzet),
                  "btw": math.ceil(bedrag) if r == "5b" else math.floor(bedrag) if r in MET_BTW else 0}
    return uit


def totalen(cijfers):
    """5a (verschuldigd), 5b en het saldo: positief is betalen, negatief is terugkrijgen. Pure functie."""
    verschuldigd = sum((cijfers[r]["btw"] for r in RUBRIEKEN if r != "5b"), 0)
    return {"5a": verschuldigd, "5b": cijfers["5b"]["btw"], "saldo": verschuldigd - cijfers["5b"]["btw"]}


def basis(c, jaar, maand):
    """Wat er nu in Exact staat voor deze maand, in centen."""
    uit, m = leeg(), btw.berekenen(c, jaar).get(maand)
    if m:
        for r in RUBRIEKEN[:-1]:
            uit[r] = {"omzet": m["grondslag"].get(r, NUL), "btw": m["btw"].get(r, NUL) if r in MET_BTW else NUL}
        uit["5b"]["btw"] = m["voorbelasting"]
    return uit


def extras(c, jaar, maand):
    return [dict(r) for r in c.execute("SELECT * FROM adm_aangifte_extra WHERE jaar = %s AND maand = %s ORDER BY id", (jaar, maand))]


def ingediend(c, jaar, maand):
    """Wat er is ingevuld: {cijfers, bron, moment}, of None. Eerst wat hier is vastgelegd, anders Petra's Excel."""
    r = c.execute("SELECT cijfers, moment FROM adm_aangifte WHERE jaar = %s AND maand = %s", (jaar, maand)).fetchone()
    if r:
        return {"cijfers": afronden(r["cijfers"]), "bron": "vastgelegd", "moment": r["moment"]}
    p = btw.petra(c, jaar).get(maand, {})
    if p.get("voorbelasting") is None:
        return None
    uit = leeg()
    for r in RUBRIEKEN[:-1]:
        uit[r] = {"omzet": p.get(f"grondslag_{r}") or NUL, "btw": p.get(f"btw_{r}") or NUL}
    uit["5b"]["btw"] = p["voorbelasting"]
    return {"cijfers": uit, "bron": "Petra's Excel", "moment": None}


def correcties(c, jaar, maand):
    """Verschillen tussen eerdere aangiftes en wat er nu in Exact staat, voor zover nog niet meegenomen. Per maand:
    {jaar, maand, naam, bron, regels: [{rubriek, omzet, btw}], saldo, suppletie}."""
    eigen = {(r["jaar"], r["maand"]) for r in c.execute("SELECT jaar, maand FROM adm_aangifte")}
    eigen |= {(r["van_jaar"], r["van_maand"]) for r in c.execute("SELECT DISTINCT van_jaar, van_maand FROM adm_aangifte_extra WHERE van_jaar IS NOT NULL")}
    kandidaten = sorted(k for k in eigen if k < (jaar, maand)) or [_vorige(jaar, maand)]
    uit = []
    for j, m in kandidaten:
        was = ingediend(c, j, m)
        if not was:
            continue
        nu = basis(c, j, m)
        erin = extras(c, j, m) if was["bron"] == "vastgelegd" else []
        later = [dict(r) for r in c.execute("SELECT * FROM adm_aangifte_extra WHERE van_jaar = %s AND van_maand = %s", (j, m))]
        regels = []
        for r in RUBRIEKEN:
            delta = {k: nu[r][k] - Decimal(str(was["cijfers"][r][k])) + sum((e[k] for e in erin if e["rubriek"] == r), NUL)
                     - sum((e[k] for e in later if e["rubriek"] == r), NUL) for k in ("omzet", "btw")}
            if abs(delta["btw"]) >= 1 or (r not in MET_BTW and abs(delta["omzet"]) >= 1):  # onder een euro: afronding
                regels.append({"rubriek": r, "naam": NAMEN[r], **delta})
        if regels:
            saldo = sum((x["btw"] if x["rubriek"] != "5b" else -x["btw"] for x in regels), NUL)
            al = sum((e["btw"] if e["rubriek"] != "5b" else -e["btw"] for e in later), NUL)
            uit.append({"jaar": j, "maand": m, "naam": naam(j, m), "bron": was["bron"], "regels": regels, "saldo": saldo,
                        "suppletie": abs(saldo + al) > SUPPLETIE})
    return uit


def _bewerkbaar(c, jaar, maand):
    if c.execute("SELECT 1 FROM adm_aangifte WHERE jaar = %s AND maand = %s", (jaar, maand)).fetchone():
        raise AangifteFout(f"De aangifte over {naam(jaar, maand)} is al vastgelegd. Zet hem eerst terug.")


def neem_mee(c, jaar, maand, van_jaar, van_maand, rubrieken):
    """Correcties op een eerdere maand in deze aangifte zetten. De bedragen rekent de server zelf uit."""
    _bewerkbaar(c, jaar, maand)
    k = next((x for x in correcties(c, jaar, maand) if (x["jaar"], x["maand"]) == (van_jaar, van_maand)), None)
    if not k:
        raise AangifteFout("Voor die maand is er geen verschil meer.")
    if k["suppletie"]:
        raise AangifteFout("Dit verschil is meer dan € 1.000 btw. Daarvoor is een suppletie nodig.")
    n = 0
    for r in k["regels"]:
        if r["rubriek"] in rubrieken:
            c.execute("""INSERT INTO adm_aangifte_extra (jaar, maand, rubriek, omzet, btw, omschrijving, van_jaar, van_maand)
                         VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                      (jaar, maand, r["rubriek"], r["omzet"], r["btw"], f"Correctie {k['naam']}", van_jaar, van_maand))
            n += 1
    if not n:
        raise AangifteFout("Vink eerst aan wat je wilt meenemen.")
    stukken.log(c, None, f"aangifte {naam(jaar, maand)}: correctie op {k['naam']} meegenomen", "scherm")
    return n


def voeg_toe(c, jaar, maand, rubriek, omzet, bedrag, omschrijving):
    _bewerkbaar(c, jaar, maand)
    if rubriek not in RUBRIEKEN:
        raise AangifteFout("Kies een rubriek.")
    omzet = NUL if rubriek == "5b" else omzet
    bedrag = bedrag if rubriek in MET_BTW else NUL
    if not omzet and not bedrag:
        raise AangifteFout("Vul een bedrag in.")
    if not omschrijving.strip():
        raise AangifteFout("Zet er kort bij waar dit bedrag vandaan komt.")
    c.execute("INSERT INTO adm_aangifte_extra (jaar, maand, rubriek, omzet, btw, omschrijving) VALUES (%s, %s, %s, %s, %s, %s)",
              (jaar, maand, rubriek, omzet, bedrag, omschrijving.strip()[:200]))
    stukken.log(c, None, f"aangifte {naam(jaar, maand)}: regel toegevoegd bij {rubriek}", "scherm")


def haal_weg(c, jaar, maand, extra_id):
    _bewerkbaar(c, jaar, maand)
    c.execute("DELETE FROM adm_aangifte_extra WHERE id = %s AND jaar = %s AND maand = %s", (extra_id, jaar, maand))


def berekend(c, jaar, maand):
    """Boekingen plus extra regels, in centen."""
    uit = basis(c, jaar, maand)
    for e in extras(c, jaar, maand):
        for k in ("omzet", "btw"):
            uit[e["rubriek"]][k] += e[k]
    return uit


def indienen(c, jaar, maand, cijfers=None):
    """Vastleggen wat er bij de Belastingdienst is ingevuld. Zonder cijfers: wat Petra opgaf, anders wat Buurmanitor uitrekent."""
    if cijfers is None:
        was = ingediend(c, jaar, maand)
        cijfers = was["cijfers"] if was else berekend(c, jaar, maand)
    c.execute("""INSERT INTO adm_aangifte (jaar, maand, cijfers) VALUES (%s, %s, %s)
                 ON CONFLICT (jaar, maand) DO UPDATE SET cijfers = EXCLUDED.cijfers, moment = now()""",
              (jaar, maand, json.dumps(afronden(cijfers))))
    c.execute("INSERT INTO adm_btw_ingediend (jaar, maand) VALUES (%s, %s) ON CONFLICT DO NOTHING", (jaar, maand))
    stukken.log(c, None, f"btw-aangifte {naam(jaar, maand)} ingediend", "scherm")


def terugzetten(c, jaar, maand):
    c.execute("DELETE FROM adm_aangifte WHERE jaar = %s AND maand = %s", (jaar, maand))
    c.execute("DELETE FROM adm_btw_ingediend WHERE jaar = %s AND maand = %s", (jaar, maand))
    stukken.log(c, None, f"btw-aangifte {naam(jaar, maand)}: toch niet ingediend", "scherm")


def bankbedrag(c, jaar, maand):
    """Wat de Belastingdienst over deze maand terugbetaalde (negatief) of kreeg (positief), volgens de bank. None als dat er niet staat."""
    code = (jaar, maand)
    for r in ophalen.bank_regels(c):
        m = betalingen.AANGIFTE_IN_BANK.search(r["omschrijving"] or "")
        if m and (2000 + int(m.group(2)), btw.MAANDEN.index(m.group(1).upper()) + 1) == code:
            return -r["bedrag"]
    return None


def controles(c, jaar, maand, cijfers):
    """Wat er nog moet gebeuren voordat deze cijfers compleet zijn: [{tekst, link, knop}]. Leeg is goed."""
    begin, eind = dt.date(jaar, maand, 1), dt.date(jaar, maand, calendar.monthrange(jaar, maand)[1])
    uit = []

    def meld(tekst, link="", knop=""):
        uit.append({"tekst": tekst, "link": link, "knop": knop})
    taak = c.execute("SELECT laatst FROM taken WHERE naam = 'administratie'").fetchone()
    laatst = taak["laatst"] if taak else None
    geboekt = c.execute("SELECT max(geboekt) AS m FROM adm_stukken").fetchone()["m"]
    stripe_geboekt = c.execute("SELECT max(boek_moment) AS m FROM stripe_uitbetaling WHERE boek_status IN ('geboekt', 'controle')").fetchone()["m"]
    nieuwste = max((x for x in (geboekt, stripe_geboekt) if x), default=None)
    if not laatst or dt.datetime.now(dt.timezone.utc) - laatst > dt.timedelta(hours=12) or (nieuwste and nieuwste > laatst):
        meld("De cijfers uit Exact zijn niet van na je laatste boeking. Klik op Nu bijwerken en wacht een minuut.", knop="bijwerken")
    ontbreekt = [r for r in betalingen.overzicht(c, begin)["ontbreekt"] if r["datum"] <= eind]
    for r in ontbreekt[:10]:
        meld(f"Factuur ontbreekt: {r.get('relatie_naam') or (r.get('omschrijving') or 'onbekend')[:50]}, € {geld(r['betaald'])} op {r['datum']:%d-%m-%Y}.",
             "/administratie/betalingen")
    if len(ontbreekt) > 10:
        meld(f"En nog {len(ontbreekt) - 10} betalingen zonder factuur.", "/administratie/betalingen")
    for s in c.execute("""SELECT id, naam, status, gelezen->'tegenpartij'->>'naam' AS wie, gelezen->>'factuurdatum' AS datum FROM adm_stukken
                          WHERE status = ANY(%s) ORDER BY id""", (list(stukken.OPEN),)).fetchall():
        if not s["datum"] or s["datum"][:10] <= eind.isoformat():
            meld(f"Stuk {s['id']} ({s['wie'] or s['naam']}): {stukken.STATUS.get(s['status'], s['status'])}.", f"/administratie/stuk/{s['id']}")
    for u in stripe_boeken.verrijk(c, stripe.overzicht(c, [])):
        dag = dt.date.fromisoformat(u["boeking"]["datum"]) if u.get("boeking") else u["aankomst"]
        if not u["verkoop"] and begin <= dag <= eind:
            meld(f"Stripe-uitbetaling van {u['aankomst']:%d-%m-%Y} (€ {geld(u['bedrag'])}) is nog niet geboekt.", "/administratie/stripe")
    for d in betalingen.dubbel_geboekt(c):
        if begin <= d["datum"] <= eind:
            meld(f"Mogelijk dubbel in de kosten: {d['naam']}, € {geld(d['bedrag'])}.", "/administratie/betalingen#dubbel")
    m = btw.berekenen(c, jaar).get(maand)
    if m:
        if m["onbekend"]:
            meld(f"Onbekende btw-code in Exact: {', '.join(m['onbekend'])}.", f"/administratie/btw/{jaar}/{maand}")
        if m["zonder"]:
            meld(f"Er is omzet zonder btw-code (€ {geld(m['zonder'])}); die telt niet mee. Klopt dat?", f"/administratie/btw/{jaar}/{maand}")
        if abs(m["voorbelasting"] - m["voorbelasting_grootboek"]) >= 1:
            meld(f"De voorbelasting uit de regels (€ {geld(m['voorbelasting'])}) is anders dan het grootboek (€ {geld(m['voorbelasting_grootboek'])}).",
                 f"/administratie/btw/{jaar}/{maand}")
    else:
        meld("In Exact staan nog geen boekingen met btw in deze maand.")
    if maand == 12 and not any(e["rubriek"] == "1d" for e in extras(c, jaar, maand)):
        meld("Laatste aangifte van het jaar: vul bij 1d de btw over privégebruik van de auto's van de zaak in. Vraag Wilfried het bedrag.")
    if cijfers["3b"]["omzet"]:
        meld("Bij 3b staat een bedrag: doe ook de opgaaf ICP.")
    if _vorige(jaar, maand) > betalingen.periode(c)["laatst"]:
        j, mm = _vorige(jaar, maand)
        meld(f"De aangifte over {naam(j, mm)} staat nog niet op ingediend.", f"/administratie/aangifte/{j}/{mm}")
    return uit


def scherm(c, jaar, maand):
    """Alles voor het invulscherm."""
    vast = c.execute("SELECT 1 FROM adm_aangifte WHERE jaar = %s AND maand = %s", (jaar, maand)).fetchone()
    was = ingediend(c, jaar, maand)
    gedaan = bool(vast) or (jaar, maand) <= betalingen.periode(c)["laatst"]
    precies = berekend(c, jaar, maand)
    cijfers = afronden(was["cijfers"]) if was and gedaan else afronden(precies)
    j, m = betalingen._volgende(jaar, maand)  # pylint: disable=protected-access
    vorig = _vorige(jaar, maand)
    t, bank = totalen(cijfers), bankbedrag(c, jaar, maand) if gedaan else None
    # Klopt de vorige aangifte met wat de Belastingdienst echt betaalde? Anders is de correctie niet te vertrouwen.
    vorige_was, vorige_bank = (None, None) if gedaan else (ingediend(c, *vorig), bankbedrag(c, *vorig))
    vorige_saldo = totalen(afronden(vorige_was["cijfers"]))["saldo"] if vorige_was else None
    return {"jaar": jaar, "maand": maand, "naam": naam(jaar, maand), "velden": VELDEN, "cijfers": cijfers, "precies": precies, "totalen": t,
            "extras": extras(c, jaar, maand), "vast": bool(vast), "gedaan": gedaan, "bron": was["bron"] if was and gedaan else "",
            "moment": was["moment"] if was else None, "correcties": [] if gedaan else correcties(c, jaar, maand),
            "controles": [] if gedaan else controles(c, jaar, maand, cijfers), "uiterlijk": dt.date(j, m, calendar.monthrange(j, m)[1]),
            "bank": bank, "bank_anders": bank is not None and abs(bank - t["saldo"]) > 3,
            "vorige": {"jaar": vorig[0], "maand": vorig[1], "naam": naam(*vorig), "bank": vorige_bank, "saldo": vorige_saldo}
            if vorige_bank is not None and vorige_saldo is not None and abs(vorige_bank - vorige_saldo) > 3 else None}
