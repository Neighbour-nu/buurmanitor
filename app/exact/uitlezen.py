"""Een factuur of bonnetje uitlezen: leverancier of klant, nummer, datums, bedragen per btw-tarief en totaal.

- Een e-factuur (UBL, xml) wordt precies gelezen, zonder AI.
- Een pdf of foto gaat naar Claude (Anthropic API), met het rekeningschema erbij, zodat Claude ook een rekening kan
  voorstellen als Buurmanitor de leverancier nog niet kent. Claude geeft alleen gegevens terug; beslissen en boeken
  doet Buurmanitor, na akkoord.
- Daarna controles: tellen de bedragen op, klopt de btw bij het tarief, staat de factuur op naam van het bedrijf.
"""
import base64
import datetime as dt
import json
import re
from decimal import Decimal, InvalidOperation

from defusedxml import ElementTree

from ..kern import claude, config

EIGEN = ("neighbour", "zerohero", "buurman")  # namen waaronder Martijn factureert en gefactureerd wordt
TARIEVEN = (0, 9, 21)
NUL = Decimal("0.00")
UBL = {"cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2",
       "cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"}


class LeesFout(Exception):
    pass


def bedrag(w):
    """'1.234,50', '1234.50', 1234.5 -> Decimal('1234.50'); None als het geen bedrag is. Pure functie."""
    if w is None or w == "":
        return None
    if isinstance(w, (int, float, Decimal)):
        return Decimal(str(w)).quantize(Decimal("0.01"))
    t = re.sub(r"[^\d,.\-]", "", str(w))
    if "," in t and "." in t:
        t = t.replace(".", "").replace(",", ".") if t.rfind(",") > t.rfind(".") else t.replace(",", "")
    elif "," in t:
        t = t.replace(",", ".")
    try:
        return Decimal(t).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def datum(w):
    if isinstance(w, dt.date):
        return w
    try:
        return dt.date.fromisoformat(str(w or "")[:10])
    except ValueError:
        return None


# ---------------------------------------------------------------- e-factuur (UBL)

def is_ubl(data):
    kop = (data or b"")[:3000].decode("utf-8", "ignore")
    return "ubl:schema:xsd:Invoice-2" in kop or "ubl:schema:xsd:CreditNote-2" in kop


def ubl(data):
    """Een UBL-factuur (of creditnota) als gegevens, zelfde vorm als wat Claude teruggeeft. Pure functie."""
    try:
        wortel = ElementTree.fromstring(data, forbid_dtd=True)
    except Exception as e:
        raise LeesFout(f"Dit xml-bestand kan ik niet lezen: {str(e)[:120]}") from e
    credit = wortel.tag.endswith("CreditNote")

    def t(pad, waar=wortel):
        x = waar.find(pad, UBL)
        return (x.text or "").strip() if x is not None and x.text else ""

    def partij(pad):
        p = wortel.find(pad + "/cac:Party", UBL)
        if p is None:
            return {}
        return {"naam": t("cac:PartyLegalEntity/cbc:RegistrationName", p) or t("cac:PartyName/cbc:Name", p),
                "btw_nummer": t("cac:PartyTaxScheme/cbc:CompanyID", p), "kvk": t("cac:PartyLegalEntity/cbc:CompanyID", p),
                "land": t("cac:PostalAddress/cac:Country/cbc:IdentificationCode", p).upper(),
                "adres": t("cac:PostalAddress/cbc:StreetName", p), "postcode": t("cac:PostalAddress/cbc:PostalZone", p),
                "plaats": t("cac:PostalAddress/cbc:CityName", p), "email": t("cac:Contact/cbc:ElectronicMail", p)}
    lev, klant = partij("cac:AccountingSupplierParty"), partij("cac:AccountingCustomerParty")
    verkoop = _eigen(lev.get("naam")) and not _eigen(klant.get("naam"))
    regels = []
    for sub in wortel.findall("cac:TaxTotal/cac:TaxSubtotal", UBL):
        perc = bedrag(t("cac:TaxCategory/cbc:Percent", sub)) or NUL
        regels.append({"tarief": int(perc), "grondslag": bedrag(t("cbc:TaxableAmount", sub)) or NUL, "btw": bedrag(t("cbc:TaxAmount", sub)) or NUL})
    tegen = klant if verkoop else lev
    tegen["iban"] = t("cac:PaymentMeans/cac:PayeeFinancialAccount/cbc:ID")
    totaal = bedrag(t("cac:LegalMonetaryTotal/cbc:TaxInclusiveAmount")) or bedrag(t("cac:LegalMonetaryTotal/cbc:PayableAmount"))
    omschrijving = t("cac:InvoiceLine/cac:Item/cbc:Name") or t("cac:CreditNoteLine/cac:Item/cbc:Name") or t("cbc:Note")
    return {"soort": "verkoop" if verkoop else "inkoop", "creditnota": credit, "tegenpartij": tegen,
            "op_naam_van": (lev if verkoop else klant).get("naam", ""), "factuurnummer": t("cbc:ID"),
            "factuurdatum": t("cbc:IssueDate"), "vervaldatum": t("cbc:DueDate") or t("cac:PaymentMeans/cbc:PaymentDueDate"),
            "valuta": t("cbc:DocumentCurrencyCode") or "EUR", "totaal": totaal, "btw_regels": regels,
            "omschrijving": omschrijving[:80], "betaalkenmerk": t("cac:PaymentMeans/cbc:PaymentID"), "al_betaald": False,
            "bijzonder": None, "rekeningen": [], "twijfel": "", "bron": "e-factuur"}


