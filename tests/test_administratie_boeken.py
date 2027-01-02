"""Administratie fase 2 en 3: stukken aanleveren, uitlezen, voorstel met vragen, boeken in Exact na akkoord.
Exact, Claude en Telegram zijn nagebootst. De databasetests draaien alleen met TEST_DATABASE_URL.
Draaien in een eigen proces: python -m pytest tests/test_administratie_boeken.py (zie tests/alles.sh).
"""
import datetime as dt
import json
import os
import urllib.error
import urllib.parse
from decimal import Decimal

os.environ.setdefault("DATABASE_URL", os.environ.get("TEST_DATABASE_URL", "postgresql://niemand@localhost/niets"))
os.environ.pop("POLITIEK_DATABASE_URL", None)
os.environ.pop("ZEROHERO_DATABASE_URL", None)
os.environ["PROXY_GEHEIM"] = "test-geheim"
os.environ["BUURMANITOR_PLANNER"] = "0"
os.environ["PORTAL_HOST"] = "buurmanitor.neighbour.nu"
os.environ["KLUIS_SLEUTEL"] = "x5uAUzkCJN3hNJmsXBi9zLvb2Bw7l2X1z0hYwW9U6Ck="
os.environ["EXACT_CLIENT_ID"] = "11111111-2222-3333-4444-555555555555"
os.environ["EXACT_CLIENT_SECRET"] = "geheim-van-exact"
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-test")

import pytest

from app.exact import api, uitlezen
from app.exact import voorstel as vs

DB = bool(os.environ.get("TEST_DATABASE_URL"))
KOP = {"Remote-User": "martijn", "X-Proxy-Geheim": "test-geheim"}
FORM = KOP | {"Origin": "https://buurmanitor.neighbour.nu"}
D = 252499
KPN_ID = "aaaaaaaa-0000-0000-0000-000000000001"
REK = {c: f"bbbbbbbb-0000-0000-0000-{i:012d}" for i, c in enumerate(["4500", "4600", "45300", "8000", "1600", "1300", "1500", "1510", "17200", "91650", "80040", "55400"])}


def ubl_factuur(nummer="F2026-001", btw_nummer="NL009292056B01", naam="KPN B.V.", land="NL", grondslag="100.00", btw="21.00"):
    totaal = f"{Decimal(grondslag) + Decimal(btw):.2f}"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
 xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
 xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2">
 <cbc:ID>{nummer}</cbc:ID><cbc:IssueDate>2026-12-01</cbc:IssueDate><cbc:DueDate>2026-12-15</cbc:DueDate>
 <cbc:DocumentCurrencyCode>EUR</cbc:DocumentCurrencyCode>
 <cac:AccountingSupplierParty><cac:Party><cac:PartyName><cbc:Name>{naam}</cbc:Name></cac:PartyName>
  <cac:PostalAddress><cbc:StreetName>Wilhelminakade 123</cbc:StreetName><cbc:CityName>Rotterdam</cbc:CityName><cbc:PostalZone>3072 AP</cbc:PostalZone>
   <cac:Country><cbc:IdentificationCode>{land}</cbc:IdentificationCode></cac:Country></cac:PostalAddress>
  <cac:PartyTaxScheme><cbc:CompanyID>{btw_nummer}</cbc:CompanyID></cac:PartyTaxScheme>
  <cac:PartyLegalEntity><cbc:RegistrationName>{naam}</cbc:RegistrationName></cac:PartyLegalEntity></cac:Party></cac:AccountingSupplierParty>
 <cac:AccountingCustomerParty><cac:Party><cac:PartyLegalEntity><cbc:RegistrationName>Neighbour Holding B.V.</cbc:RegistrationName></cac:PartyLegalEntity></cac:Party></cac:AccountingCustomerParty>
 <cac:PaymentMeans><cbc:PaymentID>1234 5678 9012 3456</cbc:PaymentID><cac:PayeeFinancialAccount><cbc:ID>NL00BANK0123456789</cbc:ID></cac:PayeeFinancialAccount></cac:PaymentMeans>
 <cac:TaxTotal><cbc:TaxAmount currencyID="EUR">{btw}</cbc:TaxAmount>
  <cac:TaxSubtotal><cbc:TaxableAmount currencyID="EUR">{grondslag}</cbc:TaxableAmount><cbc:TaxAmount currencyID="EUR">{btw}</cbc:TaxAmount>
   <cac:TaxCategory><cbc:Percent>21</cbc:Percent></cac:TaxCategory></cac:TaxSubtotal></cac:TaxTotal>
 <cac:LegalMonetaryTotal><cbc:TaxInclusiveAmount currencyID="EUR">{totaal}</cbc:TaxInclusiveAmount><cbc:PayableAmount currencyID="EUR">{totaal}</cbc:PayableAmount></cac:LegalMonetaryTotal>
 <cac:InvoiceLine><cac:Item><cbc:Name>Zakelijk mobiel december</cbc:Name></cac:Item></cac:InvoiceLine>
</Invoice>""".encode()


# ---------------------------------------------------------------- zonder database

def test_ubl_en_controles():
    g = uitlezen.normaliseer(uitlezen.ubl(ubl_factuur()))
    assert g["soort"] == "inkoop" and g["factuurnummer"] == "F2026-001" and g["factuurdatum"] == "2026-12-01"
    assert g["tegenpartij"]["naam"] == "KPN B.V." and g["tegenpartij"]["btw_nummer"] == "NL009292056B01" and g["tegenpartij"]["land"] == "NL"
    assert g["totaal"] == Decimal("121.00") and g["btw_regels"] == [{"tarief": 21, "grondslag": Decimal("100.00"), "btw": Decimal("21.00")}]
    assert g["betaalkenmerk"] == "1234 5678 9012 3456" and g["tegenpartij"]["iban"] == "NL00BANK0123456789"
    assert uitlezen.controleren(g) == []
    # verkeerde btw en een totaal dat niet optelt
    g2 = uitlezen.normaliseer(dict(g, totaal="130", btw_regels=[{"tarief": 21, "grondslag": "100", "btw": "25"}]))
    w = " ".join(uitlezen.controleren(g2))
    assert "tellen niet op" in w and "klopt niet" in w
    # op naam van iemand anders, in dollars
    g3 = uitlezen.normaliseer(dict(g, op_naam_van="Jan Jansen", valuta="usd"))
    w = " ".join(uitlezen.controleren(g3))
    assert "op naam van Jan Jansen" in w and "USD" in w
    # een bonnetje zonder uitsplitsing: alles op 0%
    g4 = uitlezen.normaliseer({"soort": "inkoop", "totaal": "12,50", "tegenpartij": {"naam": "Bakker"}})
    assert g4["btw_regels"] == [{"tarief": 0, "grondslag": Decimal("12.50"), "btw": Decimal("0.00")}]
    # een verdacht xml-bestand wordt geweigerd
    with pytest.raises(uitlezen.LeesFout):
        uitlezen.ubl(b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><Invoice>&a;</Invoice>')


def test_bedrag_en_json():
    assert uitlezen.bedrag("1.234,50") == Decimal("1234.50") and uitlezen.bedrag("1,234.50") == Decimal("1234.50")
    assert uitlezen.bedrag("€ 82,87") == Decimal("82.87") and uitlezen.bedrag("x") is None
    assert uitlezen.json_uit('Hier: {"soort": "inkoop"} klaar')["soort"] == "inkoop"
    with pytest.raises(uitlezen.LeesFout):
        uitlezen.json_uit("geen json")


def test_naam_sleutel():
    assert vs.naam_sleutel("KPN B.V.") == "kpn" == vs.naam_sleutel("kpn bv")
    assert vs.naam_sleutel("TransIP BV") == "transip"
    assert vs.btw_sleutel("nl 0092.92.056 b01") == "NL009292056B01"


def test_guid_en_filter():
    assert api.guid(KPN_ID) == f"guid'{KPN_ID}'"
    with pytest.raises(api.ExactFout):
        api.guid("x' or 1 eq 1")
    assert api.tekst_filter("O'Brien") == "'O''Brien'"


# ---------------------------------------------------------------- nagebootst Exact

STAM = {
    "rekening": [{"ID": REK[c], "Code": c, "Description": d, "Type": t, "BalanceType": b} for c, d, t, b in [
        ("4500", "Telefoonkosten", 120, "W"), ("4600", "Software", 120, "W"), ("45300", "Representatie", 120, "W"), ("8000", "Omzet", 110, "W"),
        ("1600", "Crediteuren", 22, "B"), ("1300", "Debiteuren", 20, "B"), ("1500", "Btw te vorderen", 24, "B"),
        ("1510", "Btw af te dragen", 24, "B"), ("17200", "R/c M.J.H. Buurman", 90, "B"), ("91650", "Rekenverschillen", 120, "W"),
        ("80040", "Omzet training/workshop", 110, "W"), ("55400", "Transactiekosten Mollie", 120, "W")]],
    "btwcode": [{"ID": "v1", "Code": "2", "Description": "BTW 21% exclusief", "Percentage": 0.21, "Type": "E", "VATTransactionType": "B",
                 "GLToClaimCode": "1500", "GLToPayCode": "1510"},
                {"ID": "v2", "Code": "4", "Description": "BTW 21% inclusief", "Percentage": 0.21, "Type": "I", "VATTransactionType": "B"},
                {"ID": "v3", "Code": "0", "Description": "Geen BTW", "Percentage": 0, "Type": "N", "VATTransactionType": "B"},
                {"ID": "v4", "Code": "10", "Description": "Verwerving binnen de EU", "Percentage": 0.21, "Type": "E", "Charged": True,
                 "VATTransactionType": "P"},
                {"ID": "v5", "Code": "1", "Description": "BTW 9% exclusief", "Percentage": 0.09, "Type": "E", "VATTransactionType": "B"}],
    "dagboek": [{"ID": "j1", "Code": "70", "Description": "Verkoopboek", "Type": 20}, {"ID": "j2", "Code": "60", "Description": "Inkoopboek", "Type": 22},
                {"ID": "j3", "Code": "90", "Description": "Memoriaal", "Type": 90}],
    "relatie": [{"ID": KPN_ID, "Code": "100", "Name": "KPN B.V.", "VATNumber": "NL009292056B01", "IsSupplier": True}],
}


class NepExact:
    """Exact met boeken: houdt bij wat er gepost wordt en geeft terug wat er staat."""

    def __init__(self):
        self.posts = []
        self.entries = []  # (YourRef, Supplier, EntryID, EntryNumber, body)
        self.onzeker = False
        self.bestaand = {}  # YourRef -> EntryNumber dat er al staat (Petra)
        self.postbus = []
        self.open = []  # openstaande posten (PayablesList en ReceivablesList)
        self.open_stuk = False
        self.rekeningen = []

    def __call__(self, verzoek, timeout):
        url = urllib.parse.urlsplit(verzoek.full_url)
        q = urllib.parse.parse_qs(url.query)
        pad = url.path.removeprefix(f"/api/v1/{D}/")
        if url.path.startswith("/docs/download"):
            return 200, {}, b"%PDF-1.4 postbus"
        if verzoek.get_method() == "PUT":
            self.posts.append(("PUT " + urllib.parse.unquote(pad), json.loads(verzoek.data)))
            return 204, {}, b""
        if verzoek.get_method() == "POST":
            body = json.loads(verzoek.data)
            self.posts.append((pad, body))
            if pad.endswith("Entries") and self.onzeker:
                raise urllib.error.URLError("verbinding weg")
            if pad == "crm/Accounts":
                return 201, {}, json.dumps({"d": {"ID": "cccccccc-0000-0000-0000-000000000009", "Code": "  999", "Name": body["Name"]}}).encode()
            if pad == "documents/Documents":
                return 201, {}, json.dumps({"d": {"ID": "dddddddd-0000-0000-0000-000000000001"}}).encode()
            if pad.endswith("Entries"):
                nr = 26600000 + len(self.entries) + 1
                eid = f"eeeeeeee-0000-0000-0000-{nr:012d}"
                self.entries.append((body.get("YourRef"), body.get("Supplier") or body.get("Customer"), eid, nr, body))
                return 201, {}, json.dumps({"d": {"EntryID": eid, "EntryNumber": nr}}).encode()
            return 201, {}, json.dumps({"d": {"ID": "ffffffff-0000-0000-0000-000000000001"}}).encode()
        filt = (q.get("$filter") or [""])[0]
        if pad == "crm/Accounts":
            return 200, {}, json.dumps({"d": {"results": [{"ID": KPN_ID, "Code": "  100", "Name": "KPN B.V.", "VATNumber": "NL009292056B01",
                                                           "City": "Den Haag", "AddressLine1": "", "Postcode": ""}]}}).encode()
        if pad.startswith("read/financial/"):
            if self.open_stuk:
                raise urllib.error.HTTPError(verzoek.full_url, 400, "fout", {}, None)
            return 200, {}, json.dumps({"d": {"results": self.open}}).encode()
        if pad == "crm/BankAccounts":
            return 200, {}, json.dumps({"d": {"results": self.rekeningen}}).encode()
        if pad == "documents/DocumentTypes":
            return 200, {}, json.dumps({"d": {"results": [{"ID": 20, "Description": "Inkoopfactuur"}, {"ID": 10, "Description": "Verkoopfactuur"}]}}).encode()
        if pad == "documents/Documents":
            if filt.startswith("ID eq"):
                return 200, {}, json.dumps({"d": {"results": [{"ID": "x", "FinancialTransactionEntryID": None}]}}).encode()
            return 200, {}, json.dumps({"d": {"results": self.postbus}}).encode()
        if pad == "documents/DocumentAttachments":
            return 200, {}, json.dumps({"d": {"results": [{"ID": "y", "FileName": "postbus.pdf",
                                                           "Url": "https://start.exactonline.nl/docs/download?id=1"}]}}).encode()
        if pad.endswith("Entries"):
            if "YourRef eq" in filt:
                ref = filt.split("YourRef eq ")[1].strip("'")
                rijen = [{"EntryID": e[2], "EntryNumber": e[3]} for e in self.entries if e[0] == ref]
                if ref in self.bestaand:
                    rijen.append({"EntryID": "x", "EntryNumber": self.bestaand[ref]})
                return 200, {}, json.dumps({"d": {"results": rijen}}).encode()
            if "EntryID eq" in filt:
                eid = filt.split("guid'")[1].rstrip("'")
                e = next(x for x in self.entries if x[2] == eid)
                regels = e[4].get("PurchaseEntryLines") or e[4].get("SalesEntryLines") or e[4].get("GeneralJournalEntryLines")
                btw_ = sum(r.get("VATAmountFC") or 0 for r in regels)
                bedrag = sum(r["AmountFC"] + (0 if r.get("VATCode") == "4" else r.get("VATAmountFC") or 0) for r in regels)
                return 200, {}, json.dumps({"d": {"results": [{"EntryID": eid, "EntryNumber": e[3], "AmountFC": bedrag, "VATAmountFC": btw_}]}}).encode()
        raise AssertionError(f"onverwacht: {verzoek.get_method()} {url.path} {filt}")


# ---------------------------------------------------------------- met database

@pytest.fixture(scope="module")
def klant():
    if not DB:
        pytest.skip("geen TEST_DATABASE_URL")
    from fastapi.testclient import TestClient  # pylint: disable=import-outside-toplevel

    from app import main  # pylint: disable=import-outside-toplevel
    with TestClient(main.app) as k:
        yield k


def _c():
    from app.kern import db  # pylint: disable=import-outside-toplevel
    return db.pool.connection()


@pytest.fixture
def exact(klant, monkeypatch):
    nep = NepExact()
    monkeypatch.setattr(api, "_open", nep)
    monkeypatch.setattr(api, "_wacht_op_beurt", lambda: None)
    from app.exact import boeken, verwerken  # pylint: disable=import-outside-toplevel
    monkeypatch.setattr(verwerken, "op_achtergrond", lambda: None)
    boeken._DOCTYPES.clear()  # pylint: disable=protected-access
    with _c() as c:
        for t in ("adm_verkoop", "adm_offerte", "exact_facturen", "adm_stukken", "adm_regels", "adm_log", "adm_bank", "adm_toewijzing", "adm_btw_ingediend", "adm_debiteur", "adm_debiteur_nee", "adm_niet_dubbel", "adm_aangifte", "adm_aangifte_extra", "adm_declaratie", "exact_stam", "exact_regels",
                  "exact_koppeling"):
            c.execute(f"DELETE FROM {t}")
        c.execute("DELETE FROM instellingen WHERE sleutel IN ('adm_postbus_laatst', 'adm_declarant', 'adm_verkoop_fout')")
        api.bewaar(c, {"toegang": "toegang-1", "refresh": "ververs-1", "tot": dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=9)},
                   D, "Neighbour Holding B.V.", "Martijn Buurman")
        for soort, rijen in STAM.items():
            for r in rijen:
                c.execute("INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES (%s, %s, %s)",
                          (soort, r["ID"] if soort == "relatie" else r["Code"], json.dumps(r)))
        # zo boekte Petra KPN: twee keer op 4500 met code 2 (21% exclusief)
        for i, (entry, ref) in enumerate([(1, "F2026-0901"), (2, "F2026-1001")]):
            eid = f"00000000-0000-0000-0001-{entry:012d}"
            datum = dt.date(2026, 10 + i, 1)  # vast: de testfactuur is van 1 december
            for regel, (rek, bedrag, code) in enumerate([("1600", -121, ""), ("4500", 100, "2"), ("1500", 21, "")], 1):
                c.execute("""INSERT INTO exact_regels (id, entry_id, datum, jaar, periode, dagboek, boekstuk, regel, rekening, relatie_code,
                             relatie_naam, bedrag, btw_code, uw_ref) VALUES (%s, %s, %s, %s, %s, '60', %s, %s, %s, '100', 'KPN B.V.', %s, %s, %s)""",
                          (f"00000000-0000-0000-0002-{entry * 10 + regel:012d}", eid, datum, datum.year, datum.month, 26600000 + entry, regel,
                           rek, bedrag, code, ref))
    yield nep


def _stuk(c, sid):
    from app.exact import stukken  # pylint: disable=import-outside-toplevel
    return stukken.haal(c, sid)


def test_upload_voorstel_en_boeken(klant, exact):
    from app.exact import verwerken  # pylint: disable=import-outside-toplevel
    r = klant.post("/administratie/stukken", headers=FORM, follow_redirects=False,
                   files=[("bestanden", ("kpn.xml", ubl_factuur(), "application/xml"))])
    assert r.status_code == 303 and "ontvangen" in urllib.parse.unquote_plus(r.headers["location"])
    with _c() as c:
        sid = c.execute("SELECT id FROM adm_stukken").fetchone()["id"]
        verwerken.ronde(c)
        s = _stuk(c, sid)
        assert s["status"] == "klaar", (s["status"], s["vragen"], s["fout"])
        v = s["voorstel"]
        assert v["relatie"]["id"] == KPN_ID and v["rekening"] == "4500" and v["dagboek"] == "60"
        assert [x["code"] for x in v["regels"]] == ["2"] and "2 van de 2 keer" in " ".join(v["redenen"])
    # hetzelfde bestand nog een keer: niet dubbel
    r = klant.post("/administratie/stukken", headers=FORM, follow_redirects=False,
                   files=[("bestanden", ("kpn-kopie.xml", ubl_factuur(), "application/xml"))])
    assert "had ik al" in urllib.parse.unquote_plus(r.headers["location"])
    r = klant.get(f"/administratie/stuk/{sid}", headers=KOP)
    assert r.status_code == 200 and "Dit gebeurt er in Exact als je akkoord geeft" in r.text and "Akkoord: boeken in Exact" in r.text
    assert "Bekijken en akkoord geven" in klant.get("/administratie/stukken", headers=KOP).text
    from app.exact import boeken  # pylint: disable=import-outside-toplevel
    with _c() as c:
        vb = boeken.voorbeeld(c, sid)
    assert not vb["fout"] and ("Uw ref. (factuurnummer)", "F2026-001") in vb["kop"]
    assert [(j["rekening"], j["debet"], j["credit"]) for j in vb["journaal"]] == [
        ("4500", Decimal("100.00"), None), ("1500", Decimal("21.00"), None), ("1600", None, Decimal("121.00"))]
    assert not exact.posts  # het voorbeeld stuurt niets naar Exact

    r = klant.post(f"/administratie/stuk/{sid}/boeken", headers=FORM, follow_redirects=False)
    assert "geboekt" in urllib.parse.unquote_plus(r.headers["location"]), r.headers["location"]
    paden = [p for p, _ in exact.posts]
    assert paden == ["documents/Documents", "documents/DocumentAttachments", "purchaseentry/PurchaseEntries"]
    assert "FinInvoiceEntry.aspx?EntryID=%7Beeeeeeee-0000-0000-0000-000026600001%7D" in klant.get(f"/administratie/stuk/{sid}", headers=KOP).text
    body = exact.posts[-1][1]
    assert body["Journal"] == "60" and body["Supplier"] == KPN_ID and body["YourRef"] == "F2026-001" and body["Type"] == 30
    assert body["Document"] == "dddddddd-0000-0000-0000-000000000001" and body["PaymentReference"] == "1234 5678 9012 3456"
    assert body["PurchaseEntryLines"] == [{"GLAccount": REK["4500"], "AmountFC": 100.0, "VATCode": "2", "VATAmountFC": 21.0,
                                           "Description": "Zakelijk mobiel december"}]
    with _c() as c:
        s = _stuk(c, sid)
        assert s["status"] == "geboekt" and s["exact_boekstuk"] == 26600001
        regel = c.execute("SELECT * FROM adm_regels WHERE relatie = %s", (KPN_ID,)).fetchone()
        assert regel["rekening"] == "4500" and regel["codes"] == {"21": "2"} and not regel["automatisch"]
        assert c.execute("SELECT count(*) AS n FROM adm_log WHERE stuk_id = %s AND wat LIKE 'geboekt%%'", (sid,)).fetchone()["n"] == 1
    # nog een keer boeken kan niet
    r = klant.post(f"/administratie/stuk/{sid}/boeken", headers=FORM, follow_redirects=False)
    assert "Niet geboekt" in urllib.parse.unquote_plus(r.headers["location"]) and len(exact.entries) == 1


def test_dubbel_bij_petra(klant, exact):
    from app.exact import stukken, verwerken  # pylint: disable=import-outside-toplevel
    with _c() as c:
        # dit factuurnummer staat al in Exact (door Petra geboekt)
        sid, _ = stukken.toevoegen(c, "upload", "kpn.xml", "application/xml", ubl_factuur("F2026-1001"))
        verwerken.ronde(c)
        s = _stuk(c, sid)
        assert s["status"] == "dubbel" and "26600002" in s["fout"]
    pagina = klant.get(f"/administratie/stuk/{sid}", headers=KOP).text
    assert ("https://start.exactonline.nl/docs/FinInvoiceEntry.aspx?EntryID=%7B00000000-0000-0000-0001-000000000002%7D&amp;_Division_=252499"
            in pagina)
    with _c() as c:
        # en een factuur die Petra net in Exact zette (nog niet opgehaald): bij het boeken gezien, niet geboekt
        exact.bestaand["F2026-1201"] = 26600099
        sid2, _ = stukken.toevoegen(c, "upload", "kpn2.xml", "application/xml", ubl_factuur("F2026-1201", grondslag="50.00", btw="10.50"))
        verwerken.ronde(c)
        assert _stuk(c, sid2)["status"] == "klaar"
        uit = verwerken.boek(c, sid2)
        assert uit == "staat al in Exact" and _stuk(c, sid2)["status"] == "dubbel" and _stuk(c, sid2)["exact_boekstuk"] == 26600099
        assert not exact.entries and not exact.posts
        # toch boeken als Martijn zegt dat het niet dezelfde is
        verwerken.terugzetten(c, sid)
        assert _stuk(c, sid)["status"] == "klaar"


def test_onzeker_niet_opnieuw(klant, exact):
    from app.exact import stukken, verwerken  # pylint: disable=import-outside-toplevel
    exact.onzeker = True
    with _c() as c:
        sid, _ = stukken.toevoegen(c, "upload", "kpn3.xml", "application/xml", ubl_factuur("F2026-1301"))
        verwerken.ronde(c)
        uit = verwerken.boek(c, sid)
        s = _stuk(c, sid)
        assert uit == "onzeker, kijk in Exact" and s["status"] == "fout" and "Kijk in Exact" in s["fout"]
        assert [p for p, _ in exact.posts].count("purchaseentry/PurchaseEntries") == 1  # niet nog een keer verstuurd


def test_nieuwe_leverancier_via_claude_en_telegram(klant, exact, monkeypatch):
    from app.exact import stukken, verwerken  # pylint: disable=import-outside-toplevel
    from app.exact import uitlezen as ul
    from app.kern import telegram  # pylint: disable=import-outside-toplevel

    def claude(c, mime, data, schema="", notitie=""):
        assert mime == "application/pdf" and "4600: Software" in schema and "8000: Omzet" in schema
        return {"soort": "inkoop", "tegenpartij": {"naam": "Nieuwe Hosting B.V.", "btw_nummer": "NL123456789B01", "land": "NL",
                                                   "iban": "NL11RABO0123456789"},
                "op_naam_van": "Neighbour Holding B.V.", "factuurnummer": "NH-77", "factuurdatum": "2026-12-10", "totaal": 60.5,
                "btw_regels": [{"tarief": 21, "grondslag": 50, "btw": 10.5}], "omschrijving": "Hosting december",
                "rekeningen": [{"code": "4600", "reden": "hosting is software"}, {"code": "9999", "reden": "bestaat niet"}]}
    monkeypatch.setattr(ul, "met_claude", claude)
    # een pdf via Telegram
    monkeypatch.setattr(telegram.Bot, "bestand", lambda self, file_id: b"%PDF-1.4 factuur")
    bot = telegram.STANDAARD
    antwoord = verwerken.op_bestand(bot, {"document": {"file_id": "f1", "file_name": "hosting.pdf", "mime_type": "application/pdf",
                                                       "file_unique_id": "u1"}, "caption": "hosting"})
    assert antwoord.startswith("📥 Ontvangen")
    assert verwerken.op_bestand(bot, {"document": {"file_id": "f2", "file_name": "x.docx", "mime_type": "application/msword"}}).startswith("Dit soort")
    with _c() as c:
        sid = c.execute("SELECT id FROM adm_stukken WHERE bron = 'telegram'").fetchone()["id"]
        assert _stuk(c, sid)["notitie"] == "hosting"
        verwerken.ronde(c)
        s = _stuk(c, sid)
        assert s["status"] == "vraag" and s["vragen"][0]["id"] == "relatie"
        tekst = verwerken.samenvatting(s)
        assert "Nieuwe Hosting B.V." in tekst and "staat nog niet" in tekst
        knoppen = verwerken.knoppen(s)
        nieuw = next(i for i, o in enumerate(s["vragen"][0]["opties"]) if o["waarde"] == "nieuw")
        assert knoppen[nieuw][0][1] == f"adm:{sid}:relatie:{nieuw}"
    # antwoorden via de knoppen in Telegram
    uit = verwerken.op_knop(f"adm:{sid}:relatie:{nieuw}", {})
    assert "Genoteerd" in uit["toast"]
    with _c() as c:
        s = _stuk(c, sid)
        assert s["status"] == "vraag" and s["vragen"][0]["id"] == "rekening"
        assert [o["waarde"] for o in s["vragen"][0]["opties"]] == ["4600"]  # 9999 bestaat niet en valt af
    assert "al beantwoord" in verwerken.op_knop(f"adm:{sid}:relatie:0", {})["toast"]
    uit = verwerken.op_knop(f"adm:{sid}:rekening:0", {})
    assert "Klopt dit" in uit["tekst"] and uit["knoppen"][0][0] == ("✅ Boeken", f"adm:{sid}:boek")
    uit = verwerken.op_knop(f"adm:{sid}:boek", {})
    assert uit["toast"].startswith("geboekt"), uit
    paden = [p for p, _ in exact.posts]
    assert paden[:2] == ["crm/Accounts", "crm/BankAccounts"] and paden[-1] == "purchaseentry/PurchaseEntries"
    assert exact.posts[0][1] == {"Name": "Nieuwe Hosting B.V.", "Country": "NL", "VATNumber": "NL123456789B01", "IsSupplier": True}
    body = exact.posts[-1][1]
    assert body["Supplier"] == "cccccccc-0000-0000-0000-000000000009" and body["PurchaseEntryLines"][0]["GLAccount"] == REK["4600"]
    with _c() as c:
        assert stukken.haal(c, sid)["status"] == "geboekt"
        assert c.execute("SELECT 1 FROM exact_stam WHERE soort = 'relatie' AND sleutel = 'cccccccc-0000-0000-0000-000000000009'").fetchone()
        # de volgende factuur van dezelfde leverancier: geen vragen meer
        sid2, _ = stukken.toevoegen(c, "upload", "hosting2.pdf", "application/pdf", b"%PDF-1.4 tweede")
    monkeypatch.setattr(ul, "met_claude", lambda *a, **k: dict(claude(*a, **k), factuurnummer="NH-78"))
    with _c() as c:
        verwerken.ronde(c)
        s = _stuk(c, sid2)
        assert s["status"] == "klaar" and s["voorstel"]["rekening"] == "4600" and "eerder voor deze relatie" in " ".join(s["voorstel"]["redenen"])


def test_buitenland_en_representatie(klant, exact, monkeypatch):
    from app.exact import stukken, verwerken  # pylint: disable=import-outside-toplevel
    from app.exact import uitlezen as ul
    with _c() as c:
        sid, _ = stukken.toevoegen(c, "upload", "ie.xml", "application/xml",
                                   ubl_factuur("IE-1", btw_nummer="IE6388047V", naam="Google Ireland Ltd", land="IE", btw="0.00"))
        verwerken.ronde(c)
        s = _stuk(c, sid)
        assert s["status"] == "vraag" and s["vragen"][0]["id"] == "relatie"
        verwerken.antwoord(c, sid, "relatie", "nieuw")
        s = _stuk(c, sid)
        vraag = next(v for v in s["vragen"] if v["id"] == "buitenland")
        assert "IE" in vraag["vraag"] and vraag["opties"][0]["waarde"] == "10"
        verwerken.antwoord(c, sid, "buitenland", "10")
        verwerken.antwoord(c, sid, "rekening", "4600")
        s = _stuk(c, sid)
        assert s["status"] == "klaar" and [r["code"] for r in s["voorstel"]["regels"]] == ["10"]
        assert s["voorstel"]["regels"][0]["btw_exact"] is None  # verlegd: Exact rekent zelf
    monkeypatch.setattr(ul, "met_claude", lambda *a, **k: {
        "soort": "inkoop", "tegenpartij": {"naam": "KPN B.V.", "btw_nummer": "NL009292056B01"}, "factuurnummer": "R-1",
        "factuurdatum": "2026-12-12", "totaal": 54.5, "btw_regels": [{"tarief": 9, "grondslag": 50, "btw": 4.5}], "omschrijving": "Lunch",
        "bijzonder": "representatie"})
    with _c() as c:
        sid, _ = stukken.toevoegen(c, "upload", "bon.jpg", "image/jpeg", b"\xff\xd8 bon")
        verwerken.ronde(c)
        s = _stuk(c, sid)
        assert s["status"] == "vraag" and s["vragen"][0]["id"] == "bijzonder"
        verwerken.antwoord(c, sid, "bijzonder", "representatie")
        s = _stuk(c, sid)
        r = s["voorstel"]["regels"][0]
        assert s["status"] == "klaar" and s["voorstel"]["rekening"] == "45300" and r["code"] == "0" and Decimal(r["grondslag"]) == Decimal("54.50")
        # niet boeken
        verwerken.negeren(c, sid)
        assert _stuk(c, sid)["status"] == "genegeerd"


def test_postbus(klant, exact, monkeypatch):
    from app.exact import uitlezen as ul  # pylint: disable=import-outside-toplevel
    from app.exact import verwerken
    exact.postbus = [{"ID": "dddddddd-0000-0000-0000-0000000000aa", "Subject": "Factuur KPN", "FinancialTransactionEntryID": None},
                     {"ID": "dddddddd-0000-0000-0000-0000000000bb", "Subject": "Al geboekt", "FinancialTransactionEntryID": "e1"}]
    monkeypatch.setattr(ul, "met_claude", lambda *a, **k: uitlezen.ubl(ubl_factuur("F2026-1401")))
    with _c() as c:
        uit = verwerken.ronde(c)
        assert "postbus: 1 ongeboekt, 1 nieuw opgehaald" in uit
        s = c.execute("SELECT * FROM adm_stukken WHERE bron = 'postbus'").fetchone()
        assert str(s["exact_document"]) == "dddddddd-0000-0000-0000-0000000000aa" and s["status"] == "klaar"
        # boeken met het bestaande document: geen nieuw document
        assert verwerken.boek(c, s["id"]).startswith("geboekt")
        assert [p for p, _ in exact.posts] == ["purchaseentry/PurchaseEntries"]
        assert exact.posts[0][1]["Document"] == "dddddddd-0000-0000-0000-0000000000aa"
        # binnen een half uur niet nog eens naar de postbus
        assert "postbus" not in verwerken.ronde(c)


def test_aanpassen_op_scherm(klant, exact):
    from app.exact import stukken, verwerken  # pylint: disable=import-outside-toplevel
    with _c() as c:
        sid, _ = stukken.toevoegen(c, "upload", "kpn5.xml", "application/xml", ubl_factuur("F2026-1501"))
        verwerken.ronde(c)
    r = klant.post(f"/administratie/stuk/{sid}/aanpassen", headers=FORM, follow_redirects=False,
                   data={"relatie": KPN_ID, "rekening": "4600", "tarief_0": "21", "grondslag_0": "100.00", "btw_0": "21.00", "code_0": "4"})
    assert r.status_code == 303
    with _c() as c:
        v = _stuk(c, sid)["voorstel"]
        assert v["rekening"] == "4600" and v["regels"][0]["code"] == "4" and Decimal(v["regels"][0]["bedrag_exact"]) == Decimal("121.00")
    assert klant.get(f"/administratie/stuk/{sid}/bestand", headers=KOP).headers["content-type"] == "application/octet-stream"
    assert klant.post("/administratie/stuk/999999/negeren", headers=FORM).status_code == 404


def test_mailregel_naar_administratie(klant, exact):
    from app.bram import regels  # pylint: disable=import-outside-toplevel
    v, a, fout = regels.uit_formulier({"factuur": "1", "administratie": "1", "gelezen": "1"})
    assert not fout and a["administratie"] and regels.heeft_bijlage_acties(a)
    assert "naar Administratie" in regels.beschrijf(v, a)[1]
    with _c() as c:
        uit = regels.naar_administratie(c, {"id": 77, "van_naam": "KPN", "onderwerp": "Uw factuur"},
                                        [{"naam": "factuur.pdf", "soort": "application/pdf", "data": b"%PDF-1.4 mail"},
                                         {"naam": "logo.gif", "soort": "image/gif", "data": b"GIF89a"},
                                         {"naam": "voorwaarden.docx", "soort": "application/msword", "data": b"doc"}])
        assert uit == "2 naar Administratie"
        assert c.execute("SELECT ref FROM adm_stukken WHERE bron = 'mail' ORDER BY id").fetchone()["ref"] == "mail:77:factuur.pdf"
        with pytest.raises(regels.RegelFout):
            regels.naar_administratie(c, {"id": 78}, [{"naam": "a.docx", "soort": "", "data": b"x"}])


def test_koppel_pure():
    from app.exact import betalingen  # pylint: disable=import-outside-toplevel
    posten = [{"AccountName": "TransIP B.V.", "Amount": -82.87, "YourRef": "F0000.2612", "EntryNumber": 1},
              {"AccountName": "KPN B.V.", "Amount": -82.87, "YourRef": "K1", "EntryNumber": 2}]
    p, hoe = betalingen.koppel({"bedrag": Decimal("-82.87"), "relatie_naam": "TransIP BV", "omschrijving": "FACTUUR"}, posten)
    assert p["EntryNumber"] == 1 and hoe == "naam"
    assert betalingen.koppel({"bedrag": Decimal("-82.87"), "relatie_naam": "Iemand", "omschrijving": ""}, posten) == (None, None)
    r = {"bedrag": Decimal("-121.00"), "datum": dt.date(2026, 12, 3), "relatie_naam": "KPN", "omschrijving": "x"}
    assert betalingen.controles(r, {"totaal": Decimal("121.00"), "soort": "inkoop"}) == []
    w = " ".join(betalingen.controles(r, {"totaal": Decimal("100.00"), "soort": "verkoop"}))
    assert "niet gelijk aan de betaling" in w and "lijkt een verkoopfactuur" in w
    assert "al betaald" in betalingen.notitie(r)


def test_betalingen_zonder_factuur(klant, exact):
    from app.exact import stukken, verwerken  # pylint: disable=import-outside-toplevel
    vandaag = dt.datetime.now(dt.timezone.utc).date()
    regels = {"kpn": "00000000-0000-0000-0003-000000000001", "transip": "00000000-0000-0000-0003-000000000002",
              "bd": "00000000-0000-0000-0003-000000000003", "klant": "00000000-0000-0000-0003-000000000004"}
    with _c() as c:
        c.execute("""INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES
                     ('dagboek', '24', '{"Code": "24", "Description": "Zakelijke rekening SNS", "Type": 12, "GLAccountCode": "2299"}'),
                     ('open_inkoop', '1', '{"HID": 1, "AccountName": "TransIP B.V.", "Amount": -82.87, "YourRef": "F0000.2612", "EntryNumber": 26600050,
                       "JournalCode": "60"}')""")
        for i, (sleutel, bedrag, naam, oms) in enumerate([("kpn", -121, "KPN B.V.", "Factuur december"), ("transip", -82.87, "TransIP BV", "FACTUUR"),
                                                          ("bd", -500, "Belastingdienst", "Betaling loonheffing"), ("klant", 250, "Club X", "Lezing")]):
            c.execute("""INSERT INTO exact_regels (id, entry_id, datum, dagboek, boekstuk, regel, rekening, relatie_naam, omschrijving, bedrag)
                         VALUES (%s, %s, %s, '24', %s, 1, '2299', %s, %s, %s)""",
                      (regels[sleutel], f"00000000-0000-0000-0004-{i:012d}", vandaag, 26240000 + i, naam, oms, bedrag))
    r = klant.get("/administratie/betalingen", headers=KOP)
    assert r.status_code == 200
    ontbreekt, _, rest = r.text.partition("Factuur ontbreekt (")[2].partition("alleen nog afletteren")
    assert "KPN B.V." in ontbreekt and "Club X" in ontbreekt and "waarschijnlijk geen factuur" in ontbreekt
    assert "TransIP" in rest and "26600050" in rest
    # Belastingdienst: geen factuur nodig, en weer terug
    r = klant.post(f"/administratie/betaling/{regels['bd']}/geen", headers=FORM, data={"notitie": "x"}, follow_redirects=False)
    assert "Kies een reden" in urllib.parse.unquote_plus(r.headers["location"])
    klant.post(f"/administratie/betaling/{regels['bd']}/geen", headers=FORM, data={"reden": "belasting", "notitie": "loonheffing"})
    assert "Belasting (btw, loonheffing" in klant.get("/administratie/betalingen", headers=KOP).text.partition("Geen factuur nodig (")[2]
    ontbreekt = klant.get("/administratie/betalingen", headers=KOP).text.partition("Factuur ontbreekt (")[2].partition("alleen nog afletteren")[0]
    assert "Belastingdienst" not in ontbreekt
    klant.post(f"/administratie/betaling/{regels['bd']}/terug", headers=FORM)
    assert "Belastingdienst" in klant.get("/administratie/betalingen", headers=KOP).text.partition("Factuur ontbreekt (")[2].partition("alleen nog afletteren")[0]
    # factuur uploaden bij de betaling aan KPN: uitgelezen, gecontroleerd tegen de betaling, en geboekt
    r = klant.post(f"/administratie/betaling/{regels['kpn']}/factuur", headers=FORM, follow_redirects=False,
                   files={"bestand": ("kpn.xml", ubl_factuur("F2026-1601"), "application/xml")})
    assert "Factuur ontvangen" in urllib.parse.unquote_plus(r.headers["location"])
    with _c() as c:
        s = c.execute("SELECT * FROM adm_stukken WHERE ref = %s", (f"bank:{regels['kpn']}",)).fetchone()
        assert "al betaald" in s["notitie"]
        verwerken.ronde(c)
        s = stukken.haal(c, s["id"])
        assert s["status"] == "klaar" and s["gelezen"]["al_betaald"] and s["waarschuwingen"] == []
        from app.exact import boeken  # pylint: disable=import-outside-toplevel
        vb = boeken.voorbeeld(c, s["id"])
        assert vb["betaling"]["omschrijving"] == "Factuur december" and vb["betaling"]["betaald"] == Decimal("121.00") and vb["betaling"]["open"]
        pagina = klant.get(f"/administratie/stuk/{s['id']}", headers=KOP).text
        assert "De betaling waar deze factuur bij hoort" in pagina and "gelijk aan de factuur" in pagina
        assert verwerken.boek(c, s["id"]).startswith("geboekt")
    r = klant.get("/administratie/betalingen", headers=KOP).text
    assert "KPN B.V." in r.partition("alleen nog afletteren")[2]  # nu alleen nog afletteren
    # een factuur met een ander bedrag dan de betaling geeft een vraag
    with _c() as c:
        sid, _ = stukken.toevoegen(c, "upload", "transip.xml", "application/xml", ubl_factuur("F2026-1701", grondslag="80.00", btw="16.80"),
                                   ref=f"bank:{regels['klant']}")
        verwerken.ronde(c)
        s = stukken.haal(c, sid)
        assert s["status"] == "vraag" and any(v["id"] == "controle" for v in s["vragen"])
        assert any("niet gelijk aan de betaling" in w for w in s["waarschuwingen"]) and any("ontvangen" in w for w in s["waarschuwingen"])
    assert klant.post("/administratie/betaling/geen-uuid/geen", headers=FORM).status_code == 404


