"""Ophalen uit Exact (en Mollie): stamgegevens, alle boekingsregels en de bankregels. Fase 1: alleen lezen.

- Stamgegevens (rekeningschema, btw-codes, dagboeken, relaties, btw-aangiften): elke nacht volledig.
- Boekingsregels: via het sync-endpoint van Exact, dat alleen nieuwe en gewijzigde regels geeft sinds de vorige keer
  (op 'Timestamp'). De eerste keer komt de hele historie binnen. Verwijderde regels komen via sync/Deleted.
- Bankregels zijn gewone boekingsregels in de bankdagboeken (SNS 24, Mollie 1). Een ingelezen regel die nog niet
  verwerkt is, staat op de tussenrekening van dat dagboek: zo ziet Buurmanitor wat Petra nu met de hand afhandelt.
"""
import datetime as dt
import json
from decimal import Decimal

from ..kern import config, planner
from . import api, mollie, stripe

TL_VELDEN = ("ID,EntryID,Timestamp,Date,FinancialYear,FinancialPeriod,JournalCode,EntryNumber,LineNumber,Type,"
             "GLAccountCode,GLAccountDescription,AccountCode,AccountName,Description,AmountDC,AmountVATBaseFC,AmountVATFC,"
             "VATCode,VATPercentage,InvoiceNumber,YourRef,PaymentReference,Document,Status,Currency")

STAM = {
    "rekening": ("/{d}/financial/GLAccounts", "ID,Code,Description,Type,TypeDescription,BalanceType,BalanceSide,VATCode,IsBlocked", "Code"),
    "btwcode": ("/{d}/vat/VATCodes", ("ID,Code,Description,Percentage,Type,VATTransactionType,Charged,EUSalesListing,"
                                     "GLToClaimCode,GLToPayCode,IsBlocked"), "Code"),
    "dagboek": ("/{d}/financial/Journals", "ID,Code,Description,Type,GLAccountCode,GLAccountDescription,BankAccountIBAN", "Code"),
    "relatie": ("/{d}/bulk/CRM/Accounts", ("ID,Code,Name,VATNumber,ChamberOfCommerce,IsSupplier,IsSales,"
                                                "AddressLine1,Postcode,City,Country,Website,Email"), "ID"),
    "aangifte": ("/{d}/read/financial/Returns", ("DocumentID,Amount,Currency,Description,DueDate,Frequency,Period,"
                                                "PeriodDescription,Status,Type,Year"), "DocumentID"),
    # Openstaande posten: facturen die nog niet (helemaal) betaald of afgeletterd zijn. Om bankregels naast te leggen.
    "open_inkoop": ("/{d}/read/financial/PayablesList", ("HID,AccountCode,AccountId,AccountName,Amount,Description,DueDate,EntryNumber,"
                                                        "InvoiceDate,JournalCode,YourRef"), "HID"),
    "open_verkoop": ("/{d}/read/financial/ReceivablesList", ("HID,AccountCode,AccountId,AccountName,Amount,Description,DueDate,EntryNumber,"
                                                            "InvoiceDate,InvoiceNumber,JournalCode,YourRef"), "HID"),
}


def _getal(w):
    if w is None or w == "":
        return None
    return Decimal(str(w))


def divisie_kiezen(c):
    """Na het koppelen: de administratie van de gebruiker (in jouw geval Neighbour Holding)."""
    me = api.lees(c, "/current/Me")
    if isinstance(me, dict) and "results" in me:
        me = me["results"][0] if me["results"] else {}
    d = int(me.get("CurrentDivision") or 0)
    naam = ""
    try:
        r = api.alles(c, f"/{d}/hrm/Divisions", {"$select": "Code,Description", "$filter": f"Code eq {d}"})
        naam = (r[0].get("Description") or "") if r else ""
    except api.ExactFout:
        pass
    c.execute("UPDATE exact_koppeling SET divisie = %s, divisie_naam = %s, gebruiker = %s WHERE id = 1",
              (d, naam or me.get("DivisionCustomerName") or "", me.get("FullName") or me.get("UserName") or ""))
    return d, naam


