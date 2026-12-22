"""Openstaande verkoopfacturen (debiteuren): wie moet nog betalen, en hoe lang al te laat.

Bron: de openstaande posten uit Exact (ReceivablesList, elke nacht en met Nu bijwerken opgehaald), alleen posten uit
een verkoopdagboek. Per factuur kijkt Buurmanitor of er al een ontvangst in de bank staat die er waarschijnlijk bij
hoort (zelfde bedrag, of door Martijn gekoppeld): dan is hij waarschijnlijk betaald en hoeft hij alleen afgeletterd.
Voor een herinnering maakt Buurmanitor een e-mail klaar (mailto: je eigen mailprogramma opent hem); er wordt niets
vanzelf verstuurd.
"""
import datetime as dt
import json
from decimal import Decimal
from urllib.parse import quote

from ..kern import config
from . import api, betalingen, btw, mollie, ophalen

CENT = Decimal("0.01")
GROEPEN = (("niet vervallen", None, 0), ("1 tot 30 dagen te laat", 1, 30), ("31 tot 60 dagen te laat", 31, 60), ("meer dan 60 dagen te laat", 61, None))


def _datum(w):
    d = api.datum(w)
    return d.date() if isinstance(d, dt.datetime) else d


def groep(dagen):
    for naam, van, tot in GROEPEN:
        if (van is None and dagen <= 0) or (van is not None and dagen >= van and (tot is None or dagen <= tot)):
            return naam
    return GROEPEN[0][0]


def herinnering(f):
    """Onderwerp en tekst van een vriendelijke herinnering (B1, zonder gedachtestreepjes). Pure functie."""
    nr = f["nummer"]
    verval = f" De vervaldatum was {f['verval']:%d-%m-%Y}." if f.get("verval") else ""
    tekst = (f"Beste {f['klant']},\n\n"
             f"Volgens onze administratie staat factuur {nr} van {f['datum']:%d-%m-%Y} nog open. Het bedrag is {euro(f['open'])}.{verval}\n\n"
             "Wilt u het bedrag overmaken? Hebt u al betaald, dan kunt u deze mail als niet verzonden beschouwen. "
             "Hebt u een vraag over de factuur, laat het me dan weten.\n\n"
             "Met vriendelijke groet,\n\nMartijn Buurman\nNeighbour Holding B.V.")
    return f"Herinnering factuur {nr}", tekst


def euro(w):
    return ("€ " + f"{Decimal(str(w)):,.2f}").replace(",", "X").replace(".", ",").replace("X", ".")


def mailto(f):
    onderwerp, tekst = herinnering(f)
    return f"mailto:{quote(f.get('email') or '')}?subject={quote(onderwerp)}&body={quote(tekst)}"