def test_verschil_met_betaling(klant, exact, monkeypatch):
    """Fooi: de bon is 229,75 en er is 240,00 betaald. De fooi komt als eigen regel in de boeking."""
    from app.exact import boeken, stukken, verwerken  # pylint: disable=import-outside-toplevel
    from app.exact import uitlezen as ul
    rid = "00000000-0000-0000-0003-000000000011"
    monkeypatch.setattr(ul, "met_claude", lambda *a, **k: {
        "soort": "inkoop", "tegenpartij": {"naam": "KPN B.V.", "btw_nummer": "NL009292056B01"}, "factuurnummer": "4275",
        "factuurdatum": "2026-12-21", "totaal": 229.75, "btw_regels": [{"tarief": 9, "grondslag": 210.78, "btw": 18.97}],
        "omschrijving": "Diner", "bijzonder": "representatie"})
    with _c() as c:
        c.execute("""INSERT INTO exact_regels (id, entry_id, datum, dagboek, boekstuk, regel, rekening, relatie_naam, omschrijving, bedrag)
                     VALUES (%s, '00000000-0000-0000-0004-000000000011', '2026-12-21', '24', 26240011, 1, '2299', '', 'Restaurant', -240)""", (rid,))
        sid, _ = stukken.toevoegen(c, "upload", "bon.jpg", "image/jpeg", b"\xff\xd8 fooi", ref=f"bank:{rid}")
        # de betaling is hier niet 'open' volgens het dagboek; de waarschuwing komt normaal van betalingen.controles
        verwerken.ronde(c)
        verwerken.antwoord(c, sid, "bijzonder", "representatie")
        s = _stuk(c, sid)
        assert s["status"] == "vraag" and [q["id"] for q in s["vragen"]] == ["verschil"]
        assert "10.25 meer betaald" in s["vragen"][0]["vraag"]
        assert [o["waarde"] for o in s["vragen"][0]["opties"]] == ["fooi", "afronding", "prive", "los", "negeren"]
        # een oud stuk waarbij 'toch boeken' al gekozen was: geen vraag, wel de keuze op het scherm
        stukken.bewaar(c, sid, waarschuwingen=["Het totaal op de factuur (229.75) is niet gelijk aan de betaling (240.00)."])
        verwerken.antwoord(c, sid, "controle", "toch")
        assert _stuk(c, sid)["status"] == "klaar"
    pagina = klant.get(f"/administratie/stuk/{sid}", headers=KOP).text
    assert "Verschil met de betaling: € 10,25" in pagina and "Fooi: zelfde rekening" in pagina and "⚠️" not in pagina

    def kies(**data):
        r = klant.post(f"/administratie/stuk/{sid}/verschil", headers=FORM, data=data, follow_redirects=False)
        return urllib.parse.unquote_plus(r.headers["location"])
    assert "kan niet" in kies(keuze="onzin") and "kan niet" in kies(keuze="rekening", rekening="99999")

    def regel():
        with _c() as c:
            return _stuk(c, sid)["voorstel"]["regels"][1:]
    kies(keuze="prive")
    assert regel()[0]["rekening"] == "17200"
    kies(keuze="rekening", rekening="4600")
    assert regel()[0]["rekening"] == "4600"
    kies(keuze="los")
    assert regel() == []
    kies(keuze="")
    kies(keuze="fooi")
    assert regel()[0]["rekening"] == "45300" and regel()[0]["omschrijving"] == "Fooi"
    pagina = klant.get(f"/administratie/stuk/{sid}", headers=KOP).text
    assert "Wordt meegeboekt als <b>Fooi</b>" in pagina and "gelijk aan de factuur plus fooi" in pagina
    assert 'name="grondslag_0"' in pagina and 'value="10.25"' not in pagina  # de fooi staat niet tussen de regels van de bon
    # Opslaan op het scherm laat de fooi staan; bedrag van de bon aangepast: de fooi rekent mee
    klant.post(f"/administratie/stuk/{sid}/aanpassen", headers=FORM, data={"relatie": KPN_ID, "rekening": "45300", "tarief_0": "0",
                                                                           "grondslag_0": "230.00", "btw_0": "0.00", "code_0": "0"})
    assert Decimal(regel()[0]["grondslag"]) == Decimal("10.00")
    with _c() as c:
        assert sum(Decimal(str(r["bedrag"])) for r in boeken.voorbeeld(c, sid)["regels"]) == Decimal("240.00")
        assert "Fooi: € 10,00 op 45300" in verwerken.samenvatting(_stuk(c, sid))
        assert verwerken.boek(c, sid).startswith("geboekt")
        regels = exact.posts[-1][1]["PurchaseEntryLines"]
        assert [(r["AmountFC"], r["Description"]) for r in regels] == [(230.0, "Diner"), (10.0, "Fooi")]
        assert _stuk(c, sid)["status"] == "geboekt"
        assert c.execute("SELECT rekening, codes FROM adm_regels").fetchone()["rekening"] == "45300"


@pytest.mark.parametrize("storing", [False, True])
def test_factuur_bij_stukken_haalt_betaling_uit_ontbreekt(klant, exact, storing):
    """Factuur geüpload bij Stukken (niet bij de betaling): na het boeken staat de betaling meteen bij 'alleen nog afletteren'."""
    from app.exact import betalingen, stukken, verwerken  # pylint: disable=import-outside-toplevel
    vandaag = dt.datetime.now(dt.timezone.utc).date()
    with _c() as c:
        c.execute("""INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES
            ('dagboek', '24', '{"Code": "24", "Description": "SNS", "Type": 12, "GLAccountCode": "11004"}')""")
        c.execute("""INSERT INTO exact_regels (id, entry_id, datum, dagboek, boekstuk, regel, rekening, omschrijving, bedrag)
                     VALUES ('00000000-0000-0000-0098-000000000001', '00000000-0000-0000-0008-000000000001', %s, '24', 26240600, 1, '11004',
                             'KPN Factuur F-LOS', -121.00)""", (vandaag,))
        sid, _ = stukken.toevoegen(c, "upload", "kpn.xml", "application/xml", ubl_factuur("F-LOS"))
        verwerken.uitlezen_en_voorstellen(c, sid)
        assert len(betalingen.overzicht(c, vandaag)["ontbreekt"]) == 1
        dagboek = next(iter(r["sleutel"] for r in c.execute("SELECT sleutel FROM exact_stam WHERE soort = 'dagboek' AND gegevens->>'Type' = '22'")))
        exact.open = [{"HID": 77, "AccountName": "KPN B.V.", "Amount": -121.0, "YourRef": "F-LOS", "EntryNumber": 26600001, "JournalCode": dagboek}]
        exact.open_stuk = storing
        assert verwerken.boek(c, sid).startswith("geboekt") and _stuk(c, sid)["status"] == "geboekt"
        o = betalingen.overzicht(c, vandaag)
        assert (len(o["ontbreekt"]), len(o["afletteren"])) == ((1, 0) if storing else (0, 1))


def test_bankregel_open_of_verwerkt(klant, exact):
    """Exact boekt elke bankmutatie dubbel: aan de tegenrekening is te zien of hij al verwerkt is."""
    from app.exact import betalingen, ophalen, stukken  # pylint: disable=import-outside-toplevel
    eid, vandaag = "00000000-0000-0000-0009-000000000001", dt.datetime.now(dt.timezone.utc).date()
    gevallen = [("parkeren", 1.00, "4600", "Q-Park betaling"), ("parkeren2", 15.40, "4600", "Q-Park betaling"), ("afgeletterd", 119.79, "1600", "ExactOnlineNL"),
                ("vodafone", 1680.56, "1600", "VODAFONE LIBERTEL"), ("onbekend", 24.70, "21100", "ovpay"), ("prive", 50, "17200", "Pellopay"),
                ("split", 12.10, None, "Bon met btw"), ("los", 7, "", "Geen tegenregel"),
                ("kruis", 1578.95, "12200", "Fitwinkel Helmond B.V. Factuur 20262062"), ("eigen", 10000, "12200", "NEIGHBOUR HOLDING BV"),
                ("mollie", -150.16, "12200", "Stichting X")]
    ids = {}
    with _c() as c:
        c.execute("""INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES
            ('dagboek', '24', '{"Code": "24", "Description": "SNS", "Type": 12, "GLAccountCode": "11004"}'),
            ('rekening', '21100', '{"Code": "21100", "Description": "Tussenrekening nog te matchen bankmutaties", "Type": 90, "BalanceType": "B"}'),
            ('rekening', '12200', '{"Code": "12200", "Description": "Kruisposten liquide middelen", "Type": 90, "BalanceType": "B"}'),
            ('open_inkoop', '9', '{"HID": 9, "Amount": -1680.56, "Description": "VODAFONE LIBERTEL", "EntryNumber": 26240502, "JournalCode": " 24"}')""")
        n = 0

        def regel(rek, bedrag, oms):
            nonlocal n
            n += 1
            rid = f"00000000-0000-0000-0099-{n:012d}"
            c.execute("""INSERT INTO exact_regels (id, entry_id, datum, dagboek, boekstuk, regel, rekening, omschrijving, bedrag)
                         VALUES (%s, %s, %s, '24', 26240502, %s, %s, %s, %s)""", (rid, eid, vandaag, n, rek, oms, bedrag))
            return rid
        for naam, bedrag, tegen, oms in gevallen:
            if tegen is None:
                regel("4500", 10, oms)
                regel("1500", 2.10, oms)
            elif tegen:
                regel(tegen, bedrag, oms)
            ids[regel("11004", -bedrag, oms)] = naam
        assert {ids[str(r["id"])] for r in ophalen.bank_open(c)} == {"vodafone", "onbekend", "los", "kruis"}
        per_naam = {v: k for k, v in ids.items()}
        assert betalingen.betaling(c, per_naam["parkeren"]) is None and betalingen.betaling(c, per_naam["vodafone"])["bedrag"] < 0
        assert betalingen.al_als_kosten(c, per_naam["parkeren2"]) == [("4600", "Software")] and betalingen.al_als_kosten(c, per_naam["prive"]) == []
        # een betaling met fooi: deels crediteuren, deels kosten. Dat is niet dubbel
        regel("1600", 229.75, "Restaurant met fooi")
        regel("4600", 10.25, "Restaurant met fooi")
        fooi = regel("11004", -240, "Restaurant met fooi")
        assert betalingen.al_als_kosten(c, fooi) == [] and betalingen.betaling(c, fooi) is None
        c.execute("DELETE FROM exact_regels WHERE omschrijving = 'Restaurant met fooi'")
        # de lijst is opgehaald en er staat geen enkele bankpost meer open: dan is ook een betaling van twee facturen klaar
        c.execute("""UPDATE exact_stam SET gegevens = gegevens || '{"JournalCode": "60"}' WHERE soort = 'open_inkoop'""")
        assert {ids[str(r["id"])] for r in ophalen.bank_open(c)} == {"onbekend", "los", "kruis"}
        # zonder openstaande lijst: dan telt het factuurnummer op de regel
        c.execute("DELETE FROM exact_stam WHERE soort = 'open_inkoop'")
        c.execute("UPDATE exact_regels SET factuurnummer = 26600284 WHERE omschrijving = 'ExactOnlineNL'")
        assert {ids[str(r["id"])] for r in ophalen.bank_open(c)} == {"vodafone", "onbekend", "los", "kruis"}
        # een factuur geboekt bij een betaling die al op kosten stond
        sid, _ = stukken.toevoegen(c, "upload", "kpn.xml", "application/xml", ubl_factuur("F-DUBBEL"), ref=f"bank:{per_naam['parkeren2']}")
        stukken.bewaar(c, sid, status="geboekt", exact_boekstuk=26600294, gelezen={"tegenpartij": {"naam": "KPN"}, "factuurnummer": "F-DUBBEL"})
    pagina = klant.get("/administratie/betalingen", headers=KOP).text
    assert "Mogelijk dubbel in de kosten (1)" in pagina and "26600294" in pagina and "ExactOnlineNL" not in pagina
    assert "Fitwinkel" in pagina and pagina.count("Staat in Exact op Kruisposten") == 1 and "NEIGHBOUR HOLDING BV" not in pagina
    # 'Is niet dubbel': de melding verdwijnt voor deze betaling. Een latere betaling van hetzelfde bedrag bij de factuur die nog
    # openstaat, wordt wel gemeld; een betaling van voor de factuurdatum niet.
    klant.post(f"/administratie/betaling/{per_naam['parkeren2']}/niet-dubbel", headers=FORM, data={"boekstuk": "26600294"})
    with _c() as c:
        assert betalingen.dubbel_geboekt(c) == []
        inkoop = next(r["sleutel"] for r in c.execute("SELECT sleutel FROM exact_stam WHERE soort = 'dagboek' AND gegevens->>'Type' = '22'"))
        ms = int(dt.datetime.combine(vandaag, dt.time(), dt.timezone.utc).timestamp() * 1000)
        c.execute("INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('open_inkoop', '55', %s)", (json.dumps(
            {"HID": 55, "AccountName": "Q-Park Nederland", "Amount": -15.40, "EntryNumber": 26600294, "YourRef": "F-DUBBEL", "JournalCode": inkoop,
             "InvoiceDate": f"/Date({ms})/"}),))
        assert betalingen.dubbel_geboekt(c) == []
        for dagen, nr in ((-3, 1), (10, 2)):
            for rek, bedrag, x in (("4600", 15.40, 1), ("11004", -15.40, 2)):
                c.execute("""INSERT INTO exact_regels (id, entry_id, datum, dagboek, boekstuk, regel, rekening, omschrijving, bedrag)
                             VALUES (%s, %s, %s, '24', %s, %s, %s, 'Q-Park betaling', %s)""",
                          (f"00000000-0000-0000-0077-00000000{nr:02d}{x:02d}", f"00000000-0000-0000-0077-0000000000{nr:02d}",
                           vandaag + dt.timedelta(days=dagen), 26240700 + nr, x, rek, bedrag))
        d = betalingen.dubbel_geboekt(c)
        assert [(x["bank_boekstuk"], x["exact_boekstuk"], x["id"]) for x in d] == [(26240702, "26600294", sid)]
    assert "Is niet dubbel" in klant.get("/administratie/betalingen", headers=KOP).text
    assert klant.get("/administratie", headers=KOP).status_code == 200


def test_factuur_over_meer_rekeningen(klant, exact, monkeypatch):
    """Leaseprijs en brandstof op één factuur: verdelen, onthouden en de volgende keer vanzelf."""
    from app.exact import stukken, verwerken  # pylint: disable=import-outside-toplevel
    from app.exact import uitlezen as ul
    assert vs.post_sleutel("Brandstofvoorschot januari 2027") == "brandstofvoorschot"
    nummer = {"n": "14612011"}
    monkeypatch.setattr(ul, "met_claude", lambda *a, **k: {
        "soort": "inkoop", "tegenpartij": {"naam": "KPN B.V.", "btw_nummer": "NL009292056B01"}, "factuurnummer": nummer["n"], "factuurdatum": "2026-12-15",
        "totaal": 995.45, "btw_regels": [{"tarief": 21, "grondslag": 822.69, "btw": 172.76}], "omschrijving": "Lease januari",
        "posten": [{"omschrijving": "Basis-leaseprijs", "tarief": 21, "grondslag": 624.25, "btw": 131.09, "rekening": "4500"},
                   {"omschrijving": "Brandstofvoorschot", "tarief": 21, "grondslag": 198.44, "rekening": "4600"}]})
    # posten die niet optellen, tellen niet mee
    g = ul.normaliseer(dict(ul.met_claude(), posten=[{"omschrijving": "a", "tarief": 21, "grondslag": 1}, {"omschrijving": "b", "tarief": 21, "grondslag": 2}]))
    assert g["posten"] == []

    def nieuw(inhoud):
        with _c() as c:
            sid, _ = stukken.toevoegen(c, "upload", "lease.jpg", "image/jpeg", inhoud)
            verwerken.ronde(c)
            return sid

    def regels(sid):
        with _c() as c:
            return [(r["rekening"], str(r["grondslag"]), str(r["btw"])) for r in _stuk(c, sid)["voorstel"]["regels"]]
    sid = nieuw(b"\xff\xd8 lease1")
    assert regels(sid) == [("4500", "822.69", "172.76")]
    assert "Verdeel over deze rekeningen" in klant.get(f"/administratie/stuk/{sid}", headers=KOP).text
    klant.post(f"/administratie/stuk/{sid}/splitsen", headers=FORM)
    verdeeld = [("4500", "624.25", "131.09"), ("4600", "198.44", "41.67")]
    assert regels(sid) == verdeeld
    pagina = klant.get(f"/administratie/stuk/{sid}", headers=KOP).text
    assert "Verdeel over deze rekeningen" not in pagina and 'value="Brandstofvoorschot"' in pagina and "Regel toevoegen" in pagina
    # weer samenvoegen (tweede regel leeg), en met de hand splitsen; de btw rekent hij zelf uit
    basis = {"relatie": KPN_ID, "rekening": "4500", "tarief_0": "21", "code_0": "2"}
    klant.post(f"/administratie/stuk/{sid}/aanpassen", headers=FORM, data=basis | {"grondslag_0": "822.69", "btw_0": "172.76", "tarief_1": "21", "grondslag_1": ""})
    assert regels(sid) == [("4500", "822.69", "172.76")]
    klant.post(f"/administratie/stuk/{sid}/aanpassen", headers=FORM, data=basis | {
        "grondslag_0": "624,25", "btw_0": "131,09", "omschrijving_0": "Basis-leaseprijs", "rekening_0": "4500", "tarief_1": "21", "grondslag_1": "",
        "tarief_2": "21", "grondslag_2": "198,44", "btw_2": "", "rekening_2": "4600", "omschrijving_2": "Brandstofvoorschot", "code_2": "4"})
    assert regels(sid) == verdeeld
    with _c() as c:
        assert [r["code"] for r in _stuk(c, sid)["voorstel"]["regels"]] == ["2", "4"]
        assert "Brandstofvoorschot op 4600" in verwerken.samenvatting(_stuk(c, sid))
        assert verwerken.boek(c, sid).startswith("geboekt")
        geboekt = exact.posts[-1][1]["PurchaseEntryLines"]
        assert [(r["GLAccount"], r["AmountFC"], r["Description"]) for r in geboekt] == [(REK["4500"], 624.25, "Basis-leaseprijs"), (REK["4600"], 240.11, "Brandstofvoorschot")]
        assert c.execute("SELECT posten FROM adm_regels").fetchone()["posten"] == {"basis leaseprijs": "4500", "brandstofvoorschot": "4600"}
    # de volgende keer vanzelf
    nummer["n"] = "14612999"
    sid = nieuw(b"\xff\xd8 lease2")
    assert regels(sid) == verdeeld
    assert "zoals je eerder voor deze relatie deed" in klant.get(f"/administratie/stuk/{sid}", headers=KOP).text


