"""Btw over privégebruik van de auto's van de zaak: vak 1d in de laatste aangifte van het jaar.

De regels van de Belastingdienst (belastingdienst.nl, 'Btw en privégebruik auto van de zaak', gelezen op 24-12-2026):
- Zonder kilometeradministratie: 2,7% van de catalogusprijs (met btw en bpm), ook bij lease. Het is 1,5% als het privégebruik later
  is dan vier jaar na het jaar van ingebruikname, of als bij de aankoop geen btw is afgetrokken.
- Een deel van het jaar: naar verhouding. Petra rekende met dagen, dat doen we ook.
- Nooit meer dan de btw die dit jaar op onderhoud en gebruik is afgetrokken, plus een vijfde van de btw op de aanschaf (tot en met
  vier jaar na het jaar van ingebruikname).
- Met een sluitende kilometeradministratie: het privédeel van die btw. Woon-werk telt voor de btw als privé.
- Zonder kilometeradministratie vul je bij de omzet 0 in, anders het bedrag waarover je de btw berekent.
Per auto naar beneden afgerond op hele euro's. ZAAM boekt het in Exact bij de jaarafsluiting (44750 en 15520), Buurmanitor niet.
"""
import calendar
import datetime as dt
import json
import math
import re
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal

from . import aangifte, btw, stukken

NUL = Decimal(0)
RDW = "https://opendata.rdw.nl/resource/m9d7-ebf2.json"
SOORTEN = {"lease": "Lease", "koop": "Gekocht, btw afgetrokken", "marge": "Gekocht zonder btw-aftrek"}
MANIEREN = {"forfait": "Vast percentage (geen kilometeradministratie)", "werkelijk": "Sluitende kilometeradministratie",
            "geen": "Helemaal niet privé gereden"}
AUTOKOSTEN = re.compile(r"\bauto|brandstof|benzine|leas|laadkosten|opladen", re.I)


def kenteken(tekst):
    return re.sub(r"[^A-Z0-9]", "", str(tekst or "").upper())


def netjes(k):
    """X891TX wordt X-891-TX: streepjes tussen letters en cijfers, en tussen vier letters of cijfers op rij."""
    delen = re.findall(r"[A-Z]+|\d+", k)
    return "-".join(x for d in delen for x in ([d[:2], d[2:]] if len(d) == 4 else [d]))


def _open(verzoek, timeout):
    with urllib.request.urlopen(verzoek, timeout=timeout) as r:
        return r.read()


def _datum(w):
    m = re.match(r"(\d{4})-?(\d\d)-?(\d\d)", str(w or ""))
    try:
        return dt.date(*map(int, m.groups())) if m else None
    except ValueError:
        return None


def rdw(k):
    """{naam, waarde, van} uit de open data van de RDW; None als het kenteken niet bestaat. AangifteFout als de RDW niet antwoordt."""
    verzoek = urllib.request.Request(RDW + "?" + urllib.parse.urlencode({"kenteken": k}), headers={"Accept": "application/json", "User-Agent": "Buurmanitor/1.0"})
    try:
        rijen = json.loads(_open(verzoek, 20) or b"[]")
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as e:
        raise aangifte.AangifteFout("De RDW antwoordt nu niet.") from e
    if not isinstance(rijen, list) or not rijen:
        return None
    r = rijen[0]
    merk, model = str(r.get("merk") or "").strip(), str(r.get("handelsbenaming") or "").strip()
    naam = model if model.lower().startswith(merk.lower()) else f"{merk} {model}".strip()
    try:
        waarde = Decimal(str(r.get("catalogusprijs") or 0))
    except ArithmeticError:
        waarde = NUL
    return {"naam": naam[:80], "waarde": waarde if waarde.is_finite() and waarde > 0 else None,
            "van": _datum(r.get("datum_eerste_tenaamstelling_in_nederland")) or _datum(r.get("datum_eerste_toelating"))}


