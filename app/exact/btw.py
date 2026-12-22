"""Btw narekenen uit de boekingen in Exact, en vergelijken met Petra's Excel-overzicht.

Exact geeft via de API niet per btw-code in welke rubriek van de aangifte hij valt. Buurmanitor leidt de rubriek af
uit de eigenschappen van de code (percentage, verkoop of inkoop, verlegd, EU-listing) en de omschrijving; per code
kan Martijn dat overschrijven. Het narekenen van 2026 tegen Petra's cijfers laat zien of de afleiding klopt.

Rubrieken (zoals in Petra's Excel):
  1a omzet 21%, 1b omzet 9%, 1c overige tarieven, 1d privégebruik, 1e 0% of niet bij u belast,
  2a verlegd binnenland (inkoop), 3a buiten de EU, 3b binnen de EU, 4a uit landen buiten de EU, 4b uit EU-landen,
  5b voorbelasting.
"""
import io
import re
from collections import defaultdict
from decimal import Decimal, InvalidOperation

RUBRIEKEN = ["1a", "1b", "1c", "1d", "1e", "2a", "3a", "3b", "3c", "4a", "4b"]
VERSCHULDIGD = ["1a", "1b", "1c", "1d", "2a", "4a", "4b"]
NIET_KOSTEN = {10, 12, 14, 16, 20, 22, 24}  # kas, bank, creditcard, betaaldienst, debiteuren, crediteuren, btw
MAANDNAMEN = ["januari", "februari", "maart", "april", "mei", "juni", "juli", "augustus", "september", "oktober", "november",
              "december"]
MAANDEN = ["JAN", "FEB", "MRT", "APR", "MEI", "JUN", "JUL", "AUG", "SEP", "OKT", "NOV", "DEC"]
NUL = Decimal(0)


def _int(w, standaard=0):
    try:
        return int(w)
    except (TypeError, ValueError):
        return standaard


def stam(c, soort):
    return {r["sleutel"].strip(): r["gegevens"] for r in c.execute("SELECT sleutel, gegevens FROM exact_stam WHERE soort = %s", (soort,))}


def _code(w):
    return str(w or "").strip()


def rubriek_van(code, info, zijde, overschrijven=None):
    """De rubriek voor een btw-code aan verkoop- of inkoopzijde. Overschrijven gaat voor."""
    if overschrijven and overschrijven.get(code):
        return overschrijven[code]
    info = info or {}
    oms = (info.get("Description") or "").lower()
    perc = Decimal(str(info.get("Percentage") or 0))
    if perc and perc < 1:  # Exact geeft soms 0.21 in plaats van 21
        perc *= 100
    verlegd = bool(info.get("Charged")) or "verlegd" in oms
    if "privé" in oms or "prive" in oms:
        return "1d"
    if zijde == "verkoop":
        if (info.get("EUSalesListing") or "N") in ("L", "S") or "binnen eu" in oms or "intracommunautair" in oms:
            return "3b"
        if "buiten eu" in oms or "export" in oms:
            return "3a"
        if verlegd or perc == 0:
            return "1e"
        if perc == 21:
            return "1a"
        if perc == 9:
            return "1b"
        return "1c"
    if "buiten eu" in oms or "import" in oms:
        return "4a"
    if "binnen eu" in oms or " eu" in oms or "intracommunautair" in oms:
        return "4b"
    if verlegd:
        return "2a"
    return "5b"


def _indeling(c):
    """Alles wat nodig is om een boekingsregel in een rubriek te zetten."""
    codes, rekeningen, dagboeken = stam(c, "btwcode"), stam(c, "rekening"), stam(c, "dagboek")
    btw_rekeningen = {_code(i.get("GLToClaimCode")) for i in codes.values()} | {_code(i.get("GLToPayCode")) for i in codes.values()}
    btw_rekeningen |= {k for k, i in rekeningen.items() if _int(i.get("Type")) == 24}
    btw_rekeningen.discard("")
    return {"codes": codes, "rekeningen": rekeningen, "dagboeken": dagboeken, "btw_rekeningen": btw_rekeningen,
            "te_vorderen": {_code(i.get("GLToClaimCode")) for i in codes.values()} - {""},
            "overschrijven": {r["btw_code"]: r["rubriek"] for r in c.execute("SELECT btw_code, rubriek FROM exact_btw_rubriek")}}