def test_dubbel_met_spaties_en_op_bedrag(klant, exact):
    """NS: '44 300 48 680 35' stond als 443004868035 al in Exact en werd toch nog eens geboekt."""
    from app.exact import boeken, stukken, verwerken  # pylint: disable=import-outside-toplevel
    with _c() as c:
        c.execute("UPDATE exact_regels SET uw_ref = '443004868035' WHERE boekstuk = 26600002")
        sid, _ = stukken.toevoegen(c, "upload", "ns.xml", "application/xml", ubl_factuur("44 300 48 680 35"))
        verwerken.ronde(c)
        assert _stuk(c, sid)["status"] == "dubbel" and "26600002" in _stuk(c, sid)["fout"]
        exact.bestaand = {"443004868035": 26600283}
        assert boeken.al_in_exact(c, "inkoop", KPN_ID, "44 300 48 680 35") == 26600283
        # ander nummer, zelfde bedrag en datum: een vraag. De crediteurenregel is in Exact regel 0.
        c.execute("UPDATE exact_regels SET datum = '2026-12-02' WHERE boekstuk = 26600002")
        c.execute("UPDATE exact_regels SET regel = 0 WHERE boekstuk = 26600002 AND rekening = '1600'")
        sid, _ = stukken.toevoegen(c, "upload", "ns2.xml", "application/xml", ubl_factuur("ANDERS-1"))
        verwerken.ronde(c)
        assert [q["id"] for q in _stuk(c, sid)["vragen"]] == ["dubbel"]


def test_toewijzing_woorden():
    from app.exact import toewijzing  # pylint: disable=import-outside-toplevel
    assert toewijzing.woorden("", "MJH Buurman Salaris M. Buurman november 2026") == "MJH Buurman Salaris"
    assert toewijzing.woorden("Belastingdienst", "5819040576601100 Betaling loonheffing") == "Belastingdienst"
    assert toewijzing.woorden("", "Transactiekosten 01-11-26 tot 01-12-26") == "Transactiekosten tot"


def test_toewijzingsregels(klant, exact):
    vandaag = dt.datetime.now(dt.timezone.utc).date()
    with _c() as c:
        c.execute("""INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES
                     ('dagboek', '24', '{"Code": "24", "Description": "Zakelijke rekening SNS", "Type": 12, "GLAccountCode": "2299"}')""")
        for i in range(4):  # vier maanden salaris, steeds op de rekening-courant geboekt
            datum = vandaag - dt.timedelta(days=30 * (i + 1))
            for regel, (rek, bedrag) in enumerate([("1100", -4068.33), ("17200", 4068.33)]):  # regel 0: de bank zelf
                c.execute("""INSERT INTO exact_regels (id, entry_id, datum, dagboek, boekstuk, regel, rekening, omschrijving, bedrag)
                             VALUES (%s, %s, %s, '24', %s, %s, %s, %s, %s)""",
                          (f"00000000-0000-0000-0005-{i * 10 + regel:012d}", f"00000000-0000-0000-0006-{i:012d}", datum, 26250000 + i, regel, rek,
                           f"MJH Buurman Salaris M. Buurman {datum:%B} 2026", bedrag))
        # en één die nog openstaat (op de tussenrekening)
        c.execute("""INSERT INTO exact_regels (id, entry_id, datum, dagboek, boekstuk, regel, rekening, omschrijving, bedrag)
                     VALUES ('00000000-0000-0000-0005-000000000999', '00000000-0000-0000-0006-000000000999', %s, '24', 26250099, 1, '2299',
                             'MJH Buurman Salaris M. Buurman december 2026', -4068.33)""", (vandaag,))
    r = klant.get("/administratie/toewijzing", headers=KOP)
    assert r.status_code == 200 and "MJH Buurman Salaris" in r.text and "17200 R/c M.J.H. Buurman" in r.text
    with _c() as c:
        t = c.execute("SELECT * FROM adm_toewijzing").fetchone()
        assert t["rekening"] == "17200" and t["aantal"] == 4 and t["vast"] == 100 and t["open"] == 1 and t["status"] == "voorstel"
    klant.post(f"/administratie/toewijzing/{t['id']}", headers=FORM, data={"actie": "akkoord", "woorden": "Salaris M. Buurman", "rekening": "17200",
                                                                          "btw_code": ""})
    r = klant.get("/administratie/toewijzing", headers=KOP)
    assert "klaar om in Exact te maken" in r.text
    with _c() as c:
        t = c.execute("SELECT * FROM adm_toewijzing").fetchone()
        assert t["status"] == "akkoord" and t["woorden"] == "Salaris M. Buurman"
    assert klant.post(f"/administratie/toewijzing/{t['id']}", headers=FORM, data={"actie": "akkoord", "rekening": "0000"},
                      follow_redirects=False).status_code == 303
    with _c() as c:
        assert c.execute("SELECT rekening FROM adm_toewijzing").fetchone()["rekening"] == "17200"  # onbekende rekening geweigerd



def test_drive_puur():
    from app.exact import (
        drive_facturen as df,  # pylint: disable=import-outside-toplevel
    )
    assert df.mappen("Administratie/Facturen/{jaar}", {2026, 2025}) == [("Administratie/Facturen/2025", 1), ("Administratie/Facturen/2026", 1)]
    assert df.mappen("Facturen/{jaar}/{afzender}", {2026}) == [("Facturen/2026", 2)]
    kop, bedragen, totaal = df.lees_bestand("kpn.xml", "application/xml", ubl_factuur())
    assert "121.00" in bedragen and "KPN" in kop and totaal == "121.00"
    r = {"bedrag": Decimal("-121.00"), "datum": dt.date(2026, 12, 10), "relatie_naam": "KPN B.V.", "omschrijving": "Factuur december"}
    goed = {"id": "f1", "naam": "2026-12-03 KPN factuur.pdf", "datum": dt.date(2026, 12, 3), "bedragen": ["100.00", "121.00"],
            "totaal": Decimal("121.00"), "kop": "KPN B.V. Factuur"}
    alleen_naam = {"id": "f2", "naam": "2026-10-01 KPN factuur.pdf", "datum": dt.date(2026, 10, 1), "bedragen": ["99.00"], "totaal": None, "kop": ""}
    ander = {"id": "f3", "naam": "2026-12-05 Ziggo.pdf", "datum": dt.date(2026, 12, 5), "bedragen": ["55.00"], "totaal": None, "kop": "Ziggo"}
    k = df.kandidaten(r, [ander, alleen_naam, goed])
    assert [x["id"] for x in k] == ["f1", "f2"] and k[0]["score"] >= df.STERK
    assert "totaal gelijk aan de betaling" in k[0]["redenen"] and "naam in de bestandsnaam" in k[0]["redenen"]


def test_drive_koppelen(klant, exact, monkeypatch):
    from app.bram import drive, sync  # pylint: disable=import-outside-toplevel
    from app.exact import (  # pylint: disable=import-outside-toplevel
        drive_facturen as df,
    )
    from app.exact import stukken, verwerken
    vandaag = dt.datetime.now(dt.timezone.utc).date()
    regel = "00000000-0000-0000-0003-000000000011"
    bestanden_drive = {"d1": ("KPN factuur.xml", ubl_factuur("F2026-1801")), "d2": ("Ziggo.xml", ubl_factuur("Z-1", naam="Ziggo", grondslag="50.00",
                                                                                                             btw="10.50"))}
    monkeypatch.setattr(sync, "toegang", lambda c, k: "tok")
    monkeypatch.setattr(drive, "zoek_map", lambda tok, pad: "map-" + pad if pad.endswith(str(vandaag.year)) else None)
    monkeypatch.setattr(drive, "lijst", lambda tok, mid, diepte=2: [
        {"id": fid, "name": f"{vandaag:%Y-%m-%d} {naam}", "mimeType": "application/xml", "size": "2000",
         "modifiedTime": f"{vandaag}T10:00:00Z"} for fid, (naam, _) in bestanden_drive.items()])
    monkeypatch.setattr(drive, "downloaden", lambda tok, fid: bestanden_drive[fid][1])
    with _c() as c:
        c.execute("DELETE FROM adm_drive")
        c.execute("DELETE FROM instellingen WHERE sleutel LIKE 'adm_drive_%%'")
        kid = c.execute("""INSERT INTO post_koppelingen (soort, naam, account, drive) VALUES ('google', 'Neighbour', 'x', true) RETURNING id""").fetchone()["id"]
        df.bewaar_instellingen(c, kid, "Administratie/Facturen/{jaar}", True)
        c.execute("""INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES
                     ('dagboek', '24', '{"Code": "24", "Description": "Zakelijke rekening SNS", "Type": 12, "GLAccountCode": "2299"}')""")
        c.execute("""INSERT INTO exact_regels (id, entry_id, datum, dagboek, boekstuk, regel, rekening, relatie_naam, omschrijving, bedrag)
                     VALUES (%s, '00000000-0000-0000-0004-000000000011', %s, '24', 26240099, 1, '2299', 'KPN B.V.', 'Factuur', -121)""",
                  (regel, vandaag))
    try:
        r = klant.get("/administratie/betalingen", headers=KOP)
        assert "Facturen uit Google Drive" in r.text and "Administratie/Facturen/{jaar}" in r.text
        with _c() as c:
            uit = df.ronde(c)
            assert "2 bestanden, 2 nieuw gelezen" in uit and "1 automatisch gekoppeld" in uit, uit
            s = c.execute("SELECT * FROM adm_stukken WHERE bron = 'drive'").fetchone()
            assert s["ref"] == f"bank:{regel}" and "al betaald" in s["notitie"]
            assert c.execute("SELECT stuk_id FROM adm_drive WHERE id = 'd1'").fetchone()["stuk_id"] == s["id"]
            assert c.execute("SELECT stuk_id FROM adm_drive WHERE id = 'd2'").fetchone()["stuk_id"] is None
            verwerken.ronde(c)
            assert stukken.haal(c, s["id"])["status"] == "klaar"  # boeken pas na akkoord
            assert "0 nieuw gelezen" in df.ronde(c)  # niet nog een keer
        # handmatig koppelen via de knop: Ziggo bij dezelfde betaling kan niet twee keer, wel een nieuwe koppeling
        r = klant.post(f"/administratie/betaling/{regel}/drive/d2", headers=FORM, follow_redirects=False)
        assert "Gekoppeld" in urllib.parse.unquote_plus(r.headers["location"])
        r = klant.post(f"/administratie/betaling/{regel}/drive/onbekend", headers=FORM, follow_redirects=False)
        assert "bestaat niet" in urllib.parse.unquote_plus(r.headers["location"])
    finally:
        with _c() as c:
            c.execute("DELETE FROM post_koppelingen WHERE naam = 'Neighbour' AND account = 'x'")


def test_drive_nul_tekens():
    from app.exact import (
        drive_facturen as df,  # pylint: disable=import-outside-toplevel
    )
    assert df.schoon("Kollenburg\x00 Design\x01\n") == "Kollenburg Design\n"
    kop, bedragen, _ = df.lees_bestand("x.xml", "application/xml", ubl_factuur(naam="Kollenburg\x00Design"))
    assert "\x00" not in kop and "121.00" in bedragen


def test_pdf_met_bom():
    assert uitlezen.pdf_schoon(b"\xef\xbb\xbf%PDF-1.4\n...") == b"%PDF-1.4\n..."
    assert uitlezen.pdf_schoon(b"%PDF-1.7") == b"%PDF-1.7"
    with pytest.raises(uitlezen.LeesFout):
        uitlezen.pdf_schoon(b"<html>geen pdf</html>")


def test_relatie_verschillen():
    from app.exact import relatie  # pylint: disable=import-outside-toplevel
    v = relatie.verschillen({"VATNumber": "NL 0092.92.056 B01", "City": "Den Haag", "Email": ""},
                            {"btw_nummer": "NL009292056B01", "plaats": "Rotterdam", "email": "factuur@kpn.com", "kvk": ""})
    assert [(x["veld"], x["actie"]) for x in v] == [("VATNumber", "gelijk"), ("City", "anders"), ("Email", "aanvullen")]


def test_relatie_aanvullen(klant, exact):
    from app.exact import (  # pylint: disable=import-outside-toplevel
        relatie,
        stukken,
        verwerken,
    )
    with _c() as c:
        sid, _ = stukken.toevoegen(c, "upload", "kpn9.xml", "application/xml", ubl_factuur("F2026-1901"))
        verwerken.ronde(c)
        vs_ = relatie.voorstel(c, stukken.haal(c, sid))
        acties = {x["veld"]: x["actie"] for x in vs_["velden"]}
        assert acties["AddressLine1"] == "aanvullen" and acties["VATNumber"] == "gelijk" and acties["IBAN"] == "aanvullen"
    r = klant.get(f"/administratie/stuk/{sid}", headers=KOP)
    assert "Relatie KPN B.V. aanvullen in Exact" in r.text and "Aanvullen in Exact" in r.text
    r = klant.post(f"/administratie/stuk/{sid}/relatie-aanvullen", headers=FORM, follow_redirects=False)
    assert "aangevuld in Exact" in urllib.parse.unquote_plus(r.headers["location"])
    put = [x for x in exact.posts if x[0].startswith("PUT ")]
    assert len(put) == 1 and put[0][0] == f"PUT crm/Accounts(guid'{KPN_ID}')"
    # alleen lege velden: Plaats (Den Haag) en btw-nummer blijven staan
    assert put[0][1] == {"AddressLine1": "Wilhelminakade 123", "Postcode": "3072 AP", "Country": "NL"}
    assert ("crm/BankAccounts", {"Account": KPN_ID, "BankAccount": "NL00BANK0123456789", "BankAccountHolderName": "KPN B.V."}) in exact.posts
    with _c() as c:
        assert c.execute("SELECT gegevens->>'Postcode' AS p FROM exact_stam WHERE soort = 'relatie' AND sleutel = %s", (KPN_ID,)).fetchone()["p"] == "3072 AP"


def test_periode_btw(klant, exact):
    from app.exact import betalingen  # pylint: disable=import-outside-toplevel
    assert betalingen.reden_voorstel({"relatie_naam": "", "omschrijving": "MJH Buurman Salaris M. Buurman november 2026"}) == "salaris"
    assert betalingen.reden_voorstel({"relatie_naam": "Belastingdienst", "omschrijving": "Betaling l"}) == "belasting"
    assert betalingen.reden_voorstel({"relatie_naam": "KPN", "omschrijving": "Factuur"}) == ""
    with _c() as c:
        c.execute("DELETE FROM adm_btw_ingediend")
        # niets bekend: op de termijn. Op 22 december is oktober de laatste die binnen moest zijn
        p = betalingen.periode(c, dt.date(2026, 12, 22))
        assert p["start"] == dt.date(2026, 11, 1) and p["maanden"] == ["november 2026", "december 2026"]
        # een teruggaaf over oktober in de bank telt als ingediend
        c.execute("""INSERT INTO exact_regels (id, entry_id, datum, dagboek, boekstuk, regel, rekening, omschrijving, bedrag)
                     VALUES ('00000000-0000-0000-0007-000000000001', '00000000-0000-0000-0008-000000000001', %s, '24', 1, 1, '2299',
                             'Belastingdienst TERUGGAAF NR. 819040575O016100 OB.OKT.26 (NE', 1587)""", (dt.date(2026, 12, 11),))
        p = betalingen.periode(c, dt.date(2026, 12, 22))
        assert p["laatst"] == (2026, 10) and p["bron"] == "gezien in de bank" and p["start"] == dt.date(2026, 11, 1)
    # Martijn vinkt november aan: dan december en januari
    klant.post("/administratie/btw-ingediend", headers=FORM, data={"jaar": "2026", "maand": "11"})
    with _c() as c:
        p = betalingen.periode(c, dt.date(2027, 1, 5))
        assert p["start"] == dt.date(2026, 12, 1) and p["maanden"] == ["december 2026", "januari 2027"] and p["handmatig"]
    klant.post("/administratie/btw-ingediend", headers=FORM, data={"jaar": "2026", "maand": "11", "actie": "terug"})
    with _c() as c:
        assert betalingen.periode(c, dt.date(2027, 1, 5))["start"] == dt.date(2026, 11, 1)
        c.execute("DELETE FROM adm_btw_ingediend")


def test_aangifte_afronden():
    from app.exact import aangifte, web_aangifte  # pylint: disable=import-outside-toplevel
    a = aangifte.afronden({"1a": {"omzet": Decimal("1995.12"), "btw": Decimal("418.99")}, "1b": {"omzet": Decimal("-0.18"), "btw": Decimal("-0.02")},
                           "1e": {"omzet": 50, "btw": 9}, "5b": {"omzet": 7, "btw": Decimal("2069.30")}})
    assert a["1a"] == {"omzet": 1995, "btw": 418} and a["1b"] == {"omzet": -1, "btw": -1} and a["1e"] == {"omzet": 50, "btw": 0}
    assert a["5b"] == {"omzet": 0, "btw": 2070} and aangifte.totalen(a) == {"5a": 417, "5b": 2070, "saldo": -1653}
    assert [web_aangifte.bedrag(x) for x in ("1.234,56", "1234.56", "€ 12", "", "-3,5")] == [Decimal(x) for x in ("1234.56", "1234.56", "12", "0", "-3.5")]
    for fout in ("abc", "NaN", "1e99"):
        with pytest.raises(aangifte.AangifteFout):
            web_aangifte.bedrag(fout)


def test_aangifte_invullen(klant, exact):
    """November invullen: de boekingen, een correctie op oktober (na het indienen geboekt), afronden, vastleggen."""
    from app.exact import aangifte, btw  # pylint: disable=import-outside-toplevel
    n = 0

    def boek(c, maand, dagboek, rek, bedrag, btw_, code):
        nonlocal n
        n += 1
        c.execute("""INSERT INTO exact_regels (id, entry_id, datum, jaar, periode, dagboek, boekstuk, regel, rekening, bedrag, btw_bedrag, btw_code)
                     VALUES (%s, %s, %s, 2026, %s, %s, %s, 1, %s, %s, %s, %s)""",
                  (f"00000000-0000-0000-0066-{n:012d}", f"00000000-0000-0000-0065-{n:012d}", dt.date(2026, maand, 5), maand, dagboek, 26600900 + n, rek, bedrag, btw_, code))
    with _c() as c:
        c.execute("DELETE FROM exact_regels")
        c.execute("DELETE FROM btw_petra WHERE jaar = 2026")
        c.execute("DELETE FROM stripe_uitbetaling")
        dagboeken = {btw._int(g.get("Type")): k for k, g in btw.stam(c, "dagboek").items()}  # pylint: disable=protected-access
        omzet = next(k for k, g in btw.stam(c, "rekening").items() if btw._int(g.get("Type")) == 110)  # pylint: disable=protected-access
        inkoop, verkoop = dagboeken[22], dagboeken[20]
        btw.bewaar_petra(c, 2026, {10: {"grondslag_1a": Decimal(1000), "btw_1a": Decimal(210), "voorbelasting": Decimal(100)}, 11: {"btw_1a": Decimal(0)}}, "petra.xlsx")
        c.execute("INSERT INTO adm_btw_ingediend (jaar, maand) VALUES (2026, 10)")
        boek(c, 10, verkoop, omzet, -1000, -210, "2")
        boek(c, 10, inkoop, "4500", 476.67, 100.10, "2")
        boek(c, 11, verkoop, omzet, -1995.12, -418.99, "2")
        boek(c, 11, inkoop, "4500", 500, 105.30, "2")
        assert aangifte.correcties(c, 2026, 11) == []  # tien cent is afronding
        boek(c, 10, inkoop, "4500", 1116.45, 234.45, "2")
        k = aangifte.correcties(c, 2026, 11)
        assert [(r["rubriek"], r["btw"]) for r in k[0]["regels"]] == [("5b", Decimal("234.55"))] and k[0]["bron"] == "Petra's Excel" and not k[0]["suppletie"]
        assert aangifte.ingediend(c, 2026, 11) is None  # Petra's lege maand telt niet
    r = klant.get("/administratie/aangifte", headers=KOP, follow_redirects=False)
    assert r.headers["location"] == "/administratie/aangifte/2026/11"
    pad = "/administratie/aangifte/2026/11"
    pagina = klant.get(pad, headers=KOP).text
    assert 'data-kopie="1995"' in pagina and 'data-kopie="418"' in pagina and 'data-kopie="106"' in pagina
    assert "Correcties van eerdere maanden" in pagina and "Meenemen in deze aangifte" in pagina and "31-12-2026" in pagina
    klant.post(f"{pad}/correctie", headers=FORM, data={"van_jaar": "2026", "van_maand": "10", "rubriek": "5b"})
    klant.post(f"{pad}/extra", headers=FORM, data={"rubriek": "1d", "btw": "29,40", "omschrijving": "Auto"})
    r = klant.post(f"{pad}/extra", headers=FORM, data={"rubriek": "1d", "btw": "x", "omschrijving": "Auto"}, follow_redirects=False)
    assert "geen bedrag" in urllib.parse.unquote_plus(r.headers["location"])
    pagina = klant.get(pad, headers=KOP).text
    assert 'data-kopie="340"' in pagina and 'data-kopie="29"' in pagina and "Meenemen in deze aangifte" not in pagina  # 105,30 + 234,55 = 339,85
    klant.post(f"{pad}/ingediend", headers=FORM, data={"omzet_1a": "1995", "btw_1a": "418", "btw_1d": "29", "btw_5b": "340"})
    with _c() as c:
        assert aangifte.totalen(aangifte.ingediend(c, 2026, 11)["cijfers"])["saldo"] == 107
        assert aangifte.correcties(c, 2026, 12) == []  # niets veranderd: ook oktober komt niet terug
        boek(c, 11, inkoop, "4500", 100, 21, "2")
        assert [(x["maand"], [(r["rubriek"], r["btw"] > 20) for r in x["regels"]]) for x in aangifte.correcties(c, 2026, 12)] == [(11, [("5b", True)])]
        boek(c, 11, inkoop, "4500", 10000, 2100, "2")
        assert aangifte.correcties(c, 2026, 12)[0]["suppletie"]
        with pytest.raises(aangifte.AangifteFout):
            aangifte.neem_mee(c, 2026, 12, 2026, 11, {"5b"})
        with pytest.raises(aangifte.AangifteFout):
            aangifte.haal_weg(c, 2026, 11, 1)
    assert "is ingediend" in klant.get(pad, headers=KOP).text
    dec = klant.get("/administratie/aangifte/2026/12", headers=KOP).text
    assert "suppletie" in dec and "privégebruik" in dec
    assert klant.get("/administratie/aangifte/2026/10", headers=KOP).status_code == 200
    klant.post(f"{pad}/terug", headers=FORM)
    with _c() as c:
        assert not c.execute("SELECT 1 FROM adm_btw_ingediend WHERE maand = 11").fetchone()
        c.execute("DELETE FROM btw_petra WHERE jaar = 2026")
        c.execute("DELETE FROM adm_btw_ingediend")


def _bon(naam, totaal, tarief=21, datum=None, **meer):
    btw_ = (Decimal(totaal) * tarief / (100 + tarief)).quantize(Decimal("0.01"))
    return {"soort": "inkoop", "tegenpartij": {"naam": naam, "land": "NL"}, "totaal": str(totaal), "factuurdatum": datum, "omschrijving": f"Aankoop {naam}",
            "btw_regels": [{"tarief": tarief, "grondslag": str(Decimal(totaal) - btw_), "btw": str(btw_)}], "al_betaald": True,
            "rekeningen": [{"code": "4600", "reden": ""}], **meer}


def test_declaratie(klant, exact, monkeypatch):
    """Privé betaald: bonnen met vragen, een bon in dollars, één boeking per maand, en de uitbetaling herkennen."""
    from app.exact import declaratie, stukken, uitlezen as lees, verwerken  # pylint: disable=import-outside-toplevel
    vandaag = dt.date.today()
    dag = vandaag.replace(day=1).isoformat()
    bonnen = {b"bol": _bon("Bol", "60.50", datum=dag), b"groot": _bon("Webshop", "242.00", datum=dag, op_naam_van="M. Buurman"),
              b"usd": _bon("Tool Inc", "50.00", 0, dag, valuta="USD"), b"eten": _bon("Bistro", "109.00", 9, dag, bijzonder="representatie"),
              b"retour": _bon("Bol", "12.10", datum=dag, creditnota=True), b"eten2": _bon("Bistro", "54.50", 9, dag, bijzonder="representatie")}
    bonnen[b"usd"]["tegenpartij"]["land"] = "US"

    def lezen(_c2, stuk, _schema=""):
        g = lees.normaliseer(bonnen[bytes(stuk["data"])])
        return g, lees.controleren(g)
    monkeypatch.setattr(lees, "lezen", lezen)

    def upload(*namen):
        return klant.post("/administratie/declaraties", headers=FORM, follow_redirects=False,
                          files=[("bestanden", (f"{n.decode()}.jpg", n, "image/jpeg")) for n in namen])

    def ids(c):
        return {bytes(r["data"]): r["id"] for r in c.execute("SELECT id, data FROM adm_stukken")}
    assert "5 bonnen ontvangen" in urllib.parse.unquote_plus(upload(b"bol", b"groot", b"usd", b"eten", b"retour").headers["location"])
    with _c() as c:
        verwerken.ronde(c)
        i = ids(c)
        vragen = {k: [v["id"] for v in _stuk(c, sid)["vragen"]] for k, sid in i.items()}
        assert vragen[b"bol"] == ["rekening"]  # geen vraag over de relatie
        assert vragen[b"groot"] == ["op_naam", "rekening"] and "eur" in vragen[b"usd"] and "buitenland" in vragen[b"usd"] and "bijzonder" in vragen[b"eten"]
        assert "boven" not in verwerken.boek(c, i[b"bol"]) and _stuk(c, i[b"bol"])["status"] == "vraag"
        for k in (b"bol", b"groot", b"usd", b"eten", b"retour"):
            verwerken.antwoord(c, i[k], "rekening", "4600")
        verwerken.antwoord(c, i[b"groot"], "op_naam", "bruto")
        verwerken.antwoord(c, i[b"eten"], "bijzonder", "representatie")
        verwerken.antwoord(c, i[b"usd"], "buitenland", "0")
        assert _stuk(c, i[b"usd"])["status"] == "vraag"
        assert "privé betaald" in verwerken.boek(c, i[b"bol"]) and not exact.posts
    klant.post(f"/administratie/stuk/{i[b'usd']}/afgeschreven", headers=FORM, data={"eur": "46,20"})
    klant.post(f"/administratie/stuk/{i[b'eten']}/afgeschreven", headers=FORM, data={"eur": "115"})  # met fooi
    with _c() as c:
        assert _stuk(c, i[b"usd"])["status"] == "klaar" and _stuk(c, i[b"eten"])["vragen"][0]["id"] == "verschil"
        assert verwerken.verschil(c, i[b"eten"], "fooi") and _stuk(c, i[b"eten"])["status"] == "klaar"
        m = declaratie.open_(c)[0]
        assert m["totaal"] == Decimal("451.60") and m["btw"] == Decimal("8.40") and not m["wacht"]  # 60,50 + 242 + 46,20 + 115 - 12,10
    assert "Kies één keer" in klant.get("/administratie/declaraties", headers=KOP).text
    pad = f"/administratie/declaraties/{m['jaar']}/{m['maand']}/boeken"

    def post(p, **data):
        return urllib.parse.unquote_plus(klant.post(p, headers=FORM, data=data, follow_redirects=False).headers["location"])
    assert "Kies eerst" in post(pad, totaal="451.60")
    assert "Vastgelegd" in post("/administratie/declaraties/relatie", relatie="nieuw", naam="M.J.H. Buurman (declaraties)")
    assert exact.posts[-1] == ("crm/Accounts", {"Name": "M.J.H. Buurman (declaraties)", "Country": "NL", "IsSupplier": True})
    exact.posts.clear()
    assert "intussen veranderd" in post(pad, totaal="400.00") and not exact.posts
    pagina = klant.get("/administratie/declaraties", headers=KOP).text
    assert "Akkoord: declaratie van € 451,60 boeken" in pagina
    assert "privé betaald" in klant.get(f"/administratie/stuk/{i[b'bol']}", headers=KOP).text

    # geen antwoord van Exact: niet dubbel, de bonnen blijven vast en opnieuw proberen lukt
    exact.onzeker = True
    assert "Niet geboekt" in post(pad, totaal="451.60")
    with _c() as c:
        d = declaratie.eerdere(c)[0]
        assert d["status"] == "fout" and d["vast"] and _stuk(c, i[b"bol"])["status"] == "boeken" and declaratie.open_(c) == []
    exact.onzeker = False
    exact.posts.clear()
    assert "Geboekt in Exact" in post(f"/administratie/declaraties/{d['id']}/opnieuw")
    assert [p for p, _ in exact.posts] == ["purchaseentry/PurchaseEntries"]  # document en bijlagen stonden er al
    body, nummer = exact.posts[-1][1], f"DECL-{m['jaar']}-{m['maand']:02d}"
    assert body["YourRef"] == nummer and body["Supplier"] == "cccccccc-0000-0000-0000-000000000009" and len(body["PurchaseEntryLines"]) == 6
    assert round(sum(r["AmountFC"] + (r.get("VATAmountFC") or 0 if r["VATCode"] == "2" else 0) for r in body["PurchaseEntryLines"]), 2) == 451.60
    assert body["PurchaseEntryLines"][0]["Description"].startswith("Bol: Aankoop") and any(r["AmountFC"] < 0 for r in body["PurchaseEntryLines"])
    assert "al geboekt" in post(f"/administratie/declaraties/{d['id']}/opnieuw") and len(exact.entries) == 1
    with _c() as c:
        d = declaratie.eerdere(c)[0]
        assert d["status"] == "geboekt" and d["bonnen"] == 5 and len(d["bijlagen"]) == 6 and not d["betaald"], d["fout"]
        assert _stuk(c, i[b"bol"])["status"] == "geboekt" and _stuk(c, i[b"bol"])["exact_boekstuk"] == d["boekstuk"]
    # een tweede bon van dezelfde leveranciers: onthouden zonder relatie, en de btw op eten blijft niet aftrekbaar
    upload(b"eten2")
    with _c() as c:
        verwerken.ronde(c)
        s = _stuk(c, ids(c)[b"eten2"])
        assert s["status"] == "klaar", s["vragen"]
        m2 = declaratie.open_(c)[0]
        assert (m2["totaal"], m2["btw"]) == (Decimal("54.50"), 0)
        assert "Geboekt" in declaratie.boek(c, m2["jaar"], m2["maand"], m2["totaal"])
        c.execute("""INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES
            ('dagboek', '24', '{"Code": "24", "Description": "SNS", "Type": 12, "GLAccountCode": "11004"}')""")
        c.execute("""INSERT INTO exact_regels (id, entry_id, datum, dagboek, boekstuk, regel, rekening, omschrijving, bedrag)
                     VALUES ('00000000-0000-0000-0055-000000000001', '00000000-0000-0000-0054-000000000001', %s, '24', 1, 1, '11004', %s, -451.60)""",
                  (vandaag, f"M Buurman {nummer.lower()}"))
        betaald = {x["nummer"]: bool(x["betaald"]) for x in declaratie.eerdere(c)}
        assert betaald == {nummer: True, f"{nummer}-2": False}
        # al geboekt: kan niet meer van kenmerk wisselen
        assert not verwerken.zet_prive(c, i[b"bol"], False)
    pagina = klant.get("/administratie/declaraties", headers=KOP).text
    assert "opgespaard</span>" in pagina and "betaald</span> op" in pagina
    assert declaratie.maand_van(dt.date(2026, 10, 5), (2026, 12)) == (2026, 12) and declaratie.boekdatum(2026, 11, dt.date(2026, 12, 23)) == dt.date(2026, 11, 30)
    assert stukken.STATUS["geboekt"] and declaratie.boekdatum(2026, 12, dt.date(2026, 12, 23)) == dt.date(2026, 12, 23)


