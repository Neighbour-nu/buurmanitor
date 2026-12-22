"""Openstaande verkoopfacturen (debiteuren): wie moet nog betalen, en hoe lang al te laat.

Bron: de openstaande posten uit Exact (ReceivablesList, elke nacht en met Nu bijwerken opgehaald), alleen posten uit
een verkoopdagboek. Per factuur kijkt Buurmanitor of er al een ontvangst in de bank staat die er waarschijnlijk bij
hoort (zelfde bedrag, of door Martijn gekoppeld): dan is hij waarschijnlijk betaald en hoeft hij alleen afgeletterd.
Voor een herinnering maakt Buurmanitor een e-mail klaar (mailto: je eigen mailprogramma opent hem); er wordt niets
vanzelf verstuurd.
"""
import datetime as dt
import json
import re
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
    leer = geleerd(c)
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
            zelfde = [o for o in ontvangsten if past(f, o["datum"], _banktekst(o)) and abs(Decimal(str(o["bedrag"])) - f["open"]) <= CENT and f"bank:{o['id']}" not in gebruikt
                      and not geen_match(f, "bank", o["id"], o.get("relatie_naam"), _banktekst(o), leer)]
            if zelfde:
                o = zelfde[0]
                f["betaling"] = f"waarschijnlijk betaald op {o['datum']:%d-%m-%Y} ({(o.get('relatie_naam') or o.get('omschrijving') or '')[:40]})"
        f["mailto"] = mailto(f)
        f["afgehandeld"] = afgehandeld.get(str(p.get("HID")))
        f["order"] = ordernummer(f["omschrijving"])
        if not f["credit"] and not f["afgehandeld"] and str(p.get("HID")) not in gekoppeld:
            f["kandidaten"] = kandidaten_betaling(f, van_mollie, ontvangsten, gebruikt, leer)
            zonder = kandidaten_betaling(f, van_mollie, ontvangsten, gebruikt, aantal=None)
            f["verborgen"] = len(zonder) - len(kandidaten_betaling(f, van_mollie, ontvangsten, gebruikt, leer, aantal=None))
            via = next((k for k in f["kandidaten"] if k["zeker"]), None)
            if via:
                f["betaling"] = f"betaald: order {f['order']} op {via['datum']:%d-%m-%Y}"
            elif f["order"]:
                f["mollie_stand"] = mollie_stand(c, f["order"])
        facturen.append(f)
    facturen.sort(key=lambda f: (-f["dagen"], f["klant"].casefold()))
    afgedaan = [f for f in facturen if f["afgehandeld"]]
    for f in afgedaan:
        a = f["afgehandeld"]
        if a["status"] == "betaald" and a["bron"] == "mollie":
            m = c.execute("SELECT gegevens, koppel FROM mollie_items WHERE soort = 'betaling' AND id = %s", (a["ref"],)).fetchone()
            u = c.execute("SELECT moment, omschrijving FROM mollie_items WHERE soort = 'uitbetaling' AND id = %s", (m["koppel"],)).fetchone() if m else None
            f["geld"] = mollie.geld(m["gegevens"] or {}, u) if m else None
    facturen = [f for f in facturen if not f["afgehandeld"]]
    groepen = {naam: sum((f["open"] for f in facturen if f["groep"] == naam and not f["credit"]), Decimal(0)) for naam, _v, _t in GROEPEN}
    per_klant = {}
    for f in facturen:
        k = per_klant.setdefault(f["klant"], {"klant": f["klant"], "open": Decimal(0), "aantal": 0, "oudste": 0})
        k["open"] += -f["open"] if f["credit"] else f["open"]
        k["aantal"] += 1
        k["oudste"] = max(k["oudste"], f["dagen"])
    zeker = sum(1 for f in facturen if any(k["zeker"] for k in f.get("kandidaten") or []))
    return {"facturen": facturen, "zeker": zeker, "afgedaan": afgedaan, "groepen": groepen, "per_klant": sorted(per_klant.values(), key=lambda k: -k["open"]),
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
            oudste = [_datum(p.get("InvoiceDate")) for p in betalingen._open_posten(c, "open_verkoop")  # pylint: disable=protected-access
                      if ordernummer(p.get("Description"))]
            if any(oudste):
                oud = mollie.historie(c, min(d for d in oudste if d) - dt.timedelta(days=MARGE_DAGEN))
                uit += f" {oud} oudere Mollie-betalingen opgehaald." if oud else ""
        except mollie.MollieFout as e:
            uit += f" Mollie lukte niet: {e}"
    return uit


# ---------------------------------------------------------------- koppelen aan een betaling (Mollie of bank)

def _woorden(t):
    from .voorstel import naam_sleutel  # pylint: disable=import-outside-toplevel
    return {w for w in naam_sleutel(t).split() if len(w) >= 3}


MARGE_DAGEN = 30
ORDER = re.compile(r"\b(?:order|bestelling)\s*#?\s*(\d{3,7})\b", re.IGNORECASE)


def ordernummer(omschrijving):
    """Facturen uit de webwinkel hebben als omschrijving alleen het ordernummer ('2678'). Pure functie."""
    m = re.fullmatch(r"#?(\d{3,7})", (omschrijving or "").strip())
    return m.group(1) if m else ""


def past(f, dag, tekst):
    """Kan deze betaling bij deze factuur horen? Nee als er een ander ordernummer in staat, of als er ruim voor de
    factuurdatum is betaald. Pure functie."""
    order = f.get("order") or ordernummer(f.get("omschrijving"))
    orders = set(ORDER.findall(tekst or ""))
    if order and orders:
        return order in orders
    return not (f.get("datum") and dag and dag < f["datum"] - dt.timedelta(days=MARGE_DAGEN))


def mollie_stand(c, order):
    """Waarom er geen betaling bij deze order is gevonden: wat Mollie er wel over weet."""
    rijen = [r for r in c.execute("""SELECT moment, bedrag, omschrijving, gegevens->>'status' AS status FROM mollie_items
                                     WHERE soort = 'betaling' AND omschrijving LIKE %s ORDER BY moment DESC""", (f"%{order}%",))
             if order in ORDER.findall(r["omschrijving"])]
    if not rijen:
        return f"order {order} niet gevonden in Mollie"
    namen = {"paid": "betaald", "expired": "verlopen", "canceled": "geannuleerd", "failed": "mislukt", "open": "nog open"}
    return f"Mollie, order {order}: " + ", ".join(
        f"{namen.get(r['status'], r['status'])} ({r['moment'].astimezone(config.TZ):%d-%m-%Y}, € {r['bedrag']})".replace(".", ",") for r in rijen[:3])


def _sleutel(naam):
    from .voorstel import naam_sleutel  # pylint: disable=import-outside-toplevel
    return naam_sleutel(naam)


def _banktekst(b):
    return f"{b.get('relatie_naam') or ''} {b.get('omschrijving') or ''}"


def _mollie_naam(m):
    return ((m["gegevens"] or {}).get("details") or {}).get("consumerName") or ""


def geleerd(c):
    """Wat Martijn met 'Geen match' en 'Koppelen' heeft laten zien: losse paren (factuur, betaling) die niet kloppen,
    betalers die niet bij een klant horen, en betalers die eerder wel aan een klant zijn gekoppeld."""
    nee = [dict(r) for r in c.execute("SELECT * FROM adm_debiteur_nee")]
    wel = [r["info"] for r in c.execute("SELECT info FROM adm_debiteur WHERE status = 'betaald'")]
    return {"paren": {(r["hid"], r["bron"], r["ref"]) for r in nee},
            "niet": {(r["klant"], r["betaler"]) for r in nee if r["betaler"]},
            "wel": {(i["klant"], i["betaler"]) for i in wel if i.get("klant") and i.get("betaler")}}


def geen_match(f, bron, ref, betaler, tekst, leer):
    """Is deze combinatie afgewezen, of hoort de betaler niet bij deze klant? Staat het factuurnummer in de betaling, dan
    telt alleen een afwijzing van precies dit paar. Pure functie."""
    if (str(f.get("hid")), bron, str(ref)) in leer["paren"]:
        return True
    paar = (_sleutel(f["klant"]), _sleutel(betaler))
    order = f.get("order") or ordernummer(f.get("omschrijving"))
    return bool(paar[1]) and paar in leer["niet"] and paar not in leer["wel"] and not (
        f["nummer"] and f["nummer"] in tekst) and not (order and order in ORDER.findall(tekst))


def kandidaten_betaling(f, van_mollie, bank, gebruikt, leer=None, aantal=4):
    """Betalingen die bij deze factuur kunnen horen: Mollie-betalingen en open ontvangsten in de bank, met hetzelfde
    bedrag; die met het factuurnummer, een eerder gekoppelde betaler of de klantnaam eerst. Wat Martijn afwees (of wat
    daaruit volgt, zie geen_match) valt weg. Pure functie."""
    uit = []
    leer = leer or {"paren": set(), "niet": set(), "wel": set()}

    order = f.get("order") or ordernummer(f.get("omschrijving"))

    def bekend(betaler):
        return (_sleutel(f["klant"]), _sleutel(betaler)) in leer["wel"]
    klant = _woorden(f["klant"])
    for m in van_mollie:
        if f"mollie:{m['id']}" in gebruikt or abs(Decimal(str(m["bedrag"] or 0)) - f["open"]) > CENT:
            continue
        g = m["gegevens"] or {}
        naam = _mollie_naam(m)
        tekst = f"{m['omschrijving']} {naam} {json_tekst(g.get('metadata'))}"
        score = (2 if f["nummer"] and f["nummer"] in tekst else 0) + (1 if klant & _woorden(tekst) else 0)
        moment = m["moment"].astimezone(config.TZ) if isinstance(m["moment"], dt.datetime) else m["moment"]
        dag = moment.date() if isinstance(moment, dt.datetime) else moment
        if not past(f, dag, m["omschrijving"]) or geen_match(f, "mollie", m["id"], naam, tekst, leer):
            continue
        terug = sum(Decimal(str((g.get(veld) or {}).get("value") or 0)) for veld in ("amountRefunded", "amountChargedBack"))
        zelfde_order = bool(order) and order in ORDER.findall(m["omschrijving"] or "")
        score += 4 if zelfde_order else 0
        uit.append({"bron": "mollie", "ref": m["id"], "datum": dag, "bedrag": m["bedrag"], "score": score + bekend(naam), "waarom": _waarom(score, bekend(naam)),
                    "zeker": zelfde_order and not terug,
                    "tekst": f"Mollie {dag:%d-%m-%Y}: {m['omschrijving'][:60]}" + (f" ({naam})" if naam else "")
                    + (f", € {terug} terugbetaald".replace(".", ",") if terug else "")})
    for b in bank:
        if f"bank:{b['id']}" in gebruikt or abs(Decimal(str(b["bedrag"])) - f["open"]) > CENT:
            continue
        tekst = _banktekst(b)
        if not past(f, b["datum"], tekst) or geen_match(f, "bank", b["id"], b.get("relatie_naam"), tekst, leer):
            continue
        score = (2 if f["nummer"] and f["nummer"] in tekst else 0) + (1 if klant & _woorden(tekst) else 0)
        zelfde_order = bool(order) and order in ORDER.findall(tekst)
        score += 4 if zelfde_order else 0
        uit.append({"bron": "bank", "zeker": zelfde_order, "ref": str(b["id"]), "datum": b["datum"], "bedrag": b["bedrag"],
                    "score": score + bekend(b.get("relatie_naam")), "waarom": _waarom(score, bekend(b.get("relatie_naam"))),
                    "tekst": f"Bank {b['datum']:%d-%m-%Y}: {tekst.strip()[:70]}"})
    if any(k["score"] >= 4 for k in uit):  # het ordernummer klopt: de rest is ruis
        uit = [k for k in uit if k["score"] >= 4]
    return sorted(uit, key=lambda x: (-x["score"], x["datum"]))[:aantal]


def _waarom(score, bekend):
    return ("zelfde ordernummer en bedrag" if score >= 4 else "factuurnummer staat erin" if score >= 2 else "eerder gekoppeld aan deze klant" if bekend
            else "klantnaam staat erin" if score else "")


def json_tekst(w):
    return " ".join(str(v) for v in (w.values() if isinstance(w, dict) else [w] if w else []))


def mollie_betalingen(c):
    return [dict(r) for r in c.execute("""SELECT id, moment, bedrag, omschrijving, gegevens FROM mollie_items
                                          WHERE soort = 'betaling' AND gegevens->>'status' = 'paid' AND moment IS NOT NULL
                                          ORDER BY moment DESC LIMIT 5000""")]


def koppelen(c, hid, bron, ref, door="scherm"):
    """Een openstaande verkoopfactuur koppelen aan een betaling (vastleggen; afletteren gebeurt in Exact)."""
    from . import stukken  # pylint: disable=import-outside-toplevel
    post = c.execute("SELECT gegevens FROM exact_stam WHERE soort = 'open_verkoop' AND sleutel = %s", (str(hid),)).fetchone()
    if not post or bron not in ("mollie", "bank"):
        raise ValueError("Deze factuur of betaling bestaat niet (meer).")
    if bron == "mollie":
        m = c.execute("SELECT id, moment, bedrag, omschrijving, gegevens FROM mollie_items WHERE soort = 'betaling' AND id = %s", (ref,)).fetchone()
        betaler = _mollie_naam(m) if m else ""
        info = {"tekst": f"Mollie-betaling {m['id']} van {m['moment']:%d-%m-%Y}: {m['omschrijving'][:80]}"} if m else None
    else:
        b = betalingen.betaling(c, ref)
        betaler = (b.get("relatie_naam") or "") if b else ""
        info = {"tekst": f"ontvangst van {b['datum']:%d-%m-%Y}: {(b.get('relatie_naam') or b.get('omschrijving') or '')[:80]}"} if b else None
    if not info:
        raise ValueError("Deze betaling bestaat niet (meer).")
    info |= {"klant": _sleutel(post["gegevens"].get("AccountName")), "betaler": _sleutel(betaler)}
    # toch gekoppeld: dan klopte een eerdere afwijzing van dit paar niet
    c.execute("DELETE FROM adm_debiteur_nee WHERE hid = %s AND bron = %s AND ref = %s", (str(hid), bron, ref))
    c.execute("""INSERT INTO adm_debiteur (hid, status, bron, ref, info) VALUES (%s, 'betaald', %s, %s, %s)
                 ON CONFLICT (hid) DO UPDATE SET status = 'betaald', bron = EXCLUDED.bron, ref = EXCLUDED.ref, info = EXCLUDED.info,
                   bijgewerkt = now()""", (str(hid), bron, ref, json.dumps(info, default=str)))
    nr = betalingen.factuurnummer(post["gegevens"])
    stukken.log(c, None, f"verkoopfactuur {nr} gekoppeld aan {info['tekst']}", door)
    return f"Factuur {nr} gekoppeld aan {info['tekst']}."


def koppel_zekere(c, door="scherm"):
    """Alle facturen koppelen waarvan het ordernummer en het bedrag precies kloppen. Geeft het aantal."""
    n = 0
    for f in overzicht(c)["facturen"]:
        k = next((k for k in f.get("kandidaten") or [] if k["zeker"]), None)
        if k:
            koppelen(c, f["hid"], k["bron"], k["ref"], door)
            n += 1
    return n


def afwijzen(c, hid, bron, ref, door="scherm"):
    """'Geen match': deze betaling niet meer voorstellen bij deze factuur. Heeft de betaler een heel andere naam dan de
    klant, dan stelt Buurmanitor zijn betalingen bij geen enkele factuur van die klant meer voor. Lijken de namen op
    elkaar, dan kan de betaling bij een andere factuur van dezelfde klant horen: dan geldt het alleen voor dit paar."""
    from . import stukken  # pylint: disable=import-outside-toplevel
    post = c.execute("SELECT gegevens FROM exact_stam WHERE soort = 'open_verkoop' AND sleutel = %s", (str(hid),)).fetchone()
    if not post or bron not in ("mollie", "bank"):
        raise ValueError("Deze factuur of betaling bestaat niet (meer).")
    if bron == "mollie":
        m = c.execute("SELECT gegevens FROM mollie_items WHERE soort = 'betaling' AND id = %s", (ref,)).fetchone()
        naam = _mollie_naam(m) if m else None
    else:
        b = betalingen.betaling(c, ref)
        naam = (b.get("relatie_naam") or "") if b else None
    if naam is None:
        raise ValueError("Deze betaling bestaat niet (meer).")
    klantnaam = post["gegevens"].get("AccountName") or ""
    leren = bool(_woorden(naam)) and bool(_woorden(klantnaam)) and not _woorden(naam) & _woorden(klantnaam)
    c.execute("""INSERT INTO adm_debiteur_nee (hid, bron, ref, klant, betaler) VALUES (%s, %s, %s, %s, %s)
                 ON CONFLICT (hid, bron, ref) DO UPDATE SET klant = EXCLUDED.klant, betaler = EXCLUDED.betaler, moment = now()""",
              (str(hid), bron, ref, _sleutel(klantnaam), _sleutel(naam) if leren else ""))
    nr = betalingen.factuurnummer(post["gegevens"])
    stukken.log(c, None, f"geen match: {bron}-betaling {ref} hoort niet bij verkoopfactuur {nr} van {klantnaam}", door)
    return f"Deze betaling stel ik niet meer voor bij factuur {nr}." + (
        f" Betalingen van {naam} stel ik ook niet meer voor bij andere facturen van {klantnaam}, tenzij het factuurnummer erin staat." if leren else "")


def afwijzing_terug(c, hid, door="scherm"):
    """De verborgen suggesties van deze factuur weer tonen, met wat er over de betalers van deze klant is geleerd."""
    from . import stukken  # pylint: disable=import-outside-toplevel
    post = c.execute("SELECT gegevens FROM exact_stam WHERE soort = 'open_verkoop' AND sleutel = %s", (str(hid),)).fetchone()
    klant = _sleutel(post["gegevens"].get("AccountName")) if post else ""
    n = c.execute("DELETE FROM adm_debiteur_nee WHERE hid = %s OR (betaler <> '' AND klant = %s)", (str(hid), klant)).rowcount
    stukken.log(c, None, f"{n} keer 'geen match' teruggedraaid (HID {hid}, klant {klant})", door)
    return "De verborgen suggesties staan er weer."


# ---------------------------------------------------------------- afschrijven als oninbaar (creditnota)

AFBOEK_WOORDEN = ("oninba", "dubieu", "afboeking deb", "afschrijving deb", "afgeboekte deb", "debiteurenverlies")


def afboekrekening(gg):
    """De rekening voor oninbare debiteuren, als die er is ('' anders). Pure functie op de stamgegevens."""
    for k, i in sorted(gg.rekeningen.items()):
        oms = (i.get("Description") or "").casefold()
        if any(w in oms for w in AFBOEK_WOORDEN) and not i.get("IsBlocked") and i.get("BalanceType") != "B":
            return k
    return ""


# Waarom de factuur weg moet: (tekst in de keuzelijst, begin van de omschrijving in Exact). Bij oninbaar is er wel geleverd:
# een verlies op de afboekrekening. Bij de andere twee was er geen verkoop: de omzet terug, op de rekeningen van de factuur.
SOORTEN = {"geannuleerd": ("Order geannuleerd", "Order geannuleerd"),
           "onterecht": ("Factuur was onterecht", "Creditering onterechte factuur"),
           "oninbaar": ("Oninbaar (geleverd, maar klant betaalt niet)", "Oninbaar")}


def afschrijf_voorstel(c, hid, rekening="", met_btw=True, reden="", soort="oninbaar"):
    """De creditnota die de factuur afschrijft: zelfde klant en btw-codes, naar rato van het open bedrag. Oninbaar: op de
    afboekrekening. Geannuleerd of onterecht: op de omzetrekeningen van de factuur zelf (dus ook de verzendkosten apart),
    altijd met btw. Zonder soort: een webwinkelorder is geannuleerd, de rest oninbaar. Geeft (voorstel, fout). Het
    voorstel heeft de vorm die boeken.boeking() gebruikt."""
    from . import voorstel as vs  # pylint: disable=import-outside-toplevel
    post = c.execute("SELECT gegevens FROM exact_stam WHERE soort = 'open_verkoop' AND sleutel = %s", (str(hid),)).fetchone()
    if not post:
        return None, "Deze factuur staat niet (meer) open in Exact."
    p = post["gegevens"]
    gg = vs.Gegevens(c)
    if soort not in SOORTEN:
        soort = "geannuleerd" if ordernummer(p.get("Description")) else "oninbaar"
    omzet_terug = soort != "oninbaar"
    met_btw = met_btw or omzet_terug
    rekening = "" if omzet_terug else rekening or afboekrekening(gg)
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
        sleutel = (r["btw_code"] or "", r["rekening"] if omzet_terug else rekening)
        per_code[sleutel] = per_code.get(sleutel, Decimal(0)) - Decimal(str(r["bedrag"] or 0))  # omzet staat credit (min)
    regels, totaal_factuur = [], Decimal(0)
    for (code, _rek), netto in per_code.items():
        perc = Decimal(str((gg.code_info(code) or {}).get("Percentage") or 0))
        perc = perc if perc < 1 else perc / 100
        totaal_factuur += netto * (1 + perc) if gg.code_type(code) in ("E", "I") else netto
    factor = (open_ / totaal_factuur) if totaal_factuur else Decimal(1)
    geen_btw = gg.code_voor(0, "verkoop")
    for (code, rek), netto in per_code.items():
        perc = Decimal(str((gg.code_info(code) or {}).get("Percentage") or 0))
        perc = perc if perc < 1 else perc / 100
        grond = (netto * factor).quantize(CENT)
        btw_ = (grond * perc).quantize(CENT) if gg.code_type(code) in ("E", "I") else Decimal(0)
        if met_btw and code and gg.code_type(code) in ("E", "I"):
            # exclusieve code: bedrag zonder btw en de btw apart; inclusieve code: bedrag met btw
            bedrag_exact = -(grond + btw_) if gg.code_type(code) == "I" else -grond
            regels.append({"tarief": round(perc * 100), "grondslag": grond, "btw": btw_, "code": code, "code_type": gg.code_type(code),
                           "rekening": rek, "rekening_naam": gg.rekening_naam(rek), "bedrag_exact": bedrag_exact, "btw_exact": -btw_,
                           "code_naam": gg.code_info(code).get("Description") or ""})
        else:
            regels.append({"tarief": 0, "grondslag": grond + btw_, "btw": Decimal(0), "code": geen_btw, "code_type": "N", "rekening": rek,
                           "rekening_naam": gg.rekening_naam(rek), "bedrag_exact": -(grond + btw_), "btw_exact": None, "code_naam": gg.code_info(geen_btw).get("Description") or ""})
    verschil = open_ - sum((r["grondslag"] + r["btw"] for r in regels), Decimal(0))
    if regels and abs(verschil) <= Decimal("0.05"):  # afronding: op de eerste regel
        regels[0]["grondslag"] += verschil
        regels[0]["bedrag_exact"] -= verschil
    v = {"soort": "verkoop", "dagboek": gg.dagboek("verkoop"), "datum": dt.datetime.now(config.TZ).date().isoformat(), "creditnota": True,
         "soort_afboeking": soort, "met_btw": met_btw,
         "omschrijving": SOORTEN[soort][1] + (" " if soort == "onterecht" else ": factuur ") + nr + (f" ({reden})" if reden else ""), "factuurnummer": f"Afboeking {nr}"[:30],
         "valuta": "EUR", "regels": regels, "rekening": rekening, "rekening_naam": gg.rekening_naam(rekening), "klant": p.get("AccountName"),
         "klant_id": p.get("AccountId"), "open": open_, "nummer": nr, "boekstuk_factuur": p.get("EntryNumber")}
    if not rekening and not omzet_terug:
        return v, "Kies de rekening waarop de afschrijving komt (in Exact is geen rekening voor oninbare debiteuren gevonden)."
    return v, ""


def afschrijven(c, hid, rekening, met_btw, reden, soort="oninbaar", door="scherm"):
    """Na akkoord: de creditnota boeken in Exact en vastleggen. Geeft een korte uitslag."""
    from . import boeken, stukken  # pylint: disable=import-outside-toplevel
    from . import voorstel as vs
    if c.execute("SELECT 1 FROM adm_debiteur WHERE hid = %s AND status = 'oninbaar'", (str(hid),)).fetchone():
        return "Deze factuur is al afgeschreven."
    v, fout = afschrijf_voorstel(c, hid, rekening, met_btw, reden, soort)
    if fout:
        return fout
    al = boeken.al_in_exact(c, "verkoop", v["klant_id"], v["factuurnummer"])
    if al:
        return f"Er staat al een afboeking voor deze factuur in Exact (boekstuk {al})."
    pad, body = boeken.boeking(vs.Gegevens(c), v, v["klant_id"], None)
    rec = api.schrijf(c, f"/{api.divisie(c)}/{pad}", body)
    boekstuk, verschillen = boeken.terugkijken(c, pad, rec.get("EntryID"), v)
    info = {"boekstuk": boekstuk or rec.get("EntryNumber"), "entry": rec.get("EntryID"), "reden": reden,
            "soort": v["soort_afboeking"], "rekening": ", ".join(dict.fromkeys(x["rekening"] for x in v["regels"])),
            "bedrag": str(v["open"]), "met_btw": v["met_btw"], "verschillen": verschillen}
    c.execute("""INSERT INTO adm_debiteur (hid, status, bron, ref, info) VALUES (%s, 'oninbaar', 'creditnota', %s, %s)
                 ON CONFLICT (hid) DO UPDATE SET status = 'oninbaar', bron = 'creditnota', ref = EXCLUDED.ref, info = EXCLUDED.info,
                   bijgewerkt = now()""", (str(hid), str(info["boekstuk"] or ""), json.dumps(info, default=str)))
    stukken.log(c, None, f"verkoopfactuur {v['nummer']} van {v['klant']} afgeschreven ({v['soort_afboeking']}): creditnota boekstuk {info['boekstuk']}",
                door, verzonden=body)
    return f"Afgeschreven: creditnota boekstuk {info['boekstuk']} voor factuur {v['nummer']}." + (
        " Nakijken: " + "; ".join(verschillen) if verschillen else "")
