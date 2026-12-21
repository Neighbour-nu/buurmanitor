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

from . import api, btw, stukken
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
            if oms.startswith("overig") or oms in ("miscellaneous", "other"):
                _DOCTYPES.setdefault("overig", r["ID"])
    return _DOCTYPES.get(soort) or {"inkoop": 20, "verkoop": 10}.get(soort, 55)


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


def memoriaal(gg, v, document_id=None):
    """De memoriaalboeking zoals Exact hem wil (GeneralJournalEntries). Pure functie op de stamgegevens."""
    datum = dt.date.fromisoformat(v["datum"])
    regels = []
    for r in v["regels"]:
        rek = gg.rekeningen.get(r["rekening"])
        if not rek or not rek.get("ID"):
            raise BoekFout(f"Rekening {r['rekening']} bestaat niet in Exact.")
        regel = {"GLAccount": rek["ID"], "AmountFC": _getal(Decimal(str(r["debet"])) - Decimal(str(r["credit"]))), "Date": f"{datum}T00:00:00",
                 "Description": (r.get("omschrijving") or v.get("omschrijving") or "")[:60]}
        if document_id:
            regel["Document"] = document_id
        regels.append(regel)
    if not regels or round(sum(r["AmountFC"] for r in regels), 2) != 0:
        raise BoekFout("De journaalpost is niet in evenwicht.")
    return "generaljournalentry/GeneralJournalEntries", {"JournalCode": v["dagboek"], "FinancialYear": datum.year, "FinancialPeriod": datum.month,
                                                         "GeneralJournalEntryLines": regels}


def memoriaal_boeken(c, stuk, v, gg, door):
    """Een loonjournaal boeken in het memoriaal. Er is geen factuurnummer om dubbel op te controleren: dat deed het
    voorstel al (zelfde maand, zelfde totaal). Valt de verbinding weg, dan niet opnieuw versturen."""
    sid = stuk["id"]
    stukken.bewaar(c, sid, voorstel=v)
    memoriaal(gg, v)  # eerst controleren (rekeningen, evenwicht), dan pas het document maken
    document = None
    try:
        if not stuk["exact_document"]:
            body_doc = {"Subject": v.get("omschrijving") or stuk["naam"], "Type": documenttype(c, "overig"),
                        "DocumentDate": f"{v['datum']}T00:00:00"}
            doc = api.schrijf(c, f"/{_d(c)}/documents/Documents", body_doc)
            stukken.bewaar(c, sid, exact_document=doc["ID"])
            api.schrijf(c, f"/{_d(c)}/documents/DocumentAttachments", {"Document": doc["ID"], "FileName": stuk["naam"][:100],
                                                                      "Attachment": base64.b64encode(bytes(stuk["data"])).decode()})
            document = doc["ID"]
        else:
            document = str(stuk["exact_document"])
    except api.Onzeker:
        raise
    except api.ExactFout as e:  # zonder document kan de boeking nog steeds; het stuk staat in Buurmanitor
        stukken.log(c, sid, f"document niet in Exact gezet: {e}", door)
    pad, body = memoriaal(gg, v, document)
    try:
        rec = api.schrijf(c, f"/{_d(c)}/{pad}", body)
    except api.Onzeker as e:
        stukken.bewaar(c, sid, status="fout", fout=f"{e} Kijk in het memoriaal in Exact of de boeking er staat voordat je opnieuw boekt.")
        stukken.log(c, sid, f"onzeker: {e}", door)
        return "onzeker, kijk in Exact"
    entry = rec.get("EntryID")
    stukken.log(c, sid, "geboekt in Exact (memoriaal)", door, entry=entry, verzonden=body)
    rijen = api.alles(c, f"/{_d(c)}/{pad}", {"$select": "EntryID,EntryNumber", "$filter": f"EntryID eq {api.guid(entry)}"}, maximum=1) if entry else []
    boekstuk = (rijen[0].get("EntryNumber") if rijen else None) or rec.get("EntryNumber")
    verschil = [] if rijen else ["De boeking is niet terug te vinden in Exact."]
    stukken.bewaar(c, sid, status="controle" if verschil else "geboekt", exact_entry=entry, exact_boekstuk=boekstuk,
                   geboekt=dt.datetime.now(dt.timezone.utc), fout="; ".join(verschil))
    return f"geboekt, boekstuk {boekstuk}"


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
        if v["soort"] == "memoriaal":
            return memoriaal_boeken(c, stuk, v, gg, door)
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