def _aangifte_pdf(regels, tijdvak="01-11-2026 t/m 30-11-2026", kop="Verzonden: Btw aangifte", naam="Neighbour Holding B.V."):
    from app.exact import stripe_boeken  # pylint: disable=import-outside-toplevel
    tekst = [kop, naam, "BTW-aangifte " + tijdvak, "Pagina 1 van 2", "Aangiftenummer 123B01", "Tijdvak " + tijdvak, *regels]
    return stripe_boeken.pdf([[(40, 800 - 16 * i, 10, False, t) for i, t in enumerate(tekst)]])


REGELS = ["Rubriek 1: Prestaties binnenland", "Omzet Btw", "1a. Leveringen/diensten belast met hoog tarief € 1.963 € 412",
          "1b. Leveringen/diensten belast met laag tarief € 169 € 15", "1e. Leveringen/diensten belast met 0% of niet bij u belast € -3",
          "Rubriek 4: Prestaties vanuit het buitenland aan u verricht", "4a. Leveringen/diensten uit landen buiten de EU € 116 € 24",
          "Rubriek 5: Voorbelasting en eindtotaal", "5a. Verschuldigde btw € 451", "5b. Voorbelasting € 2.091", "Totaal -", "€ -1.640",
          "Totaal te ontvangen € 1.640"]


def test_aangifte_pdf(klant, exact):
    from app.exact import aangifte  # pylint: disable=import-outside-toplevel
    a = aangifte.lees_pdf(_aangifte_pdf(REGELS))
    assert (a["jaar"], a["maand"], a["kenmerk"]) == (2026, 11, "123B01")
    assert a["cijfers"]["1a"] == {"omzet": 1963, "btw": 412} and a["cijfers"]["1e"]["omzet"] == -3 and a["cijfers"]["4a"]["btw"] == 24
    assert aangifte.totalen(a["cijfers"]) == {"5a": 451, "5b": 2091, "saldo": -1640}
    # alleen btw bij privégebruik, en betalen
    b = aangifte.lees_pdf(_aangifte_pdf(["1d. Privégebruik € 2.940", "5a. Verschuldigde btw € 2.940", "5b. Voorbelasting € 940", "Totaal te betalen € 2.000"]))
    assert b["cijfers"]["1d"] == {"omzet": 0, "btw": 2940}
    for data, tekst in [(b"geen pdf", "niet als pdf"), (_aangifte_pdf(REGELS, kop="Concept: Btw aangifte"), "verzonden"),
                        (_aangifte_pdf(REGELS, tijdvak="01-10-2026 t/m 31-12-2026"), "één maand"),
                        (_aangifte_pdf([r.replace("€ 412", "€ 413") for r in REGELS]), "tellen niet op")]:
        with pytest.raises(aangifte.AangifteFout, match=tekst):
            aangifte.lees_pdf(data)

    def upload(data):
        r = klant.post("/administratie/aangifte/pdf", headers=FORM, files={"bestand": ("aangifte.pdf", data, "application/pdf")}, follow_redirects=False)
        return urllib.parse.unquote_plus(r.headers["location"])
    assert "niet van Neighbour" in upload(_aangifte_pdf(REGELS, naam="Ander Bedrijf B.V."))
    with _c() as c:
        goed = {r: dict(v) for r, v in a["cijfers"].items()}
        goed["4a"], goed["4b"] = goed["4b"], goed["4a"]
        aangifte.indienen(c, 2026, 11, goed)  # Buurmanitor had 4b
    waar = upload(_aangifte_pdf(REGELS))
    assert waar.startswith("/administratie/aangifte/2026/11?") and "4a: btw 24 in plaats van 0" in waar and "4b: omzet 0 in plaats van 116" in waar
    assert "Alle bedragen kloppen" in upload(_aangifte_pdf(REGELS))
    with _c() as c:
        assert aangifte.ingediend(c, 2026, 11)["cijfers"]["4a"] == {"omzet": 116, "btw": 24}
    pagina = klant.get("/administratie/aangifte/2026/11", headers=KOP).text
    assert "Ingediende aangifte (pdf)" in pagina and "123B01" in pagina
    r = klant.get("/administratie/aangifte/2026/11/pdf", headers=KOP)
    assert r.content.startswith(b"%PDF") and klant.get("/administratie/aangifte/2026/9/pdf", headers=KOP).status_code == 404
    assert "Ingediende aangifte inlezen" in klant.get("/administratie", headers=KOP).text
    with _c() as c:
        c.execute("DELETE FROM adm_btw_ingediend")


def test_aangifte_archief(klant, exact):
    """Alle ingediende maanden terugzien; oude pdf's inlezen geeft geen correcties in de volgende aangifte."""
    from app.exact import aangifte, btw  # pylint: disable=import-outside-toplevel
    pad = "/administratie/aangifte/archief"
    with _c() as c:
        c.execute("DELETE FROM btw_petra")
        assert aangifte.archief(c) == []
    assert "nog geen ingediende" in klant.get(pad, headers=KOP).text
    with _c() as c:
        btw.bewaar_petra(c, 2026, {9: {"btw_1a": Decimal(210), "voorbelasting": Decimal(100)}, 12: {"voorbelasting": Decimal(5)}}, "petra.xlsx")
        aangifte.indienen(c, 2026, 11, {"1a": {"omzet": 1000, "btw": 210}, "5b": {"btw": 1500}})
        j = aangifte.archief(c)
        assert [(x["jaar"], [m["maand"] for m in x["maanden"]], x["bekend"]) for x in j] == [(2026, [11, 10, 9], 2)]  # december is nog niet ingediend
        assert j[0]["totalen"] == {"5a": 420, "5b": 1600, "saldo": -1180} and j[0]["maanden"][1]["totalen"] is None
        voor = aangifte.correcties(c, 2026, 12)
    pagina = klant.get(pad, headers=KOP).text
    assert "Niet bewaard" in pagina and "1.290" in pagina and "Petra&#39;s Excel" in pagina and "2 van 3 maanden" in pagina
    assert "is hier niet bewaard" in klant.get("/administratie/aangifte/2026/10", headers=KOP).text
    oud = _aangifte_pdf(REGELS, tijdvak="01-12-2025 t/m 31-12-2025")
    r = klant.post(f"{pad}/pdf", headers=FORM, follow_redirects=False, files=[
        ("bestand", ("dec.pdf", oud, "application/pdf")), ("bestand", ("kapot.pdf", b"geen pdf", "application/pdf")),
        ("bestand", ("okt.pdf", _aangifte_pdf(REGELS, tijdvak="01-10-2026 t/m 31-10-2026"), "application/pdf"))])
    waar = urllib.parse.unquote_plus(r.headers["location"])
    assert "Ingelezen: december 2025, oktober 2026." in waar and "kapot.pdf: Dit bestand kan ik niet" in waar
    with _c() as c:
        assert [x["jaar"] for x in aangifte.archief(c)] == [2026, 2025]
        assert aangifte.correcties(c, 2026, 12) == voor  # de oude maanden komen er niet bij
        assert not c.execute("SELECT archief FROM adm_aangifte WHERE maand = 11").fetchone()["archief"]
    klant.post(f"{pad}/pdf", headers=FORM, files={"bestand": ("nov.pdf", _aangifte_pdf(REGELS), "application/pdf")})
    with _c() as c:
        assert not c.execute("SELECT archief FROM adm_aangifte WHERE maand = 11").fetchone()["archief"]  # de laatste blijft meetellen
    assert klant.get("/administratie/aangifte/2025/12/pdf", headers=KOP).content == oud
    assert "Kies eerst" in klant.post(f"{pad}/pdf", headers=FORM).text
    with _c() as c:
        for t in ("adm_btw_ingediend", "adm_aangifte", "btw_petra"):
            c.execute(f"DELETE FROM {t}")


def test_verkoopfacturen_en_koppelen(klant, exact):
    from app.exact import (  # pylint: disable=import-outside-toplevel
        betalingen,
        debiteuren,
    )
    vandaag = dt.datetime.now(dt.timezone.utc).date()
    ms = lambda d: f"/Date({int(dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc).timestamp() * 1000)})/"
    klant_id = "cccccccc-0000-0000-0000-0000000000c1"
    with _c() as c:
        c.execute("""INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES
                     ('dagboek', '24', '{"Code": "24", "Description": "Zakelijke rekening SNS", "Type": 12, "GLAccountCode": "2299"}'),
                     ('relatie', %s, %s)""", (klant_id, json.dumps({"ID": klant_id, "Code": "500", "Name": "Club X", "Email": "penningmeester@clubx.nl"})))
        for hid, bedrag, dagen, nr in [(1, 250.0, 40, 26700101), (2, 99.0, 5, 26700102), (3, 300.0, -10, 26700103)]:
            c.execute("INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('open_verkoop', %s, %s)", (str(hid), json.dumps({
                "HID": hid, "AccountId": klant_id, "AccountName": "Club X", "Amount": bedrag, "JournalCode": "70", "InvoiceNumber": nr,
                "EntryNumber": nr, "InvoiceDate": ms(vandaag - dt.timedelta(days=dagen + 14)), "DueDate": ms(vandaag - dt.timedelta(days=dagen))})))
        # een losse ontvangst op debiteuren (geen factuur) telt niet mee
        c.execute("""INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('open_verkoop', '9',
                     '{"HID": 9, "AccountName": "Stripe", "Amount": -88.71, "JournalCode": "24"}')""")
        # binnengekomen: 99 (met hetzelfde bedrag als factuur 2) en 120 (deelbetaling, geen factuur met dat bedrag)
        for i, bedrag, oms in [(1, 99, "Club X lezing"), (2, 120, "Club X deel")]:
            c.execute("""INSERT INTO exact_regels (id, entry_id, datum, dagboek, boekstuk, regel, rekening, relatie_naam, omschrijving, bedrag)
                         VALUES (%s, %s, %s, '24', %s, 1, '2299', '', %s, %s)""",
                      (f"00000000-0000-0000-0009-{i:012d}", f"00000000-0000-0000-0010-{i:012d}", vandaag, 26249000 + i, oms, bedrag))
        o = debiteuren.overzicht(c, vandaag)
        assert [f["nummer"] for f in o["facturen"]] == ["26700101", "26700102", "26700103"] and o["totaal"] == Decimal("649.00")
        f1, f2, f3 = o["facturen"]
        assert f1["dagen"] == 40 and f1["groep"] == "31 tot 60 dagen te laat" and f1["email"] == "penningmeester@clubx.nl"
        assert "waarschijnlijk betaald" in f2["betaling"] and f3["groep"] == "niet vervallen"
        onderwerp, tekst = debiteuren.herinnering(f1)
        assert onderwerp == "Herinnering factuur 26700101" and "€ 250,00" in tekst and "—" not in tekst
        b = betalingen.overzicht(c, vandaag - dt.timedelta(days=5))
        assert [r["omschrijving"] for r in b["afletteren"]] == ["Club X lezing"]
        deel = next(r for r in b["ontbreekt"] if r["omschrijving"] == "Club X deel")
        assert [p["HID"] for p in deel["exact_facturen"]] == [2, 1, 3]  # niets met hetzelfde bedrag: op naam, dan kleinste verschil
    pagina = klant.get("/administratie/debiteuren", headers=KOP).text
    assert "Openstaande verkoopfacturen" in pagina and "40 dagen te laat" in pagina and "Herinnering" in pagina
    # de deelbetaling koppelen aan factuur 1
    r = klant.post("/administratie/betaling/00000000-0000-0000-0009-000000000002/exact-factuur", headers=FORM, data={"hid": "1"},
                   follow_redirects=False)
    assert "Gekoppeld aan factuur 26700101" in urllib.parse.unquote_plus(r.headers["location"])
    with _c() as c:
        b = betalingen.overzicht(c, vandaag - dt.timedelta(days=5))
        r = next(x for x in b["afletteren"] if x["omschrijving"] == "Club X deel")
        assert r["hoe"] == "gekozen" and r["deel"]
        assert debiteuren.overzicht(c, vandaag)["facturen"][0]["betaling"] == "door jou gekoppeld aan een ontvangst"
    assert "deelbetaling?" in klant.get("/administratie/betalingen", headers=KOP).text


def test_verkoopfactuur_mollie_en_afschrijven(klant, exact):
    from app.exact import debiteuren  # pylint: disable=import-outside-toplevel
    vandaag = dt.datetime.now(dt.timezone.utc).date()
    ms = lambda d: f"/Date({int(dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc).timestamp() * 1000)})/"
    iv = "cccccccc-0000-0000-0000-0000000000d1"
    with _c() as c:
        c.execute("DELETE FROM adm_debiteur")
        c.execute("DELETE FROM mollie_items")
        for hid, naam, bedrag, nr, kid in [(11, "IV Academy B.V.", 250.0, 26700201, iv), (12, "Jan Jansen", 36.65, 26700202, None)]:
            c.execute("INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('open_verkoop', %s, %s)", (str(hid), json.dumps({
                "HID": hid, "AccountId": kid, "AccountName": naam, "Amount": bedrag, "JournalCode": "70", "InvoiceNumber": nr, "EntryNumber": nr,
                "InvoiceDate": ms(vandaag - dt.timedelta(days=200)), "DueDate": ms(vandaag - dt.timedelta(days=180))})))
        # de regels van factuur 26700201 (omzet 206,61 met 21% btw)
        for regel, (rek, bedrag, code) in enumerate([("1300", 250, ""), ("8000", -206.61, "2"), ("1510", -43.39, "")], 1):
            c.execute("""INSERT INTO exact_regels (id, entry_id, datum, dagboek, boekstuk, regel, rekening, bedrag, btw_code)
                         VALUES (%s, '00000000-0000-0000-0011-000000000001', %s, '70', 26700201, %s, %s, %s, %s)""",
                      (f"00000000-0000-0000-0012-{regel:012d}", vandaag - dt.timedelta(days=200), regel, rek, bedrag, code))
        # een Mollie-betaling voor het boek van Jan Jansen
        c.execute("""INSERT INTO mollie_items (soort, id, moment, bedrag, omschrijving, gegevens) VALUES
                     ('betaling', 'tr_boek1', now() - interval '3 days', 36.65, 'De Keeper-mindset bestelling 26700202',
                      '{"status": "paid", "details": {"consumerName": "J. Jansen"}}')""")
        o = debiteuren.overzicht(c, vandaag)
        jan = next(f for f in o["facturen"] if f["klant"] == "Jan Jansen")
        assert jan["kandidaten"][0]["bron"] == "mollie" and jan["kandidaten"][0]["score"] >= 2
    r = klant.post("/administratie/debiteuren/12/koppelen", headers=FORM, data={"bron": "mollie", "ref": "tr_boek1"}, follow_redirects=False)
    assert "gekoppeld aan Mollie-betaling tr_boek1" in urllib.parse.unquote_plus(r.headers["location"])
    with _c() as c:
        o = debiteuren.overzicht(c, vandaag)
        assert [f["klant"] for f in o["facturen"]] == ["IV Academy B.V."] and o["afgedaan"][0]["klant"] == "Jan Jansen"
        assert o["totaal"] == Decimal("250.00")
        v, probleem = debiteuren.afschrijf_voorstel(c, 11, reden="failliet")
        assert "Kies de rekening" in probleem
        v, probleem = debiteuren.afschrijf_voorstel(c, 11, "45300", True, "failliet")
        assert not probleem and [(r["code"], r["grondslag"], r["btw"]) for r in v["regels"]] == [("2", Decimal("206.61"), Decimal("43.39"))]
    assert "Dit gebeurt er in Exact als je akkoord geeft" in klant.get("/administratie/debiteuren/11/afschrijven?rekening=45300", headers=KOP).text
    r = klant.post("/administratie/debiteuren/11/afschrijven", headers=FORM, data={"rekening": "45300", "met_btw": "1", "reden": "failliet"},
                   follow_redirects=False)
    assert "Afgeschreven: creditnota boekstuk" in urllib.parse.unquote_plus(r.headers["location"]), r.headers["location"]
    pad, body = exact.posts[-1]
    assert pad == "salesentry/SalesEntries" and body["Type"] == 21 and body["Customer"] == iv and body["YourRef"] == "Afboeking 26700201"
    assert body["SalesEntryLines"] == [{"GLAccount": REK["45300"], "AmountFC": -206.61, "VATCode": "2", "VATAmountFC": -43.39,
                                        "Description": "Oninbaar: factuur 26700201 (failliet)"}]
    with _c() as c:
        o = debiteuren.overzicht(c, vandaag)
        assert not o["facturen"] and {f["afgehandeld"]["status"] for f in o["afgedaan"]} == {"oninbaar", "betaald"}
        assert "al afgeschreven" in debiteuren.afschrijven(c, 11, "45300", True, "failliet")
    r = klant.post("/administratie/debiteuren/11/terug", headers=FORM, follow_redirects=False)
    assert "draai je in Exact terug" in urllib.parse.unquote_plus(r.headers["location"])
    assert "Gekoppeld of afgeschreven" in klant.get("/administratie/debiteuren", headers=KOP).text


def test_kandidaten_mollie_en_bank_door_elkaar():
    from app.exact import debiteuren  # pylint: disable=import-outside-toplevel
    f = {"klant": "Jan Jansen", "nummer": "26700300", "open": Decimal("36.65")}
    mollie = [{"id": "tr_1", "bedrag": Decimal("36.65"), "omschrijving": "Boek", "moment": dt.datetime(2026, 12, 1, 23, 30, tzinfo=dt.timezone.utc),
               "gegevens": {"details": {"consumerName": "J. Jansen"}, "metadata": ["x"]}}]
    bank = [{"id": 7, "bedrag": Decimal("36.65"), "datum": dt.date(2026, 11, 30), "relatie_naam": "Jansen", "omschrijving": "26700300"}]
    uit = debiteuren.kandidaten_betaling(f, mollie, bank, set())
    assert [k["bron"] for k in uit] == ["bank", "mollie"] and uit[1]["datum"] == dt.date(2026, 12, 2)
    assert debiteuren.kandidaten_betaling(f, mollie, bank, {"mollie:tr_1", "bank:7"}) == []


def test_verkoopfacturen_verversen(klant, exact, monkeypatch):
    from app.exact import ophalen  # pylint: disable=import-outside-toplevel
    from app.kern import config  # pylint: disable=import-outside-toplevel
    monkeypatch.setattr(config, "MOLLIE_TOKEN", "")
    post = {"AccountName": "IV experts B.V.", "JournalCode": "70", "InvoiceDate": "/Date(1777593600000)/", "DueDate": "/Date(1780185600000)/"}
    in_exact = [{**post, "HID": 21, "Amount": 1815.0, "InvoiceNumber": 25700007, "EntryNumber": 25700007}]
    paden, echt = [], api.alles

    def alles(c, pad, params=None, maximum=200):
        paden.append(pad)
        return [dict(r) for r in in_exact] if "ReceivablesList" in pad else echt(c, pad, params, maximum)
    monkeypatch.setattr(api, "alles", alles)
    monkeypatch.setattr(ophalen, "_sync_lezen", lambda *a: {})
    with _c() as c:
        for hid, bedrag, nr in [(21, 1815.0, 25700007), (22, -17348.38, 26700052), (23, 17348.38, 26700051)]:
            c.execute("INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('open_verkoop', %s, %s)", (str(hid), json.dumps(
                {**post, "HID": hid, "Amount": bedrag, "InvoiceNumber": nr, "EntryNumber": nr})))
    assert "26700051" in klant.get("/administratie/debiteuren", headers=KOP).text

    def ververs():
        r = klant.post("/administratie/debiteuren/verversen", headers=FORM, follow_redirects=False)
        return urllib.parse.unquote_plus(r.headers["location"])
    assert "1 open, 2 niet meer open, 0 nieuw" in ververs()
    assert len(paden) == 1 and not exact.posts  # alleen de verkoopfacturen, en niets geschreven
    tekst = klant.get("/administratie/debiteuren", headers=KOP).text
    assert "25700007" in tekst and "26700051" not in tekst and "Ververs uit Exact" in tekst
    in_exact.clear()
    assert "0 open, 1 niet meer open" in ververs()
    assert "bijgewerkt" in klant.get("/administratie/debiteuren", headers=KOP).text

    def stuk(*a, **k):
        raise api.ExactFout("Exact is even niet bereikbaar")
    monkeypatch.setattr(api, "alles", stuk)
    assert "Verversen lukte niet: Exact is even niet bereikbaar" in ververs()


def test_geen_match_leert(klant, exact):
    from app.exact import (  # pylint: disable=import-outside-toplevel
        betalingen,
        debiteuren,
    )
    vandaag = dt.datetime.now(dt.timezone.utc).date()
    post = {"AccountName": "Erik Soepenberg", "JournalCode": "70", "InvoiceDate": "/Date(1777593600000)/", "DueDate": "/Date(1780185600000)/"}
    with _c() as c:
        c.execute("DELETE FROM mollie_items")
        for hid, naam in [(31, "Erik Soepenberg"), (32, "Erik Soepenberg"), (33, "Ingrid Nannings")]:
            c.execute("INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('open_verkoop', %s, %s)", (str(hid), json.dumps(
                {**post, "HID": hid, "AccountName": naam, "Amount": 47.9, "InvoiceNumber": 26700300 + hid, "EntryNumber": 26700300 + hid})))
        for i, (oms, naam) in enumerate([("Boek", "P. de Vries"), ("Boek", "P. de Vries"), ("Boek 26700332", "P. de Vries"), ("Boek", "E. Soepenberg")], 1):
            c.execute("""INSERT INTO mollie_items (soort, id, moment, bedrag, omschrijving, gegevens) VALUES ('betaling', %s, now(), 47.90, %s, %s)""",
                      (f"tr_{i}", oms, json.dumps({"status": "paid", "details": {"consumerName": naam}})))

    def refs():
        with _c() as c:
            return {f["hid"]: {k["ref"] for k in f["kandidaten"]} for f in debiteuren.overzicht(c, vandaag)["facturen"]}

    def doe(hid, wat, ref=""):
        r = klant.post(f"/administratie/debiteuren/{hid}/{wat}", headers=FORM, data={"bron": "mollie", "ref": ref}, follow_redirects=False)
        return urllib.parse.unquote_plus(r.headers["location"])
    alle = {"tr_1", "tr_2", "tr_3", "tr_4"}
    assert refs() == {31: alle, 32: alle, 33: alle}
    # andere naam dan de klant: geldt voor alle facturen van Erik, behalve waar het factuurnummer in de betaling staat
    assert "ook niet meer voor bij andere facturen van Erik Soepenberg" in doe(31, "geen-match", "tr_1")
    assert refs() == {31: {"tr_4"}, 32: {"tr_3", "tr_4"}, 33: alle}
    # zelfde naam: alleen dit ene paar
    assert "andere facturen" not in doe(31, "geen-match", "tr_4")
    assert refs() == {31: set(), 32: {"tr_3", "tr_4"}, 33: alle}
    tekst = klant.get("/administratie/debiteuren", headers=KOP).text
    assert "Geen match</button>" in tekst and "4 suggesties verborgen" in tekst
    doe(31, "suggesties-terug")
    assert refs() == {31: alle, 32: alle, 33: alle}
    # koppelen leert ook: dezelfde betaler staat daarna bovenaan bij een andere factuur van die klant
    doe(31, "koppelen", "tr_1")
    with _c() as c:
        f = next(x for x in debiteuren.overzicht(c, vandaag)["facturen"] if x["hid"] == 32)
        assert next(k for k in f["kandidaten"] if k["ref"] == "tr_2")["waarom"] == "eerder gekoppeld aan deze klant"
        # een afgewezen bankontvangst: geen 'waarschijnlijk betaald' meer, en ook niet bij Betalingen zonder factuur
        c.execute("DELETE FROM exact_stam WHERE soort = 'open_verkoop' AND sleutel <> '33'")
        c.execute("INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('dagboek', '24', %s)",
                  (json.dumps({"Code": "24", "Description": "SNS", "Type": 12, "GLAccountCode": "2299"}),))
        rid = "00000000-0000-0000-0099-000000000001"
        c.execute("""INSERT INTO exact_regels (id, entry_id, datum, dagboek, boekstuk, regel, rekening, relatie_naam, omschrijving, bedrag)
                     VALUES (%s, %s, %s, '24', 1, 1, '2299', 'Pietersen', 'boek', 47.90)""", (rid, rid, vandaag))
        assert debiteuren.overzicht(c, vandaag)["facturen"][0].get("betaling")
        assert len(betalingen.overzicht(c, vandaag)["afletteren"]) == 1
        debiteuren.afwijzen(c, 33, "bank", rid)
        assert not debiteuren.overzicht(c, vandaag)["facturen"][0].get("betaling")
        o = betalingen.overzicht(c, vandaag)
        assert not o["afletteren"] and not o["ontbreekt"][0]["exact_facturen"]


