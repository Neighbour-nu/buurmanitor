"""Administratie fase 1: koppelen met Exact, ophalen (sync), Mollie, btw narekenen tegen Petra's Excel.
Exact en Mollie zijn nagebootst. De databasetests draaien alleen met TEST_DATABASE_URL.
Draaien in een eigen proces: python -m pytest tests/test_administratie.py (zie tests/alles.sh).
"""
import datetime as dt
import io
import json
import os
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
os.environ["MOLLIE_TOKEN"] = "access_test"
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-test")

import pytest

from app.exact import api, betalingen, btw, mollie, ophalen

DB = bool(os.environ.get("TEST_DATABASE_URL"))
KOP = {"Remote-User": "martijn", "X-Proxy-Geheim": "test-geheim"}
FORM = KOP | {"Origin": "https://buurmanitor.neighbour.nu"}
D = 252499


# ---------------------------------------------------------------- zonder database

def test_datum_en_auth_url():
    assert api.datum("/Date(1772409600000)/").date() == dt.date(2026, 3, 2)
    assert api.datum(None) is None
    url = api.auth_url("abc")
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    assert url.startswith("https://start.exactonline.nl/api/oauth2/auth?")
    assert q["redirect_uri"] == ["https://buurmanitor.neighbour.nu/exact/terug"] and q["state"] == ["abc"]
    assert q["client_id"] == [os.environ["EXACT_CLIENT_ID"]] and "client_secret" not in q


def test_rubriek_van():
    hoog = {"Description": "BTW hoog", "Percentage": 21, "VATTransactionType": "B"}
    assert btw.rubriek_van("2", hoog, "verkoop") == "1a" and btw.rubriek_van("2", hoog, "inkoop") == "5b"
    assert btw.rubriek_van("3", {"Description": "laag", "Percentage": 0.09}, "verkoop") == "1b"
    assert btw.rubriek_van("0", {"Description": "Geen btw", "Percentage": 0}, "verkoop") == "1e"
    # Kosten zonder btw in een verkoopboeking (Stripe) zijn geen omzet; echte omzet zonder btw staat wel in 1e
    ind = {"codes": {"0": {"Description": "Geen btw", "Percentage": 0}}, "dagboeken": {"70": {"Type": 20}}, "btw_rekeningen": set(),
           "overschrijven": {}, "rekeningen": {"55400": {"BalanceType": "W", "Type": 121}, "80080": {"BalanceType": "W", "Type": 110}}}
    regel = {"dagboek": "70", "btw_code": "0", "btw_bedrag": Decimal(0)}
    assert btw.rubriceer({**regel, "rekening": "55400", "bedrag": Decimal("0.29")}, ind) is None
    assert btw.rubriceer({**regel, "rekening": "80080", "bedrag": Decimal("-50")}, ind)[:2] == ("1e", Decimal(50))
    assert btw.rubriek_van("7", {"Description": "Verlegd", "Charged": True, "Percentage": 21}, "inkoop") == "2a"
    assert btw.rubriek_van("8", {"Description": "Diensten binnen EU", "Percentage": 21}, "inkoop") == "4b"
    assert btw.rubriek_van("9", {"Description": "Import buiten EU", "Percentage": 21}, "inkoop") == "4a"
    assert btw.rubriek_van("4", {"Description": "ICP", "EUSalesListing": "S", "Percentage": 0}, "verkoop") == "3b"
    assert btw.rubriek_van("2", hoog, "verkoop", {"2": "1c"}) == "1c"


def test_venster():
    from app.exact import web as exact_web  # pylint: disable=import-outside-toplevel
    assert exact_web.venster(dt.date(2026, 12, 21)) == ([(2026, 10), (2026, 11), (2026, 12)], dt.date(2026, 10, 1))
    assert exact_web.venster(dt.date(2027, 1, 5)) == ([(2026, 11), (2026, 12), (2027, 1)], dt.date(2026, 11, 1))
    assert exact_web.venster(dt.date(2027, 2, 28))[1] == dt.date(2026, 12, 1)