def rubriceer(r, ind):
    """(rubriek, grondslag, btw, zijde) voor een boekingsregel, of None als hij niet in de aangifte telt.
    Rubriek 'zonder' = een omzetregel (resultatenrekening, credit) zonder btw-code: telt niet mee, wel melden."""
    bedrag = r["bedrag"] or NUL
    rekening = ind["rekeningen"].get(r["rekening"]) or {}
    if r["rekening"] in ind["btw_rekeningen"] or _int(rekening.get("Type")) in NIET_KOSTEN:
        return None
    if not r["btw_code"]:
        if rekening.get("BalanceType") == "W" and _int(rekening.get("Type")) == 110 and bedrag:
            return ("zonder", -bedrag, NUL, "verkoop")
        return None
    if rekening.get("BalanceType") == "B" and not r["btw_bedrag"]:
        # Een balansrekening (rekening-courant, lening, overboeking) met een btw-code maar zonder btw: geen omzet of inkoop.
        return None
    info = ind["codes"].get(_code(r["btw_code"]))
    dagboektype = _int((ind["dagboeken"].get(r["dagboek"]) or {}).get("Type"))
    soort = (info or {}).get("VATTransactionType") or "B"
    if dagboektype in (20, 21) or soort == "S":
        zijde = "verkoop"
    elif dagboektype in (22, 23) or soort == "P":
        zijde = "inkoop"
    else:
        zijde = "verkoop" if bedrag < 0 else "inkoop"
    grondslag = -bedrag if zijde == "verkoop" else bedrag
    btw = abs(r["btw_bedrag"] or NUL) * (1 if grondslag >= 0 else -1)
    rubriek = rubriek_van(_code(r["btw_code"]), info, zijde, ind["overschrijven"])
    if rubriek == "1e" and not btw and rekening.get("BalanceType") == "W" and _int(rekening.get("Type"), 110) != 110:
        # Kosten zonder btw in een verkoopboeking (bijvoorbeeld de kosten van Stripe): geen omzet, dus niet in 1e.
        return None
    return (rubriek, grondslag, btw, zijde)


def berekenen(c, jaar):
    """Per maand: grondslag en btw per rubriek, voorbelasting, saldo. Plus de voorbelasting volgens het grootboek."""
    ind = _indeling(c)
    maanden = defaultdict(lambda: {"grondslag": defaultdict(lambda: NUL), "btw": defaultdict(lambda: NUL),
                                   "voorbelasting": NUL, "voorbelasting_grootboek": NUL, "regels": 0, "onbekend": set(),
                                   "zonder": NUL})
    for r in c.execute("""SELECT periode, dagboek, rekening, bedrag, btw_bedrag, btw_code, soort FROM exact_regels
                          WHERE jaar = %s AND regel > 0""", (jaar,)):
        m = maanden[_int(r["periode"])]
        if r["rekening"] in ind["te_vorderen"] and _int(r["soort"]) != 50:  # 50 = btw-aangifte (afboeking), niet meetellen
            m["voorbelasting_grootboek"] += r["bedrag"] or NUL
        uit = rubriceer(r, ind)
        if uit is None:
            continue
        rub, grondslag, btw, _ = uit
        if rub == "zonder":
            m["zonder"] += grondslag
            continue
        if _code(r["btw_code"]) not in ind["codes"]:
            m["onbekend"].add(r["btw_code"])
        m["regels"] += 1
        if rub == "5b":
            m["voorbelasting"] += btw
            continue
        m["grondslag"][rub] += grondslag
        m["btw"][rub] += btw
        if rub in ("2a", "4a", "4b"):  # verlegd: verschuldigd én aftrekbaar
            m["voorbelasting"] += btw
    uit = {}
    for maand, m in maanden.items():
        if not maand:
            continue
        verschuldigd = sum((m["btw"][k] for k in VERSCHULDIGD), NUL)
        uit[maand] = {"grondslag": {k: m["grondslag"][k] for k in RUBRIEKEN}, "btw": {k: m["btw"][k] for k in RUBRIEKEN},
                      "verschuldigd": verschuldigd, "voorbelasting": m["voorbelasting"],
                      "voorbelasting_grootboek": m["voorbelasting_grootboek"], "saldo": verschuldigd - m["voorbelasting"],
                      "regels": m["regels"], "onbekend": sorted(m["onbekend"]), "zonder": m["zonder"]}
    return uit