def test_match_op_ordernummer(klant, exact, monkeypatch):
    from app.exact import debiteuren, mollie  # pylint: disable=import-outside-toplevel
    vandaag = dt.date(2026, 12, 22)
    ms = lambda d: f"/Date({int(dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc).timestamp() * 1000)})/"
    with _c() as c:
        c.execute("DELETE FROM mollie_items")
        for hid, naam, bedrag, oms, dag in [(41, "Ingrid Nannings", 46.9, "2678", dt.date(2026, 3, 16)), (42, "Stijn Carteur", 46.65, "2684", dt.date(2026, 3, 24)),
                                            (43, "Keep it Goal", 66.9, "1356", dt.date(2024, 7, 15)), (44, "Tom Scherder", 46.9, "2724", dt.date(2026, 3, 31))]:
            c.execute("INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('open_verkoop', %s, %s)", (str(hid), json.dumps(
                {"HID": hid, "AccountName": naam, "Amount": bedrag, "JournalCode": "70", "InvoiceNumber": 26700400 + hid, "EntryNumber": hid,
                 "Description": oms, "InvoiceDate": ms(dag), "DueDate": ms(dag)})))
        for i, (oms, bedrag, status, dag, extra) in enumerate([
                ("Order 2677", 46.9, "paid", "2026-03-16", {}), ("Order 2678", 46.9, "paid", "2026-03-16", {}), ("Order 1846", 46.9, "paid", "2025-01-29", {}),
                ("Order 2684", 46.65, "expired", "2026-03-24", {}), ("Order 2724", 46.9, "paid", "2026-03-31", {"amountRefunded": {"value": "46.90"}})], 1):
            c.execute("INSERT INTO mollie_items (soort, id, moment, bedrag, omschrijving, gegevens) VALUES ('betaling', %s, %s, %s, %s, %s)",
                      (f"tr_o{i}", dag + "T12:00:00Z", bedrag, oms, json.dumps({"status": status, **extra})))
        o = debiteuren.overzicht(c, vandaag)
        f = {x["hid"]: x for x in o["facturen"]}
        assert [k["ref"] for k in f[41]["kandidaten"]] == ["tr_o2"] and f[41]["betaling"] == "betaald: order 2678 op 16-03-2026"
        assert not f[42]["kandidaten"] and "verlopen (24-03-2026, € 46,65)" in f[42]["mollie_stand"]
        assert f[43]["mollie_stand"] == "order 1356 niet gevonden in Mollie"
        assert "46,90 terugbetaald" in f[44]["kandidaten"][0]["tekst"] and not f[44]["kandidaten"][0]["zeker"] and o["zeker"] == 1
    assert "Koppel deze</button>" in klant.get("/administratie/debiteuren", headers=KOP).text
    r = klant.post("/administratie/debiteuren/koppel-zekere", headers=FORM, follow_redirects=False)
    assert "1 factuur gekoppeld op ordernummer" in urllib.parse.unquote_plus(r.headers["location"])
    # oudere betalingen: een keer ophalen, daarna alleen als er nog verder terug moet
    vraag = []

    def betalingen_(tot):
        vraag.append(tot.date())
        yield {"id": "tr_oud", "createdAt": "2024-07-15T10:00:00+00:00", "amount": {"value": "66.90"}, "description": "Order 1356", "status": "paid"}
    monkeypatch.setattr(mollie, "_betalingen", betalingen_)
    monkeypatch.setattr(mollie, "_uitbetalingen", lambda tot: iter([]))
    with _c() as c:
        c.execute("DELETE FROM exact_sync WHERE bron LIKE 'mollie_historie%'")
        assert mollie.historie(c, dt.date(2024, 6, 15)) == 1 and mollie.historie(c, dt.date(2024, 9, 1)) == 0
        assert mollie.historie(c, dt.date(2024, 5, 1)) == 0 and vraag == [dt.date(2024, 6, 15), dt.date(2024, 5, 1)]
        f = next(x for x in debiteuren.overzicht(c, vandaag)["facturen"] if x["hid"] == 43)
        assert f["kandidaten"][0]["zeker"] and f["betaling"].startswith("betaald: order 1356")
        c.execute("DELETE FROM exact_sync WHERE bron LIKE 'mollie_historie%'")


def test_order_geannuleerd_neemt_rekeningen_van_factuur_over(klant, exact):
    from app.exact import debiteuren  # pylint: disable=import-outside-toplevel
    iv = "cccccccc-0000-0000-0000-0000000000d2"
    dag = dt.date(2026, 3, 16)
    with _c() as c:
        # 9% inclusief, zoals in de administratie; boek op 8000 en verzendkosten op 8010
        c.execute("INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('btwcode', '93', %s)", (json.dumps(
            {"ID": "v93", "Code": "93", "Description": "BTW 9% inclusief", "Percentage": 0.09, "VATTransactionType": "S", "Type": "I"}),))
        c.execute("INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('rekening', '8010', %s)", (json.dumps(
            {"ID": "8010aaaa-0000-0000-0000-000000000001", "Code": "8010", "Description": "Omzet overig", "Type": 110, "BalanceType": "W"}),))
        c.execute("INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('open_verkoop', '51', %s)", (json.dumps(
            {"HID": 51, "AccountId": iv, "AccountName": "Ingrid Nannings", "Amount": 46.9, "JournalCode": "70", "InvoiceNumber": 26700026,
             "EntryNumber": 26700026, "Description": "2678", "InvoiceDate": "/Date(1773619200000)/", "DueDate": "/Date(1774310400000)/"}),))
        for regel, (rek, bedrag, code) in enumerate([("1300", 46.9, ""), ("8000", -36.65, "93"), ("8010", -6.38, "93"), ("1510", -3.87, "93")], 1):
            c.execute("""INSERT INTO exact_regels (id, entry_id, datum, dagboek, boekstuk, regel, rekening, bedrag, btw_code)
                         VALUES (%s, '00000000-0000-0000-0051-000000000001', %s, '70', 26700026, %s, %s, %s, %s)""",
                      (f"00000000-0000-0000-0052-{regel:012d}", dag, regel, rek, bedrag, code))
        assert debiteuren.afschrijf_voorstel(c, 51, soort="")[0]["soort_afboeking"] == "geannuleerd"  # webwinkelorder
        assert debiteuren.afschrijf_voorstel(c, 51, soort="onterecht")[0]["omschrijving"] == "Creditering onterechte factuur 26700026"
        assert debiteuren.afschrijf_voorstel(c, 51, soort="oninbaar", rekening="45300")[0]["regels"][0]["rekening"] == "45300"
    tekst = klant.get("/administratie/debiteuren/51/afschrijven", headers=KOP).text
    assert "Order geannuleerd: factuur 26700026" in tekst and "8010 Omzet overig" in tekst and 'name="rekening"><' not in tekst.replace("\n", "")
    r = klant.post("/administratie/debiteuren/51/afschrijven", headers=FORM, data={"soort": "geannuleerd", "met_btw": "0", "reden": ""}, follow_redirects=False)
    assert "Afgeschreven: creditnota boekstuk" in urllib.parse.unquote_plus(r.headers["location"]), r.headers["location"]
    _pad, body = exact.posts[-1]
    assert body["Type"] == 21 and body["YourRef"] == "Afboeking 26700026" and body["Description"] == "Order geannuleerd: factuur 26700026"
    assert [(x["AmountFC"], x["VATCode"], x["VATAmountFC"]) for x in body["SalesEntryLines"]] == [(-39.95, "93", -3.3), (-6.95, "93", -0.57)]
    assert len({x["GLAccount"] for x in body["SalesEntryLines"]}) == 2
    assert "order geannuleerd</span>" in klant.get("/administratie/debiteuren", headers=KOP).text


def test_mollie_geld_echt_ontvangen(klant, exact):
    from app.exact import mollie  # pylint: disable=import-outside-toplevel
    nu = dt.datetime.now(dt.timezone.utc)
    uit = {"moment": dt.datetime(2024, 8, 1, 10, tzinfo=dt.timezone.utc), "omschrijving": "19102121.2408.01"}
    assert mollie.geld({"settlementId": "stl_1", "method": "ideal"}, uit) == {"tekst": "uitbetaald op 01-08-2024 (19102121.2408.01), methode ideal", "let_op": False}
    assert mollie.geld({"mode": "test"})["let_op"]
    paypal = mollie.geld({"method": "paypal", "createdAt": "2024-07-15T10:00:00+00:00"})
    assert "op je PayPal-rekening" in paypal["tekst"] and not paypal["let_op"]
    g = mollie.geld({"amountRefunded": {"value": "66.90"}, "settlementId": "stl_1"}, uit)
    assert g["let_op"] and g["tekst"].startswith("€ 66,90 terugbetaald aan de klant, uitbetaald op")
    assert not mollie.geld({"createdAt": nu.isoformat()})["let_op"] and mollie.geld({"createdAt": "2024-07-15T10:00:00+00:00"})["let_op"]
    with _c() as c:
        c.execute("DELETE FROM mollie_items")
        c.execute("INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('open_verkoop', '61', %s)", (json.dumps(
            {"HID": 61, "AccountName": "Keep it Goal", "Amount": 66.9, "JournalCode": "70", "InvoiceNumber": 24700023, "EntryNumber": 24700023,
             "Description": "1356", "InvoiceDate": "/Date(1721001600000)/", "DueDate": "/Date(1721692800000)/"}),))
        c.execute("""INSERT INTO mollie_items (soort, id, moment, bedrag, omschrijving, gegevens) VALUES ('betaling', 'tr_kig', '2024-07-15', 66.90,
                     'Order 1356', '{"status": "paid", "createdAt": "2024-07-15T10:00:00+00:00"}')""")
    klant.post("/administratie/debiteuren/61/koppelen", headers=FORM, data={"bron": "mollie", "ref": "tr_kig"}, follow_redirects=False)
    tekst = klant.get("/administratie/debiteuren", headers=KOP).text
    assert "let op</span>" in tekst and "nog niet uitbetaald door Mollie" in tekst


def test_stripe_uitbetalingen(klant, exact, monkeypatch):
    from app.exact import stripe  # pylint: disable=import-outside-toplevel
    from app.kern import config  # pylint: disable=import-outside-toplevel
    assert "Nog niet gekoppeld" in klant.get("/administratie/stripe", headers=KOP).text
    monkeypatch.setattr(config, "STRIPE_SLEUTEL", "rk_live_test")
    ts = lambda *a: int(dt.datetime(*a, tzinfo=dt.timezone.utc).timestamp())
    gevraagd = []

    def nep(verzoek, timeout):
        assert verzoek.get_method() == "GET"
        url = urllib.parse.urlsplit(verzoek.full_url)
        q = urllib.parse.parse_qs(url.query)
        gevraagd.append(url.path)
        if url.path == "/v1/payouts":
            return json.dumps({"has_more": False, "data": [
                {"id": "po_1", "amount": 8871, "currency": "eur", "arrival_date": ts(2026, 11, 19), "status": "paid", "automatic": True},
                {"id": "po_2", "amount": 8871, "currency": "eur", "arrival_date": ts(2026, 11, 20), "status": "paid", "automatic": True}]}).encode()
        po = q["payout"][0]
        eerste = "starting_after" not in q
        if po == "po_1" and eerste:  # twee pagina's
            return json.dumps({"has_more": True, "data": [{"id": "txn_p", "type": "payout", "amount": -8871, "created": ts(2026, 11, 19)}]}).encode()
        return json.dumps({"has_more": False, "data": [{"id": f"txn_{po}", "type": "charge", "amount": 9000, "fee": 129, "net": 8871, "created": ts(2026, 11, 12, 10),
                           "source": {"object": "charge", "description": "Order or_77" if po == "po_1" else "Keeperscongres", "metadata": {},
                                      "billing_details": {"name": "Piet Paal", "email": "piet@voorbeeld.nl"}}}]}).encode()
    monkeypatch.setattr(stripe, "_open", nep)
    orders = [{"order_id": "or_77", "besteld": dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc), "totaal_cent": 9000, "aantal": 1, "tickettypes": {"Vroegboek": 1},
               "evenement": "Keeperscongres", "status": "completed"},
              {"order_id": "or_88", "besteld": dt.datetime(2026, 11, 12, 10, 3, tzinfo=dt.timezone.utc), "totaal_cent": 9000, "aantal": 2, "tickettypes": {},
               "evenement": "Keeperscongres", "status": "completed"}]
    monkeypatch.setattr(stripe, "tickettailor", lambda: orders)
    with _c() as c:
        c.execute("DELETE FROM stripe_uitbetaling")
        c.execute("INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('dagboek', '24', %s)", (json.dumps({"Code": "24", "Type": 12, "GLAccountCode": "2299"}),))
        for i, dag in enumerate((19, 20)):
            rid = f"00000000-0000-0000-0077-00000000000{i}"
            c.execute("""INSERT INTO exact_regels (id, entry_id, datum, dagboek, boekstuk, regel, rekening, rekening_naam, omschrijving, bedrag)
                         VALUES (%s, %s, %s, '24', %s, 1, '1300', 'Debiteuren', 'Stripe Technology Europe Ltd', -88.71)""", (rid, rid, dt.date(2026, 11, dag), 26240481 + i))
    r = klant.post("/administratie/stripe/verversen", headers=FORM, follow_redirects=False)
    assert "2 uitbetalingen nieuw" in urllib.parse.unquote_plus(r.headers["location"])
    with _c() as c:
        o = {u["id"]: u for u in stripe.overzicht(c)}
        assert o["po_1"]["bank"]["boekstuk"] == 26240481 and o["po_2"]["bank"]["boekstuk"] == 26240482  # zelfde bedrag: op datum
        assert len(o["po_1"]["regels"]) == 1 and o["po_1"]["kosten"] == Decimal("1.29")
        assert o["po_1"]["regels"][0]["order"]["order_id"] == "or_77" and o["po_2"]["regels"][0]["order"]["order_id"] == "or_88"
        assert "piet@" not in json.dumps(o["po_1"]["regels"], default=str)
        gevraagd.clear()
        assert stripe.ophalen(c) == "0 uitbetalingen nieuw" and gevraagd == ["/v1/payouts"]  # complete uitbetalingen niet opnieuw
    tekst = klant.get("/administratie/stripe", headers=KOP).text
    assert "Piet Paal" in tekst and "26240482" in tekst and "Keeperscongres: 2 kaarten" in tekst
    with _c() as c:
        c.execute("DELETE FROM stripe_uitbetaling")


def test_stripe_boeken(klant, exact, monkeypatch):
    """De verkoop in een Stripe-storting boeken: omzet met 21% btw, kosten apart, totaal gelijk aan de storting."""
    import base64  # pylint: disable=import-outside-toplevel
    import io

    from pypdf import PdfReader  # pylint: disable=import-outside-toplevel

    from app.exact import ophalen, stripe, stripe_boeken  # pylint: disable=import-outside-toplevel
    monkeypatch.setattr(stripe, "tickettailor", lambda: [
        {"order_id": "or_89241023", "besteld": dt.datetime(2026, 12, 15, 9, tzinfo=dt.timezone.utc), "totaal_cent": 5900, "aantal": 1, "tickettypes": {},
         "evenement": "Keeperscongres (2027)", "status": "completed"}])
    monkeypatch.setattr(ophalen, "stamgegevens", lambda c, s=None: {})
    stripe_id = "aaaaaaaa-0000-0000-0000-000000000410"

    def regel(dag, bruto, kosten, naam, oms="", soort="betaling"):
        return {"id": "t", "soort": soort, "moment": dt.datetime.combine(dag, dt.time(9), dt.timezone.utc).isoformat(), "bruto": bruto, "kosten": kosten,
                "netto": str(Decimal(bruto) - Decimal(kosten)), "naam": naam, "omschrijving": oms, "verwijzing": ""}
    d = dt.date
    with _c() as c:
        c.execute("DELETE FROM stripe_uitbetaling")
        c.execute("INSERT INTO adm_btw_ingediend (jaar, maand) VALUES (2026, 10)")
        for uid, aankomst, bedrag, regels in [
                ("po_dec", d(2026, 12, 18), "58.71", [regel(d(2026, 12, 15), "59.00", "0.29", "Harm (H.) Zeinstra", "or_89241023")]),
                ("po_nov", d(2026, 11, 5), "118.61", [regel(d(2026, 11, 2), "118.90", "0.29", "Yorik")]),
                ("po_okt", d(2026, 10, 16), "88.71", [regel(d(2026, 10, 13), "89.00", "0.29", "Meike")]),
                ("po_raar", d(2026, 12, 19), "10.00", [regel(d(2026, 12, 16), "10.00", "0.00", "", soort="correctie")])]:
            c.execute("INSERT INTO stripe_uitbetaling (id, aankomst, bedrag, status, regels, compleet) VALUES (%s, %s, %s, 'paid', %s, true)",
                      (uid, aankomst, bedrag, json.dumps(regels)))
        o = {u["id"]: u for u in stripe_boeken.verrijk(c, stripe.overzicht(c))}
        assert "relatie Stripe staat niet" in o["po_dec"]["boek_fout"]
        c.execute("INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('relatie', %s, %s)", (stripe_id, json.dumps({"ID": stripe_id, "Code": " 410", "Name": "Stripe"})))
        # Petra boekte november al: omzet en kosten met btw
        for i, (rek, bedrag, btw) in enumerate([("1300", 118.61, 0), ("8000", -98.26, -20.64), ("8000", 0.24, 0.05), ("1510", -20.59, 0)]):
            c.execute("""INSERT INTO exact_regels (id, entry_id, datum, dagboek, boekstuk, regel, rekening, relatie_naam, bedrag, btw_bedrag)
                         VALUES (%s, '00000000-0000-0000-0008-000000000001', '2026-11-05', '70', 26700086, %s, %s, 'Stripe', %s, %s)""",
                      (f"00000000-0000-0000-0088-00000000000{i}", i, rek, bedrag, btw))
        o = {u["id"]: u for u in stripe_boeken.verrijk(c, stripe.overzicht(c))}
    assert o["po_nov"]["verkoop"] == 26700086 and "al ingediend" in o["po_okt"]["boek_fout"] and "correctie" in o["po_raar"]["boek_fout"]
    v = o["po_dec"]["boeking"]
    assert v["datum"] == "2026-12-15" and v["totaal"] == Decimal("58.71") and v["btw_totaal"] == Decimal("10.24")
    pagina = klant.get("/administratie/stripe", headers=KOP).text
    assert pagina.count("Akkoord: boeken in Exact") == 1 and "26700086" in pagina and "Congres 89241023 Harm" in pagina
    pdf = klant.get("/administratie/stripe/po_dec/specificatie", headers=KOP).content
    tekst = PdfReader(io.BytesIO(pdf)).pages[0].extract_text()
    assert "Harm (H.) Zeinstra" in tekst and "89241023" in tekst and "geen factuur" in tekst and "€ 58,71" in tekst
    assert klant.get("/administratie/stripe/po_okt/specificatie", headers=KOP).status_code == 404

    def boek(uid="po_dec"):
        r = klant.post(f"/administratie/stripe/{uid}/boeken", headers=FORM, follow_redirects=False)
        return urllib.parse.unquote_plus(r.headers["location"])
    # verbinding weg: niet stil opnieuw, wel een melding; daarna nog eens zonder tweede document
    exact.onzeker = True
    assert "Niet geboekt" in boek() and "Kijk in Exact" in urllib.parse.unquote_plus(boek())
    exact.onzeker = False
    assert "melding=Geboekt in Exact" in boek()
    assert [p for p, _ in exact.posts].count("documents/Documents") == 1
    body = exact.posts[-1][1]
    assert exact.posts[-1][0] == "salesentry/SalesEntries" and body["Customer"] == stripe_id and body["YourRef"] == "po_dec" and body["EntryDate"].startswith("2026-12-15")
    assert [(r["AmountFC"], r["VATCode"], r.get("VATAmountFC")) for r in body["SalesEntryLines"]] == [(59.0, "4", 10.24), (-0.29, "0", None)]
    bijlage = next(b for p, b in exact.posts if p == "documents/DocumentAttachments")
    assert base64.b64decode(bijlage["Attachment"]).startswith(b"%PDF")
    n = len(exact.posts)
    assert "al geboekt" in boek() and len(exact.posts) == n  # niet twee keer
    assert "verkoop geboekt" in klant.get("/administratie/stripe", headers=KOP).text
    assert "Niet geboekt" in boek("po_okt") and "Niet geboekt" in boek("po_onbekend") and len(exact.posts) == n
    with _c() as c:
        c.execute("DELETE FROM stripe_uitbetaling")


def test_stripe_boeken_bij_kaartje(klant, exact, monkeypatch):
    """Boeken bij het kaartje: 9% btw, maar alleen bij nieuwe bestellingen en alleen als zeker is wat ze kostten."""
    from app.exact import stripe_boeken  # pylint: disable=import-outside-toplevel
    from app.exact import voorstel as vs  # pylint: disable=import-outside-toplevel
    nieuw, oud = dt.datetime(2027, 1, 5, 9, tzinfo=dt.timezone.utc), dt.datetime(2026, 12, 30, 18, 43, tzinfo=dt.timezone.utc)
    rel = "aaaaaaaa-0000-0000-0000-000000000410"
    with _c() as c:
        c.execute("INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('relatie', %s, %s)", (rel, json.dumps({"ID": rel, "Code": "410", "Name": "Stripe"})))
        assert stripe_boeken.boekrekening(c, vs.Gegevens(c)) == ""
        for i, (rek, oms) in enumerate((("80100", "Verzendkosten webwinkel"), ("80200", "Omzet boeken"))):
            c.execute("INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('rekening', %s, %s)", (rek, json.dumps(
                {"ID": f"0000000{i}-0000-0000-0000-0000000000b1", "Code": rek, "Description": oms, "Type": 110, "BalanceType": "W"})))
        for i, rek in enumerate(("80100", "80100", "80200")):
            rid = f"00000000-0000-0000-0066-00000000000{i}"
            c.execute("""INSERT INTO exact_regels (id, entry_id, datum, dagboek, boekstuk, regel, rekening, bedrag, btw_code)
                         VALUES (%s, %s, current_date, '70', %s, 1, %s, -10, '1')""", (rid, rid, 900 + i, rek))
        gg = vs.Gegevens(c)
        rek = stripe_boeken.boekrekening(c, gg)
    assert rek == "80200"

    def doe(besteld, boeken, bruto="118.90", soort="betaling", zonder=False):
        order = None if zonder else {"order_id": "or_9", "besteld": besteld, "totaal_cent": 11890, "boeken": boeken}
        r = {"soort": soort, "moment": besteld.isoformat(), "bruto": bruto, "kosten": "0.29", "naam": "An", "omschrijving": "", "verwijzing": "", "order": order}
        return stripe_boeken.voorstel(gg, {"id": "po_9", "valuta": "EUR", "status": "paid", "bedrag": Decimal(bruto) - Decimal("0.29"), "aankomst": besteld.date(), "regels": [r]}, rek)
    v, fout = doe(nieuw, {"aantal": 2, "cent": 2990, "klopt": True})
    assert not fout and [(r["rekening"], r["tarief"], r["grondslag"] + r["btw"], r["btw"]) for r in v["regels"]] == [
        ("80040", 21, Decimal("89.00"), Decimal("15.45")), ("80200", 9, Decimal("29.90"), Decimal("2.47")), ("55400", 0, Decimal("-0.29"), 0)]
    assert v["btw_totaal"] == Decimal("17.92") and v["totaal"] == Decimal("118.61") and v["regels"][1]["omschrijving"].startswith("Boeken")
    assert stripe_boeken.specificatie({"id": "po_9", "aankomst": nieuw.date(), "bedrag": v["totaal"], "regels": []}, v).count(b"21%: \x80 15,45 en 9%: \x80 2,47") == 1
    # van voor de omzetting: alles 21%, want dat staat op de factuur
    v, _ = doe(oud, {"aantal": 2, "cent": 2990, "klopt": True})
    assert v["btw_totaal"] == Decimal("20.64") and [r["tarief"] for r in v["regels"]] == [21, 0]
    assert doe(nieuw, {"aantal": 0, "cent": 0, "klopt": True})[0]["btw_totaal"] == Decimal("20.64")
    assert "nog niet helemaal opgehaald" in doe(nieuw, None)[1] and "korting of toeslag" in doe(nieuw, {"aantal": 1, "cent": 1995, "klopt": False})[1]
    assert "korting of toeslag" in doe(nieuw, {"aantal": 1, "cent": 1995, "klopt": True}, bruto="100.00")[1]
    assert doe(nieuw, None, zonder=True)[0]["regels"][0]["zonder_order"]


def test_boeken_in_bestelling():
    import importlib.util  # pylint: disable=import-outside-toplevel
    import re
    # de werkruimte ZEROHERO leest bij het laden zijn eigen omgeving: hier alleen de pure functie
    bron = (__import__("pathlib").Path(importlib.util.find_spec("app").submodule_search_locations[0]) / "zerohero" / "tickettailor.py").read_text()
    ruimte = {"re": re}
    exec(bron[bron.index("BOEK = "):bron.index("\n\n\ndef actief")] + "\n" + bron[bron.index("def boeken("):bron.index("def _rij(")], ruimte)  # noqa: S102
    regel = lambda naam, n, totaal, **k: {"description": naam, "quantity": n, "total": totaal} | k
    kaart = regel("ZEROHERO Keeperscongres 2027", 1, 8900, type="ticket")
    o = {"total": 11890, "line_items": [kaart, regel("Keepersboek ZEROHERO", 1, 1995), regel('Boek "De Keeper-mindset"', 1, 995)]}
    assert ruimte["boeken"](o) == {"aantal": 2, "cent": 2990, "klopt": True}
    assert ruimte["boeken"](o | {"total": 10000})["klopt"] is False and ruimte["boeken"]({"total": 0})["klopt"] is False
    assert ruimte["boeken"]({"total": 17800, "line_items": [regel("Vroegboek", 1, 8900), regel("Keeperscongres met boek", 1, 8900)]}) == {"aantal": 0, "cent": 0, "klopt": True}
    assert ruimte["boeken"]({"total": 3990, "line_items": [{"description": "Add-on: Keepersboek ZEROHERO", "quantity": 2, "value": 1995}]}) == {"aantal": 2, "cent": 3990, "klopt": True}


def test_stripe_ontbrekend_recht(monkeypatch):
    import io  # pylint: disable=import-outside-toplevel

    from app.exact import stripe  # pylint: disable=import-outside-toplevel
    from app.kern import config  # pylint: disable=import-outside-toplevel
    monkeypatch.setattr(config, "STRIPE_SLEUTEL", "rk_live_geheim")
    mag = {"bron": False, "payouts": False}

    def nep(verzoek, timeout):
        def weiger(recht):
            tekst = f"The provided key 'rk_live_****heim' does not have the required permissions. Having the '{recht}' permission would allow this request to continue."
            raise urllib.error.HTTPError(verzoek.full_url, 403, "x", {}, io.BytesIO(json.dumps({"error": {"message": tekst}}).encode()))
        if "/payouts" in verzoek.full_url and not mag["payouts"]:
            weiger("rak_payout_read")
        if "expand" in verzoek.full_url:
            weiger("rak_balance_transaction_source_read")
        if "/charges/ch_1" in verzoek.full_url:
            return json.dumps({"id": "ch_1", "description": "Kaart", "billing_details": {"name": "Piet Paal"}}).encode()
        return json.dumps({"has_more": False, "data": [{"id": "txn_1", "type": "charge", "amount": 100, "fee": 1, "net": 99, "created": 1, "source": "ch_1"}]}).encode()
    monkeypatch.setattr(stripe, "_open", nep)
    with pytest.raises(stripe.GeenRecht) as e:
        stripe._lees("/payouts")  # pylint: disable=protected-access
    assert "Read) op Payouts." in str(e.value) and "heim" not in str(e.value)
    assert stripe.regel(stripe._mutaties("po_1")[0])["naam"] == "Piet Paal"  # pylint: disable=protected-access
    assert "gevraagd: /payouts" in stripe.recht_melding("", "/payouts")


def test_menu(klant, exact):
    """Het menu staat op elke pagina van Administratie, met het juiste onderdeel actief en tellers voor wat er te doen is."""
    from app.exact import menu, stukken  # pylint: disable=import-outside-toplevel
    with _c() as c:
        sid, _ = stukken.toevoegen(c, "upload", "bon.pdf", "application/pdf", b"%PDF-1.4 menu")
        c.execute("UPDATE adm_stukken SET status = 'vraag' WHERE id = %s", (sid,))
    assert menu.tellers()["stukken"] == 1 and menu.tellers()["declaraties"] == 0
    for pad, naam in [("", "Overzicht"), ("/stukken", "Stukken"), (f"/stuk/{sid}", "Stukken"), ("/betalingen", "Betalingen"), ("/declaraties", "Declaraties"), ("/lonen", "Lonen"), ("/facturen", "Factureren"),
                      ("/debiteuren", "Verkoop"), ("/stripe", "Stripe"), ("/aangifte/2026/11", "Btw-aangifte"), ("/btw/2026/11", "Btw-aangifte"),
                      ("/toewijzing", "Regels")]:
        r = klant.get("/administratie" + pad, headers=KOP)
        assert r.status_code == 200, pad
        actief = r.text.split('aria-current="page">')
        assert r.text.count('class="admmenu"') == 1 and f"<span>{naam}</span>" in r.text.split('class="actief" aria-current="page">')[1][:400], (pad, len(actief))
    assert 'class="admmenu"' not in klant.get("/gezondheid", headers=KOP).text