def voorbeeld(c, sid):
    """Wat er in Exact gebeurt als Martijn akkoord geeft, zonder iets naar Exact te sturen. Voor het scherm."""
    from . import uitlezen  # pylint: disable=import-outside-toplevel
    stuk = stukken.haal(c, sid)
    if not stuk["gelezen"]:
        return None
    gg = vs.Gegevens(c)
    g = uitlezen.normaliseer(stuk["gelezen"])
    v, vragen = vs.maken(c, sid, g, (stuk["voorstel"] or {}).get("antwoorden") or {}, stuk["waarschuwingen"] or [], gg)
    if v["soort"] == "memoriaal":
        return _voorbeeld_memoriaal(gg, stuk, v, vragen)
    inkoop = v["soort"] == "inkoop"
    rel = v.get("relatie") or {}
    uit = {"stappen": [], "kop": [], "regels": [], "journaal": [], "fout": ""}
    if vragen:
        uit["fout"] = "Eerst de vragen beantwoorden: " + vragen[0]["vraag"]
    if rel.get("nieuw"):
        gr = rel.get("gegevens") or {}
        details = ", ".join(x for x in (f"btw {gr.get('btw_nummer')}" if gr.get("btw_nummer") else "", f"kvk {gr.get('kvk')}" if gr.get("kvk") else "",
                                        gr.get("land") or "NL", f"IBAN {gr.get('iban')}" if gr.get("iban") else "") if x)
        uit["stappen"].append(f"Nieuwe {'leverancier' if inkoop else 'klant'} aanmaken in Exact: {rel.get('naam')} ({details}).")
    if v.get("factuurnummer") and rel:
        uit["stappen"].append(f"Eerst in Exact kijken of factuur {v['factuurnummer']} van {rel.get('naam')} er al staat. Zo ja: niet boeken.")
    if stuk["bron"] == "postbus" and stuk["exact_document"]:
        uit["stappen"].append("Het document uit de digitale postbus aan de boeking koppelen (geen nieuw document).")
    else:
        uit["stappen"].append(f"De {('pdf' if stuk['mime'] == 'application/pdf' else 'het bestand')} {stuk['naam']} als document "
                              f"'{'Inkoopfactuur' if inkoop else 'Verkoopfactuur'}' in Exact zetten en aan de boeking koppelen.")
    dagboek = gg.dagboeken.get(v.get("dagboek")) or {}
    uit["stappen"].append(f"De boeking toevoegen in dagboek {v.get('dagboek')} {dagboek.get('Description') or ''}, met status open, "
                          "zoals Petra boekt.")
    uit["stappen"].append("De boeking teruglezen uit Exact en de bedragen vergelijken. Wijkt iets af, dan zie je dat hier en in Telegram.")
    if v.get("rekening") and rel:
        uit["stappen"].append(f"Onthouden: {rel.get('naam')} voortaan op {v['rekening']} {v.get('rekening_naam') or ''} met dezelfde btw-codes.")
    uit["stappen"].append("Er wordt niets gewijzigd of verwijderd in Exact, en er wordt niets betaald.")
    uit["kop"] = [("Dagboek", f"{v.get('dagboek')} {dagboek.get('Description') or ''}"),
                  ("Soort", ("Inkoopcreditnota" if v.get("creditnota") else "Inkoopfactuur") if inkoop else
                   ("Verkoopcreditnota" if v.get("creditnota") else "Verkoopfactuur")),
                  ("Leverancier" if inkoop else "Klant", f"{rel.get('naam') or '?'}" + (f" ({rel['code']})" if rel.get("code") else " (nieuw)")),
                  ("Factuurdatum", v.get("datum") or "?"), ("Vervaldatum", v.get("vervaldatum") or "volgens de betalingsconditie in Exact"),
                  ("Uw ref. (factuurnummer)", v.get("factuurnummer") or "(leeg)"), ("Omschrijving", v.get("omschrijving") or "")]
    if inkoop and v.get("betaalkenmerk"):
        uit["kop"].append(("Betalingskenmerk", v["betaalkenmerk"]))
    teken = Decimal(-1) if v.get("creditnota") else Decimal(1)
    tegen = Decimal(0)
    btw_reks = {}
    for r in v["regels"]:
        info = gg.code_info(r["code"])
        uit["regels"].append({"rekening": r["rekening"], "naam": gg.rekening_naam(r["rekening"]), "omschrijving": v.get("omschrijving") or "",
                              "code": r["code"], "code_naam": r.get("code_naam") or "", "bedrag": r["bedrag_exact"],
                              "btw": r["btw_exact"] if r["btw_exact"] is not None else "Exact rekent", "rubriek": r.get("rubriek")})
        uit["journaal"].append((r["rekening"], gg.rekening_naam(r["rekening"]), r["grondslag"] * teken))
        tegen += r["grondslag"] + r["btw"]
        if r.get("code_type") == "V":
            perc = Decimal(str(info.get("Percentage") or 0))
            perc = perc if perc < 1 else perc / 100
            verlegd = (r["grondslag"] * perc).quantize(Decimal("0.01")) * teken
            for veld, factor in (("GLToClaimCode", 1), ("GLToPayCode", -1)):
                rek = str(info.get(veld) or "").strip()
                if rek:
                    btw_reks[rek] = btw_reks.get(rek, Decimal(0)) + verlegd * factor
        elif r["btw"]:
            rek = str(info.get("GLToClaimCode" if inkoop else "GLToPayCode") or "").strip() or "?"
            btw_reks[rek] = btw_reks.get(rek, Decimal(0)) + r["btw"] * teken
    for rek, bedrag in btw_reks.items():
        uit["journaal"].append((rek, gg.rekening_naam(rek) or "btw", bedrag))
    tegen_type = 22 if inkoop else 20
    tegen_rek = next((k for k, i in sorted(gg.rekeningen.items()) if btw._int(i.get("Type")) == tegen_type), "")  # pylint: disable=protected-access
    uit["journaal"].append((tegen_rek, f"{gg.rekening_naam(tegen_rek) or ('Crediteuren' if inkoop else 'Debiteuren')} ({rel.get('naam') or '?'})",
                            -tegen * teken))
    # inkoop: kosten en btw debet, crediteuren credit; verkoop andersom
    uit["journaal"] = [{"rekening": rek, "naam": naam, "debet": b if (b > 0) == inkoop and b else None,
                        "credit": abs(b) if (b > 0) != inkoop and b else None} for rek, naam, b in uit["journaal"]]
    try:
        boeking(gg, v, rel.get("id") or "(nieuw)", None)
    except BoekFout as e:
        uit["fout"] = uit["fout"] or str(e)
    return uit


