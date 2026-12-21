"""Boeken in Exact, na akkoord: relatie aanmaken als dat moet, de pdf als document, de boeking, en terugkijken.

Veiligheid:
- Alleen toevoegen (POST). Buurmanitor wijzigt of verwijdert nooit iets in Exact.
- Vlak voor het boeken kijkt Buurmanitor in Exact zelf of deze factuur er al staat (zelfde relatie en factuurnummer),
  want Petra boekt ook nog. Een document uit de digitale postbus dat intussen geboekt is, wordt niet nog eens geboekt.
- Komt er geen antwoord op het boeken, dan wordt er niet opnieuw verstuurd: Buurmanitor kijkt of de boeking er staat,
  en anders krijgt het stuk de status fout met de vraag om in Exact te kijken.
- Na het boeken leest Buurmanitor de boeking terug en vergelijkt de bedragen.
"""
import base64
import datetime as dt
import json
from decimal import Decimal

from . import api, stukken
from . import voorstel as vs

NUL = Decimal("0.00")
_DOCTYPES = {}


class BoekFout(Exception):
    pass


def _d(c):
    return api.divisie(c)


def _getal(w):
    return float(Decimal(str(w)).quantize(Decimal("0.01")))


def documenttype(c, soort):
    """Het id van het documenttype 'Inkoopfactuur' of 'Verkoopfactuur' in deze administratie."""
    if not _DOCTYPES:
        for r in api.alles(c, f"/{_d(c)}/documents/DocumentTypes", {"$select": "ID,Description"}):
            oms = (r.get("Description") or "").casefold()
            if "inkoopfactuur" in oms or oms == "purchase invoice":
                _DOCTYPES.setdefault("inkoop", r["ID"])
            if "verkoopfactuur" in oms or oms == "sales invoice":
                _DOCTYPES.setdefault("verkoop", r["ID"])
    return _DOCTYPES.get(soort) or (20 if soort == "inkoop" else 10)


def relatie_aanmaken(c, rel, soort, sid):
    g = rel.get("gegevens") or {}
    naam = (g.get("naam") or rel.get("naam") or "").strip()
    if not naam:
        raise BoekFout("De nieuwe relatie heeft geen naam.")
    body = {"Name": naam[:50], "Country": (g.get("land") or "NL")[:2]}
    for veld, sleutel in (("VATNumber", "btw_nummer"), ("ChamberOfCommerce", "kvk"), ("Email", "email"), ("AddressLine1", "adres"),
                          ("Postcode", "postcode"), ("City", "plaats")):
        if g.get(sleutel):
            body[veld] = str(g[sleutel])[:60]
    if soort == "inkoop":
        body["IsSupplier"] = True
    else:
        body["Status"] = "C"
    try:
        rec = api.schrijf(c, f"/{_d(c)}/crm/Accounts", body)
    except api.Onzeker:
        gevonden = api.alles(c, f"/{_d(c)}/crm/Accounts", {"$select": "ID,Code,Name", "$filter": f"Name eq {api.tekst_filter(naam[:50])}"})
        if not gevonden:
            raise
        rec = gevonden[0]
    rec = {k: (w.strip() if isinstance(w, str) else w) for k, w in rec.items() if k != "__metadata"}
    c.execute("""INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('relatie', %s, %s)
                 ON CONFLICT (soort, sleutel) DO UPDATE SET gegevens = EXCLUDED.gegevens, bijgewerkt = now()""",
              (rec["ID"], json.dumps({"ID": rec["ID"], "Code": rec.get("Code") or "", "Name": rec.get("Name") or naam,
                                      "VATNumber": body.get("VATNumber", ""), "IsSupplier": soort == "inkoop", "IsSales": soort == "verkoop"})))
    stukken.log(c, sid, f"relatie aangemaakt in Exact: {naam} ({rec.get('Code') or ''})", exact=rec.get("ID"))
    if g.get("iban"):
        try:
            api.schrijf(c, f"/{_d(c)}/crm/BankAccounts", {"Account": rec["ID"], "BankAccount": g["iban"][:34], "BankAccountHolderName": naam[:50]})
        except api.ExactFout as e:
            stukken.log(c, sid, f"IBAN niet toegevoegd aan de relatie: {e}")
    return {"id": rec["ID"], "code": rec.get("Code") or "", "naam": rec.get("Name") or naam, "nieuw": False, "gegevens": g}