def _petra_excel(met_uitkomsten=False):
    import openpyxl  # pylint: disable=import-outside-toplevel
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Aangifte OB 2026"
    ws["B2"] = "AANGIFTE OMZETBELASTING 2026"
    for i, m in enumerate(btw.MAANDEN):
        ws.cell(6, 3 + i, m)
    ws["A8"], ws["B8"], ws["E8"] = "1A", "OMZET 21 %", "=600+400"
    ws["A9"], ws["B9"], ws["E9"] = "1B", "OMZET 9%", 100
    ws["A13"], ws["B13"] = "1E", "O%/ELDERS BELAST"
    ws["B25"] = "BEREKENING BELASTING"
    ws["A27"], ws["B27"], ws["E27"] = "1A", "OMZET 21 %", "=E8*0.21"
    ws["A28"], ws["B28"], ws["E28"] = "1B", "OMZET9%", "=E9*0.09"
    ws["A37"], ws["B37"], ws["E37"] = "5B", "VOORBELASTING", 42
    ws["B40"], ws["E40"] = "TOTAAL", "=E27+E28-E37"
    if met_uitkomsten:  # zoals in een bestand dat Excel heeft opgeslagen: dan staan er getallen
        ws["E8"], ws["E27"], ws["E28"], ws["E40"] = 1000, 210, 9, 177
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


def test_lees_petra():
    for uitkomsten in (False, True):
        cijfers = btw.lees_petra(_petra_excel(uitkomsten))
        m = cijfers[3]
        assert m["grondslag_1a"] == 1000 and m["grondslag_1b"] == 100 and m["voorbelasting"] == 42
        assert m["btw_1a"] == Decimal("210.00") and m["btw_1b"] == Decimal("9.00") and m["totaal"] == 177
        assert set(cijfers) == {3}
    with pytest.raises(ValueError):
        import openpyxl  # pylint: disable=import-outside-toplevel
        b = io.BytesIO()
        openpyxl.Workbook().save(b)
        btw.lees_petra(b.getvalue())


# ---------------------------------------------------------------- nagebootst Exact en Mollie

def _r(d):
    return {"d": d}


def _tl(i, ts, entry, regel, dagboek, rekening, bedrag, btw_code="", btw_bedrag=None, relatie=("", ""), oms="", periode=3, nr=1):
    return {"ID": f"00000000-0000-0000-0000-{i:012d}", "EntryID": f"00000000-0000-0000-0001-{entry:012d}", "Timestamp": ts,
            "Date": "/Date(1772409600000)/", "FinancialYear": 2026, "FinancialPeriod": periode, "JournalCode": dagboek,
            "EntryNumber": nr, "LineNumber": regel, "Type": 20, "GLAccountCode": f"  {rekening}", "GLAccountDescription": f"rek {rekening}",
            "AccountCode": relatie[0], "AccountName": relatie[1], "Description": oms, "AmountDC": bedrag, "AmountVATBaseFC": None,
            "AmountVATFC": btw_bedrag, "VATCode": f"  {btw_code}" if btw_code else "", "VATPercentage": None, "InvoiceNumber": None, "YourRef": "",
            "PaymentReference": "", "Document": None, "Status": 20, "Currency": "EUR"}


KPN = ("  100", "KPN B.V.")
PAGINA1 = [_tl(1, 1, 1, 0, "70", "1300", 1210, "2"),  # kopregel (LineNumber 0): telt niet mee
           _tl(2, 2, 1, 1, "70", "1300", 1210),
           _tl(3, 3, 1, 2, "70", "8000", -1000, "2", -210),
           _tl(4, 4, 1, 3, "70", "1510", -210),
           _tl(5, 5, 2, 1, "70", "8000", -100, "3", -9)]
PAGINA2 = [_tl(6, 6, 3, 1, "60", "1600", -121, relatie=KPN, nr=11), _tl(7, 7, 3, 2, "60", "4500", 100, "5", 21, relatie=KPN, nr=11),
           _tl(8, 8, 3, 3, "60", "1500", 21, relatie=KPN, nr=11),
           _tl(9, 9, 4, 1, "60", "1600", -121, relatie=KPN, nr=12), _tl(10, 10, 4, 2, "60", "4500", 100, "5", 21, relatie=KPN, nr=12),
           _tl(11, 11, 4, 3, "60", "1500", 21, relatie=KPN, nr=12),
           _tl(12, 12, 5, 1, "24", "1100", 82.87, oms="TransIP B.V. FACTUUR F0000.2612", nr=21),
           _tl(13, 13, 5, 2, "24", "2299", -82.87, oms="TransIP B.V. FACTUUR F0000.2612", nr=21),
           _tl(14, 14, 6, 1, "90", "4500", 5, nr=31),  # wordt hieronder als verwijderd gemeld
           _tl(15, 15, 7, 1, "24", "17200", -10000, "0", 0, oms="Terugboeking voorschot", nr=22)]  # rekening-courant: geen omzet