def _voorbeeld_memoriaal(gg, stuk, v, vragen):
    dagboek = gg.dagboeken.get(v.get("dagboek")) or {}
    uit = {"stappen": [f"Het bestand {stuk['naam']} als document in Exact zetten.",
                       (f"De journaalpost toevoegen in dagboek {v.get('dagboek')} {dagboek.get('Description') or ''}, periode "
                        f"{(v.get('datum') or '????-??')[:7]}."),
                       "De boeking teruglezen uit Exact.",
                       "Er wordt niets gewijzigd of verwijderd in Exact, en er wordt niets betaald."],
           "kop": [("Dagboek", f"{v.get('dagboek')} {dagboek.get('Description') or ''}"), ("Datum", v.get("datum") or "?"),
                   ("Omschrijving", v.get("omschrijving") or "")],
           "regels": [], "fout": "Eerst de vragen beantwoorden: " + vragen[0]["vraag"] if vragen else "",
           "journaal": [{"rekening": r["rekening"], "naam": f"{gg.rekening_naam(r['rekening'])} · {r.get('omschrijving') or ''}",
                         "debet": r["debet"] or None, "credit": r["credit"] or None} for r in v["regels"]]}
    if not uit["fout"] and v.get("datum"):
        try:
            memoriaal(gg, v)
        except BoekFout as e:
            uit["fout"] = str(e)
    return uit