def al_in_exact(c, soort, relatie_id, factuurnummer):
    """Het boekstuknummer als deze factuur al in Exact staat (zelfde relatie en factuurnummer), anders None."""
    if not factuurnummer or not relatie_id:
        return None
    pad, veld = ("purchaseentry/PurchaseEntries", "Supplier") if soort == "inkoop" else ("salesentry/SalesEntries", "Customer")
    rijen = api.alles(c, f"/{_d(c)}/{pad}", {"$select": "EntryID,EntryNumber",
                                             "$filter": f"{veld} eq {api.guid(relatie_id)} and YourRef eq {api.tekst_filter(factuurnummer[:30])}"},
                      maximum=1)
    return (rijen[0].get("EntryNumber") or -1) if rijen else None


def postbus_geboekt(c, document_id):
    rijen = api.alles(c, f"/{_d(c)}/documents/Documents", {"$select": "ID,FinancialTransactionEntryID",
                                                          "$filter": f"ID eq {api.guid(document_id)}"}, maximum=1)
    return bool(rijen and rijen[0].get("FinancialTransactionEntryID"))


def document_maken(c, stuk, soort, relatie_id, onderwerp, datum):
    body = {"Subject": onderwerp[:200] or stuk["naam"], "Type": documenttype(c, soort), "Account": relatie_id}
    if datum:
        body["DocumentDate"] = f"{datum}T00:00:00"
    doc = api.schrijf(c, f"/{_d(c)}/documents/Documents", body)
    stukken.bewaar(c, stuk["id"], exact_document=doc["ID"])
    api.schrijf(c, f"/{_d(c)}/documents/DocumentAttachments", {"Document": doc["ID"], "FileName": stuk["naam"][:100],
                                                              "Attachment": base64.b64encode(bytes(stuk["data"])).decode()})
    stukken.log(c, stuk["id"], "pdf als document in Exact gezet", document=doc["ID"])
    return doc["ID"]


def boeking(gg, v, relatie_id, document_id):
    """De boeking zoals Exact hem wil (PurchaseEntries of SalesEntries). Pure functie op de stamgegevens."""
    inkoop = v["soort"] == "inkoop"
    regels = []
    for r in v["regels"]:
        rek = gg.rekeningen.get(r["rekening"])
        if not rek or not rek.get("ID"):
            raise BoekFout(f"Rekening {r['rekening']} bestaat niet in Exact.")
        if not r.get("code"):
            raise BoekFout(f"Er is geen btw-code voor de regel van {r['tarief']}%.")
        regel = {"GLAccount": rek["ID"], "AmountFC": _getal(r["bedrag_exact"]), "VATCode": r["code"],
                 "Description": (v.get("omschrijving") or "")[:60]}
        if r.get("btw_exact") is not None:
            regel["VATAmountFC"] = _getal(r["btw_exact"])
        regels.append(regel)
    if not regels:
        raise BoekFout("Er zijn geen regels om te boeken.")
    kop = {"Journal": v["dagboek"], "EntryDate": f"{v['datum']}T00:00:00", "Description": (v.get("omschrijving") or "")[:60],
           "YourRef": (v.get("factuurnummer") or "")[:30]}
    if v.get("valuta") and v["valuta"] != "EUR":
        kop["Currency"] = v["valuta"]
    if v.get("vervaldatum"):
        kop["DueDate"] = f"{v['vervaldatum']}T00:00:00"
    if document_id:
        kop["Document"] = document_id
    if inkoop:
        kop |= {"Supplier": relatie_id, "Type": 31 if v.get("creditnota") else 30, "PurchaseEntryLines": regels}
        if v.get("betaalkenmerk"):
            kop["PaymentReference"] = v["betaalkenmerk"][:50]
        return "purchaseentry/PurchaseEntries", kop
    kop |= {"Customer": relatie_id, "Type": 21 if v.get("creditnota") else 20, "SalesEntryLines": regels}
    return "salesentry/SalesEntries", kop