def test_betalen(klant, exact):
    """De QR-code voor de bankapp, en de controles vooraf: IBAN, afwijkend nummer, al betaald, incasso."""
    from app.exact import betalen, stukken, verwerken  # pylint: disable=import-outside-toplevel
    goed = "NL91ABNA0417164300"
    assert betalen.iban_goed("nl91 abna 0417 1643 00") and betalen.iban_goed("BE68539007547034")
    assert not any(betalen.iban_goed(x) for x in ("NL91ABNA0417164301", "NL91ABNA041716430", "", "NL00BANK0123456789"))
    regels = betalen.epc("KPN\nB.V.", goed, Decimal("121"), "Factuur F-1").split("\n")
    assert regels == ["BCD", "002", "1", "SCT", "", "KPN B.V.", goed, "EUR121.00", "", "", "Factuur F-1"]
    assert betalen.epc("X", goed, Decimal("1"), "RF18 5390 0754 7034").split("\n")[-2:] == ["RF18539007547034", ""]
    vandaag = dt.date.today()
    with _c() as c:
        sid, _ = stukken.toevoegen(c, "upload", "kpn.xml", "application/xml", ubl_factuur("F-BET").replace(b"NL00BANK0123456789", goed.encode()))
        verwerken.uitlezen_en_voorstellen(c, sid)
        s = _stuk(c, sid)
        assert s["gelezen"]["tegenpartij"]["iban"] == goed, s["gelezen"]
        b = betalen.scherm(c, sid)
        assert not b["stop"] and not b["let_op"] and b["bekend"] == "nieuw" and b["omschrijving"] == "1234 5678 9012 3456" and b["kenmerk"] and "<svg" in b["qr"]
        assert not betalen.kan(dict(s, prive_betaald=True)) and not betalen.kan(dict(s, ref="bank:x")) and not betalen.kan(dict(s, gelezen=dict(s["gelezen"], creditnota=True)))
    assert "Betalen met je bankapp" in klant.get(f"/administratie/stuk/{sid}", headers=KOP).text
    r = klant.get(f"/administratie/stuk/{sid}/betalen", headers=KOP)
    assert "NL91 ABNA 0417 1643 00" in r.text and "Ik heb het nagekeken" not in r.text and r.headers["cache-control"] == "no-store"
    exact.rekeningen = [{"ID": "x", "BankAccount": "NL20INGB0001234567"}]
    r = klant.get(f"/administratie/stuk/{sid}/betalen", headers=KOP)
    assert "ander rekeningnummer dan in Exact" in r.text and "Ik heb het nagekeken" in r.text
    exact.rekeningen = [{"ID": "x", "BankAccount": goed}]
    with _c() as c:
        assert betalen.scherm(c, sid)["bekend"] == "bekend"
        stukken.log(c, sid, "relatie KPN aangevuld in Exact: IBAN", "scherm", iban=True)
        assert betalen.scherm(c, sid)["bekend"] == "nieuw"  # dat nummer kwam uit deze factuur zelf
        c.execute("""INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES
            ('dagboek', '24', '{"Code": "24", "Description": "SNS", "Type": 12, "GLAccountCode": "11004"}')""")
        for n, (dag, oms, bedrag) in enumerate([(vandaag - dt.timedelta(days=400), "KPN B.V. RCUR 123", -50), (vandaag + dt.timedelta(days=1), "KPN B.V. F-BET", -121)]):
            c.execute("""INSERT INTO exact_regels (id, entry_id, datum, dagboek, boekstuk, regel, rekening, omschrijving, bedrag)
                         VALUES (%s, %s, %s, '24', 1, 1, '11004', %s, %s)""", (f"00000000-0000-0000-0044-{n:012d}", f"00000000-0000-0000-0043-{n:012d}", dag, oms, bedrag))
        tekst = " ".join(betalen.scherm(c, sid)["let_op"])
        assert "lijkt al betaald" in tekst and "schreef eerder automatisch af" in tekst
        c.execute("""UPDATE adm_stukken SET gelezen = jsonb_set(gelezen, '{tegenpartij,iban}', '"NL91ABNA0417164301"') WHERE id = %s""", (sid,))
        b = betalen.scherm(c, sid)
        assert "controlegetal" in b["stop"][0] and not b["qr"]
    klant.post(f"/administratie/stuk/{sid}/betalen", headers=FORM, data={"gedaan": "1"})
    with _c() as c:
        assert not betalen.te_betalen(c, _stuk(c, sid))  # de bank laat zien dat hij betaald is
        c.execute("DELETE FROM exact_regels")
        assert betalen.te_betalen(c, _stuk(c, sid))
    assert "overgemaakt</span> gemeld" in klant.get(f"/administratie/stuk/{sid}", headers=KOP).text
    klant.post(f"/administratie/stuk/{sid}/betalen", headers=FORM, data={"gedaan": "0"})
    with _c() as c:
        assert _stuk(c, sid)["overgemaakt"] is None


def test_betalen_qr_leesbaar():
    """De code is echt te scannen (alleen als opencv er is)."""
    cv2, numpy = pytest.importorskip("cv2"), pytest.importorskip("numpy")
    import io  # pylint: disable=import-outside-toplevel

    import segno  # pylint: disable=import-outside-toplevel

    from app.exact import betalen  # pylint: disable=import-outside-toplevel
    inhoud = betalen.epc("Café Zoë & Zn.", "NL91ABNA0417164300", Decimal("1234.50"), "Factuur 2026-0001")
    b = io.BytesIO()
    segno.make(inhoud, error="m", micro=False, encoding="utf-8").save(b, kind="png", scale=8, border=4)
    beeld = cv2.imdecode(numpy.frombuffer(b.getvalue(), numpy.uint8), cv2.IMREAD_GRAYSCALE)
    assert cv2.QRCodeDetector().detectAndDecode(beeld)[0] == inhoud


def test_autos_berekening():
    """Dezelfde uitkomst als Petra's tabblad (naar dagen), en de regels van de Belastingdienst: 1,5%, het maximum en de kilometers."""
    from app.exact import autos  # pylint: disable=import-outside-toplevel

    def auto(**k):
        return {"waarde": Decimal(75441), "soort": "lease", "btw_aanschaf": Decimal(0), "van": dt.date(2024, 2, 6), "tot": None, "manier": "forfait",
                "km_totaal": None, "km_prive": None, "btw_kosten": None, "bijdrage": Decimal(0)} | k
    r = autos.bereken(auto(), 2024)
    assert (r["btw"], r["dagen"], r["omzet"]) == (1836, 330, 0)  # Petra over 2024
    assert autos.bereken(auto(waarde=Decimal(41104), van=dt.date(2020, 1, 1), tot=dt.date(2024, 2, 5)), 2024)["btw"] == 109  # Petra: Mercedes
    assert autos.bereken(auto(), 2026)["btw"] == 2036 and autos.bereken(auto(), 2023)["btw"] == 0
    assert autos.bereken(auto(van=dt.date(2022, 5, 1)), 2026)["percentage"] == Decimal("2.7")
    assert autos.bereken(auto(van=dt.date(2021, 5, 1)), 2026)["btw"] == 1131  # later dan vier jaar: 1,5%
    assert autos.bereken(auto(soort="marge"), 2026)["percentage"] == Decimal("1.5")
    # voorbeeld van de Belastingdienst: 2,7% van 75.000 is 2.025, verlaagd tot 1.365
    r = autos.bereken(auto(waarde=Decimal(75000), btw_kosten=Decimal(1365)), 2026)
    assert r["btw"] == 1365 and "verlaagd" in r["uitleg"]
    r = autos.bereken(auto(soort="koop", btw_aanschaf=Decimal(5000), btw_kosten=Decimal(500)), 2026)
    assert r["btw"] == 1500
    r = autos.bereken(auto(manier="werkelijk", km_totaal=30000, km_prive=6000, btw_kosten=Decimal(3200)), 2026)
    assert r["btw"] == 640 and r["omzet"] == Decimal("3047.62")
    assert len(autos.bereken(auto(manier="werkelijk"), 2026)["mist"]) == 2 and autos.bereken(auto(waarde=None), 2026)["mist"]
    assert autos.bereken(auto(manier="geen"), 2026)["btw"] == 0 and autos.bereken(auto(bijdrage=Decimal(12100)), 2026)["let_op"][0].startswith("De btw over")
    assert [autos.netjes(autos.kenteken(x)) for x in ("x-891-tx", "S921JH", "12abcd", "GKK 89 B")] == ["X-891-TX", "S-921-JH", "12-AB-CD", "GKK-89-B"]


def test_autos_in_aangifte(klant, exact, monkeypatch):
    from app.exact import aangifte, autos  # pylint: disable=import-outside-toplevel
    gevraagd = []

    def rdw(verzoek, timeout):  # noqa: ARG001
        gevraagd.append(verzoek.full_url)
        if "X891TX" in verzoek.full_url:
            return json.dumps([{"kenteken": "X891TX", "merk": "BMW", "handelsbenaming": "I4 EDRIVE40", "catalogusprijs": "75441",
                                "datum_eerste_toelating": "20240206", "datum_eerste_tenaamstelling_in_nederland": "20240206"}]).encode()
        if "ZZ999Z" in verzoek.full_url:
            return b"[]"
        raise urllib.error.URLError("weg")
    monkeypatch.setattr(autos, "_open", rdw)
    with _c() as c:
        c.execute("DELETE FROM adm_auto")
        c.execute("UPDATE exact_stam SET gegevens = jsonb_set(gegevens, '{Description}', '\"Brandstofkosten auto''s\"') WHERE soort = 'rekening' AND sleutel = '4600'")
        c.execute("""INSERT INTO exact_regels (id, entry_id, datum, jaar, periode, dagboek, boekstuk, regel, rekening, relatie_naam, bedrag, btw_bedrag, btw_code)
                     VALUES ('00000000-0000-0000-0077-000000000001', '00000000-0000-0000-0077-000000000002', '2026-05-01', 2026, 5, '60', 1, 1, '4600', 'Leasebaas', 10000, 2100, '2')""")
    pad = "/administratie/autos/2026"

    def post(deel, **data):
        r = klant.post(pad + deel, headers=FORM, data=data, follow_redirects=False)
        assert r.status_code == 303, r.text
        return urllib.parse.unquote_plus(r.headers["location"])
    assert klant.get("/administratie/autos", headers=KOP, follow_redirects=False).status_code == 303
    assert "vak 1d" in klant.get("/administratie/aangifte/2026/12", headers=KOP).text and "nog geen auto" in klant.get(pad, headers=KOP).text
    assert "eerst je auto" in post("/meenemen")
    assert "RDW opgehaald" in post("/nieuw", kenteken="x-891-tx") and "staat er al" in post("/nieuw", kenteken="X891TX")
    assert "kent dit kenteken niet" in post("/nieuw", kenteken="ZZ-999-Z") and "antwoordt nu niet" in post("/nieuw", kenteken="S-921-JH")
    assert "Vul een kenteken" in post("/nieuw", kenteken="?")
    with _c() as c:
        ids = {r["kenteken"]: r["id"] for r in c.execute("SELECT id, kenteken FROM adm_auto")}
    assert "mist nog" in post("/meenemen")
    post(f"/{ids['ZZ999Z']}/weg")
    basis = {"naam": "Skoda Kamiq", "bestuurder": "Brigit", "waarde": "33.781,00", "soort": "lease", "manier": "forfait", "van": "2022-06-01"}
    assert "geen datum" in post(f"/{ids['S921JH']}", **(basis | {"van": "x"})) and "einddatum" in post(f"/{ids['S921JH']}", **(basis | {"tot": "2021-01-01"}))
    assert "Opgeslagen" in post(f"/{ids['S921JH']}", **basis)
    pagina = klant.get(pad, headers=KOP).text
    assert "€ 2036" in pagina and "€ 912" in pagina and "€ 2948" in pagina and "Leasebaas" in pagina and "minder btw op autokosten" in pagina
    waar = post("/meenemen")
    assert waar.startswith("/administratie/aangifte/2026/12?") and "€ 2948" in waar
    dec = klant.get("/administratie/aangifte/2026/12", headers=KOP).text
    assert 'data-kopie="2948"' in dec and "X-891-TX" in dec and "staat er nog niet in" not in dec
    with _c() as c:
        assert autos.controle(c, 2026) is None and autos.stand(c, 2026) == "klopt"
    # gewijzigd na het meenemen: melden, en opnieuw meenemen telt niet dubbel
    post(f"/{ids['S921JH']}", **(basis | {"tot": "2026-06-30"}))
    assert "opnieuw mee" in klant.get("/administratie/aangifte/2026/12", headers=KOP).text
    post("/meenemen")
    with _c() as c:
        assert [e["btw"] for e in aangifte.extras(c, 2026, 12)] == [Decimal(2036), Decimal(452)]
        aangifte.voeg_toe(c, 2026, 12, "1d", Decimal(0), Decimal(10), "zelf")
        assert "dubbel" in autos.controle(c, 2026)
        aangifte.indienen(c, 2026, 12)
    assert "al vastgelegd" in post("/meenemen") and "ingediende aangifte" in post(f"/{ids['X891TX']}/weg")
    assert "vastgelegd" in klant.get(pad, headers=KOP).text and len(autos.kenteken("")) == 0
    with _c() as c:
        c.execute("DELETE FROM adm_aangifte")
        c.execute("DELETE FROM adm_aangifte_extra")
        c.execute("DELETE FROM adm_auto")


def _loonstrook(*stroken, werkgever="NEIGHBOUR HOLDING B.V."):
    """Nagemaakte strook van Loket.nl met verzonnen mensen: (nummer, naam, periode, bedrag)."""
    from app.exact import stripe_boeken  # pylint: disable=import-outside-toplevel
    return stripe_boeken.pdf([[(40, 800 - 16 * i, 10, False, t) for i, t in enumerate(
        ["U I T T E B E T A L E N", "©2009 loket.nl", str(nr), "07-09-1975", "03-12-2026", periode, f"14035/75304/0000000/{nr:06d}/PERIODE", werkgever, "DORPSSTRAAT 1",
         "1234 AB DORP", naam, "DORPSSTRAAT 1", "1234 AB DORP", "LOON/SALARIS", "9.999,99", "NETT", "OLOON", bedrag, f"€ {bedrag}"])] for nr, naam, periode, bedrag in stroken])


def test_loonstrook_lezen():
    from app.exact import lonen  # pylint: disable=import-outside-toplevel
    data = _loonstrook((1, "DE HEER P.J. JANSEN", "12/2026", "2.500,10"), (2, "MEVROUW A.B. DE VRIES - VAN DIJK", "12/2026", "900,00"))
    assert lonen.is_loonstrook(data) and not lonen.is_loonstrook(b"%PDF-1.4 kapot") and not lonen.is_loonstrook(b"\x89PNG")
    assert not lonen.is_loonstrook(_aangifte_pdf(REGELS))
    a, b = lonen.lees(data)
    assert (a["nummer"], a["naam"], a["jaar"], a["maand"], a["netto"]) == (1, "P.J. Jansen", 2026, 12, Decimal("2500.10"))
    assert b["naam"] == "A.B. de Vries - van Dijk" and [lonen.kort(x["naam"]) for x in (a, b)] == ["P. Jansen", "A. de Vries"]
    for fout in (b"x", _loonstrook((1, "DE HEER P. JANSEN", "13/2026", "1,00")), _loonstrook((1, "P. JANSEN", "12/2026", "1,00")),
                 _loonstrook((1, "DE HEER P. JANSEN", "12/2026", "geen"))):
        with pytest.raises(lonen.LoonFout):
            lonen.lees(fout)


def test_lonen(klant, exact, monkeypatch):
    """Van loonstrook naar QR-code, en zien aan de bank dat hij betaald is (de maand telt, niet alleen het bedrag)."""
    from app.exact import betalen, lonen, menu, stukken, uitlezen as ul  # pylint: disable=import-outside-toplevel
    codes = []
    echt = betalen.epc
    monkeypatch.setattr(betalen, "epc", lambda *a: codes.append(echt(*a)) or codes[-1])
    monkeypatch.setattr(ul, "lezen", lambda *a, **k: pytest.fail("een loonstrook gaat niet naar Claude"))
    with _c() as c:
        c.execute("DELETE FROM adm_loon_persoon")
        c.execute("DELETE FROM instellingen WHERE sleutel = %s", (lonen.GEREGELD,))
        c.execute("DELETE FROM exact_regels")
        c.execute("""INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('dagboek', '24', '{"Code": "24", "Description": "SNS", "Type": 12, "GLAccountCode": "11004"}')""")
    n = 0

    def bank(datum, oms, bedrag):
        nonlocal n
        n += 1
        with _c() as c:
            for regel, rek, b in ((1, "11004", bedrag), (2, "20000", -bedrag)):
                c.execute("""INSERT INTO exact_regels (id, entry_id, datum, jaar, periode, dagboek, boekstuk, regel, rekening, omschrijving, bedrag)
                             VALUES (%s, %s, %s, %s, %s, '24', %s, %s, %s, %s, %s)""",
                          (f"00000000-0000-0000-0088-{n * 10 + regel:012d}", f"00000000-0000-0000-0089-{n:012d}", datum, datum.year, datum.month, n, regel, rek, oms, b))

    def post(pad, data=None, bestand=None):
        r = klant.post("/administratie/" + pad, headers=FORM, data=data or {}, files=[("bestanden", ("strook.pdf", bestand, "application/pdf"))] if bestand else None, follow_redirects=False)
        assert r.status_code == 303, r.text
        return urllib.parse.unquote_plus(r.headers["location"])
    dec = _loonstrook((1, "DE HEER P. JANSEN", "12/2026", "2.500,10"), (2, "MEVROUW A. DE VRIES", "12/2026", "900,00"))
    bank(dt.date(2026, 11, 27), "P Jansen Salaris P. Jansen november 2026", Decimal("-2500.10"))
    assert "niet van Neighbour" in post("lonen", bestand=_loonstrook((1, "DE HEER P. JANSEN", "12/2026", "1,00"), werkgever="ANDER B.V."))
    assert "2 loonstroken van december 2026 ingelezen" in post("lonen", bestand=dec) and "2 had ik al" in post("lonen", bestand=dec)
    # ook via Stukken: herkend, niet als stuk bewaard
    waar = post("stukken", bestand=_loonstrook((1, "DE HEER P. JANSEN", "10/2026", "2.500,10")))
    assert "oktober 2026" in waar and "Lonen" in waar and "fout=" not in waar
    with _c() as c:
        assert c.execute("SELECT count(*) AS n FROM adm_stukken").fetchone()["n"] == 0
        rijen = {(r["nummer"], r["maand"]): r for r in lonen.lijst(c)}
        assert not any(r["klaar"] for r in rijen.values())  # de betaling van november telt niet voor december of oktober
        een, twee, okt = (rijen[k]["id"] for k in ((1, 12), (2, 12), (1, 10)))
    assert menu.tellers()["lonen"] == 3
    post(f"lonen/{okt}/weg")
    pagina = klant.get("/administratie/lonen", headers=KOP).text
    assert "€ 3400,10" in pagina and "Vul eerst het rekeningnummer in" in pagina
    assert "Vul eerst bij Lonen" in klant.get(f"/administratie/lonen/{een}/betalen", headers=KOP).text and not codes
    assert "klopt niet" in post("lonen/persoon/1", {"iban": "NL91ABNA0417164301", "rekening_naam": "P Jansen", "kort": "P. Jansen"})
    assert "Opgeslagen" in post("lonen/persoon/1", {"iban": "nl91 abna 0417 1643 00", "rekening_naam": "P Jansen", "kort": "P. Jansen"})
    with _c() as c:
        assert "ABNA" not in c.execute("SELECT iban FROM adm_loon_persoon WHERE nummer = 1").fetchone()["iban"]
    r = klant.get(f"/administratie/lonen/{een}/betalen", headers=KOP)
    assert "<svg" in r.text and r.headers["cache-control"] == "no-store" and f'action="/administratie/lonen/{een}/betalen"' in r.text and "Terug naar lonen" in r.text
    assert codes[-1].split("\n")[5:] == ["P Jansen", "NL91ABNA0417164300", "EUR2500.10", "", "", "Salaris P. Jansen december 2026"]
    # een voorschot
    bank(dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=60), "P Jansen Voorschot salaris", Decimal("-500"))
    assert "€ 500,00" in klant.get("/administratie/lonen", headers=KOP).text
    assert "tot en met" in post(f"lonen/{een}/verreken", {"bedrag": "3000"}) and "geen bedrag" in post(f"lonen/{een}/verreken", {"bedrag": "x"})
    post(f"lonen/{een}/verreken", {"bedrag": "200"})
    klant.get(f"/administratie/lonen/{een}/betalen", headers=KOP)
    assert "EUR2300.10" in codes[-1] and "€ 300,00" in klant.get("/administratie/lonen", headers=KOP).text
    post("lonen/voorschot-geregeld")
    assert "Is al geregeld" not in klant.get("/administratie/lonen", headers=KOP).text
    post(f"lonen/{een}/verreken", {"bedrag": ""})
    # gemeld, en daarna gezien in de bank
    post(f"lonen/{een}/betalen", {"gedaan": "1"})
    assert "al overgemaakt" in post(f"lonen/{een}/verreken", {"bedrag": "1"}) and "nog niet in de bank gezien" in klant.get("/administratie/lonen", headers=KOP).text
    bank(dt.date(2026, 12, 28), "P Jansen Salaris P. Jansen december 2026", Decimal("-2500.10"))
    bank(dt.date(2027, 1, 2), "P Jansen Salaris A. de Vries december 2026", Decimal("-900"))
    pagina = klant.get("/administratie/lonen", headers=KOP).text
    assert "betaald op 28-12-2026" in pagina and "betaald op 02-01-2027" in pagina and "Nog over te maken" not in pagina
    assert "al betaald" in klant.get(f"/administratie/lonen/{een}/betalen", headers=KOP).text and menu.tellers()["lonen"] == 0
    # een tweede, andere strook in dezelfde maand
    post("lonen", bestand=_loonstrook((2, "MEVROUW A. DE VRIES", "12/2026", "950,00")))
    assert "meer stroken" in klant.get("/administratie/lonen", headers=KOP).text and twee
    assert klant.get("/administratie/lonen/999999/betalen", headers=KOP).status_code == 404
    with _c() as c:
        with pytest.raises(stukken.StukFout, match="is een loonstrook"):
            stukken.toevoegen(c, "mail", "x.pdf", "application/pdf", _loonstrook((1, "P. JANSEN", "12/2026", "1,00")))
        c.execute("DELETE FROM adm_loon_persoon")


def test_declaraties_in_bulk(klant, exact, monkeypatch):
    """Een stapel bonnen, ook als zip: alles in één keer gelezen, één Telegram-bericht, en vragen per leverancier in één keer beantwoord."""
    import io  # pylint: disable=import-outside-toplevel
    import zipfile  # pylint: disable=import-outside-toplevel
    from app.exact import declaratie, stukken, uitlezen as lees, verwerken  # pylint: disable=import-outside-toplevel
    dag = dt.date.today().replace(day=1).isoformat()

    def lezen(_c2, stuk, _schema=""):
        soort, nr = bytes(stuk["data"]).decode().split("-")
        g = _bon("Bol" if soort == "bol" else "Tool Inc", f"{10 + int(nr)}.00", 21 if soort == "bol" else 0, dag, **({} if soort == "bol" else {"valuta": "USD"}))
        g = lees.normaliseer(g)
        return g, lees.controleren(g)
    monkeypatch.setattr(lees, "lezen", lezen)
    monkeypatch.setattr(verwerken, "op_achtergrond", lambda: None)
    with _c() as c:
        c.execute("DELETE FROM adm_bundel")
    berichten = []
    monkeypatch.setattr(verwerken.telegram.STANDAARD, "actief", lambda: True)
    monkeypatch.setattr(verwerken.telegram.STANDAARD, "stuur", lambda t, k=None: berichten.append(t) or {"message_id": 1})
    monkeypatch.setattr(verwerken.telegram.STANDAARD, "bewerk", lambda *a, **k: None)

    def maak_zip(*inhoud):
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w") as z:
            for n, d in inhoud:
                z.writestr(n, d)
        return b.getvalue()

    def upload(bestanden, **data):
        return klant.post("/administratie/declaraties", headers=FORM, data=data, files=[("bestanden", x) for x in bestanden], follow_redirects=False)
    zipje = maak_zip(*[(f"map/bol{i}.jpg", f"bol-{i}") for i in range(10, 18)], ("leesmij.txt", "x"), ("__MACOSX/._a.jpg", "x"))
    r = upload([(f"b{i}.jpg", f"bol-{i}".encode(), "image/jpeg") for i in range(5)], deel="1", bundel="abcdef0123")
    assert r.json() == {"nieuw": 5, "al": 0, "fouten": []}
    with _c() as c:
        verwerken.ronde(c)
        assert not berichten  # de stapel is nog niet compleet
    r = upload([("z.zip", zipje, "application/zip"), ("u.jpg", b"usd-1", "image/jpeg"), ("b0.jpg", b"bol-0", "image/jpeg"), ("k.zip", b"PKkapot", "application/zip")],
               deel="1", bundel="abcdef0123", laatste="1").json()
    assert (r["nieuw"], r["al"]) == (9, 1) and "1 bestand overgeslagen" in r["fouten"][0] and "niet uitpakken" in r["fouten"][1]
    pagina = klant.get("/administratie/declaraties", headers=KOP).text
    assert "leest nog 9 bonnen" in pagina and "Hier heb ik je nodig (5)" in pagina
    with _c() as c:
        assert "9 uitgelezen" in verwerken.ronde(c)  # meer dan één portie van PER_RONDE
        assert len(berichten) == 1 and "14 bonnen gelezen" in berichten[0] and "Bij 14" in berichten[0]
        verwerken.ronde(c)
        assert len(berichten) == 1
        ids = {bytes(x["data"]).decode(): x["id"] for x in c.execute("SELECT id, data FROM adm_stukken")}

    def antwoord(stuk, vraag, waarde, **meer):
        r = klant.post("/administratie/declaraties/antwoord", headers=FORM, data={"stuk": ids[stuk], "vraag": vraag, "waarde": waarde} | meer, follow_redirects=False)
        return urllib.parse.unquote_plus(r.headers["location"])
    pagina = klant.get("/administratie/declaraties", headers=KOP).text
    assert "Ook voor de 12 andere bonnen van Bol" in pagina and 'id="bezig"' not in pagina and "Afgeschreven in euro" in pagina
    assert "Kies eerst" in antwoord("bol-0", "rekening", "bestaatniet") and "al beantwoord" in antwoord("bol-0", "soort", "x")
    assert "Genoteerd.#vragen" in antwoord("bol-0", "rekening", "4600")
    assert "voor 12 bonnen" in antwoord("bol-1", "rekening", "4500", ook="1")
    assert "in euro" in antwoord("usd-1", "eur", "abc") and "Genoteerd" in antwoord("usd-1", "eur", "9,80")
    with _c() as c:
        assert _stuk(c, ids["bol-0"])["voorstel"]["rekening"] == "4600" and _stuk(c, ids["bol-17"])["voorstel"]["rekening"] == "4500"
        m = declaratie.open_(c)[0]
        assert len(m["klaar"]) == 13 and [s["id"] for s in m["wacht"]] == [ids["usd-1"]] and len(berichten) == 1
    # zonder javascript: alles in één keer
    waar = urllib.parse.unquote_plus(upload([("z.zip", maak_zip(*[(f"{i}.jpg", f"bol-{i}") for i in range(20, 25)]), "application/zip")]).headers["location"])
    assert "5 bonnen ontvangen" in waar
    with _c() as c:
        verwerken.ronde(c)
        assert len(berichten) == 2 and "5 bonnen gelezen" in berichten[1]
    assert "Kies een of meer" in urllib.parse.unquote_plus(upload([("", b"", "")]).headers["location"])
    monkeypatch.setattr(stukken, "ZIP_MAX", 2)
    with pytest.raises(stukken.StukFout, match="te groot"):
        stukken.uitpakken("z.zip", zipje)


def test_eigen_kaart(klant, exact, monkeypatch):
    """Een factuur die met Martijns eigen kaart betaald is, gaat vanzelf naar Declaraties; een andere kaart en een verkoopfactuur niet."""
    from app.exact import stukken, uitlezen as lees, verwerken  # pylint: disable=import-outside-toplevel
    assert lees.kaart({"kaart": "**** 1234"}) == "1234" and lees.kaart({"kaart": "12"}) == "" and lees.kaart({}) == ""
    assert lees.kaart({"twijfel": "bedrag in USD, betaald per Visa eindigend op 1234."}) == "1234" and lees.kaart({"twijfel": "Visa, 27 dec 2026"}) == ""
    dag = dt.date.today().replace(day=1).isoformat()
    bonnen = {b"oud": _bon("Stats Inc", "16.00", 0, dag, valuta="USD", factuurnummer="1", twijfel="Betaald per Visa eindigend op 1234."),
              b"nieuw": _bon("Stats Inc", "16.00", 0, dag, valuta="USD", factuurnummer="2", kaart="1234"),
              b"ander": _bon("Tool BV", "12.10", 21, dag, kaart="9999"), b"verkoop": _bon("Klant BV", "121.00", 21, dag, soort="verkoop", kaart="1234")}

    def lezen(_c2, stuk, _schema=""):
        g = lees.normaliseer(bonnen[bytes(stuk["data"])])
        return g, lees.controleren(g)
    monkeypatch.setattr(lees, "lezen", lezen)
    i = {}

    def binnen(*namen):
        with _c() as c:
            for n in namen:
                i[n] = stukken.toevoegen(c, "mail", f"{n.decode()}.jpg", "image/jpeg", n)[0]
            verwerken.ronde(c)

    def prive(n):
        with _c() as c:
            return _stuk(c, i[n])["prive_betaald"]

    def post(pad, **data):
        r = klant.post(pad, headers=FORM, data=data, follow_redirects=False)
        assert r.status_code == 303, r.text
        return urllib.parse.unquote_plus(r.headers["location"])
    with _c() as c:
        c.execute("DELETE FROM instellingen WHERE sleutel = %s", (verwerken.KAARTEN,))
    binnen(b"oud", b"ander")
    pagina = klant.get(f"/administratie/stuk/{i[b'oud']}", headers=KOP).text
    assert not prive(b"oud") and "Kaart 1234 is van mij" in pagina and "USD 16" in pagina and "€ 16,00 · via" not in pagina
    assert "1 open factuur" in post(f"/administratie/stuk/{i[b'oud']}/kaart")
    assert prive(b"oud") and not prive(b"ander") and "is van mij" not in klant.get(f"/administratie/stuk/{i[b'oud']}", headers=KOP).text
    binnen(b"nieuw", b"verkoop")
    assert prive(b"nieuw") and not prive(b"verkoop")
    with _c() as c:
        assert _stuk(c, i[b"nieuw"])["vragen"][0]["id"] == "eur"  # wat er echt is afgeschreven
    pagina = klant.get("/administratie/declaraties", headers=KOP).text
    assert "Hoeveel euro is er van je creditcard afgeschreven" in pagina and 'value="1234"' in pagina
    assert "alleen de laatste vier" in post("/administratie/declaraties/kaarten", kaarten="1234 5555444433332222")
    assert "1 factuur staat" in post("/administratie/declaraties/kaarten", kaarten="1234 9999") and prive(b"ander")
    post("/administratie/declaraties/kaarten", kaarten="")
    with _c() as c:
        assert verwerken.prive_kaarten(c) == []