def overzicht(c, vandaag=None):
    """{'facturen': [...], 'groepen': {naam: bedrag}, 'per_klant': [...], 'totaal'}."""
    vandaag = vandaag or dt.datetime.now(config.TZ).date()
    relaties = btw.stam(c, "relatie")
    posten = betalingen._open_posten(c, "open_verkoop")  # pylint: disable=protected-access
    ontvangsten = [dict(r) for r in ophalen.bank_open(c) if (r["bedrag"] or 0) > 0]
    gekoppeld = {}
    for r in c.execute("SELECT regel, factuur FROM adm_bank WHERE status = 'factuur' AND factuur IS NOT NULL"):
        gekoppeld[str(r["factuur"].get("HID"))] = str(r["regel"])
    afgehandeld = {r["hid"]: dict(r) for r in c.execute("SELECT * FROM adm_debiteur")}
    gebruikt = {f"{r['bron']}:{r['ref']}" for r in afgehandeld.values() if r["status"] == "betaald"} | {f"bank:{x}" for x in gekoppeld.values()}
    van_mollie = mollie_betalingen(c)
    facturen = []
    for p in posten:
        bedrag = Decimal(str(p.get("Amount") or 0))
        if abs(bedrag) < CENT:
            continue
        verval = _datum(p.get("DueDate"))
        datum = _datum(p.get("InvoiceDate"))
        dagen = (vandaag - verval).days if verval else 0
        rel = relaties.get(str(p.get("AccountId") or "").lower()) or relaties.get(str(p.get("AccountId") or "")) or {}
        f = {"hid": p.get("HID"), "klant": p.get("AccountName") or "", "klant_id": p.get("AccountId"), "email": rel.get("Email") or "",
             "nummer": betalingen.factuurnummer(p), "boekstuk": p.get("EntryNumber"), "omschrijving": p.get("Description") or "",
             "datum": datum or vandaag, "verval": verval, "open": abs(bedrag), "credit": bedrag < 0, "dagen": dagen, "groep": groep(dagen)}
        if str(p.get("HID")) in gekoppeld:
            f["betaling"] = "door jou gekoppeld aan een ontvangst"
        else:
            zelfde = [o for o in ontvangsten if abs(Decimal(str(o["bedrag"])) - f["open"]) <= CENT]
            if zelfde:
                o = zelfde[0]
                f["betaling"] = f"waarschijnlijk betaald op {o['datum']:%d-%m-%Y} ({(o.get('relatie_naam') or o.get('omschrijving') or '')[:40]})"
        f["mailto"] = mailto(f)
        f["afgehandeld"] = afgehandeld.get(str(p.get("HID")))
        if not f["credit"] and not f["afgehandeld"] and str(p.get("HID")) not in gekoppeld:
            f["kandidaten"] = kandidaten_betaling(f, van_mollie, ontvangsten, gebruikt)
        facturen.append(f)
    facturen.sort(key=lambda f: (-f["dagen"], f["klant"].casefold()))
    afgedaan = [f for f in facturen if f["afgehandeld"]]
    facturen = [f for f in facturen if not f["afgehandeld"]]
    groepen = {naam: sum((f["open"] for f in facturen if f["groep"] == naam and not f["credit"]), Decimal(0)) for naam, _v, _t in GROEPEN}
    per_klant = {}
    for f in facturen:
        k = per_klant.setdefault(f["klant"], {"klant": f["klant"], "open": Decimal(0), "aantal": 0, "oudste": 0})
        k["open"] += -f["open"] if f["credit"] else f["open"]
        k["aantal"] += 1
        k["oudste"] = max(k["oudste"], f["dagen"])
    return {"facturen": facturen, "afgedaan": afgedaan, "groepen": groepen, "per_klant": sorted(per_klant.values(), key=lambda k: -k["open"]),
            "totaal": sum((-f["open"] if f["credit"] else f["open"] for f in facturen), Decimal(0)), "vandaag": vandaag}


# ---------------------------------------------------------------- verversen (de knop op het scherm)

def verversen(c):
    """Alleen wat dit scherm nodig heeft: openstaande verkoopfacturen, nieuwe boekingen en bankregels, en Mollie.
    Leest alleen. Wat in Exact is afgeletterd, verdwijnt zo uit de lijst. Geeft een korte uitslag."""
    def hids():
        return {str(p.get("HID")) for p in betalingen._open_posten(c, "open_verkoop")}  # pylint: disable=protected-access
    voor = hids()
    uitslag = ophalen.stamgegevens(c, ("open_verkoop",)).get("open_verkoop")
    if not isinstance(uitslag, int):
        raise api.ExactFout(str(uitslag).removeprefix("fout: "))
    ophalen.boekingen(c)
    na = hids()
    uit = f"Bijgewerkt uit Exact: {len(na)} open, {len(voor - na)} niet meer open, {len(na - voor)} nieuw."
    if config.MOLLIE_TOKEN:
        try:
            mollie.ophalen(c)
        except mollie.MollieFout as e:
            uit += f" Mollie lukte niet: {e}"
    return uit


# ---------------------------------------------------------------- koppelen aan een betaling (Mollie of bank)

def _woorden(t):
    from .voorstel import naam_sleutel  # pylint: disable=import-outside-toplevel
    return {w for w in naam_sleutel(t).split() if len(w) >= 3}