def _eigen(naam):
    n = (naam or "").casefold()
    return any(e in n for e in EIGEN)


# ---------------------------------------------------------------- pdf of foto via Claude

INSTRUCTIE = """Je leest een factuur, creditnota of bonnetje voor de boekhouding van Neighbour Holding B.V. (handelsnamen onder
meer Neighbour en ZEROHERO; directeur Martijn Buurman). Geef ALLEEN een JSON-object terug, zonder uitleg eromheen:
{
 "soort": "inkoop" als Neighbour Holding de koper is, "verkoop" als Neighbour Holding (of ZEROHERO) de verkoper is, "geen_factuur" als het geen factuur of bon is,
 "creditnota": true of false,
 "tegenpartij": {"naam": "", "btw_nummer": "", "kvk": "", "iban": "", "land": "NL (ISO-code van het land van de tegenpartij)", "email": "", "adres": "", "postcode": "", "plaats": ""},
 "op_naam_van": "naam van de koper zoals op de factuur",
 "factuurnummer": "", "factuurdatum": "JJJJ-MM-DD", "vervaldatum": "JJJJ-MM-DD of leeg", "valuta": "EUR",
 "totaal": totaalbedrag inclusief btw als getal (bij een creditnota positief),
 "btw_regels": [{"tarief": 21, "grondslag": bedrag zonder btw, "btw": btw-bedrag}] per btw-tarief (0, 9, 21 of een ander percentage; zonder btw: tarief 0),
 "omschrijving": "korte omschrijving van wat er gekocht of verkocht is, hooguit 60 tekens",
 "betaalkenmerk": "betalingskenmerk als dat er staat, anders leeg",
 "al_betaald": true als op het stuk staat dat het al betaald is (pinbon, creditcard, automatische incasso uitgevoerd),
 "bijzonder": null, of "representatie" (etentje, borrel, relatiegeschenk), "prive" (lijkt privé), "investering" (duurzaam bedrijfsmiddel boven 450 euro), "boete", of "buitenland_btw" (buitenlandse btw op de factuur of btw verlegd),
 "rekeningen": [{"code": "rekeningcode uit de lijst hieronder", "reden": "kort waarom"}] de beste drie rekeningen voor deze kosten of omzet,
 "twijfel": "wat je niet zeker weet, anders leeg"
}
Bedragen als getallen met een punt als decimaalteken. Verzin niets: wat niet op het stuk staat, laat je leeg.
Als het bedrag zonder btw en de btw niet apart vermeld staan (een bonnetje), reken ze uit met het tarief dat erop staat."""


LOON = """Je leest een loonjournaal of loonstroken uit een salarispakket voor de boekhouding van Neighbour Holding B.V.
Maak daarvan de journaalpost voor het memoriaal. Geef ALLEEN een JSON-object terug, zonder uitleg eromheen:
{
 "soort": "memoriaal",
 "periode": "JJJJ-MM (de maand van de lonen)",
 "datum": "JJJJ-MM-DD (laatste dag van die maand)",
 "omschrijving": "Loonjournaal <maand> <jaar>",
 "regels": [{"rekening": "rekeningcode uit het rekeningschema", "omschrijving": "kort, bijvoorbeeld Bruto loon M. Buurman", "debet": bedrag of 0, "credit": bedrag of 0}],
 "twijfel": "wat je niet zeker weet, anders leeg"
}
Kosten (bruto lonen, werkgeverslasten, pensioenpremie werkgever) staan debet; wat nog betaald moet worden (netto lonen,
af te dragen loonheffing, pensioenpremie) staat credit. Het totaal debet moet precies gelijk zijn aan het totaal credit.
Gebruik bij voorkeur dezelfde rekeningen als in de eerdere loonjournaalposten hieronder. Bedragen als getallen met een
punt als decimaalteken. Verzin niets."""