def terugkijken(c, pad, entry_id, v):
    """De boeking teruglezen en vergelijken. Geeft (boekstuk, verschillen)."""
    rijen = api.alles(c, f"/{_d(c)}/{pad}", {"$select": "EntryID,EntryNumber,AmountFC,VATAmountFC,YourRef",
                                             "$filter": f"EntryID eq {api.guid(entry_id)}"}, maximum=1)
    if not rijen:
        return None, ["De boeking is niet terug te vinden in Exact."]
    r = rijen[0]
    verschillen = []
    totaal = sum((x["grondslag"] + x["btw"] for x in v["regels"]), NUL)
    btw_ = sum((x["btw"] for x in v["regels"] if x.get("code_type") != "V"), NUL)
    bedrag = abs(Decimal(str(r.get("AmountFC") or 0))).quantize(Decimal("0.01"))
    if abs(bedrag - totaal) > Decimal("0.02") and abs(bedrag - (totaal - btw_)) > Decimal("0.02"):
        verschillen.append(f"bedrag in Exact {bedrag}, verwacht {totaal}")
    exact_btw = abs(Decimal(str(r.get("VATAmountFC") or 0))).quantize(Decimal("0.01"))
    if not any(x.get("code_type") == "V" for x in v["regels"]) and abs(exact_btw - btw_) > Decimal("0.02"):
        verschillen.append(f"btw in Exact {exact_btw}, verwacht {btw_}")
    return r.get("EntryNumber"), verschillen


def leren(c, v):
    """Wat er geboekt is, onthouden voor deze relatie (gaat de volgende keer voor Petra's patroon)."""
    rel = v.get("relatie") or {}
    if not rel.get("id") or not v.get("rekening"):
        return
    a = v.get("antwoorden") or {}
    codes = {"alles": a["buitenland"]} if a.get("buitenland") and a["buitenland"] not in ("0", "negeren") else \
        {str(r["tarief"]): r["code"] for r in v["regels"] if r.get("code")}
    c.execute("""INSERT INTO adm_regels (relatie, naam, soort, rekening, codes) VALUES (%s, %s, %s, %s, %s)
                 ON CONFLICT (relatie) DO UPDATE SET naam = EXCLUDED.naam, soort = EXCLUDED.soort, rekening = EXCLUDED.rekening,
                   codes = EXCLUDED.codes, bijgewerkt = now()""",
              (rel["id"], rel.get("naam") or "", v["soort"], v["rekening"], json.dumps(codes)))