STAM = {
    "financial/GLAccounts": [{"ID": "g1", "Code": c, "Description": d, "Type": t} for c, d, t in [
        ("8000", "Omzet", 110), ("4500", "Telefoon", 120), ("1300", "Debiteuren", 20), ("1600", "Crediteuren", 22),
        ("1500", "Btw te vorderen", 24), ("1510", "Btw af te dragen", 24), ("1100", "SNS", 12), ("2299", "Tussenrekening", 90)]]
        + [{"ID": "g2", "Code": "  17200", "Description": "R/c M.J.H. Buurman", "Type": 90, "BalanceType": "B"}],
    "vat/VATCodes": [{"ID": "v1", "Code": "  2", "Description": "BTW hoog verkoop", "Percentage": 0.21, "VATTransactionType": "S",
                      "GLToPayCode": "1510", "Type": "E"},
                     {"ID": "v2", "Code": "  3", "Description": "BTW laag verkoop", "Percentage": 0.09, "VATTransactionType": "S",
                      "GLToPayCode": "1510", "Type": "E"},
                     {"ID": "v3", "Code": "  5", "Description": "BTW hoog inkoop", "Percentage": 0.21, "VATTransactionType": "P",
                      "GLToClaimCode": "  1500", "Type": "E"},
                     {"ID": "v4", "Code": "  0", "Description": "Geen BTW", "Percentage": 0, "VATTransactionType": "B", "Type": "N"}],
    "financial/Journals": [{"ID": "j1", "Code": "70", "Description": "Verkoopboek", "Type": 20},
                           {"ID": "j2", "Code": "60", "Description": "Inkoopboek", "Type": 22},
                           {"ID": "j3", "Code": "  24", "Description": "Zakelijke rekening SNS", "Type": 12, "GLAccountCode": "  2299"},
                           {"ID": "j4", "Code": "90", "Description": "Memoriaal", "Type": 30}],
    "bulk/CRM/Accounts": [{"ID": "a1", "Code": "  100", "Name": "KPN B.V.", "IsSupplier": True}],
    "read/financial/Returns": [],
    "read/financial/PayablesList": [{"HID": 7, "AccountName": "KPN B.V.", "Amount": -121, "YourRef": "K1", "EntryNumber": 12}],
    "read/financial/ReceivablesList": [],
}


class NepExact:
    def __init__(self):
        self.verzoeken = []
        self.refresh = 0

    def __call__(self, verzoek, timeout):
        url = urllib.parse.urlsplit(verzoek.full_url)
        q = urllib.parse.parse_qs(url.query)
        self.verzoeken.append((verzoek.get_method(), url.path, q))
        if url.path == "/api/oauth2/token":
            data = urllib.parse.parse_qs(verzoek.data.decode())
            assert data["client_secret"] == ["geheim-van-exact"]
            if data["grant_type"] == ["refresh_token"]:
                self.refresh += 1
                return 200, {}, json.dumps({"access_token": f"toegang-{self.refresh + 1}", "refresh_token": f"ververs-{self.refresh + 1}",
                                            "expires_in": "600"}).encode()
            assert data["code"] == ["de-code"] and data["redirect_uri"] == ["https://buurmanitor.neighbour.nu/exact/terug"]
            return 200, {}, json.dumps({"access_token": "toegang-1", "refresh_token": "ververs-1", "expires_in": "600"}).encode()
        assert verzoek.get_method() == "GET", "fase 1 schrijft niets in Exact"
        assert verzoek.headers.get("Authorization", "").startswith("Bearer toegang-")
        pad = url.path.removeprefix("/api/v1/")
        if pad == "current/Me":
            return 200, {}, json.dumps(_r({"results": [{"CurrentDivision": D, "FullName": "Martijn Buurman"}]})).encode()
        pad = pad.removeprefix(f"{D}/")
        if pad == "hrm/Divisions":
            return 200, {}, json.dumps(_r({"results": [{"Code": D, "Description": "Neighbour Holding B.V."}]})).encode()
        if pad in STAM:
            return 200, {}, json.dumps(_r({"results": STAM[pad]})).encode()
        if pad == "sync/Financial/TransactionLines":
            stand = int(q["$filter"][0].split("gt ")[1].rstrip("L"))
            rijen = [r for r in PAGINA1 + PAGINA2 if r["Timestamp"] > stand][:5]
            return 200, {}, json.dumps(_r({"results": rijen})).encode()
        if pad == "sync/Deleted":
            stand = int(q["$filter"][0].split("gt ")[1].rstrip("L"))
            rijen = [{"Timestamp": 20, "EntityKey": PAGINA2[-1]["ID"], "EntityType": 1}] if stand < 20 else []
            return 200, {}, json.dumps(_r({"results": rijen})).encode()
        raise AssertionError(f"onverwacht: {url.path}")