def bereken(a, jaar):
    """De btw voor één auto. a: waarde, soort, btw_aanschaf, van, tot, manier, km_totaal, km_prive, btw_kosten, bijdrage. Pure functie.
    Geeft {btw, omzet, uitleg, dagen, percentage, mist: [...], let_op: [...]}; bij 'mist' is er nog geen bedrag."""
    uit = {"btw": 0, "omzet": NUL, "uitleg": "", "dagen": 0, "percentage": None, "mist": [], "let_op": []}
    if not a["van"]:
        uit["mist"].append("sinds wanneer je de auto gebruikt")
        return uit
    begin, eind = max(a["van"], dt.date(jaar, 1, 1)), min(a["tot"] or dt.date(jaar, 12, 31), dt.date(jaar, 12, 31))
    dagen, heel = max((eind - begin).days + 1, 0), 366 if calendar.isleap(jaar) else 365
    uit["dagen"] = dagen
    if not dagen:
        uit["uitleg"] = f"niet in gebruik in {jaar}"
        return uit
    if a["manier"] == "geen":
        uit["uitleg"] = "niet privé gereden"
        uit["let_op"].append("Dat moet je kunnen aantonen met een kilometeradministratie. Woon-werk telt voor de btw als privé.")
        return uit
    jong = jaar <= a["van"].year + 4
    aanschaf = a["btw_aanschaf"] / 5 if a["soort"] == "koop" and jong else NUL
    afgetrokken = None if a["btw_kosten"] is None else a["btw_kosten"] + aanschaf
    if a["manier"] == "werkelijk":
        if not a["km_totaal"] or a["km_prive"] is None:
            uit["mist"].append("de kilometers")
        elif a["km_prive"] > a["km_totaal"]:
            uit["mist"].append("kloppende kilometers (privé is meer dan het totaal)")
        if afgetrokken is None:
            uit["mist"].append("de btw die dit jaar op deze auto is afgetrokken")
        if uit["mist"]:
            return uit
        precies = afgetrokken * a["km_prive"] / a["km_totaal"]
        uit["btw"] = math.floor(precies)
        uit["omzet"] = (precies / Decimal("0.21")).quantize(Decimal("0.01"))
        uit["uitleg"] = f"{a['km_prive']} van {a['km_totaal']} km privé, over € {aangifte.geld(afgetrokken)} btw"
        return uit
    if not a["waarde"]:
        uit["mist"].append("de cataloguswaarde")
        return uit
    uit["percentage"] = Decimal("2.7") if jong and a["soort"] != "marge" else Decimal("1.5")
    uit["btw"] = math.floor(a["waarde"] * uit["percentage"] / 100 * dagen / heel)
    uit["uitleg"] = f"{str(uit['percentage']).replace('.', ',')}% van € {aangifte.geld(a['waarde'])}" + (f", {dagen} van {heel} dagen" if dagen < heel else "")
    if afgetrokken is not None and afgetrokken < uit["btw"]:
        uit["btw"] = math.floor(max(afgetrokken, NUL))
        uit["uitleg"] += f", verlaagd tot de afgetrokken btw (€ {aangifte.geld(afgetrokken)})"
    if a["bijdrage"]:
        over = a["bijdrage"] * 21 / 121
        if over > uit["btw"]:
            uit["let_op"].append(f"De btw over de eigen bijdrage (€ {aangifte.geld(over)}) is hoger dan dit bedrag. Dan geldt een andere regel: vraag het Wilfried.")
        else:
            uit["let_op"].append("Er is een eigen bijdrage. Dit bedrag mag dan, maar je geeft over de bijdrage zelf geen btw meer aan.")
    return uit


def lijst(c, jaar):
    """De auto's die in dit jaar meetellen, met de berekening."""
    uit = []
    for r in c.execute("""SELECT a.*, coalesce(j.manier, 'forfait') AS manier, j.km_totaal, j.km_prive, j.btw_kosten, coalesce(j.bijdrage, 0) AS bijdrage
                          FROM adm_auto a LEFT JOIN adm_auto_jaar j ON j.auto_id = a.id AND j.jaar = %s
                          WHERE (a.van IS NULL OR a.van <= %s) AND (a.tot IS NULL OR a.tot >= %s) ORDER BY a.waarde DESC NULLS LAST, a.id""",
                       (jaar, dt.date(jaar, 12, 31), dt.date(jaar, 1, 1))).fetchall():
        a = dict(r)
        uit.append(a | {"plaat": netjes(a["kenteken"]), "r": bereken(a, jaar)})
    return uit