def boeken(c, sid, door="martijn"):
    """Boek een stuk dat op status 'boeken' staat (de aanroeper heeft het geclaimd). Geeft een korte uitslag.
    Het voorstel wordt eerst opnieuw opgebouwd (met de stand van nu in Exact), zodat er nooit een verouderd voorstel
    geboekt wordt."""
    from . import uitlezen  # pylint: disable=import-outside-toplevel
    stuk = stukken.haal(c, sid, met_data=True)
    a = dict((stuk["voorstel"] or {}).get("antwoorden") or {})
    try:
        gg = vs.Gegevens(c)
        g = uitlezen.normaliseer(stuk["gelezen"])
        v, vragen = vs.maken(c, sid, g, a, stuk["waarschuwingen"] or [], gg)
        if v.get("negeren"):
            raise BoekFout("Dit stuk staat op niet boeken.")
        if vragen:
            raise BoekFout("Er staan nog vragen open: " + vragen[0]["vraag"])
        if v.get("dubbel"):
            raise BoekFout("Deze factuur staat al in Exact" + (f" (boekstuk {v['dubbel'].get('boekstuk')})" if v["dubbel"].get("boekstuk") else "")
                           + ". Kies 'Toch boeken' als dat niet zo is.")
        rel = v.get("relatie") or {}
        if not rel:
            raise BoekFout("Er is nog geen relatie gekozen.")
        if not v.get("datum"):
            raise BoekFout("Er is geen factuurdatum.")
        if rel.get("nieuw"):
            rel = relatie_aanmaken(c, rel, v["soort"], sid)
            a["relatie"] = rel["id"]
            if (a.get("handmatig") or {}).get("relatie") == "nieuw":
                a["handmatig"] = dict(a["handmatig"], relatie=rel["id"])
            gg = vs.Gegevens(c)
            v, vragen = vs.maken(c, sid, g, a, stuk["waarschuwingen"] or [], gg)
            if vragen:
                stukken.bewaar(c, sid, voorstel=v, vragen=vragen)
                raise BoekFout("Na het aanmaken van de relatie is er een nieuwe vraag: " + vragen[0]["vraag"])
            rel = v["relatie"]
        stukken.bewaar(c, sid, voorstel=v)
        # vlak voor het boeken: staat hij er intussen al (Petra)?
        if stuk["exact_document"] and stuk["bron"] == "postbus" and postbus_geboekt(c, stuk["exact_document"]):
            stukken.bewaar(c, sid, status="dubbel", fout="Dit document uit de postbus is intussen in Exact geboekt.")
            stukken.log(c, sid, "niet geboekt: het postbusdocument is al geboekt in Exact", door)
            return "staat al in Exact"
        if a.get("dubbel") != "toch":
            al = al_in_exact(c, v["soort"], rel["id"], v.get("factuurnummer"))
            if al:
                stukken.bewaar(c, sid, status="dubbel", exact_boekstuk=al if al > 0 else None,
                               fout=f"Factuur {v.get('factuurnummer')} van {rel.get('naam')} staat al in Exact" + (f" (boekstuk {al})." if al > 0 else "."))
                stukken.log(c, sid, "niet geboekt: staat al in Exact", door, boekstuk=al)
                return "staat al in Exact"
        bestaand = str(stuk["exact_document"]) if stuk["exact_document"] else None
        pad, body = boeking(gg, v, rel["id"], bestaand)  # eerst controleren, dan pas het document maken
        document = bestaand or document_maken(c, stuk, v["soort"], rel["id"],
                                                             f"{rel.get('naam')} {v.get('factuurnummer') or ''}".strip(), v.get("datum"))
        body["Document"] = document
        try:
            rec = api.schrijf(c, f"/{_d(c)}/{pad}", body)
        except api.Onzeker as e:
            al = al_in_exact(c, v["soort"], rel["id"], v.get("factuurnummer"))
            if not al or al < 0:
                stukken.bewaar(c, sid, status="fout", fout=f"{e} Kijk in Exact of de boeking er staat voordat je opnieuw boekt.")
                stukken.log(c, sid, f"onzeker: {e}", door)
                return "onzeker, kijk in Exact"
            rec = api.alles(c, f"/{_d(c)}/{pad}", {"$select": "EntryID,EntryNumber", "$filter": f"EntryNumber eq {int(al)}"}, maximum=1)[0]
        entry = rec.get("EntryID")
        stukken.log(c, sid, f"geboekt in Exact ({pad.split('/')[-1]})", door, entry=entry, verzonden=body)
        boekstuk, verschillen = terugkijken(c, pad, entry, v)
        boekstuk = boekstuk or rec.get("EntryNumber")
        status = "controle" if verschillen else "geboekt"
        stukken.bewaar(c, sid, status=status, exact_entry=entry, exact_boekstuk=boekstuk, geboekt=dt.datetime.now(dt.timezone.utc),
                       fout="; ".join(verschillen))
        if verschillen:
            stukken.log(c, sid, "terugkijken wijkt af: " + "; ".join(verschillen), door)
        leren(c, v)
        return f"geboekt, boekstuk {boekstuk}" + (" (nakijken: " + "; ".join(verschillen) + ")" if verschillen else "")
    except (BoekFout, api.ExactFout) as e:
        nu = stukken.haal(c, sid)
        terug = ("vraag" if nu["vragen"] else "klaar") if isinstance(e, BoekFout) else "fout"
        stukken.bewaar(c, sid, status=terug, fout=str(e)[:500])
        stukken.log(c, sid, f"boeken lukte niet: {e}", door)
        if isinstance(e, BoekFout):
            return f"niet geboekt: {e}"
        raise