def test_declaraties_in_een_bedrag(klant, exact, monkeypatch):
    """Eén QR-code voor alle open declaraties, en dat ene bedrag weer herkennen in de bank."""
    from app.exact import betalen, betalingen, declaratie  # pylint: disable=import-outside-toplevel
    codes = []
    echt = betalen.epc
    monkeypatch.setattr(betalen, "epc", lambda *a: codes.append(echt(*a)) or codes[-1])

    def d(i, nummer, totaal):
        return {"id": i, "nummer": nummer, "totaal": Decimal(totaal)}

    def r(oms, bedrag):
        return {"omschrijving": oms, "bedrag": Decimal(bedrag)}
    drie = [d(1, "DECL-2026-12", "100"), d(2, "DECL-2026-12-2", "50.50"), d(3, "DECL-2027-01", "7")]

    def wie(*a):
        return [x["id"] for x in declaratie.uitbetaling(r(*a), drie)]
    assert wie("MJH Buurman DECL-2026-12 DECL-2026-12-2", "-150.50") == [1, 2] and wie("decl 2026 12 2", "-50.50") == [2]
    assert wie("DECL-2026-12", "-100") == [1] and wie("DECL-2026-12", "-99") == [] and wie("DECL-2026-12", "100") == [] and wie("iets anders", "-100") == []
    assert wie("DECL-2026-12DECL-2026-12-2DECL-2027-01", "-157.50") == [1, 2, 3]

    pad = "/administratie/declaraties"

    def post(p, **data):
        antw = klant.post(pad + p, headers=FORM, data=data, follow_redirects=False)
        assert antw.status_code == 303, antw.text
        return urllib.parse.unquote_plus(antw.headers["location"])
    assert "niets meer" in urllib.parse.unquote_plus(klant.get(pad + "/overmaken", headers=KOP, follow_redirects=False).headers["location"])
    with _c() as c:
        c.execute("DELETE FROM instellingen WHERE sleutel = %s", (declaratie.REKENING,))
        c.execute("DELETE FROM adm_declaratie")
        c.execute("DELETE FROM exact_regels")
        ids = [c.execute("INSERT INTO adm_declaratie (nummer, jaar, maand, status, totaal, boekstuk) VALUES (%s, 2026, %s, 'geboekt', %s, %s) RETURNING id", x).fetchone()["id"]
               for x in (("DECL-2026-11", 11, "100.00", 26600901), ("DECL-2026-12", 12, "50.50", 26600902))]
        c.execute("""INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('dagboek', '24', '{"Code": "24", "Description": "SNS", "Type": 12, "GLAccountCode": "11004"}'),
                     ('open_inkoop', 'x1', '{"EntryNumber": 26600901, "JournalCode": "60", "Amount": -100, "AccountName": "M.J.H. Buurman (declaraties)"}'),
                     ('open_inkoop', 'x2', '{"EntryNumber": 26600902, "JournalCode": "60", "Amount": -50.5, "AccountName": "M.J.H. Buurman (declaraties)"}')""")
    assert "eerst je rekeningnummer" in klant.get(pad, headers=KOP).text and "Vul eerst" in klant.get(pad + "/overmaken", headers=KOP).text and not codes
    assert "klopt niet" in post("/rekening", iban="NL00ABNA0417164300", naam="M.J.H. Buurman") and "opgeslagen" in post("/rekening", iban="NL91 ABNA 0417 1643 00", naam="M.J.H. Buurman")
    with _c() as c:
        assert "ABNA" not in c.execute("SELECT waarde FROM instellingen WHERE sleutel = %s", (declaratie.REKENING,)).fetchone()["waarde"]
    pagina = klant.get(pad, headers=KOP).text
    assert "€ 150,50" in pagina and "In één keer overmaken" in pagina and pagina.count('name="kies"') == 2
    pagina = klant.get(pad + "/overmaken", headers=KOP)
    assert "<svg" in pagina.text and pagina.headers["cache-control"] == "no-store" and f'action="{pad}/overmaken?ids={ids[0]},{ids[1]}"' in pagina.text
    assert codes[-1].split("\n")[5:] == ["M.J.H. Buurman", "NL91ABNA0417164300", "EUR150.50", "", "", "DECL-2026-11 DECL-2026-12"]
    klant.get(f"{pad}/overmaken?ids={ids[1]}", headers=KOP)
    assert "EUR50.50" in codes[-1]
    klant.get(f"{pad}/overmaken?kies={ids[0]}&kies={ids[1]}", headers=KOP)
    assert "EUR150.50" in codes[-1]
    klant.get(f"{pad}/overmaken?kies={ids[0]}", headers=KOP)
    assert "EUR100.00" in codes[-1]
    post(f"/overmaken?ids={ids[0]},{ids[1]}", gedaan="1")
    pagina = klant.get(pad, headers=KOP).text
    assert "gemeld, nog niet in de bank gezien" in pagina and 'id="overmaken"' not in pagina
    # Exact zet de betaling op de rekening-courant: dat moet je zien
    with _c() as c:
        for regel, rek, b in ((1, "11004", "-150.50"), (2, "17200", "150.50")):
            c.execute("""INSERT INTO exact_regels (id, entry_id, datum, jaar, periode, dagboek, boekstuk, regel, rekening, omschrijving, bedrag) VALUES
                         (%s, '00000000-0000-0000-0099-000000000001', current_date, 2026, 12, '24', 1, %s, %s, 'MJH Buurman DECL-2026-11 DECL-2026-12', %s)""",
                      (f"00000000-0000-0000-0098-{regel:012d}", regel, rek, b))
    pagina = klant.get(pad, headers=KOP).text
    assert "in één bedrag van € 150,50" in pagina and "17200" in pagina and "Nog afletteren in Exact" in pagina
    # op crediteuren: bij Betalingen onder 'alleen nog afletteren', niet als ontbrekende factuur
    with _c() as c:
        c.execute("UPDATE exact_regels SET rekening = '1600' WHERE rekening = '17200'")
        c.execute("""INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('open_inkoop', 'x3',
                     '{"EntryNumber": 1, "JournalCode": "24", "Amount": 150.5, "Description": "MJH Buurman DECL-2026-11 DECL-2026-12"}')""")
        o = betalingen.overzicht(c, dt.date(2020, 1, 1))
        assert not o["ontbreekt"] and [len(x["declaraties"]) for x in o["afletteren"]] == [2]
    assert "je declaraties</a>: DECL-2026-1" in klant.get("/administratie/betalingen", headers=KOP).text
    pagina = klant.get(pad, headers=KOP).text
    assert "Nog afletteren in Exact" in pagina and "17200" not in pagina
    with _c() as c:
        c.execute("DELETE FROM exact_stam WHERE soort = 'open_inkoop'")
    assert "Nog afletteren" not in klant.get(pad, headers=KOP).text
    with _c() as c:
        c.execute("DELETE FROM adm_declaratie")


# ---------------------------------------------------------------- verkoopfacturen maken

FAC = "abababab-0000-0000-0000-000000000001"
KLANT_ID = "aaaaaaaa-0000-0000-0000-0000000000f1"


class NepVerkoop:
    """De verkoopfacturen van Exact, met daaronder de gewone nagebootste Exact."""

    def __init__(self, nep):
        self.sjablonen = ["Verkoopfactuur standaard", "Verkoopfactuur standaard (zonder G-rekening)", "ZEROHERO Verkoopfactuur"]
        self.nep, self.facturen, self.weg, self.scheef, self.dicht, self.print_weg, self.pdf_klaar = nep, {}, False, 0, False, False, True

    def __call__(self, verzoek, timeout):  # pylint: disable=too-many-return-statements
        url = urllib.parse.urlsplit(verzoek.full_url)
        pad = url.path.removeprefix(f"/api/v1/{D}/")
        filt = (urllib.parse.parse_qs(url.query).get("$filter") or [""])[0]

        def geef(rijen):
            # met $top geeft Exact een kale lijst terug, zonder 'results'
            return 200, {}, json.dumps({"d": rijen if "top=" in url.query else {"results": rijen}}).encode()
        if pad == "logistics/Items":
            return geef([{"ID": "11110000-0000-0000-0000-000000000001", "Code": "CONSULT", "Description": "Consultancy per uur", "SalesVatCode": "2  "},
                         {"ID": "11110000-0000-0000-0000-000000000002", "Code": "BOEK", "Description": "Boek", "SalesVatCode": "4"}])
        if pad == "salesinvoice/Layouts":
            return geef([{"ID": f"99990000-0000-0000-0000-00000000000{i}", "Subject": n, "Type": 1} for i, n in enumerate(self.sjablonen)])
        if pad == "documents/DocumentAttachments" and not self.pdf_klaar:
            return geef([])
        if not pad.startswith("salesinvoice/"):
            return self.nep(verzoek, timeout)
        if self.dicht:
            raise urllib.error.HTTPError(verzoek.full_url, 403, "dicht", {}, __import__("io").BytesIO(b""))
        if verzoek.get_method() == "POST":
            body = json.loads(verzoek.data)
            self.nep.posts.append((pad, body))
            if pad.endswith("PrintedSalesInvoices"):
                f = self.facturen[body["InvoiceID"]]
                f.update(Status=50, InvoiceNumber=26700100 + len(self.facturen))
                if self.print_weg:
                    raise urllib.error.URLError("weg")
                return 201, {}, json.dumps({"d": {"InvoiceID": body["InvoiceID"], "Document": "dddddddd-0000-0000-0000-00000000000a"}}).encode()
            fid = f"abababab-0000-0000-0000-{len(self.facturen) + 1:012d}"
            som = sum(r["Quantity"] * r["UnitPrice"] * (1.21 if r["VATCode"] == "2" else 1) for r in body["SalesInvoiceLines"])
            self.facturen[fid] = {"InvoiceID": fid, "Status": 20, "InvoiceNumber": None, "OrderedBy": body["OrderedBy"], "AmountFC": round(som + self.scheef, 2)}
            if self.weg:
                raise urllib.error.URLError("weg")
            return 201, {}, json.dumps({"d": {"InvoiceID": fid}}).encode()
        if pad.endswith("SalesInvoiceLines"):
            return geef([{"ItemCode": "CONSULT", "Description": "Consultancy per uur", "Quantity": 2, "UnitPrice": 125, "VATCode": "2  "}])
        if "InvoiceID eq" in filt:
            return geef([f for k, f in self.facturen.items() if k in filt])
        if "Status eq 20" in filt:
            return geef([f for f in self.facturen.values() if f["Status"] == 20 and f["OrderedBy"] in filt])
        return geef([{"InvoiceID": "abababab-0000-0000-0000-0000000000aa", "Status": 50, "InvoiceNumber": 26700001, "InvoiceDate": "/Date(1793404800000)/",
                      "OrderedBy": KLANT_ID, "Remarks": "Sessie oktober", "Description": "", "AmountFC": 302.5}])


@pytest.fixture
def verkopen(exact, monkeypatch):
    from app.bram import bronnen, sync  # pylint: disable=import-outside-toplevel
    from app.exact import verkoop  # pylint: disable=import-outside-toplevel
    nep = NepVerkoop(exact)
    nep.mails = []
    monkeypatch.setattr(api, "_open", nep)
    monkeypatch.setattr(verkoop, "PDF_WACHT", 0)
    monkeypatch.setattr(verkoop, "op_achtergrond", lambda: None)
    monkeypatch.setattr(sync, "koppelingen", lambda c, alleen_actief=False: [
        {"id": 1, "soort": "google", "account": "ik@voorbeeld.nl", "domein": "prive"}, {"id": 2, "soort": "microsoft", "account": "login@werk.nl", "domein": "fbim"},
        {"id": 3, "soort": "microsoft", "account": "raad@gemeente.nl", "domein": "politiek"}])
    monkeypatch.setattr(sync, "toegang", lambda c, k: "t")
    monkeypatch.setattr(bronnen, "_gmail", lambda t, pad, **k: {"sendAs": [{"sendAsEmail": "ik@voorbeeld.nl", "isPrimary": True}, {"sendAsEmail": "Ik@club.nl", "verificationStatus": "accepted"},
                                                                          {"sendAsEmail": "oud@club.nl", "verificationStatus": "pending"}]})
    nep.outlook = []
    monkeypatch.setattr(bronnen, "_graph", lambda t, pad, **k: nep.outlook.append(k["body"]) or {"id": "o-1"} if "body" in k else {"mail": "Ik@werk.nl"})
    verkoop._AFZENDERS.clear()  # pylint: disable=protected-access
    monkeypatch.setattr(bronnen, "gmail_concept", lambda t, ruw: nep.mails.append(ruw) or "concept-1")
    with _c() as c:
        c.execute("INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('relatie', %s, %s)", (KLANT_ID, json.dumps(
            {"ID": KLANT_ID, "Code": "200", "Name": "Stichting Voorbeeld", "IsSales": True, "Email": "admin@klant.nl"})))
        assert "2 artikelen, 1 eerdere" in verkoop.proef(c) and verkoop.exact_stand(c) == ""
    return nep


def _posts(nep, eind):
    return [b for p, b in nep.nep.posts if p.endswith(eind)]


INVOER = {"relatie": KLANT_ID, "artikel": "CONSULT", "omschrijving": "Consultancy", "aantal": "5", "prijs": "125", "btw": "2", "titel": "Sessie", "datum": "2026-12-26",
          "referentie": "V-001", "opmerking": "Sessie van 30 november", "mail_van": "ik@club.nl", "mail_aan": "admin@klant.nl", "mail_tekst": "Beste Jan"}


def _opgesteld(klant):
    pad = klant.post("/administratie/facturen/nieuw", headers=FORM, data={"relatie": KLANT_ID}, follow_redirects=False).headers["location"]
    assert "location" and klant.post(pad, headers=FORM, data=INVOER, follow_redirects=False).status_code == 303
    return pad, int(pad.rsplit("/", 1)[1])


def _akkoord(klant, pad, **data):
    return urllib.parse.unquote_plus(klant.post(pad + "/akkoord", headers=FORM, data=data, follow_redirects=False).headers["location"])


def test_factuur_van_voorbeeld_tot_concept(klant, verkopen):
    from app.exact import verkoop  # pylint: disable=import-outside-toplevel
    pad = klant.post("/administratie/facturen/nieuw", headers=FORM, data={"relatie": KLANT_ID}, follow_redirects=False).headers["location"]
    r = klant.get(pad, headers=KOP).text
    assert "Nog invullen: het aantal" in r and 'value="125"' in r and "Akkoord: maak" not in r  # de regels van de vorige factuur, zonder aantal
    assert "Er mist nog" in _akkoord(klant, pad, verwacht="756.25") and not verkopen.nep.posts
    klant.post(pad, headers=FORM, data=INVOER)
    r = klant.get(pad, headers=KOP).text
    assert "Akkoord: maak de factuur van € 756,25" in r and "€ 131,25" in r
    assert "Bekijk eerst" in _akkoord(klant, pad) and "veranderd" in _akkoord(klant, pad, verwacht="100.00") and not verkopen.nep.posts
    uit = _akkoord(klant, pad, verwacht="756.25")
    assert "Factuur 26700101 is gemaakt" in uit and "conceptmail" in uit
    b = _posts(verkopen, "/SalesInvoices")
    assert len(b) == 1 and b[0]["OrderedBy"] == KLANT_ID and b[0]["YourRef"] == "V-001" and b[0]["Remarks"] == "Sessie van 30 november" and b[0]["Description"] == "Sessie" and b[0]["Journal"] == "70"
    assert b[0]["SalesInvoiceLines"] == [{"Item": "11110000-0000-0000-0000-000000000001", "Description": "Consultancy", "Quantity": 5.0, "UnitPrice": 125.0, "VATCode": "2"}]
    p = _posts(verkopen, "PrintedSalesInvoices")[0]
    assert p["SendEmailToCustomer"] is False and p["DocumentLayout"].endswith("1")
    import email  # pylint: disable=import-outside-toplevel
    m = email.message_from_bytes(verkopen.mails[0])
    assert m["From"] == "ik@club.nl" and m["To"] == "admin@klant.nl" and m["Subject"] == "Factuur 26700101: Sessie" and [d.get_filename() for d in m.walk() if d.get_filename()] == ["Factuur 26700101.pdf"]
    assert klant.get(pad + "/pdf", headers=KOP).content.startswith(b"%PDF")
    # nog een keer akkoord, wijzigen of weghalen kan niet meer
    assert "al gemaakt" in _akkoord(klant, pad, verwacht="756.25") and len(_posts(verkopen, "/SalesInvoices")) == 1
    assert "niet meer gewijzigd" in urllib.parse.unquote_plus(klant.post(pad, headers=FORM, data=INVOER, follow_redirects=False).headers["location"])
    assert "kan hier niet weg" in urllib.parse.unquote_plus(klant.post(pad + "/weg", headers=FORM, follow_redirects=False).headers["location"])
    t = klant.get("/administratie/facturen", headers=KOP).text
    assert "26700101" in t and "staat klaar, nog niet verstuurd" in t and klant.get(pad, headers=KOP).status_code == 200
    with _c() as c:
        assert verkoop.open_aantal(c) == 0
    assert klant.post(pad + "/akkoord", headers=KOP).status_code == 403


def test_factuur_als_het_misgaat(klant, verkopen):
    # de verbinding valt weg bij het open zetten: teruggevonden, niet opnieuw verstuurd; ook bij het definitief maken
    pad, _ = _opgesteld(klant)
    verkopen.weg = verkopen.print_weg = True
    assert "is gemaakt" in _akkoord(klant, pad, verwacht="756.25")
    assert len(_posts(verkopen, "/SalesInvoices")) == 1 == len(_posts(verkopen, "PrintedSalesInvoices"))
    verkopen.weg = verkopen.print_weg = False
    # Exact rekent iets anders: stoppen voor hij definitief is; na herstel in Exact gewoon verder
    pad, _ = _opgesteld(klant)
    verkopen.scheef = 10
    assert "Exact rekent € 766.25" in _akkoord(klant, pad, verwacht="756.25") and len(_posts(verkopen, "PrintedSalesInvoices")) == 1
    assert "Verder" in klant.get(pad, headers=KOP).text and "Aanpassen</h2>" not in klant.get(pad, headers=KOP).text
    list(verkopen.facturen.values())[-1]["AmountFC"] = 756.25
    assert "is gemaakt" in _akkoord(klant, pad) and len(_posts(verkopen, "/SalesInvoices")) == 2
    # daar verwijderd: terug naar af, met een nieuw akkoord
    pad, _ = _opgesteld(klant)
    _akkoord(klant, pad, verwacht="756.25")
    verkopen.facturen.popitem()
    assert "staat niet meer in Exact" in _akkoord(klant, pad) and "Akkoord: maak" in klant.get(pad, headers=KOP).text
    # de pdf is er nog niet: de factuur is gemaakt en afronden kan later
    verkopen.scheef, verkopen.pdf_klaar = 0, False
    pad, _ = _opgesteld(klant)
    assert "nog niet binnen" in _akkoord(klant, pad, verwacht="756.25") and "Opnieuw proberen" in klant.get(pad, headers=KOP).text
    verkopen.pdf_klaar, n = True, len(verkopen.mails)
    assert "staat klaar" in urllib.parse.unquote_plus(klant.post(pad + "/afronden", headers=FORM, follow_redirects=False).headers["location"]) and len(verkopen.mails) == n + 1
    # geen rechten in Exact: duidelijke melding, aanpassen kan nog
    verkopen.dicht = True
    pad, _ = _opgesteld(klant)
    _akkoord(klant, pad, verwacht="756.25")
    assert "Aanpassen</h2>" not in klant.get(pad, headers=KOP).text or "rechten" in klant.get(pad, headers=KOP).text
    klant.post("/administratie/facturen/verversen", headers=FORM)
    assert "geen toegang tot de verkoopfacturen" in klant.get("/administratie/facturen", headers=KOP).text


def _offerte(**kw):
    return {"soort": "offerte", "klant": {"naam": "Stichting Voorbeeld", "contactpersoon": "Jan Jansen", "email": ""}, "nummer": "V-2026-9", "getekend": True, "omschrijving": "Traject",
            "totaal_excl": 1000, "twijfel": "", "facturen": [
                {"titel": "Eerste termijn", "datum": "", "moment": "", "regels": [{"omschrijving": "30% bij opdracht", "artikel": "CONSULT", "aantal": 1, "prijs": 300, "prijs_incl_btw": False, "btw": 21}]},
                {"titel": "Tweede termijn", "datum": "2099-02-01", "moment": "", "regels": [{"omschrijving": "30%", "artikel": "CONSULT", "aantal": 1, "prijs": 300, "btw": 21}]},
                {"titel": "Laatste termijn", "datum": "", "moment": "bij oplevering", "regels": [{"omschrijving": "40%", "artikel": "", "aantal": 1, "prijs": 400, "btw": 21}]}]} | kw


def test_offerte_wordt_facturen(klant, verkopen, monkeypatch):
    from app.exact import verkoop  # pylint: disable=import-outside-toplevel
    antwoord = {"g": _offerte()}
    monkeypatch.setattr(verkoop.claude, "gesprek", lambda *a, **k: json.dumps(antwoord["g"]))

    def upload(data):
        r = klant.post("/administratie/facturen/offerte", headers=FORM, files=[("bestanden", ("offerte.pdf", data, "application/pdf"))], follow_redirects=False)
        with _c() as c:
            verkoop.lees_nieuwe(c)
        return urllib.parse.unquote_plus(r.headers["location"])
    assert "1 offerte ontvangen" in upload(b"%PDF-1.4 een") and "had ik al" in upload(b"%PDF-1.4 een")
    with _c() as c:
        assert "vanaf welk adres je de mail stuurt" in verkoop.lijst(c)["te_doen"][0]["mist"]  # het adres raadt hij niet
        c.execute("UPDATE adm_verkoop SET mail_van = 'ik@werk.nl'")
        l = verkoop.lijst(c)
        assert [len(l[k]) for k in ("te_doen", "later", "wacht")] == [1, 1, 1] and verkoop.open_aantal(c) == 1
        v = l["te_doen"][0]
        assert v["relatie"] == KLANT_ID and v["referentie"] == "V-2026-9" and v["r"]["totaal"] == Decimal("363.00") and v["mail_tekst"].startswith("Beste Jan,") and not v["mist"]
        assert any("artikel" in m for m in l["wacht"][0]["mist"])  # geen artikel verzinnen
        assert not verkopen.nep.posts  # uit een offerte gaat nooit vanzelf iets naar Exact
        # op de dag zelf een herinnering, een keer
        c.execute("UPDATE adm_verkoop SET datum = %s, moment = now() - interval '3 days' WHERE id = %s", (verkoop._vandaag(), l["later"][0]["id"]))  # pylint: disable=protected-access
        assert verkoop.herinneren(c) == 1 and verkoop.herinneren(c) == 0
    t = klant.get("/administratie/facturen", headers=KOP).text
    assert "getekend" in t and "bij oplevering" in t and "0 van 3 facturen gemaakt" in t
    assert "is gemaakt" in _akkoord(klant, f"/administratie/facturen/{v['id']}", verwacht="363.00")
    assert "1 van 3 facturen gemaakt" in klant.get("/administratie/facturen", headers=KOP).text
    # niet getekend, telt niet op, uren zonder aantal en een nieuwe klant
    antwoord["g"] = _offerte(getekend=False, totaal_excl=1500, klant={"naam": "Nieuw BV", "adres": "Dorpsstraat 1", "postcode": "5701 AA", "plaats": "Helmond"})
    upload(b"%PDF-1.4 twee")
    with _c() as c:
        o = verkoop.offertes(c)[0]
        assert "geen handtekening" in o["waarschuwingen"][0] and "samen € 1000.00" in o["waarschuwingen"][1]
        v = verkoop.voorbeeld(c, verkoop.haal(c, o["facturen"][0]["id"]))
        c.execute("UPDATE adm_verkoop SET mail_aan = ''")
        v = verkoop.voorbeeld(c, verkoop.haal(c, v["id"]))
        assert v["nieuwe_klant"] and "nog niet als klant" in v["let_op"][0] and not v["mist"]
    assert "is gemaakt" in _akkoord(klant, f"/administratie/facturen/{v['id']}", verwacht="363.00")
    assert _posts(verkopen, "crm/Accounts")[0]["Name"] == "Nieuw BV" and len(_posts(verkopen, "crm/Accounts")) == 1
    with _c() as c:
        assert {str(r["relatie"]) for r in c.execute("SELECT relatie FROM adm_verkoop WHERE offerte_id = %s", (o["id"],))} == {"cccccccc-0000-0000-0000-000000000009"}
    # niets te factureren
    antwoord["g"] = {"soort": "anders", "facturen": []}
    upload(b"%PDF-1.4 drie")
    assert "geen factuur uit halen" in klant.get("/administratie/facturen", headers=KOP).text


def test_opdracht_in_woorden(klant, verkopen, monkeypatch):
    from app.exact import verkoop  # pylint: disable=import-outside-toplevel
    from app.kern import telegram  # pylint: disable=import-outside-toplevel
    monkeypatch.setattr(verkoop.claude, "gesprek", lambda *a, **k: json.dumps(_offerte(soort="opdracht", getekend=None, totaal_excl=None, facturen=[
        {"titel": "Boeken", "regels": [{"omschrijving": "Boek", "artikel": "BOEK", "aantal": 3, "prijs": None}, {"omschrijving": "", "artikel": "CONSULT", "aantal": 1.5, "prijs": None}]}])))
    bot = telegram.STANDAARD
    assert "Genoteerd" in verkoop.op_tekst(bot, {"text": "Factuur: Stichting Voorbeeld, 3 boeken"}) and verkoop.op_tekst(bot, {"text": "hoi"}) is None
    assert verkoop.op_bestand(bot, {"document": {"file_id": "x", "file_name": "bon.pdf"}}) is None
    with _c() as c:
        assert verkoop.lees_nieuwe(c) == 1
        v = verkoop.lijst(c)["te_doen"][0]
        assert [r["btw"] for r in v["regels"]] == ["4", "2"] and [r["prijs"] for r in v["regels"]] == ["", "125"]  # de laatste prijs, of leeg
        assert v["mist"] == ["de prijs bij 'Boek'", "vanaf welk adres je de mail stuurt"]
        assert not c.execute("SELECT waarschuwingen FROM adm_offerte").fetchone()["waarschuwingen"]
        # btw inclusief: het bedrag blijft gelijk
        r = verkoop.bereken(vs.Gegevens(c), verkoop.artikelen(c), [{"artikel": "BOEK", "aantal": "3", "prijs": "12,10"}])
        assert r["totaal"] == Decimal("36.30") and r["btw"] == [(21, Decimal("6.30"))] and r["excl"] == Decimal("30.00")
    assert verkoop.getal("1.250,00") == 1250 and verkoop.getal("7,5") == Decimal("7.5") and verkoop.getal("1.250") == 1250


def test_afzender_per_factuur(klant, verkopen, monkeypatch):
    from app.bram import sync  # pylint: disable=import-outside-toplevel
    from app.exact import verkoop  # pylint: disable=import-outside-toplevel
    with _c() as c:
        assert [a for a, _ in verkoop.afzenders(c)] == ["ik@voorbeeld.nl", "ik@club.nl", "ik@werk.nl"]  # aliassen wel, onbevestigd en de gemeente niet
    pad, vid = _opgesteld(klant)
    assert "niet gekoppeld" in urllib.parse.unquote_plus(klant.post(pad, headers=FORM, data=INVOER | {"mail_van": "raad@gemeente.nl"}, follow_redirects=False).headers["location"])
    klant.post(pad, headers=FORM, data=INVOER | {"mail_van": ""})
    assert "Nog invullen: vanaf welk adres" in klant.get(pad, headers=KOP).text
    klant.post(pad, headers=FORM, data=INVOER | {"mail_van": "ik@werk.nl", "mail_aan": "a@klant.nl, b@klant.nl"})
    assert "Concepten van ik@werk.nl" in _akkoord(klant, pad, verwacht="756.25") and not verkopen.mails
    m = verkopen.outlook[0]
    assert m["subject"] == "Factuur 26700101: Sessie" and [x["emailAddress"]["address"] for x in m["toRecipients"]] == ["a@klant.nl", "b@klant.nl"]
    assert m["attachments"][0]["name"] == "Factuur 26700101.pdf" and __import__("base64").b64decode(m["attachments"][0]["contentBytes"]).startswith(b"%PDF")
    # de volgende factuur voor deze klant stelt hetzelfde adres voor
    with _c() as c:
        assert verkoop.haal(c, verkoop.nieuw(c, KLANT_ID))["mail_van"] == "ik@werk.nl"
    # achteraf toch vanaf een ander adres: een nieuw concept, geen nieuwe factuur
    data = {"opnieuw": "1", "mail_van": "ik@voorbeeld.nl", "mail_aan": "a@klant.nl"}
    r = klant.post(pad + "/afronden", headers=FORM, data=data, follow_redirects=False)
    assert "Concepten van ik@voorbeeld.nl" in urllib.parse.unquote_plus(r.headers["location"]) and len(verkopen.mails) == 1 == len(_posts(verkopen, "/SalesInvoices"))
    # een adres dat niet meer gekoppeld is: de factuur is er, maar geen concept vanaf een ander adres
    pad, _ = _opgesteld(klant)
    monkeypatch.setattr(sync, "koppelingen", lambda c, alleen_actief=False: [])
    assert "klaarzetten lukte niet" in _akkoord(klant, pad, verwacht="756.25") and len(verkopen.mails) == 1
    assert "niet (meer) gekoppeld" in klant.get(pad, headers=KOP).text
    with _c() as c:
        assert verkoop.haal(c, vid)["status"] == "gemaakt"