def autokosten(c, jaar):
    """De afgetrokken btw op autokosten in Exact, per leverancier: [{naam, btw}], de hoogste eerst."""
    ind, som = btw._indeling(c), {}  # pylint: disable=protected-access
    for r in c.execute("""SELECT periode, dagboek, rekening, bedrag, btw_bedrag, btw_code, soort, relatie_naam FROM exact_regels
                          WHERE jaar = %s AND regel > 0""", (jaar,)):
        if not AUTOKOSTEN.search((ind["rekeningen"].get(r["rekening"]) or {}).get("Description") or ""):
            continue
        uit = btw.rubriceer(r, ind)
        if uit and uit[0] == "5b" and uit[2]:
            naam = r["relatie_naam"] or "Overig"
            som[naam] = som.get(naam, NUL) + uit[2]
    return [{"naam": n, "btw": b} for n, b in sorted(som.items(), key=lambda x: -x[1])]


def _regels(c, jaar):
    return {r["auto_id"]: r for r in c.execute("SELECT * FROM adm_aangifte_extra WHERE jaar = %s AND maand = 12 AND auto_id IS NOT NULL", (jaar,))}


def meenemen(c, jaar):
    """De bedragen in vak 1d van de aangifte over december zetten. Wat er van eerder stond, wordt vervangen."""
    aangifte._bewerkbaar(c, jaar, 12)  # pylint: disable=protected-access
    autos = lijst(c, jaar)
    if not autos:
        raise aangifte.AangifteFout("Voeg eerst je auto's toe.")
    for a in autos:
        if a["r"]["mist"]:
            raise aangifte.AangifteFout(f"Bij {a['naam'] or a['plaat']} mist nog: {', '.join(a['r']['mist'])}.")
    c.execute("DELETE FROM adm_aangifte_extra WHERE jaar = %s AND maand = 12 AND auto_id IS NOT NULL", (jaar,))
    for a in autos:
        c.execute("INSERT INTO adm_aangifte_extra (jaar, maand, rubriek, omzet, btw, omschrijving, auto_id) VALUES (%s, 12, '1d', %s, %s, %s, %s)",
                  (jaar, a["r"]["omzet"], a["r"]["btw"], f"Privégebruik {a['naam']} {a['plaat']}: {a['r']['uitleg']}"[:200], a["id"]))
    totaal = sum(a["r"]["btw"] for a in autos)
    stukken.log(c, None, f"aangifte december {jaar}: privégebruik auto's € {totaal}", "scherm")
    return totaal


def stand(c, jaar):
    """'leeg' (nog niet in de aangifte), 'anders' (gegevens daarna gewijzigd) of 'klopt'."""
    erin = _regels(c, jaar)
    if not erin:
        return "leeg"
    nu = {a["id"]: (Decimal(a["r"]["btw"]), a["r"]["omzet"]) for a in lijst(c, jaar)}
    return "klopt" if nu == {k: (r["btw"], r["omzet"]) for k, r in erin.items()} else "anders"


def controle(c, jaar):
    """Wat er voor de aangifte over december nog moet gebeuren, of None."""
    erin = [e for e in aangifte.extras(c, jaar, 12) if e["rubriek"] == "1d"]
    if not erin:
        return "Laatste aangifte van het jaar: de btw over privégebruik van de auto's van de zaak (vak 1d) staat er nog niet in."
    s = stand(c, jaar)
    if s == "anders":
        return "De gegevens van je auto's zijn gewijzigd nadat je ze in de aangifte zette. Neem ze opnieuw mee."
    if s == "klopt" and len(erin) > len(_regels(c, jaar)):
        return "Bij 1d staat ook nog een bedrag dat je zelf hebt toegevoegd. Staat het privégebruik van de auto's er niet dubbel in?"
    if s == "klopt" and aangifte.basis(c, jaar, 12)["1d"]["btw"]:
        return "In Exact staat ook al btw voor privégebruik in december. Staat het er niet dubbel in?"
    return None