def stamgegevens(c, soorten=None):
    """Alle stamgegevens, of alleen de genoemde soorten (bijvoorbeeld alleen de openstaande verkoopfacturen)."""
    d = api.divisie(c)
    aantallen = {}
    for soort, (pad, velden, sleutel) in STAM.items():
        if soorten and soort not in soorten:
            continue
        try:
            rijen = api.alles(c, pad.format(d=d), {"$select": velden})
        except api.ExactFout as e:
            if isinstance(e, api.OpnieuwKoppelen):
                raise
            aantallen[soort] = f"fout: {e}"
            continue
        gezien = []
        for r in rijen:
            r.pop("__metadata", None)
            # Exact zet codes rechts uitgelijnd met spaties ervoor ("  2", "  100"): overal zonder spaties bewaren.
            r = {veld: (w.strip() if isinstance(w, str) else w) for veld, w in r.items()}
            k = str(r.get(sleutel) or "").strip()
            if not k:
                continue
            gezien.append(k)
            c.execute("""INSERT INTO exact_stam (soort, sleutel, gegevens, bijgewerkt) VALUES (%s, %s, %s, now())
                         ON CONFLICT (soort, sleutel) DO UPDATE SET gegevens = EXCLUDED.gegevens, bijgewerkt = now()""",
                      (soort, k, json.dumps(r, default=str)))
        if gezien or soort.startswith("open_"):  # openstaande posten mogen ook allemaal weg zijn (alles betaald)
            c.execute("DELETE FROM exact_stam WHERE soort = %s AND NOT (sleutel = ANY(%s))", (soort, gezien))
        if soort.startswith("open_"):
            _zet_stand(c, soort, 0)  # wanneer opgehaald, ook als er niets meer openstaat
        aantallen[soort] = len(gezien)
    return aantallen


def _stand(c, bron):
    r = c.execute("SELECT stand FROM exact_sync WHERE bron = %s", (bron,)).fetchone()
    return r["stand"] if r else 0


def _zet_stand(c, bron, stand):
    c.execute("""INSERT INTO exact_sync (bron, stand, bijgewerkt) VALUES (%s, %s, now())
                 ON CONFLICT (bron) DO UPDATE SET stand = GREATEST(exact_sync.stand, EXCLUDED.stand), bijgewerkt = now()""",
              (bron, stand))


def _sync_lezen(c, pad, velden, stand):
    """Sync-endpoint met filter op Timestamp. Exact noemt het een Int64; we proberen eerst zonder en dan met 'L'."""
    for achtervoegsel in ("", "L"):
        try:
            return api.lees(c, pad, {"$select": velden, "$filter": f"Timestamp gt {stand}{achtervoegsel}"})
        except api.ExactFout as e:
            if achtervoegsel or isinstance(e, api.OpnieuwKoppelen) or "400" not in str(e):
                raise
    return {}


def regel_waarden(r):
    return (r["ID"], r.get("EntryID"), int(r.get("Timestamp") or 0), (api.datum(r.get("Date")) or dt.datetime(1900, 1, 1, tzinfo=dt.timezone.utc)).date(),
            r.get("FinancialYear"), r.get("FinancialPeriod"), (r.get("JournalCode") or "").strip(), r.get("EntryNumber"),
            r.get("LineNumber") or 0, r.get("Type"), (r.get("GLAccountCode") or "").strip(), r.get("GLAccountDescription") or "",
            (r.get("AccountCode") or "").strip(), r.get("AccountName") or "", r.get("Description") or "", _getal(r.get("AmountDC")),
            _getal(r.get("AmountVATBaseFC")), _getal(r.get("AmountVATFC")), (r.get("VATCode") or "").strip(), _getal(r.get("VATPercentage")),
            r.get("InvoiceNumber"), r.get("YourRef") or "", r.get("PaymentReference") or "", r.get("Document"), r.get("Status"),
            r.get("Currency") or "")