def regels_maand(c, jaar, maand):
    """Alle regels van een maand die in de aangifte tellen (of omzet zonder btw-code zijn), met hun rubriek: om een
    verschil met Petra uit te zoeken."""
    ind = _indeling(c)
    uit = []
    for r in c.execute("""SELECT datum, dagboek, boekstuk, rekening, rekening_naam, relatie_naam, omschrijving, bedrag, btw_bedrag,
                                 btw_code, factuurnummer, soort FROM exact_regels
                          WHERE jaar = %s AND periode = %s AND regel > 0 ORDER BY dagboek, boekstuk, datum""", (jaar, maand)):
        ind_r = rubriceer(r, ind)
        if ind_r is None:
            continue
        rub, grondslag, btw, zijde = ind_r
        info = ind["codes"].get(_code(r["btw_code"])) or {}
        uit.append({**r, "rubriek": rub, "grondslag": grondslag, "btw": btw, "zijde": zijde,
                    "dagboek_naam": (ind["dagboeken"].get(r["dagboek"]) or {}).get("Description") or r["dagboek"],
                    "btw_omschrijving": info.get("Description") or ""})
    volgorde = {k: i for i, k in enumerate(RUBRIEKEN + ["zonder", "5b"])}
    uit.sort(key=lambda x: (volgorde.get(x["rubriek"], 99), x["dagboek"], x["boekstuk"] or 0))
    return uit


def codes_overzicht(c):
    """Alle btw-codes met de afgeleide rubriek (verkoop en inkoop) en een eventuele eigen keuze."""
    overschrijven = {r["btw_code"]: r["rubriek"] for r in c.execute("SELECT btw_code, rubriek FROM exact_btw_rubriek")}
    gebruikt = {r["btw_code"]: r["n"] for r in c.execute(
        "SELECT btw_code, count(*) AS n FROM exact_regels WHERE btw_code <> '' AND jaar >= extract(year FROM now())::int - 1 GROUP BY btw_code")}
    uit = []
    for code, info in sorted(stam(c, "btwcode").items()):
        uit.append({"code": code, "omschrijving": info.get("Description") or "", "percentage": info.get("Percentage"),
                    "soort": info.get("VATTransactionType") or "", "verlegd": bool(info.get("Charged")),
                    "verkoop": rubriek_van(code, info, "verkoop"), "inkoop": rubriek_van(code, info, "inkoop"),
                    "eigen": overschrijven.get(code, ""), "gebruikt": gebruikt.get(code, 0), "geblokkeerd": bool(info.get("IsBlocked"))})
    return uit


# ---------------------------------------------------------------- Petra's Excel

_FORMULE = re.compile(r"^=\+?[\d.,+\-*/() ]+$")


def _waarde(cel_waarde, formule):
    """De getoonde waarde; als die ontbreekt (bestand zonder opgeslagen uitkomsten) een eenvoudige formule zelf uitrekenen."""
    if isinstance(cel_waarde, (int, float)):
        return Decimal(str(cel_waarde))
    if isinstance(formule, (int, float)):
        return Decimal(str(formule))
    if isinstance(formule, str) and _FORMULE.match(formule.replace(" ", "")):
        try:
            return Decimal(str(eval(formule[1:].replace(",", "."), {"__builtins__": {}}, {})))
        except (SyntaxError, ZeroDivisionError, InvalidOperation, TypeError):
            return None
    return None