def _blok(mime, data):
    b64 = base64.standard_b64encode(data).decode()
    if mime == "application/pdf":
        return {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": b64}}
    return {"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}}


def json_uit(tekst):
    """Het JSON-object uit het antwoord van Claude (ook als er toch tekst omheen staat). Pure functie."""
    m = re.search(r"\{.*\}", tekst or "", re.DOTALL)
    if not m:
        raise LeesFout("Claude gaf geen gegevens terug.")
    try:
        return json.loads(m.group(0))
    except ValueError as e:
        raise LeesFout("Claude gaf gegevens terug die ik niet kan lezen.") from e


def met_claude(c, mime, data, rekeningschema="", notitie="", soort="factuur", voorbeelden=""):
    systeem = (LOON if soort == "loonjournaal" else INSTRUCTIE) + ("\n\nRekeningschema (code: omschrijving):\n" + rekeningschema if rekeningschema else "")
    if voorbeelden:
        systeem += "\n\nEerdere loonjournaalposten in Exact:\n" + voorbeelden
    vraag = "Lees dit stuk uit." + (f" Opmerking van Martijn bij het aanleveren: {notitie}" if notitie else "")
    tekst = claude.gesprek(c, "administratie", systeem, [{"role": "user", "content": [_blok(mime, data), {"type": "text", "text": vraag}]}],
                           model=config.CLAUDE_MODEL, max_tokens=2000, timeout=180, inspanning="low")
    g = json_uit(tekst)
    g["bron"] = "claude"
    return g


def normaliseer_memoriaal(g):
    """Een loonjournaal: regels met rekening, debet en credit als Decimal. Pure functie."""
    g = dict(g or {})
    regels = []
    for r in g.get("regels") or []:
        debet, credit = abs(bedrag(r.get("debet")) or NUL), abs(bedrag(r.get("credit")) or NUL)
        if not debet and not credit:
            continue
        regels.append({"rekening": str(r.get("rekening") or "").strip(), "omschrijving": str(r.get("omschrijving") or "").strip()[:60],
                       "debet": debet, "credit": credit})
    d = datum(g.get("datum"))
    if not d and re.match(r"^\d{4}-\d{2}$", str(g.get("periode") or "")):
        j, m = (int(x) for x in g["periode"].split("-"))
        d = (dt.date(j + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1)) if 1 <= m <= 12 else None
    return {"soort": "memoriaal", "datum": d.isoformat() if d else "", "omschrijving": str(g.get("omschrijving") or "Loonjournaal").strip()[:60],
            "regels": regels, "twijfel": str(g.get("twijfel") or ""), "bron": g.get("bron") or "claude",
            "totaal": sum((r["debet"] for r in regels), NUL), "tegenpartij": {"naam": ""}, "factuurnummer": "", "factuurdatum": d.isoformat() if d else ""}


def controleren_memoriaal(g):
    uit = []
    if not g["regels"]:
        uit.append("Ik vond geen regels voor de journaalpost.")
    debet, credit = sum((r["debet"] for r in g["regels"]), NUL), sum((r["credit"] for r in g["regels"]), NUL)
    if debet != credit:
        uit.append(f"De journaalpost is niet in evenwicht: debet {debet}, credit {credit}.")
    if not g["datum"]:
        uit.append("Ik vond niet over welke maand het gaat.")
    return uit


def normaliseer(g):
    """Bedragen als Decimal, datums als tekst JJJJ-MM-DD, lege velden gevuld. Pure functie."""
    g = dict(g or {})
    if g.get("soort") == "memoriaal":
        return normaliseer_memoriaal(g)
    g["soort"] = g.get("soort") if g.get("soort") in ("inkoop", "verkoop", "geen_factuur") else "inkoop"
    g["creditnota"] = bool(g.get("creditnota"))
    tp = dict(g.get("tegenpartij") or {})
    for k in ("naam", "btw_nummer", "kvk", "iban", "land", "email", "adres", "postcode", "plaats"):
        tp[k] = str(tp.get(k) or "").strip()
    tp["land"] = tp["land"].upper()[:2] or (tp["btw_nummer"][:2].upper() if re.match(r"^[A-Za-z]{2}", tp["btw_nummer"]) else "")
    tp["btw_nummer"] = re.sub(r"[\s.]", "", tp["btw_nummer"]).upper()
    tp["iban"] = re.sub(r"\s", "", tp["iban"]).upper()
    g["tegenpartij"] = tp
    regels = []
    for r in g.get("btw_regels") or []:
        grond, btw_ = bedrag(r.get("grondslag")), bedrag(r.get("btw"))
        try:
            tarief = round(float(r.get("tarief") or 0))
        except (TypeError, ValueError):
            tarief = 0
        if grond is None and btw_ is None:
            continue
        regels.append({"tarief": tarief, "grondslag": abs(grond or NUL), "btw": abs(btw_ or NUL)})
    g["btw_regels"] = regels
    g["totaal"] = abs(bedrag(g.get("totaal")) or NUL) if g.get("totaal") not in (None, "") else None
    if g["totaal"] is None and regels:
        g["totaal"] = sum((r["grondslag"] + r["btw"] for r in regels), NUL)
    if not regels and g["totaal"] is not None:
        g["btw_regels"] = [{"tarief": 0, "grondslag": g["totaal"], "btw": NUL}]
    for k in ("factuurdatum", "vervaldatum"):
        d = datum(g.get(k))
        g[k] = d.isoformat() if d else ""
    for k in ("factuurnummer", "omschrijving", "betaalkenmerk", "op_naam_van", "twijfel"):
        g[k] = str(g.get(k) or "").strip()
    g["valuta"] = (str(g.get("valuta") or "EUR").strip().upper() or "EUR")[:3]
    g["bijzonder"] = g.get("bijzonder") if g.get("bijzonder") in ("representatie", "prive", "investering", "boete", "buitenland_btw") else None
    g["rekeningen"] = [{"code": str(x.get("code") or "").strip(), "reden": str(x.get("reden") or "")[:120]}
                       for x in (g.get("rekeningen") or []) if isinstance(x, dict) and x.get("code")][:3]
    g["al_betaald"] = bool(g.get("al_betaald"))
    return g


def controleren(g):
    """Wat niet klopt aan de gelezen gegevens, als lijst met zinnen. Pure functie."""
    if g.get("soort") == "memoriaal":
        return controleren_memoriaal(g)
    uit = []
    if g["soort"] == "geen_factuur":
        return ["Dit lijkt geen factuur of bon."]
    if not g["tegenpartij"]["naam"]:
        uit.append("Geen naam van de " + ("klant" if g["soort"] == "verkoop" else "leverancier") + " gevonden.")
    if not g["factuurdatum"]:
        uit.append("Geen factuurdatum gevonden.")
    if g["totaal"] is None:
        uit.append("Geen totaalbedrag gevonden.")
    som = sum((r["grondslag"] + r["btw"] for r in g["btw_regels"]), NUL)
    if g["totaal"] is not None and g["btw_regels"] and abs(som - g["totaal"]) > Decimal("0.02"):
        uit.append(f"De bedragen tellen niet op: zonder btw plus btw is {som}, het totaal is {g['totaal']}.")
    for r in g["btw_regels"]:
        if r["tarief"] not in TARIEVEN and g["tegenpartij"]["land"] in ("", "NL"):
            uit.append(f"Ongebruikelijk btw-tarief: {r['tarief']}%.")
        if g["tegenpartij"]["land"] not in ("", "NL") and not r["btw"]:
            continue  # buitenland zonder btw (verlegd): daar gaat de vraag over buitenland over
        verwacht = (r["grondslag"] * r["tarief"] / 100).quantize(Decimal("0.01"))
        if abs(verwacht - r["btw"]) > max(Decimal("0.05"), r["grondslag"] * Decimal("0.002")):
            uit.append(f"De btw van {r['tarief']}% klopt niet: {r['btw']} op {r['grondslag']} (verwacht {verwacht}).")
    if g["soort"] == "inkoop" and g["op_naam_van"] and not _eigen(g["op_naam_van"]):
        uit.append(f"De factuur staat op naam van {g['op_naam_van']}, niet van Neighbour Holding.")
    if g["valuta"] != "EUR":
        uit.append(f"De factuur is in {g['valuta']}, niet in euro.")
    return uit


def lezen(c, stuk, rekeningschema="", voorbeelden=""):
    """Gegevens en waarschuwingen van een stuk (met data)."""
    data = bytes(stuk["data"] or b"")
    if stuk.get("soort") == "loonjournaal":
        if stuk["mime"] == "application/xml":
            raise LeesFout("Een loonjournaal kan ik lezen als pdf of foto, niet als xml.")
        g = met_claude(c, stuk["mime"], data, rekeningschema, stuk.get("notitie") or "", "loonjournaal", voorbeelden)
        g["soort"] = "memoriaal"
    elif stuk["mime"] == "application/xml":
        if not is_ubl(data):
            raise LeesFout("Dit xml-bestand is geen e-factuur (UBL).")
        g = ubl(data)
    else:
        g = met_claude(c, stuk["mime"], data, rekeningschema, stuk.get("notitie") or "")
    g = normaliseer(g)
    return g, controleren(g)