def _mollie(verzoek, timeout):
    assert verzoek.headers["Authorization"] == "Bearer access_test"
    url = urllib.parse.urlsplit(verzoek.full_url)
    pad = url.path
    if pad == "/v2/payments":
        assert urllib.parse.parse_qs(url.query)["profileId"] == ["pfl_1"]
    antwoorden = {
        "/v2/profiles": {"profiles": [{"id": "pfl_1", "name": "Neighbour Holding B.V."}]},
        "/v2/payments": {"payments": [{"id": "tr_2", "createdAt": "2026-03-05T10:00:00+00:00", "amount": {"value": "50.00", "currency": "EUR"},
                                       "description": "Kaartje lezing", "settlementId": "stl_1"},
                                      {"id": "tr_1", "createdAt": "2020-01-01T10:00:00+00:00", "amount": {"value": "1.00", "currency": "EUR"},
                                       "description": "te oud"}]},
        "/v2/settlements": {"settlements": [{"id": "stl_1", "reference": "1234567.2603.01", "settledAt": "2026-03-10T00:00:00+00:00",
                                             "amount": {"value": "48.71", "currency": "EUR"}}]},
        "/v2/invoices": {"invoices": [{"id": "inv_1", "reference": "2026.10000", "issuedAt": "2026-04-01",
                                       "grossAmount": {"value": "1.56", "currency": "EUR"}}]},
        "/v2/balances/primary/transactions": {"balance_transactions": [
            {"id": "baltr_1", "type": "payment", "createdAt": "2026-03-05T10:00:01+00:00", "resultAmount": {"value": "48.71", "currency": "EUR"},
             "context": {"payment": {"paymentId": "tr_2"}}}]},
    }
    return json.dumps({"_embedded": antwoorden[pad], "_links": {"next": None}}).encode()


# ---------------------------------------------------------------- met database

@pytest.fixture(scope="module")
def klant():
    if not DB:
        pytest.skip("geen TEST_DATABASE_URL")
    from fastapi.testclient import TestClient  # pylint: disable=import-outside-toplevel

    from app import main  # pylint: disable=import-outside-toplevel
    with TestClient(main.app) as k:
        with main.db.pool.connection() as c:
            for t in ("exact_koppeling", "exact_stam", "exact_regels", "exact_sync", "exact_btw_rubriek", "mollie_items", "btw_petra"):
                c.execute(f"DELETE FROM {t}")
            c.execute("DELETE FROM taken WHERE naam = 'administratie'")
        yield k


def _c():
    from app.kern import db  # pylint: disable=import-outside-toplevel
    return db.pool.connection()