def lees_petra(inhoud):
    """Petra's 'Overzicht Omzetbelasting': per maand de grondslag per rubriek, de btw, de voorbelasting en het totaal."""
    import openpyxl  # pylint: disable=import-outside-toplevel
    waarden = openpyxl.load_workbook(io.BytesIO(inhoud), data_only=True)
    formules = openpyxl.load_workbook(io.BytesIO(inhoud), data_only=False)
    blad = next((n for n in waarden.sheetnames if "aangifte" in n.lower() or "omzetbelasting" in n.lower()), waarden.sheetnames[0])
    w, f = waarden[blad], formules[blad]
    kolommen, uit, sectie = {}, defaultdict(dict), "grondslag"
    for rij in range(1, min(w.max_row, 120) + 1):
        a = str(w.cell(rij, 1).value or "").strip().upper()
        b = str(w.cell(rij, 2).value or "").strip().upper()
        if not kolommen:
            for k in range(1, min(w.max_column, 30) + 1):
                t = str(w.cell(rij, k).value or "").strip().upper()
                if t in MAANDEN:
                    kolommen[MAANDEN.index(t) + 1] = k
            continue
        if "BEREKENING" in b:
            sectie = "btw"
            continue
        if sectie == "grondslag":
            sleutel = a.lower() if a.lower() in RUBRIEKEN else None
            sleutel = f"grondslag_{sleutel}" if sleutel else None
        else:
            if a.lower() in RUBRIEKEN:
                sleutel = f"btw_{a.lower()}"
            elif a.replace(" ", "") == "5B":
                sleutel = "voorbelasting"
            elif b == "TOTAAL":
                sleutel = "totaal"
            else:
                sleutel = None
        if not sleutel:
            continue
        for maand, k in kolommen.items():
            v = _waarde(w.cell(rij, k).value, f.cell(rij, k).value)
            if v is not None:
                uit[maand][sleutel] = v
    if not kolommen:
        raise ValueError("In dit bestand staat geen rij met de maanden (JAN, FEB, ...). Is dit Petra's btw-overzicht?")
    for m in uit.values():  # btw en totaal zelf afleiden als de uitkomsten niet in het bestand stonden
        for rub, perc in (("1a", "0.21"), ("1b", "0.09")):
            if f"btw_{rub}" not in m and f"grondslag_{rub}" in m:
                m[f"btw_{rub}"] = (m[f"grondslag_{rub}"] * Decimal(perc)).quantize(Decimal("0.01"))
        if "totaal" not in m and "voorbelasting" in m:
            m["totaal"] = sum((m.get(f"btw_{r}", NUL) for r in VERSCHULDIGD), NUL) - m["voorbelasting"]
    return dict(uit)


def bewaar_petra(c, jaar, cijfers, bestandsnaam):
    c.execute("DELETE FROM btw_petra WHERE jaar = %s", (jaar,))
    for maand, m in cijfers.items():
        for sleutel, bedrag in m.items():
            c.execute("INSERT INTO btw_petra (jaar, maand, sleutel, bedrag) VALUES (%s, %s, %s, %s)", (jaar, maand, sleutel, bedrag))
    c.execute("""INSERT INTO instellingen (sleutel, waarde) VALUES (%s, %s)
                 ON CONFLICT (sleutel) DO UPDATE SET waarde = EXCLUDED.waarde""", (f"btw_petra_{jaar}", bestandsnaam[:200]))


def petra(c, jaar):
    uit = defaultdict(dict)
    for r in c.execute("SELECT maand, sleutel, bedrag FROM btw_petra WHERE jaar = %s", (jaar,)):
        uit[r["maand"]][r["sleutel"]] = r["bedrag"]
    return dict(uit)