def kandidaten_betaling(f, van_mollie, bank, gebruikt):
    """Betalingen die bij deze factuur kunnen horen: Mollie-betalingen en open ontvangsten in de bank, met hetzelfde
    bedrag; die met het factuurnummer of de klantnaam in de omschrijving eerst. Pure functie."""
    uit = []
    klant = _woorden(f["klant"])
    for m in van_mollie:
        if f"mollie:{m['id']}" in gebruikt or abs(Decimal(str(m["bedrag"] or 0)) - f["open"]) > CENT:
            continue
        g = m["gegevens"] or {}
        naam = ((g.get("details") or {}).get("consumerName") or "")
        tekst = f"{m['omschrijving']} {naam} {json_tekst(g.get('metadata'))}"
        score = (2 if f["nummer"] and f["nummer"] in tekst else 0) + (1 if klant & _woorden(tekst) else 0)
        moment = m["moment"].astimezone(config.TZ) if isinstance(m["moment"], dt.datetime) else m["moment"]
        dag = moment.date() if isinstance(moment, dt.datetime) else moment
        uit.append({"bron": "mollie", "ref": m["id"], "datum": dag, "bedrag": m["bedrag"], "score": score,
                    "tekst": f"Mollie {dag:%d-%m-%Y}: {m['omschrijving'][:60]}" + (f" ({naam})" if naam else "")})
    for b in bank:
        if f"bank:{b['id']}" in gebruikt or abs(Decimal(str(b["bedrag"])) - f["open"]) > CENT:
            continue
        tekst = f"{b.get('relatie_naam') or ''} {b.get('omschrijving') or ''}"
        score = (2 if f["nummer"] and f["nummer"] in tekst else 0) + (1 if klant & _woorden(tekst) else 0)
        uit.append({"bron": "bank", "ref": str(b["id"]), "datum": b["datum"], "bedrag": b["bedrag"], "score": score,
                    "tekst": f"Bank {b['datum']:%d-%m-%Y}: {tekst.strip()[:70]}"})
    return sorted(uit, key=lambda x: (-x["score"], x["datum"]))[:4]


def json_tekst(w):
    return " ".join(str(v) for v in (w.values() if isinstance(w, dict) else [w] if w else []))


def mollie_betalingen(c):
    return [dict(r) for r in c.execute("""SELECT id, moment, bedrag, omschrijving, gegevens FROM mollie_items
                                          WHERE soort = 'betaling' AND gegevens->>'status' = 'paid' AND moment IS NOT NULL
                                          ORDER BY moment DESC LIMIT 1000""")]


def koppelen(c, hid, bron, ref, door="scherm"):
    """Een openstaande verkoopfactuur koppelen aan een betaling (vastleggen; afletteren gebeurt in Exact)."""
    from . import stukken  # pylint: disable=import-outside-toplevel
    post = c.execute("SELECT gegevens FROM exact_stam WHERE soort = 'open_verkoop' AND sleutel = %s", (str(hid),)).fetchone()
    if not post or bron not in ("mollie", "bank"):
        raise ValueError("Deze factuur of betaling bestaat niet (meer).")
    if bron == "mollie":
        m = c.execute("SELECT id, moment, bedrag, omschrijving FROM mollie_items WHERE soort = 'betaling' AND id = %s", (ref,)).fetchone()
        info = {"tekst": f"Mollie-betaling {m['id']} van {m['moment']:%d-%m-%Y}: {m['omschrijving'][:80]}"} if m else None
    else:
        b = betalingen.betaling(c, ref)
        info = {"tekst": f"ontvangst van {b['datum']:%d-%m-%Y}: {(b.get('relatie_naam') or b.get('omschrijving') or '')[:80]}"} if b else None
    if not info:
        raise ValueError("Deze betaling bestaat niet (meer).")
    c.execute("""INSERT INTO adm_debiteur (hid, status, bron, ref, info) VALUES (%s, 'betaald', %s, %s, %s)
                 ON CONFLICT (hid) DO UPDATE SET status = 'betaald', bron = EXCLUDED.bron, ref = EXCLUDED.ref, info = EXCLUDED.info,
                   bijgewerkt = now()""", (str(hid), bron, ref, json.dumps(info, default=str)))
    nr = betalingen.factuurnummer(post["gegevens"])
    stukken.log(c, None, f"verkoopfactuur {nr} gekoppeld aan {info['tekst']}", door)
    return f"Factuur {nr} gekoppeld aan {info['tekst']}."