def test_koppelen_en_ophalen(klant, monkeypatch):
    nep = NepExact()
    monkeypatch.setattr(api, "_open", nep)
    monkeypatch.setattr(mollie, "_open", _mollie)
    monkeypatch.setattr(api, "_wacht_op_beurt", lambda: None)
    from app.exact import web as exact_web  # pylint: disable=import-outside-toplevel
    gestart = []
    monkeypatch.setattr(exact_web, "_op_achtergrond", lambda: gestart.append(1))

    r = klant.get("/administratie/instellingen", headers=KOP)
    assert r.status_code == 200 and "Koppelen met Exact" in r.text
    assert "Exact is nog niet gekoppeld" in klant.get("/administratie", headers=KOP).text
    r = klant.post("/exact/koppelen", headers=FORM, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("https://start.exactonline.nl/api/oauth2/auth?")
    staat = urllib.parse.parse_qs(urllib.parse.urlsplit(r.headers["location"]).query)["state"][0]
    # een verkeerde staat wordt geweigerd
    r = klant.get("/exact/terug?code=de-code&state=nep", headers=KOP, follow_redirects=False)
    assert "verlopen" in urllib.parse.unquote_plus(r.headers["location"])
    r = klant.get(f"/exact/terug?code=de-code&state={staat}", headers=KOP, follow_redirects=False)
    assert r.status_code == 303 and "Gekoppeld" in urllib.parse.unquote_plus(r.headers["location"]) and gestart == [1]
    with _c() as c:
        k = c.execute("SELECT * FROM exact_koppeling").fetchone()
        assert k["divisie"] == D and k["divisie_naam"] == "Neighbour Holding B.V." and k["gebruiker"] == "Martijn Buurman"
        assert "ververs-1" not in k["geheim"] and "toegang-1" not in k["toegang"]  # versleuteld

        uitslag = ophalen.alles_ophalen(c)
        assert "15 boekingsregels nieuw of gewijzigd, 1 verwijderd" in uitslag and "Mollie: 1 betalingen nieuw" in uitslag
        assert c.execute("SELECT count(*) AS n FROM exact_regels").fetchone()["n"] == 14
        assert c.execute("SELECT stand FROM exact_sync WHERE bron = 'transactieregels'").fetchone()["stand"] == 15
        assert c.execute("SELECT count(*) AS n FROM exact_stam WHERE soort = 'rekening'").fetchone()["n"] == 9
        assert c.execute("SELECT koppel FROM mollie_items WHERE soort = 'betaling'").fetchone()["koppel"] == "stl_1"
        assert c.execute("SELECT count(*) AS n FROM mollie_items").fetchone()["n"] == 4
        # alleen GET naar de administratie
        assert all(m == "GET" for m, p, _ in nep.verzoeken if p.startswith("/api/v1/"))

        # tweede keer: niets nieuws, en de sync vraagt vanaf de laatste stand
        nep.verzoeken.clear()
        uitslag = ophalen.alles_ophalen(c)
        assert "0 boekingsregels nieuw" in uitslag
        assert any("Timestamp gt 15" in q.get("$filter", [""])[0] for _, p, q in nep.verzoeken if "TransactionLines" in p)

        # bankregels op de tussenrekening
        bank = ophalen.bank_open(c)
        assert len(bank) == 1 and bank[0]["bedrag"] == Decimal("-82.87") and bank[0]["dagboek_naam"] == "Zakelijke rekening SNS"

        # btw van maart: 1a 1000/210, 1b 100/9, voorbelasting 2 x 21
        m = btw.berekenen(c, 2026)[3]
        assert m["grondslag"]["1a"] == 1000 and m["btw"]["1a"] == 210 and m["grondslag"]["1b"] == 100 and m["btw"]["1b"] == 9
        assert m["voorbelasting"] == 42 and m["voorbelasting_grootboek"] == 42 and m["saldo"] == 177
        assert m["grondslag"]["1e"] == 0  # de terugboeking naar de rekening-courant telt niet als omzet

        lev = btw.leveranciers(c, 2026)
        assert lev[0]["naam"] == "KPN B.V." and lev[0]["boekingen"] == 2 and lev[0]["rekening"] == "4500" and lev[0]["vast"] == 100

    # Petra's Excel inlezen en vergelijken
    r = klant.post("/administratie/petra", headers=FORM, data={"jaar": "2026"}, follow_redirects=False,
                   files={"bestand": ("Neighbour Holding B V  2026 Overzicht Omzetbelasting.xlsx", _petra_excel(),
                                      "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
    assert r.status_code == 303 and "ingelezen" in urllib.parse.unquote_plus(r.headers["location"])
    with _c() as c:
        v = btw.vergelijking(c, 2026)
        assert v[0]["maand"] == 3 and v[0]["klopt"], v
    r = klant.get("/administratie?jaar=2026&alles=1", headers=KOP)
    assert r.status_code == 200
    for tekst in ("Btw-aangiften 2026", "TransIP"):
        assert tekst in r.text, tekst
    i = klant.get("/administratie/instellingen", headers=KOP).text
    for tekst in ("gekoppeld", "Neighbour Holding B.V.", "KPN B.V.", "BTW hoog verkoop", "token ingesteld", "Koppeling verwijderen", "Nu bijwerken"):
        assert tekst in i, tekst
    assert "Btw-codes en rubrieken" not in r.text and "Koppeling verwijderen" not in r.text
    assert "Petra’s Excel" not in r.text and "Verschil" not in r.text
    # maart is al ingediend: dicht. Een maand die nog ingediend moet worden, staat open
    assert '<details class="btwmaand">' in r.text and '<details class="btwmaand" open>' not in r.text
    monkeypatch.setattr(betalingen, "periode", lambda c, vandaag=None: {"laatst": (2026, 2), "volgende": (2026, 3)})
    r = klant.get("/administratie?jaar=2026&alles=1", headers=KOP)
    assert '<details class="btwmaand" open>' in r.text and "nog indienen" in r.text and "Alle regels bekijken" in r.text
    # standaard alleen de laatste drie maanden: de boekingen van maart 2026 staan er dan niet (vandaag is het later)
    from app.exact import web as exact_web2  # pylint: disable=import-outside-toplevel
    if exact_web2.venster()[1] > dt.date(2026, 3, 31):
        r = klant.get("/administratie", headers=KOP)
        assert "TransIP" not in r.text and "nog 1 oudere regels open" in r.text and "Heel 2026 bekijken" in r.text

    # de regels van maart per rubriek
    r = klant.get("/administratie/btw/2026/3", headers=KOP)
    assert r.status_code == 200 and "Omzet 21% (1a) (1)" in r.text and "Voorbelasting (5b) (2)" in r.text and "KPN B.V." in r.text
    assert klant.get("/administratie/btw/2026/13", headers=KOP).status_code == 404

    # een eigen rubriek voor een code verandert de berekening
    klant.post("/administratie/btwcode", headers=FORM, data={"code": "3", "rubriek": "1c"})
    with _c() as c:
        m = btw.berekenen(c, 2026)[3]
        assert m["grondslag"]["1c"] == 100 and m["grondslag"]["1b"] == 0
    klant.post("/administratie/btwcode", headers=FORM, data={"code": "3", "rubriek": ""})
    with _c() as c:
        assert not c.execute("SELECT 1 FROM exact_btw_rubriek").fetchone()

    # een kapot bestand wordt netjes geweigerd
    r = klant.post("/administratie/petra", headers=FORM, data={"jaar": "2026"}, follow_redirects=False,
                   files={"bestand": ("x.xlsx", b"geen excel", "application/octet-stream")})
    assert "kan ik niet lezen" in urllib.parse.unquote_plus(r.headers["location"])


def test_token_vernieuwen(klant, monkeypatch):
    nep = NepExact()
    monkeypatch.setattr(api, "_open", nep)
    monkeypatch.setattr(api, "_wacht_op_beurt", lambda: None)
    with _c() as c:
        assert api.toegang(c).startswith("toegang-")  # nog geldig: geen vernieuwing
        assert nep.refresh == 0
        c.execute("UPDATE exact_koppeling SET toegang_tot = now() - interval '1 minute'")
        assert api.toegang(c) == "toegang-2" and nep.refresh == 1
        from app.clara import kluis  # pylint: disable=import-outside-toplevel
        assert kluis.open_(api.koppeling(c)["geheim"]) == "ververs-2"
        assert api.toegang(c) == "toegang-2" and nep.refresh == 1  # nu weer geldig


def test_ingetrokken_toegang(klant, monkeypatch):
    import urllib.error  # pylint: disable=import-outside-toplevel

    def weiger(verzoek, timeout):
        raise urllib.error.HTTPError(verzoek.full_url, 400, "bad", {}, io.BytesIO(b'{"error": "invalid_grant"}'))
    monkeypatch.setattr(api, "_open", weiger)
    monkeypatch.setattr(api, "_wacht_op_beurt", lambda: None)
    with _c() as c:
        c.execute("UPDATE exact_koppeling SET toegang_tot = now() - interval '1 minute'")
        with pytest.raises(api.OpnieuwKoppelen):
            api.toegang(c)
        assert "Koppelen met Exact" in api.koppeling(c)["fout"]
    assert "Opnieuw koppelen" in klant.get("/administratie/instellingen", headers=KOP).text
    assert "lopen achter" in klant.get("/administratie", headers=KOP).text


def test_bank_meekijken(klant, monkeypatch):
    """Overdag elk uur kijken, en na 'Ophalen in Exact' elke minuut tot er iets nieuws is. Alleen lezen."""
    from app.exact import bank  # pylint: disable=import-outside-toplevel
    from app.kern import planner  # pylint: disable=import-outside-toplevel
    nep = NepExact()
    monkeypatch.setattr(api, "_open", nep)
    monkeypatch.setattr(api, "_wacht_op_beurt", lambda: None)
    wachten, rondes = [], []

    def slaap(s):
        wachten.append(s)
        if len(wachten) == 3:  # na twee minuten heeft Exact een nieuwe betaling binnen
            monkeypatch.setitem(globals(), "PAGINA2", PAGINA2 + [
                _tl(16, 30, 8, 1, "24", "1100", 50, oms="Nieuwe betaling", nr=23), _tl(17, 31, 8, 2, "24", "2299", -50, oms="Nieuwe betaling", nr=23)])
    monkeypatch.setattr(bank.time, "sleep", slaap)
    echt = planner.draai
    monkeypatch.setattr(planner, "draai", lambda *a, **k: rondes.append(echt(*a, **k)))
    draden = []

    class Draad:
        def __init__(self, target, **_):
            self.target = target

        def start(self):
            draden.append(self.target)
    monkeypatch.setattr(bank.threading, "Thread", Draad)

    r = klant.post("/administratie/bank-ophalen", headers=FORM, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"https://start.exactonline.nl/docs/MenuPortal.aspx?_Division_={D}"
    klant.post("/administratie/bank-ophalen", headers=FORM, follow_redirects=False)
    assert len(draden) == 1  # nog een klik start geen tweede
    for pad in ("/administratie/instellingen", "/administratie/betalingen"):
        pagina = klant.get(pad, headers=KOP).text
        assert "kijkt mee" in pagina and "Ophalen in Exact" in pagina and 'target="_blank"' in pagina
    draden[0]()
    assert wachten == [60] * 4 and [r.split(",")[0] for r in rondes] == ["0 nieuwe bankregels"] * 2 + ["1 nieuwe bankregels", "0 nieuwe bankregels"]
    assert all(m == "GET" for m, p, _ in nep.verzoeken if p.startswith("/api/v1/"))
    assert "kijkt mee" not in klant.get("/administratie/instellingen", headers=KOP).text
    with _c() as c:
        monkeypatch.setattr(bank, "VAN", 0)
        monkeypatch.setattr(bank, "TOT", 24)
        assert "nieuwe bankregels" in bank.ronde(c)
        monkeypatch.setattr(bank, "TOT", 0)
        assert bank.ronde(c) == "'s nachts niet"

        def stuk(*_a, **_k):
            raise api.ExactFout("Exact is nu niet bereikbaar")
        monkeypatch.setattr(bank.ophalen, "boekingen", stuk)
        assert bank.kijk(c) == (0, "Exact: Exact is nu niet bereikbaar")
        assert c.execute("SELECT fout FROM exact_koppeling").fetchone()["fout"] is None
        k = c.execute("SELECT * FROM exact_koppeling").fetchone()
        c.execute("DELETE FROM exact_koppeling")
        assert "nog niet gekoppeld" in bank.kijk(c)[1] and k
    assert "Koppel eerst" in urllib.parse.unquote_plus(klant.post("/administratie/bank-ophalen", headers=FORM, follow_redirects=False).headers["location"])