def boekingen(c, maximum_paginas=200):
    """Nieuwe en gewijzigde boekingsregels sinds de vorige keer, en verwijderde regels weghalen."""
    d = api.divisie(c)
    stand, nieuw, paginas = _stand(c, "transactieregels"), 0, 0
    while paginas < maximum_paginas:
        blok = _sync_lezen(c, f"/{d}/sync/Financial/TransactionLines", TL_VELDEN, stand)
        rijen = blok.get("results", []) if isinstance(blok, dict) else []
        if not rijen:
            break
        for r in rijen:
            if not r.get("ID"):
                continue
            c.execute("""INSERT INTO exact_regels (id, entry_id, stand, datum, jaar, periode, dagboek, boekstuk, regel, soort,
                           rekening, rekening_naam, relatie_code, relatie_naam, omschrijving, bedrag, btw_grondslag, btw_bedrag,
                           btw_code, btw_perc, factuurnummer, uw_ref, betaalkenmerk, document, status, valuta, bijgewerkt)
                         VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
                         ON CONFLICT (id) DO UPDATE SET entry_id = EXCLUDED.entry_id, stand = EXCLUDED.stand, datum = EXCLUDED.datum,
                           jaar = EXCLUDED.jaar, periode = EXCLUDED.periode, dagboek = EXCLUDED.dagboek, boekstuk = EXCLUDED.boekstuk,
                           regel = EXCLUDED.regel, soort = EXCLUDED.soort, rekening = EXCLUDED.rekening,
                           rekening_naam = EXCLUDED.rekening_naam, relatie_code = EXCLUDED.relatie_code,
                           relatie_naam = EXCLUDED.relatie_naam, omschrijving = EXCLUDED.omschrijving, bedrag = EXCLUDED.bedrag,
                           btw_grondslag = EXCLUDED.btw_grondslag, btw_bedrag = EXCLUDED.btw_bedrag, btw_code = EXCLUDED.btw_code,
                           btw_perc = EXCLUDED.btw_perc, factuurnummer = EXCLUDED.factuurnummer, uw_ref = EXCLUDED.uw_ref,
                           betaalkenmerk = EXCLUDED.betaalkenmerk, document = EXCLUDED.document, status = EXCLUDED.status,
                           valuta = EXCLUDED.valuta, bijgewerkt = now()""", regel_waarden(r))
            stand = max(stand, int(r.get("Timestamp") or 0))
            nieuw += 1
        _zet_stand(c, "transactieregels", stand)
        paginas += 1
    weg = verwijderd(c, d)
    return nieuw, weg


def verwijderd(c, d):
    stand, weg = _stand(c, "verwijderd"), 0
    for _ in range(50):
        blok = _sync_lezen(c, f"/{d}/sync/Deleted", "Timestamp,EntityKey,EntityType", stand)
        rijen = blok.get("results", []) if isinstance(blok, dict) else []
        if not rijen:
            break
        for r in rijen:
            if int(r.get("EntityType") or 0) == 1 and r.get("EntityKey"):
                weg += c.execute("DELETE FROM exact_regels WHERE id = %s", (r["EntityKey"],)).rowcount
            stand = max(stand, int(r.get("Timestamp") or 0))
        _zet_stand(c, "verwijderd", stand)
    return weg


def bank_open(c):
    """Bankregels die nog op de tussenrekening van hun dagboek staan: nog niet verwerkt."""
    return c.execute("""SELECT r.*, s.gegevens->>'Description' AS dagboek_naam FROM exact_regels r
                        JOIN exact_stam s ON s.soort = 'dagboek' AND s.sleutel = r.dagboek
                        WHERE (s.gegevens->>'Type') IN ('12', '16') AND r.regel > 0
                          AND r.rekening <> '' AND r.rekening = btrim(s.gegevens->>'GLAccountCode')
                        ORDER BY r.datum DESC, r.boekstuk DESC""").fetchall()


def alles_ophalen(c):
    """De nachtelijke ronde (en de knop 'Nu bijwerken')."""
    k = api.koppeling(c)
    delen = []
    if k and k["geheim"] and api.ingesteld():
        try:
            if not k["divisie"]:
                divisie_kiezen(c)
            stam = stamgegevens(c)
            nieuw, weg = boekingen(c)
            delen.append(f"Exact: {nieuw} boekingsregels nieuw of gewijzigd, {weg} verwijderd; "
                         + ", ".join(f"{s} {a}" for s, a in stam.items()))
            c.execute("UPDATE exact_koppeling SET fout = NULL, opgehaald = now() WHERE id = 1")
        except api.ExactFout as e:
            c.execute("UPDATE exact_koppeling SET fout = %s WHERE id = 1", (str(e),))
            delen.append(f"Exact: {e}")
    else:
        delen.append("Exact: nog niet gekoppeld")
    if config.MOLLIE_TOKEN:
        try:
            delen.append("Mollie: " + mollie.ophalen(c))
        except mollie.MollieFout as e:
            delen.append(f"Mollie: {e}")
    else:
        delen.append("Mollie: nog geen token")
    if config.STRIPE_SLEUTEL:
        try:
            delen.append("Stripe: " + stripe.ophalen(c))
        except stripe.StripeFout as e:
            delen.append(f"Stripe: {e}")
    return " · ".join(delen)


@planner.taak("administratie", om=dt.time(4, 45))
def nachtelijk(c):
    return alles_ophalen(c)