# ---------------------------------------------------------------- afschrijven als oninbaar (creditnota)

AFBOEK_WOORDEN = ("oninba", "dubieu", "afboeking deb", "afschrijving deb", "afgeboekte deb", "debiteurenverlies")


def afboekrekening(gg):
    """De rekening voor oninbare debiteuren, als die er is ('' anders). Pure functie op de stamgegevens."""
    for k, i in sorted(gg.rekeningen.items()):
        oms = (i.get("Description") or "").casefold()
        if any(w in oms for w in AFBOEK_WOORDEN) and not i.get("IsBlocked") and i.get("BalanceType") != "B":
            return k
    return ""


def afschrijf_voorstel(c, hid, rekening="", met_btw=True, reden=""):
    """De creditnota die de factuur afschrijft: zelfde klant en btw-codes, op de afboekrekening, naar rato van het open
    bedrag. Geeft (voorstel, fout). Het voorstel heeft de vorm die boeken.boeking() gebruikt."""
    from . import voorstel as vs  # pylint: disable=import-outside-toplevel
    post = c.execute("SELECT gegevens FROM exact_stam WHERE soort = 'open_verkoop' AND sleutel = %s", (str(hid),)).fetchone()
    if not post:
        return None, "Deze factuur staat niet (meer) open in Exact."
    p = post["gegevens"]
    gg = vs.Gegevens(c)
    rekening = rekening or afboekrekening(gg)
    open_ = abs(Decimal(str(p.get("Amount") or 0)))
    nr = betalingen.factuurnummer(p)
    dagboeken = [k for k in gg.dagboeken if gg.soort_dagboek(k) == "verkoop"]
    regels_in = c.execute("""SELECT rekening, btw_code, bedrag FROM exact_regels WHERE boekstuk = %s AND dagboek = ANY(%s) AND regel > 0""",
                          (p.get("EntryNumber"), dagboeken)).fetchall()
    omzet = [r for r in regels_in if gg.is_resultaat(r["rekening"])]
    if not omzet:
        return None, f"Ik vind de regels van factuur {nr} niet in de opgehaalde boekingen. Klik bij Administratie op Nu bijwerken."
    per_code = {}
    for r in omzet:
        per_code[r["btw_code"] or ""] = per_code.get(r["btw_code"] or "", Decimal(0)) + abs(Decimal(str(r["bedrag"] or 0)))
    regels, totaal_factuur = [], Decimal(0)
    for code, netto in per_code.items():
        perc = Decimal(str((gg.code_info(code) or {}).get("Percentage") or 0))
        perc = perc if perc < 1 else perc / 100
        totaal_factuur += netto * (1 + perc) if gg.code_type(code) in ("E", "I") else netto
    factor = (open_ / totaal_factuur) if totaal_factuur else Decimal(1)
    geen_btw = gg.code_voor(0, "verkoop")
    for code, netto in per_code.items():
        perc = Decimal(str((gg.code_info(code) or {}).get("Percentage") or 0))
        perc = perc if perc < 1 else perc / 100
        grond = (netto * factor).quantize(CENT)
        btw_ = (grond * perc).quantize(CENT) if gg.code_type(code) in ("E", "I") else Decimal(0)
        if met_btw and code and gg.code_type(code) in ("E", "I"):
            # exclusieve code: bedrag zonder btw en de btw apart; inclusieve code: bedrag met btw
            bedrag_exact = -(grond + btw_) if gg.code_type(code) == "I" else -grond
            regels.append({"tarief": round(perc * 100), "grondslag": grond, "btw": btw_, "code": code, "code_type": gg.code_type(code),
                           "rekening": rekening, "bedrag_exact": bedrag_exact, "btw_exact": -btw_,
                           "code_naam": gg.code_info(code).get("Description") or ""})
        else:
            regels.append({"tarief": 0, "grondslag": grond + btw_, "btw": Decimal(0), "code": geen_btw, "code_type": "N", "rekening": rekening,
                           "bedrag_exact": -(grond + btw_), "btw_exact": None, "code_naam": gg.code_info(geen_btw).get("Description") or ""})
    verschil = open_ - sum((r["grondslag"] + r["btw"] for r in regels), Decimal(0))
    if regels and abs(verschil) <= Decimal("0.05"):  # afronding: op de eerste regel
        regels[0]["grondslag"] += verschil
        regels[0]["bedrag_exact"] -= verschil
    v = {"soort": "verkoop", "dagboek": gg.dagboek("verkoop"), "datum": dt.datetime.now(config.TZ).date().isoformat(), "creditnota": True,
         "omschrijving": f"Oninbaar: factuur {nr}" + (f" ({reden})" if reden else ""), "factuurnummer": f"Afboeking {nr}"[:30],
         "valuta": "EUR", "regels": regels, "rekening": rekening, "rekening_naam": gg.rekening_naam(rekening), "klant": p.get("AccountName"),
         "klant_id": p.get("AccountId"), "open": open_, "nummer": nr, "boekstuk_factuur": p.get("EntryNumber")}
    if not rekening:
        return v, "Kies de rekening waarop de afschrijving komt (in Exact is geen rekening voor oninbare debiteuren gevonden)."
    return v, ""