def vergelijking(c, jaar, drempel=Decimal(5)):
    """Per maand: Buurmanitor tegenover Petra, met de verschillen boven de drempel (in euro)."""
    eigen, haar = berekenen(c, jaar), petra(c, jaar)
    rijen = []
    for maand in range(1, 13):
        e, p = eigen.get(maand), haar.get(maand, {})
        if not e and not p:
            continue
        e = e or {"grondslag": {}, "btw": {}, "verschuldigd": NUL, "voorbelasting": NUL, "voorbelasting_grootboek": NUL,
                  "saldo": NUL, "regels": 0, "onbekend": []}
        posten = [("Omzet 21% (1a)", e["grondslag"].get("1a", NUL), p.get("grondslag_1a")),
                  ("Omzet 9% (1b)", e["grondslag"].get("1b", NUL), p.get("grondslag_1b")),
                  ("0% of niet belast (1e)", e["grondslag"].get("1e", NUL), p.get("grondslag_1e")),
                  ("Verlegd en buitenland (2a, 4a, 4b)", sum((e["grondslag"].get(k, NUL) for k in ("2a", "4a", "4b")), NUL),
                   sum((p.get(f"grondslag_{k}", NUL) for k in ("2a", "4a", "4b")), NUL) if p else None),
                  ("Verschuldigde btw", e["verschuldigd"], sum((p.get(f"btw_{k}", NUL) for k in VERSCHULDIGD), NUL) if p else None),
                  ("Voorbelasting (5b)", e["voorbelasting"], p.get("voorbelasting")),
                  ("Saldo (te betalen +, terug -)", e["saldo"], p.get("totaal"))]
        regels = [{"post": naam, "buurmanitor": eigen_, "petra": haar_,
                   "verschil": (eigen_ - haar_) if haar_ is not None else None,
                   "afwijking": haar_ is not None and abs(eigen_ - haar_) > drempel} for naam, eigen_, haar_ in posten]
        rijen.append({"maand": maand, "regels": regels, "voorbelasting_grootboek": e["voorbelasting_grootboek"],
                      "zonder": e.get("zonder", NUL),
                      "aantal": e["regels"], "onbekend": e["onbekend"], "petra": bool(p),
                      "klopt": bool(p) and not any(r["afwijking"] for r in regels)})
    return rijen


# ---------------------------------------------------------------- leveranciers

def leveranciers(c, jaar, minimaal=2):
    """Hoe Petra elke leverancier boekte: per leverancier de meest gebruikte rekening en btw-code, en hoe vast dat is."""
    inkoop = [k for k, i in stam(c, "dagboek").items() if _int(i.get("Type")) == 22]
    if not inkoop:
        return []
    rekeningen = stam(c, "rekening")
    uitsluiten = [k for k, i in rekeningen.items() if _int(i.get("Type")) in NIET_KOSTEN]
    rijen = c.execute("""WITH koppen AS (
                           SELECT entry_id, max(relatie_code) AS code, max(relatie_naam) AS naam FROM exact_regels
                           WHERE jaar = %s AND dagboek = ANY(%s) AND relatie_code <> '' GROUP BY entry_id)
                         SELECT k.code, k.naam, r.rekening, max(r.rekening_naam) AS rekening_naam, r.btw_code,
                                count(DISTINCT r.entry_id) AS boekingen, sum(r.bedrag) AS bedrag
                         FROM exact_regels r JOIN koppen k USING (entry_id)
                         WHERE r.regel > 0 AND NOT (r.rekening = ANY(%s))
                         GROUP BY k.code, k.naam, r.rekening, r.btw_code""", (jaar, inkoop, uitsluiten)).fetchall()
    per = defaultdict(list)
    for r in rijen:
        per[(r["code"], r["naam"])].append(r)
    totaal = {k: v for k, v in ((k, c.execute("""SELECT count(DISTINCT entry_id) AS n FROM exact_regels
                                                 WHERE jaar = %s AND dagboek = ANY(%s) AND relatie_code = %s""",
                                              (jaar, inkoop, k[0])).fetchone()["n"]) for k in per)}
    uit = []
    for (code, naam), combis in per.items():
        combis.sort(key=lambda r: (-r["boekingen"], r["rekening"]))
        n = totaal.get((code, naam)) or 0
        if n < minimaal:
            continue
        top = combis[0]
        uit.append({"code": code, "naam": naam, "boekingen": n, "rekening": top["rekening"], "rekening_naam": top["rekening_naam"],
                    "btw_code": top["btw_code"], "vast": round(100 * top["boekingen"] / n) if n else 0,
                    "anders": [f"{x['rekening']} {x['btw_code'] or '-'} ({x['boekingen']}x)" for x in combis[1:4]],
                    "bedrag": sum(((x["bedrag"] or NUL) for x in combis), NUL)})
    uit.sort(key=lambda x: (-x["boekingen"], x["naam"]))
    return uit