def nieuw(c, tekst):
    """Een auto toevoegen op kenteken. Geeft een melding terug."""
    k = kenteken(tekst)
    if not 4 <= len(k) <= 8:
        raise aangifte.AangifteFout("Vul een kenteken in.")
    if c.execute("SELECT 1 FROM adm_auto WHERE kenteken = %s", (k,)).fetchone():
        raise aangifte.AangifteFout(f"{netjes(k)} staat er al.")
    try:
        g = rdw(k)
        melding = "Gegevens van de RDW opgehaald. Kijk ze na, vooral de datum." if g else "De RDW kent dit kenteken niet. Vul de gegevens zelf in."
    except aangifte.AangifteFout as e:
        g, melding = None, f"{e} Vul de gegevens zelf in."
    g = g or {"naam": "", "waarde": None, "van": None}
    c.execute("INSERT INTO adm_auto (kenteken, naam, waarde, van) VALUES (%s, %s, %s, %s)", (k, g["naam"], g["waarde"], g["van"]))
    return melding


def bewaar(c, jaar, auto_id, g):
    """De gegevens van een auto en van dit jaar opslaan. g: de velden, al omgezet."""
    if g["soort"] not in SOORTEN or g["manier"] not in MANIEREN:
        raise aangifte.AangifteFout("Maak eerst een keuze.")
    if g["van"] and g["tot"] and g["tot"] < g["van"]:
        raise aangifte.AangifteFout("De einddatum ligt voor de begindatum.")
    if any(g[k] is not None and g[k] < 0 for k in ("waarde", "btw_aanschaf", "km_totaal", "km_prive", "btw_kosten", "bijdrage")):
        raise aangifte.AangifteFout("Een bedrag of kilometerstand kan niet onder nul zijn.")
    r = c.execute("""UPDATE adm_auto SET naam = %(naam)s, bestuurder = %(bestuurder)s, waarde = %(waarde)s, soort = %(soort)s, btw_aanschaf = %(btw_aanschaf)s,
                     van = %(van)s, tot = %(tot)s WHERE id = %(id)s""", g | {"id": auto_id})
    if not r.rowcount:
        raise aangifte.AangifteFout("Deze auto bestaat niet meer.")
    c.execute("""INSERT INTO adm_auto_jaar (auto_id, jaar, manier, km_totaal, km_prive, btw_kosten, bijdrage)
                 VALUES (%(id)s, %(jaar)s, %(manier)s, %(km_totaal)s, %(km_prive)s, %(btw_kosten)s, %(bijdrage)s)
                 ON CONFLICT (auto_id, jaar) DO UPDATE SET manier = EXCLUDED.manier, km_totaal = EXCLUDED.km_totaal, km_prive = EXCLUDED.km_prive,
                 btw_kosten = EXCLUDED.btw_kosten, bijdrage = EXCLUDED.bijdrage""", g | {"id": auto_id, "jaar": jaar})


def weg(c, auto_id):
    """Alleen voor een auto die er per ongeluk staat: is hij in een ingediende aangifte gebruikt, dan blijft hij staan."""
    if c.execute("""SELECT 1 FROM adm_aangifte_extra e JOIN adm_aangifte a ON a.jaar = e.jaar AND a.maand = e.maand WHERE e.auto_id = %s""", (auto_id,)).fetchone():
        raise aangifte.AangifteFout("Deze auto zit in een ingediende aangifte. Vul in tot wanneer je hem had, dan telt hij daarna niet meer mee.")
    c.execute("DELETE FROM adm_auto WHERE id = %s", (auto_id,))


def scherm(c, jaar):
    autos, kosten = lijst(c, jaar), autokosten(c, jaar)
    ingediend = bool(c.execute("SELECT 1 FROM adm_aangifte WHERE jaar = %s AND maand = 12", (jaar,)).fetchone())
    return {"jaar": jaar, "autos": autos, "totaal": sum(a["r"]["btw"] for a in autos), "compleet": bool(autos) and not any(a["r"]["mist"] for a in autos),
            "kosten": kosten, "kosten_totaal": sum((k["btw"] for k in kosten), NUL), "stand": stand(c, jaar), "ingediend": ingediend,
            "schrikkel": calendar.isleap(jaar)}