def afschrijven(c, hid, rekening, met_btw, reden, door="scherm"):
    """Na akkoord: de creditnota boeken in Exact en vastleggen. Geeft een korte uitslag."""
    from . import boeken, stukken  # pylint: disable=import-outside-toplevel
    from . import voorstel as vs
    if c.execute("SELECT 1 FROM adm_debiteur WHERE hid = %s AND status = 'oninbaar'", (str(hid),)).fetchone():
        return "Deze factuur is al afgeschreven."
    v, fout = afschrijf_voorstel(c, hid, rekening, met_btw, reden)
    if fout:
        return fout
    al = boeken.al_in_exact(c, "verkoop", v["klant_id"], v["factuurnummer"])
    if al:
        return f"Er staat al een afboeking voor deze factuur in Exact (boekstuk {al})."
    pad, body = boeken.boeking(vs.Gegevens(c), v, v["klant_id"], None)
    rec = api.schrijf(c, f"/{api.divisie(c)}/{pad}", body)
    boekstuk, verschillen = boeken.terugkijken(c, pad, rec.get("EntryID"), v)
    info = {"boekstuk": boekstuk or rec.get("EntryNumber"), "entry": rec.get("EntryID"), "reden": reden, "rekening": v["rekening"],
            "bedrag": str(v["open"]), "met_btw": bool(met_btw), "verschillen": verschillen}
    c.execute("""INSERT INTO adm_debiteur (hid, status, bron, ref, info) VALUES (%s, 'oninbaar', 'creditnota', %s, %s)
                 ON CONFLICT (hid) DO UPDATE SET status = 'oninbaar', bron = 'creditnota', ref = EXCLUDED.ref, info = EXCLUDED.info,
                   bijgewerkt = now()""", (str(hid), str(info["boekstuk"] or ""), json.dumps(info, default=str)))
    stukken.log(c, None, f"verkoopfactuur {v['nummer']} van {v['klant']} afgeschreven als oninbaar: creditnota boekstuk {info['boekstuk']}",
                door, verzonden=body)
    return f"Afgeschreven: creditnota boekstuk {info['boekstuk']} voor factuur {v['nummer']}." + (
        " Nakijken: " + "; ".join(verschillen) if verschillen else "")