def test_herinnering_met_factuur(klant, verkopen):
    import email  # pylint: disable=import-outside-toplevel
    dag = lambda n: f"/Date({int((dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=n)).timestamp() * 1000)})/"
    with _c() as c:
        c.execute("DELETE FROM adm_herinnering")
        for hid, bedrag in ((71, 302.5), (72, -50)):
            c.execute("INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('open_verkoop', %s, %s)", (str(hid), json.dumps({
                "HID": hid, "AccountId": KLANT_ID, "AccountName": "Stichting Voorbeeld", "Amount": bedrag, "JournalCode": "70", "InvoiceNumber": 26700000 + hid,
                "EntryNumber": 26700000 + hid, "InvoiceDate": dag(40), "DueDate": dag(10)})))
    pad = "/administratie/debiteuren/71/herinnering"
    assert pad in klant.get("/administratie/debiteuren", headers=KOP).text and pad in klant.get("/administratie", headers=KOP).text
    pagina = klant.get(pad, headers=KOP).text
    assert "admin@klant.nl" in pagina and "in de bijlage" in pagina and "Factuur 26700071.pdf" in pagina and "ik@club.nl" in pagina
    data = {"mail_van": "ik@club.nl", "mail_aan": "admin@klant.nl", "onderwerp": "Herinnering factuur 26700071", "tekst": "Beste Jan,\r\nmijn eigen tekst"}
    # geen document, of een document van een andere klant: geen concept, en de tekst blijft staan
    verkopen.nep.postbus = []
    r = klant.post(pad, headers=FORM, data=data).text
    assert "geen pdf van factuur 26700071" in r and "mijn eigen tekst" in r and not verkopen.mails
    verkopen.nep.postbus = [{"ID": "dddddddd-0000-0000-0000-00000000000b", "Account": KPN_ID}]
    assert "geen pdf" in klant.post(pad, headers=FORM, data=data).text and not verkopen.mails
    assert klant.get("/administratie/debiteuren/71/factuur.pdf", headers=KOP).status_code == 404
    verkopen.nep.postbus = [{"ID": "dddddddd-0000-0000-0000-00000000000b", "Account": KLANT_ID.upper()}]
    assert "Kies vanaf" in klant.post(pad, headers=FORM, data=data | {"mail_van": "raad@gemeente.nl"}).text
    assert "klopt niet" in klant.post(pad, headers=FORM, data=data | {"mail_aan": "geen adres"}).text and not verkopen.mails
    r = klant.post(pad, headers=FORM, data=data).text
    assert "staat met de pdf klaar bij Concepten van ik@club.nl" in r and "#drafts" in r
    m = email.message_from_bytes(verkopen.mails[0])
    assert m["From"] == "ik@club.nl" and m["To"] == "admin@klant.nl" and m["Subject"] == "Herinnering factuur 26700071"
    delen = [d for d in m.walk() if d.get_filename()]
    assert [d.get_filename() for d in delen] == ["Factuur 26700071.pdf"] and delen[0].get_payload(decode=True).startswith(b"%PDF")
    assert "mijn eigen tekst" in m.get_payload(0).get_payload()
    assert klant.get("/administratie/debiteuren/71/factuur.pdf", headers=KOP).content.startswith(b"%PDF")
    assert "herinnering klaargezet op" in klant.get("/administratie/debiteuren", headers=KOP).text
    # Outlook
    assert "Concepten van ik@werk.nl" in klant.post(pad, headers=FORM, data=data | {"mail_van": "ik@werk.nl"}).text
    assert verkopen.outlook[0]["subject"] == "Herinnering factuur 26700071" and verkopen.outlook[0]["attachments"][0]["name"] == "Factuur 26700071.pdf"
    # een creditnota of onbekende post, en een verzoek van een andere site
    assert klant.get("/administratie/debiteuren/72/herinnering", headers=KOP, follow_redirects=False).status_code == 303
    assert klant.post(pad, headers=KOP, data=data).status_code == 403
    assert not verkopen.nep.posts  # niets naar Exact geschreven


def test_sjabloon_en_omschrijving(klant, verkopen):
    from app.exact import verkoop  # pylint: disable=import-outside-toplevel
    assert verkoop.kort("Eerste termijn van het traject informatiebeheer") == "Eerste termijn van het" and verkoop.kort("x" * 40) == "x" * 25
    # ZEROHERO wordt herkend aan de inhoud, en Martijn kan het zelf kiezen
    pad, _ = _opgesteld(klant)
    klant.post(pad, headers=FORM, data=INVOER | {"omschrijving": "Boek ZEROHERO", "opmerking": "Regel een\r\nRegel twee"})
    assert "Sjabloon: ZEROHERO Verkoopfactuur" in klant.get(pad, headers=KOP).text
    klant.post(pad, headers=FORM, data=INVOER | {"omschrijving": "Boek ZEROHERO", "sjabloon": "standaard"})
    assert "Sjabloon: Verkoopfactuur standaard (zonder G-rekening)" in klant.get(pad, headers=KOP).text
    klant.post(pad, headers=FORM, data=INVOER | {"sjabloon": "zerohero", "opmerking": "Regel een\r\nRegel twee"})
    _akkoord(klant, pad, verwacht="756.25")
    assert _posts(verkopen, "PrintedSalesInvoices")[0]["DocumentLayout"].endswith("2") and _posts(verkopen, "/SalesInvoices")[0]["Remarks"] == "Regel een\nRegel twee"
    # te lang of leeg: eerst aanpassen
    pad, _ = _opgesteld(klant)
    klant.post(pad, headers=FORM, data=INVOER | {"titel": "Consultancy informatiebeheer"})
    assert "een kortere omschrijving (nu 28 tekens" in klant.get(pad, headers=KOP).text and "Er mist nog" in _akkoord(klant, pad, verwacht="756.25")
    klant.post(pad, headers=FORM, data=INVOER | {"titel": ""})
    assert "een korte omschrijving" in klant.get(pad, headers=KOP).text
    # het sjabloon bestaat niet (meer) in Exact: niet stilletjes een ander gebruiken
    klant.post(pad, headers=FORM, data=INVOER)
    verkopen.sjablonen = ["Verkoopfactuur standaard"]
    klant.post("/administratie/facturen/verversen", headers=FORM)
    assert "niet gevonden in Exact" in klant.get(pad, headers=KOP).text and "Er mist nog" in _akkoord(klant, pad, verwacht="756.25")
    assert len(_posts(verkopen, "/SalesInvoices")) == 1


def test_dashboard(klant, exact):
    from app.exact import dashboard  # pylint: disable=import-outside-toplevel
    assert dashboard.bedrag(Decimal("-1234567.891")) == "-€\u00a01.234.567,89" and dashboard.bedrag(0) == "€\u00a00,00" and dashboard.bedrag(Decimal("-0.2"), False) == "€\u00a00"
    vandaag, nr = dt.date(2026, 12, 26), iter(range(1, 99))

    def regel(c, datum, rek, bedrag, naam="", dagboek="24"):
        n = next(nr)
        c.execute("""INSERT INTO exact_regels (id, entry_id, datum, jaar, periode, dagboek, boekstuk, regel, rekening, relatie_naam, bedrag)
                     VALUES (%s, %s, %s, %s, %s, %s, %s, 1, %s, %s, %s)""", (f"00000000-0000-0000-0009-{n:012d}", f"00000000-0000-0000-0008-{n:012d}", datum, min(datum.year, 2030), datum.month,
                                                                          dagboek, n, rek, naam, bedrag))

    def post(soort, hid, naam, bedrag, verval, dagboek):
        return ("INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES (%s, %s, %s)", (soort, str(hid), json.dumps(
            {"HID": hid, "AccountName": naam, "Amount": bedrag, "DueDate": f"/Date({int(dt.datetime.combine(verval, dt.time(), dt.timezone.utc).timestamp() * 1000)})/",
             "InvoiceDate": None, "InvoiceNumber": hid, "YourRef": "x", "JournalCode": dagboek, "EntryNumber": hid})))
    with _c() as c:
        for code, soort in (("24", 12), ("25", 12)):
            c.execute("INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('dagboek', %s, %s)", (code, json.dumps({"Code": code, "Description": f"Bank {code}", "Type": soort, "GLAccountCode": f"110{code}"})))
        regel(c, dt.date(2025, 1, 1), "11024", 1000)
        regel(c, dt.date(2026, 12, 3), "11024", -250)
        regel(c, dt.date(5012, 6, 21), "11024", 9999)  # typefout in Exact
        regel(c, dt.date(5012, 6, 19), "11024", 9999)  # zelfde typefout in een oud, afgesloten boekjaar: geen melding
        c.execute("UPDATE exact_regels SET jaar = 2012 WHERE datum = '5012-06-19'")
        regel(c, dt.date(2020, 1, 1), "11025", 5)  # opgeheven rekening
        regel(c, dt.date(2025, 3, 1), "8000", -400, "Klant A", "70")
        regel(c, dt.date(2025, 12, 30), "8000", -100, "Klant A", "70")  # vorig jaar, na deze dag
        regel(c, dt.date(2026, 3, 1), "8000", -800, "Klant A", "70")
        regel(c, dt.date(2026, 12, 1), "80040", -200, "Klant B", "70")
        for q in (post("open_verkoop", 501, "Klant A", 121, dt.date(2026, 12, 1), "70"), post("open_verkoop", 502, "Klant B", 242, dt.date(2027, 1, 10), "70"),
                  post("open_inkoop", 601, "Lev", -50, dt.date(2026, 12, 20), "60"), post("open_inkoop", 602, "Lev", 10, dt.date(2026, 12, 20), "60")):
            c.execute(*q)
        d = dashboard.scherm(c, vandaag)
        assert [(b["naam"], b["saldo"], b["verschil"]) for b in d["bank"]] == [("Bank 24", 750, -250)]
        o = d["omzet"]
        assert (o["totaal"], o["toen"], o["vorig_jaar"], o["groei"], o["deze_maand"]) == (1000, 400, 500, 150, 200) and o["maanden"][2]["nu_hoog"] == 100 and o["klanten"][0]["naam"] == "Klant A"
        u = d["uitstaand"]
        assert u["totaal"] == 363 and u["aantal"] == 2 and [(f["klant"], f["dagen"]) for f in u["te_laat"]] == [("Klant A", 25)] and u["som_te_laat"] == 121
        assert d["te_betalen"] == {"totaal": 40, "aantal": 1, "te_laat": 1, "som_te_laat": 50}
        assert d["btw"]["uiterlijk"] > dt.date(2026, 1, 1) and [r["datum"] for r in dashboard.rare_datums(c, vandaag)] == [dt.date(5012, 6, 21)]
        assert dashboard._zelfde_dag(dt.date(2028, 2, 29)) == dt.date(2027, 2, 28)  # pylint: disable=protected-access
    assert klant.get("/administratie", headers=KOP).status_code == 200
    tekst = klant.get("/administratie/instellingen", headers=KOP).text
    assert "21-06-5012" in tekst and "19-06-5012" not in tekst


def test_factuurmail_verstuurd(klant, verkopen, monkeypatch):
    from app.bram import bronnen  # pylint: disable=import-outside-toplevel
    from app.exact import verkoop  # pylint: disable=import-outside-toplevel
    assert bronnen._over_factuur("26700101", "Re: vraag", ["Factuur 26700101.pdf"]) and not bronnen._over_factuur("26700101", "Factuur 26700101", ["logo.png"])  # pylint: disable=protected-access
    gmail, outlook, paden = {}, [], []

    def _gmail(_t, pad, **_):
        paden.append(urllib.parse.unquote_plus(pad))
        if pad == "/settings/sendAs":
            return {"sendAs": [{"sendAsEmail": "ik@club.nl", "isPrimary": True}]}
        if pad.startswith("/messages?"):
            return {"messages": [{"id": i} for i in gmail]}
        return gmail[pad.split("/")[2].split("?")[0]]

    def _graph(_t, pad, **_):
        paden.append(urllib.parse.unquote_plus(pad))
        if "/attachments" in pad:
            return {"value": [{"name": "Factuur 26700102.pdf"}]}
        return {"value": outlook} if "sentitems" in pad else {"mail": "ik@werk.nl"}

    def bericht(mid, label, uur, bijlage):
        return {"id": mid, "labelIds": [label], "internalDate": str(1798300000000 + uur * 3600000), "payload": {
            "headers": [{"name": "Subject", "value": "Factuur 26700101"}, {"name": "From", "value": "Ik <ik@club.nl>"}, {"name": "To", "value": "Admin <admin@klant.nl>"}],
            "parts": [{"filename": bijlage, "mimeType": "application/pdf", "body": {"attachmentId": "a", "size": 9}}]}}
    pad, _ = _opgesteld(klant)
    _akkoord(klant, pad, verwacht="756.25")
    pad2, _ = _opgesteld(klant)
    klant.post(pad2, headers=FORM, data=INVOER | {"mail_van": "ik@werk.nl"})
    _akkoord(klant, pad2, verwacht="756.25")
    monkeypatch.setattr(bronnen, "_gmail", _gmail)
    monkeypatch.setattr(bronnen, "_graph", _graph)
    # een concept telt niet, en een mail zonder deze factuur ook niet
    gmail.update(x=bericht("x", "DRAFT", 0, "Factuur 26700101.pdf"), y=bericht("y", "SENT", 0, "Factuur 1.png"))
    with _c() as c:
        assert verkoop.verzonden_zoeken(c) == (0, 2, [])
    assert "nog niet verstuurd" in klant.get("/administratie/facturen", headers=KOP).text
    assert any('in:sent' in p and 'filename:"Factuur 26700101.pdf"' in p for p in paden)
    # de eerste keer telt, niet een latere herinnering; in Outlook ook met een ander onderwerp
    gmail.update(b=bericht("b", "SENT", 9, "Factuur 26700101.pdf"), a=bericht("a", "SENT", 1, "Factuur 26700101.pdf"))
    outlook.append({"id": "o", "subject": "Iets anders", "sentDateTime": "2026-12-26T18:00:00Z", "hasAttachments": True, "webLink": "https://outlook.office365.com/x",
                    "toRecipients": [{"emailAddress": {"address": "Admin@klant.nl"}}]})
    r = klant.post("/administratie/facturen/verzonden", headers=FORM, follow_redirects=False)
    assert "2 facturen verstuurd, 0 nog niet" in urllib.parse.unquote_plus(r.headers["location"])
    t = klant.get("/administratie/facturen", headers=KOP).text
    assert "#all/a" in t and "#all/b" not in t and "https://outlook.office365.com/x" in t and "26-12-2026 19:00" in t and "nog niet verstuurd" not in t
    assert "aan admin@klant.nl" in klant.get(pad, headers=KOP).text and "Bekijk de mail" in klant.get(pad, headers=KOP).text
    n = len(paden)
    with _c() as c:
        assert verkoop.verzonden_zoeken(c) == (0, 0, []) and len(paden) == n  # klaar: niet meer zoeken
    assert "staat al bij Verzonden" in urllib.parse.unquote_plus(klant.post(pad + "/verstuurd", headers=FORM, data={"niet": "1"}, follow_redirects=False).headers["location"])
    # zelf doorgeven, en terugdraaien; een postbus die niet lukt, wordt gemeld
    gmail.clear()
    outlook.clear()
    pad, _ = _opgesteld(klant)
    monkeypatch.setattr(bronnen, "gmail_concept", lambda t, ruw: "c")
    _akkoord(klant, pad, verwacht="756.25")

    def stuk(*_a, **_k):
        raise bronnen.BronFout("weg")
    monkeypatch.setattr(bronnen, "gmail_verzonden", stuk)
    with _c() as c:
        assert verkoop.verzonden_zoeken(c) == (0, 1, ["ik@voorbeeld.nl"])
    klant.post(pad + "/verstuurd", headers=FORM, data={"datum": "2026-12-20"})
    assert "op 20-12-2026, door jou doorgegeven" in klant.get(pad, headers=KOP).text
    klant.post(pad + "/verstuurd", headers=FORM, data={"niet": "1"})
    assert "Op een andere manier verstuurd" in klant.get(pad, headers=KOP).text
    assert "toekomst" in urllib.parse.unquote_plus(klant.post(pad + "/verstuurd", headers=FORM, data={"datum": "2099-01-01"}, follow_redirects=False).headers["location"])


def test_taken_en_administratie(klant, exact, monkeypatch):
    from app.exact import taken as koppel, uitlezen  # pylint: disable=import-outside-toplevel
    from app.taken import web as taken_web  # pylint: disable=import-outside-toplevel
    agenda = []
    monkeypatch.setattr(taken_web, "agenda_op_achtergrond", lambda ids, weg=None: agenda.extend(ids))
    monkeypatch.setattr(koppel, "op_achtergrond", lambda: None)
    nr = iter(range(1, 99))
    basis = {"startdatum": None, "starttijd": None, "aangemaakt": dt.datetime(2026, 12, 1, 12, tzinfo=dt.timezone.utc), "betaallink": "", "reeks_id": None, "bericht_id": None}
    assert koppel.lees_taak(basis | {"titel": "Betalen: Klonabel € 1.234,50", "beschrijving": ""})["bedrag"] == Decimal("1234.50")
    assert koppel.lees_taak(basis | {"titel": "Boodschappen", "beschrijving": ""}) is None and koppel.lees_taak(basis | {"titel": "Factuur sturen", "beschrijving": ""})["zwak"]
    assert koppel._namen("Betalen: Klonabel B.V. via Stripe") == {"klonabel"}  # pylint: disable=protected-access

    with _c() as c:
        c.execute("DELETE FROM takenbord")
        c.execute("DELETE FROM post_berichten WHERE extern_id LIKE 'adm-%%'")
        kid = c.execute("INSERT INTO post_koppelingen (soort, naam, account) VALUES ('google', 'Test', 'adm@voorbeeld.nl') RETURNING id").fetchone()["id"]
        c.execute("INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('dagboek', '24', %s)", (json.dumps({"Code": "24", "Description": "SNS", "Type": 12, "GLAccountCode": "2299"}),))

        def mail(naam, adres, onderwerp="Uw factuur"):
            return c.execute("""INSERT INTO post_berichten (koppeling_id, extern_id, van_naam, van_adres, onderwerp, ontvangen) VALUES (%s, %s, %s, %s, %s, '2026-12-01 10:00+01')
                                RETURNING id""", (kid, f"adm-{next(nr)}", naam, adres, onderwerp)).fetchone()["id"]

        def taak(titel, bericht=None, oms=""):
            return c.execute("INSERT INTO takenbord (titel, bericht_id, beschrijving, status, aangemaakt) VALUES (%s, %s, %s, 'gepland', '2026-12-01 11:00+01') RETURNING id",
                             (titel, bericht, oms)).fetchone()["id"]

        def betaald(naam, bedrag, datum=dt.date(2026, 12, 5), oms=""):
            n = next(nr)
            eid = f"00000000-0000-0000-0007-{n:012d}"
            for regel, (rek, b) in enumerate([("2299", -bedrag), ("1600", bedrag)], 1):
                c.execute("""INSERT INTO exact_regels (id, entry_id, datum, jaar, periode, dagboek, boekstuk, regel, rekening, relatie_naam, omschrijving, bedrag)
                             VALUES (%s, %s, %s, 2026, 12, '24', %s, %s, %s, %s, %s, %s)""", (f"00000000-0000-0000-0006-{n * 10 + regel:012d}", eid, datum, 900 + n, regel, rek, naam, oms or naam, b))

        def stuk(naam, nummer, totaal, ref="", **extra):
            g = uitlezen.normaliseer({"soort": "inkoop", "tegenpartij": {"naam": naam}, "factuurnummer": nummer, "factuurdatum": "2026-12-01", "totaal": totaal, "valuta": "EUR"} | extra)
            return c.execute("INSERT INTO adm_stukken (bron, hash, ref, naam, status, gelezen) VALUES ('mail', %s, %s, 'f.pdf', 'klaar', %s) RETURNING id",
                             (f"taak-{next(nr)}", ref, json.dumps(g, default=str))).fetchone()["id"]

        def stand(tid):
            return c.execute("SELECT * FROM takenbord WHERE id = %s", (tid,)).fetchone()
        # Klonabel: geen stuk, wel een mail; bedrag en naam staan in de bank
        m1 = mail("Klonabel", "billing@klonabel.net")
        t1 = taak("Betalen: Klonabel € 49,95", m1, "Uit de mail\nBedrag: € 49,95\nGeen betaallink gevonden: x")
        t2 = taak("Betalen: Klonabel € 49,95", mail("Klonabel", "billing@klonabel.net"))  # de volgende maand: een betaling telt maar een keer
        betaald("Klonabel B.V.", Decimal("49.95"))
        # met een stuk uit dezelfde mail, dat nog niet betaald is
        m3 = mail("Hostpartij", "x@hostpartij.nl")
        s3 = stuk("Hostpartij BV", "H-2026-77", "121.00", f"mail:{m3}:f.pdf")
        t3 = taak("Betalen: Hostpartij € 121,00", m3)
        # zelf gemaakt, zonder mail: alleen een vraag
        t4 = taak("Drukkerij Jansen betalen € 80,00")
        betaald("Drukkerij Jansen", Decimal("80"))
        # ander onderwerp, of een betaling van voor de mail
        t5, t6 = taak("Bellen met Klonabel"), taak("Betalen: Oudbedrijf € 10,00", mail("Oudbedrijf", "a@oudbedrijf.nl"))
        betaald("Oudbedrijf", Decimal("10"), dt.date(2026, 11, 1))
        # btw-aangifte en Exact: het factuurnummer van KPN (geboekt, niet meer open)
        c.execute("INSERT INTO adm_btw_ingediend (jaar, maand) VALUES (2026, 11)")
        t7, t8 = taak("Btw-aangifte november indienen"), taak("Btw-aangifte december indienen")
        t9 = taak("Betalen: KPN factuur F2026-1001", mail("KPN", "f@kpn.com"))
        c.execute("INSERT INTO exact_sync (bron, stand) VALUES ('open_inkoop', 0) ON CONFLICT (bron) DO UPDATE SET bijgewerkt = now()")
        c.execute("UPDATE exact_regels SET bijgewerkt = now() - interval '1 hour'")
        assert koppel.bijwerken(c) == (3, 1)
        assert stand(t1)["status"] == "afgerond" and "05-12-2026" in stand(t1)["adm_info"] and "€\u00a049,95" in stand(t1)["adm_info"]
        assert [stand(x)["status"] for x in (t2, t3, t4, t5, t6, t8)] == ["gepland"] * 6 and stand(t3)["adm_stuk"] == s3 and "Drukkerij Jansen" in stand(t4)["adm_hint"]
        assert stand(t7)["status"] == "afgerond" and stand(t9)["status"] == "afgerond" and "26600002" in stand(t9)["adm_info"] and set(agenda) == {t1, t7, t9}
    pagina = klant.get("/taken", headers=KOP).text
    assert "Lijkt al gedaan" in pagina and f"/administratie/stuk/{s3}" in pagina and "Door Administratie: op 05-12-2026" in pagina
    # overgemaakt melden rondt af; toch niet: de taak komt terug
    klant.post(f"/administratie/stuk/{s3}/betalen", headers=FORM, data={"gedaan": "1"})
    with _c() as c:
        assert koppel.bijwerken(c)[0] == 1 and "overgemaakt" in stand_van(c, t3)["adm_info"]
    klant.post(f"/administratie/stuk/{s3}/betalen", headers=FORM, data={"gedaan": "0"})
    # nee is nee, en een taak die Martijn weer openzet blijft open
    klant.post(f"/taken/{t4}/administratie", headers=FORM, data={})
    klant.post(f"/taken/{t7}/status", headers=FORM, data={"status": "actief"})
    with _c() as c:
        assert koppel.bijwerken(c) == (0, 0)
        assert stand_van(c, t3)["status"] == "nieuw" or stand_van(c, t3)["status"] == "gepland"
        assert stand_van(c, t4)["status"] == "gepland" and stand_van(c, t7)["status"] == "actief"
        c.execute("UPDATE takenbord SET adm_nee = '[]' WHERE id = %s", (t4,))
        koppel.bijwerken(c)
    klant.post(f"/taken/{t4}/administratie", headers=FORM, data={"ja": "1"})
    with _c() as c:
        assert stand_van(c, t4)["status"] == "afgerond"
        c.execute("DELETE FROM takenbord")
        c.execute("DELETE FROM post_koppelingen WHERE id = %s", (kid,))


def stand_van(c, tid):
    return c.execute("SELECT * FROM takenbord WHERE id = %s", (tid,)).fetchone()


def test_klant_staat_dubbel_in_exact(klant, verkopen, monkeypatch):
    from app.exact import verkoop  # pylint: disable=import-outside-toplevel
    monkeypatch.setattr(verkoop.claude, "gesprek", lambda *a, **k: json.dumps(_offerte(klant={"naam": "UpperTest BV"}, soort="opdracht", totaal_excl=None)))
    een, twee = "aaaaaaaa-0000-0000-0000-0000000000e1", "aaaaaaaa-0000-0000-0000-0000000000e2"
    with _c() as c:
        for i, code in ((een, "301"), (twee, "302")):
            c.execute("INSERT INTO exact_stam (soort, sleutel, gegevens) VALUES ('relatie', %s, %s)", (i, json.dumps(
                {"ID": i, "Code": code, "Name": "Upper Test B.V.", "IsSales": True, "City": "Plaats" + code, "Email": "fin@test.nl"})))
        verkoop.aanleveren(c, "tekst", tekst="UpperTest, managementfee")
        verkoop.lees_nieuwe(c)
        l = verkoop.lijst(c)
        v = l["te_doen"][0]
        assert v["relatie"] == "" and v["lijkt"] == [een, twee] and v["mist"][0] == "welke klant in Exact dit is" and not v["let_op"]
    pad = f"/administratie/facturen/{v['id']}"
    t = klant.get(pad, headers=KOP).text
    assert "staat vaker in Exact" in t and "Plaats302" in t and "Upper Test B.V. (nr. 301, Plaats301)" in t and "nog niet als klant" not in t
    assert "Er mist nog" in _akkoord(klant, pad, verwacht="363.00") and not verkopen.nep.posts
    klant.post(pad + "/klant", headers=FORM, data={"relatie": twee})
    with _c() as c:
        rijen = c.execute("SELECT relatie, mail_aan FROM adm_verkoop").fetchall()
        assert len(rijen) == 3 and all(r["relatie"] == twee and r["mail_aan"] == "fin@test.nl" for r in rijen)  # ook de andere termijnen
        # is er maar aan een van de twee gefactureerd, dan is dat hem
        c.execute("""INSERT INTO exact_regels (id, entry_id, datum, jaar, periode, dagboek, boekstuk, regel, rekening, relatie_code, bedrag)
                     VALUES (gen_random_uuid(), gen_random_uuid(), '2026-10-01', 2026, 10, '70', 1, 1, '8000', '301', -5)""")
        assert verkoop.zoek_klant(vs.Gegevens(c), {"naam": "Upper Test"}, verkoop.laatst_gefactureerd(c)) == een
        # echt nieuw: dan mag het, en dat blijft zo na opslaan
        c.execute("UPDATE adm_verkoop SET relatie = ''")
    klant.post(pad + "/klant", headers=FORM, data={"nieuw": "1"})
    klant.post(pad, headers=FORM, data=INVOER | {"relatie": "", "klant_naam": "UpperTest BV", "klant_adres": "Straat 1", "klant_postcode": "1234 AB", "klant_plaats": "Stad"})
    t = klant.get(pad, headers=KOP).text
    assert "staat vaker in Exact" not in t and "nog niet als klant in Exact" in t and "Akkoord: maak" in t


def test_factuurdatum_later(klant, verkopen):
    from app.exact import verkoop  # pylint: disable=import-outside-toplevel
    vandaag = verkoop._vandaag()  # pylint: disable=protected-access
    later = vandaag + dt.timedelta(days=5)
    pad, _ = _opgesteld(klant)
    klant.post(pad, headers=FORM, data=INVOER | {"datum": later.isoformat()})
    t = klant.get(pad, headers=KOP).text
    assert f'min="{vandaag}"' in t and f'value="{later}"></label>' in t  # de geplande datum staat al ingevuld
    for fout in (vandaag - dt.timedelta(days=1), vandaag + dt.timedelta(days=800)):
        assert "vandaag of een latere dag" in _akkoord(klant, pad, verwacht="756.25", factuurdatum=fout.isoformat())
    assert not verkopen.nep.posts and "is gemaakt" in _akkoord(klant, pad, verwacht="756.25", factuurdatum=later.isoformat())
    assert [b["InvoiceDate"] for p, b in verkopen.nep.posts if "salesinvoice" in p] == [f"{later}T00:00:00"] * 2
    assert f"Factuurdatum: {later:%d-%m-%Y}" in klant.get(pad, headers=KOP).text
    # Exact nam een andere datum: stoppen voor hij definitief is
    pad, vid = _opgesteld(klant)
    verkopen.scheef = 10
    _akkoord(klant, pad, verwacht="756.25", factuurdatum=later.isoformat())
    f = list(verkopen.facturen.values())[-1]
    f.update(AmountFC=756.25, InvoiceDate="/Date(1767225600000)/")
    assert "in plaats van" in _akkoord(klant, pad) and len(_posts(verkopen, "PrintedSalesInvoices")) == 1
    f["InvoiceDate"] = f"/Date({int(dt.datetime.combine(later, dt.time(), dt.timezone.utc).timestamp() * 1000)})/"
    assert "is gemaakt" in _akkoord(klant, pad) and _posts(verkopen, "PrintedSalesInvoices")[1]["InvoiceDate"] == f"{later}T00:00:00"
    with _c() as c:
        assert verkoop.haal(c, vid)["factuurdatum"] == later
