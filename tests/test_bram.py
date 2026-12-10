"""Bram: mail uit Gmail en Outlook ophalen, sorteren (op regels en met Claude) en na een klik opruimen.

De Gmail-, Outlook- en Claude-antwoorden zijn nagebootst. De database- en schermtests draaien alleen met
TEST_DATABASE_URL (een lege, wegwerpbare database). Draaien in een eigen proces: python -m pytest tests/test_bram.py.
"""
import base64
import datetime as dt
import json
import os
import re
import threading
import urllib.parse

os.environ.setdefault("DATABASE_URL", os.environ.get("TEST_DATABASE_URL", "postgresql://niemand@localhost/niets"))
os.environ.pop("POLITIEK_DATABASE_URL", None)
os.environ.pop("ZEROHERO_DATABASE_URL", None)
os.environ["PROXY_GEHEIM"] = "test-geheim"
os.environ["BUURMANITOR_PLANNER"] = "0"
os.environ["PORTAL_HOST"] = "buurmanitor.neighbour.nu"
os.environ["KLUIS_SLEUTEL"] = "x5uAUzkCJN3hNJmsXBi9zLvb2Bw7l2X1z0hYwW9U6Ck="
os.environ["GOOGLE_CLIENT_ID"] = "123.apps.googleusercontent.com"
os.environ["GOOGLE_CLIENT_SECRET"] = "GOCSPX-test"
os.environ["MS_CLIENT_ID"] = "00000000-0000-0000-0000-000000000001"
os.environ["MS_CLIENT_SECRET"] = "ms-geheim"
os.environ["ANTHROPIC_API_KEY"] = "sk-test"

import pytest  # noqa: E402

from app.bram import bronnen, sync, web  # noqa: E402
from app.kern import claude, config  # noqa: E402

DB = bool(os.environ.get("TEST_DATABASE_URL"))
KOP = {"Remote-User": "martijn", "X-Proxy-Geheim": "test-geheim"}
FORM = KOP | {"Origin": "https://buurmanitor.neighbour.nu"}
UTC = dt.timezone.utc



def _eerste_ophaalronde_klaar():
    """Na het koppelen haalt Bram de mail op de achtergrond op; wacht daarop."""
    for t in threading.enumerate():
        if t.name == "bram-eerste-keer":
            t.join(20)

def _b64(t):
    return base64.urlsafe_b64encode(t.encode()).decode().rstrip("=")


def gmail_ruw(mid, van, onderwerp, tekst="", labels=("INBOX", "UNREAD"), uur=1, extra=()):
    return {"id": mid, "threadId": "t" + mid, "snippet": tekst[:60], "labelIds": list(labels),
            "internalDate": str(int((dt.datetime.now(UTC) - dt.timedelta(hours=uur)).timestamp() * 1000)),
            "payload": {"mimeType": "multipart/alternative",
                        "headers": [{"name": "From", "value": van}, {"name": "To", "value": "martijn@neighbour.nu"},
                                    {"name": "Subject", "value": onderwerp}, *extra],
                        "parts": [{"mimeType": "text/html", "body": {"data": _b64(f"<p>{tekst}</p><style>x{{}}</style>")}},
                                  {"mimeType": "text/plain", "body": {"data": _b64(tekst)}}]}}


# ---------------------------------------------------------------- pure functies

def test_gmail_bericht_lezen(monkeypatch):
    ruw = gmail_ruw("m1", '"Jan de Vries" <Jan@Club.nl>', "Lezing in maart?", "Kun je op 12 maart een lezing geven?",
                    extra=[{"name": "List-Unsubscribe", "value": "<mailto:x>"}])
    monkeypatch.setattr(bronnen, "_http", lambda url, **kw: ruw)
    b = bronnen.gmail_bericht("tok", "m1", "martijn@neighbour.nu", met_tekst=True)
    assert b["van_naam"] == "Jan de Vries" and b["van_adres"] == "jan@club.nl" and b["onderwerp"] == "Lezing in maart?"
    assert not b["gelezen"] and b["nieuwsbrief"] and b["tekst"] == "Kun je op 12 maart een lezing geven?"
    assert b["link"].startswith("https://mail.google.com/mail/u/?authuser=martijn%40neighbour.nu#all/m1")
    assert b["labels"] == ["INBOX", "UNREAD"]


def test_html_naar_tekst():
    assert bronnen.html_naar_tekst("<style>p{}</style><p>Hoi&nbsp;Martijn</p><p>Groet</p>") == "Hoi\xa0Martijn\n Groet"


def test_mail_html_veilig():
    from app.bram import mailhtml  # pylint: disable=import-outside-toplevel
    vies = ('<html><head><title>Nieuwsbrief</title><meta http-equiv="refresh" content="0;url=https://kwaad.nl"><base href="https://kwaad.nl/">'
            '<style>p{color:red}</style><link rel="stylesheet" href="https://x.nl/s.css"></head><body onload="steel()">'
            '<p onclick="steel()">Hallo <b>Martijn</b> &amp; co</p><script>steel()</script><iframe src="https://kwaad.nl"></iframe>'
            '<a href="javascript:steel()">klik</a> <a href="https://zerohero.one/boek" target="_self">Naar de shop</a>'
            '<img src="cid:logo123"><img src="https://tracker.nl/pixel.gif" width="1"><form action="https://x.nl"><input name="w"></form>'
            '<div style="background:url(javascript:steel())">x</div><!--[if mso]><p>outlook</p><![endif]--></body></html>')
    uit = mailhtml.schoon(vies, {"logo123": "data:image/png;base64,AAAA"})
    for slecht in ("<script", "steel()", "<iframe", "javascript:", "onload", "onclick", "<meta", "<base", "<link", "<form", "<input", "<title", "outlook"):
        assert slecht not in uit, slecht
    assert "<p>Hallo <b>Martijn</b> &amp; co</p>" in uit and "<style>p{color:red}</style>" in uit
    assert '<a href="https://zerohero.one/boek" target="_blank" rel="noopener noreferrer">Naar de shop</a>' in uit
    assert '<img src="data:image/png;base64,AAAA">' in uit and mailhtml.heeft_externe_beelden(uit)
    assert not mailhtml.heeft_externe_beelden('<img src="data:image/png;base64,AA">')
    geblokt, aantal = mailhtml.schoon_met_telling(vies + '<td style="background-image:url(https://x.nl/a.png)">t</td><style>.a{background:url("https://x.nl/b.png")}</style>',
                                                  beelden=False)
    assert "tracker.nl" not in geblokt and "x.nl/a.png" not in geblokt and "x.nl/b.png" not in geblokt and aantal == 3
    assert 'width="1"' in geblokt  # de rest van de afbeelding blijft, alleen de bron gaat eruit
    zonder, met = mailhtml.document(uit), mailhtml.document(uit, beelden=True)
    assert "img-src data:;" in zonder and "img-src data: https: http:;" in met and "default-src 'none'" in zonder and '<base target="_blank">' in zonder
    assert mailhtml.linkify('Zie https://pro-helmond.nl/agenda. En <b>dit</b> "x"') == \
        'Zie <a href="https://pro-helmond.nl/agenda" target="_blank" rel="noopener noreferrer">https://pro-helmond.nl/agenda</a>. En &lt;b&gt;dit&lt;/b&gt; &quot;x&quot;'


def test_gmail_html_met_ingesloten_afbeelding(monkeypatch):
    import base64  # pylint: disable=import-outside-toplevel
    b64 = lambda t: base64.urlsafe_b64encode(t.encode()).decode().rstrip("=")  # noqa: E731
    bericht = {"threadId": "t1", "payload": {"mimeType": "multipart/related", "headers": [{"name": "From", "value": "Club <a@b.nl>"}, {"name": "Subject", "value": "Hoi"}],
               "parts": [{"mimeType": "multipart/alternative", "parts": [
                   {"mimeType": "text/plain", "body": {"data": b64("Hoi, zie de site")}},
                   {"mimeType": "text/html", "body": {"data": b64('<p>Hoi, zie <a href="https://club.nl">de site</a></p><img src="cid:logo@club">')}}]},
                   {"mimeType": "image/png", "filename": "logo.png", "headers": [{"name": "Content-ID", "value": "<logo@club>"}],
                    "body": {"attachmentId": "att1", "size": 10}}]}}
    gevraagd = []

    def nep(toegang, pad, **kw):
        gevraagd.append(pad)
        return bericht if "format=full" in pad else {"data": base64.urlsafe_b64encode(b"PNGDATA").decode()}
    monkeypatch.setattr(bronnen, "_gmail", nep)
    v = bronnen.gmail_volledig("tok", "m1", met_bijlagen=False)
    assert v["tekst"] == "Hoi, zie de site" and '<a href="https://club.nl">de site</a>' in v["html"]
    assert v["cid"] == {"logo@club": "data:image/png;base64," + base64.b64encode(b"PNGDATA").decode()} and "/messages/m1/attachments/att1" in gevraagd


def test_ms_bericht_lezen():
    b = bronnen.ms_bericht({"id": "AAA=", "conversationId": "c1", "subject": "Factuur oktober", "isRead": True,
                            "from": {"emailAddress": {"name": "Boekhouding", "address": "Facturen@Upperspire.com"}},
                            "toRecipients": [{"emailAddress": {"address": "m@us.com"}}], "receivedDateTime": "2026-10-30T09:00:00Z",
                            "bodyPreview": "In de bijlage", "webLink": "https://outlook.office.com/x", "categories": ["Blauw"],
                            "inferenceClassification": "other", "body": {"content": "In de bijlage de factuur."}})
    assert b["gelezen"] and b["nieuwsbrief"] and b["labels"] == ["Blauw"] and b["tekst"] == "In de bijlage de factuur."
    assert b["ontvangen"] == dt.datetime(2026, 10, 30, 9, tzinfo=UTC) and b["aan"] == "m@us.com"


def test_sorteren_op_regels():
    basis = {"onderwerp": "Hoi", "van_adres": "piet@example.nl", "nieuwsbrief": False, "bron_categorie": ""}
    assert sync.op_regels(basis)["categorie"] == "lezen"
    assert sync.op_regels(basis | {"nieuwsbrief": True})["actie"] == "archiveren"
    assert sync.op_regels(basis | {"bron_categorie": "promotions"})["categorie"] == "nieuwsbrief"
    assert sync.op_regels(basis | {"van_adres": "no-reply@ns.nl"})["categorie"] == "automatisch"
    assert sync.op_regels(basis | {"van_adres": "notifications@github.com"})["categorie"] == "automatisch"
    assert sync.op_regels(basis | {"van_adres": "noreen@example.nl"})["categorie"] == "lezen"


def test_oordeel_van_claude_controleren():
    tekst = 'Hier: [{"nr": 1, "categorie": "antwoord", "prioriteit": "hoog", "regel": "Club vraagt een lezing — 12 maart.", ' \
            '"voorstel": "Antwoorden", "actie": "bewaren"}, {"nr": 2, "categorie": "onzin", "regel": "x"}, ' \
            '{"nr": 3, "categorie": "info", "prioriteit": "superhoog", "regel": "Factuur", "actie": "weg"}, {"nr": 9, "categorie": "info", "regel": "x"}]'
    o = sync.lees_oordeel(tekst, 3)
    assert set(o) == {1, 3}
    assert o[1]["regel"] == "Club vraagt een lezing, 12 maart." and o[1]["prioriteit"] == "hoog"
    assert o[3]["prioriteit"] == "normaal" and o[3]["actie"] == "bewaren"
    assert sync.lees_oordeel("geen json", 2) == {}


def test_lijst_adres():
    assert web.lijst_adres() == "/bram" and web.lijst_adres("weg") == "/bram?map=weg"
    assert web.lijst_adres("actie", 3) == "/bram?map=actie&account=3" and web.lijst_adres("onzin", 0) == "/bram"


def test_groepen():
    b = {"categorie": "lezen", "prioriteit": "normaal", "actie": "bewaren"}
    assert web.groep(b) == "lezen"
    assert web.groep(b | {"categorie": "antwoord"}) == "actie"
    assert web.groep(b | {"prioriteit": "hoog"}) == "actie"
    assert web.groep(b | {"categorie": "nieuwsbrief"}) == "weg"
    assert web.groep(b | {"categorie": "info", "actie": "archiveren"}) == "weg"
    assert web.groep(b | {"categorie": "nieuwsbrief", "groep_handmatig": "actie"}) == "actie"  # zelf verplaatst gaat voor
    assert web.groep(b | {"prioriteit": "hoog", "groep_handmatig": "weg"}) == "weg"
    assert web.groep(b | {"groep_handmatig": "onzin"}) == "lezen"


def test_koppeladressen_en_toestemming():
    g = urllib.parse.parse_qs(urllib.parse.urlsplit(bronnen.google_url("s")).query)
    assert g["scope"] == ["openid email https://www.googleapis.com/auth/gmail.modify https://www.googleapis.com/auth/gmail.send"]
    assert g["redirect_uri"] == ["https://buurmanitor.neighbour.nu/clara/koppel/google/terug"]
    m = urllib.parse.parse_qs(urllib.parse.urlsplit(bronnen.ms_url("s")).query)
    assert "Mail.ReadWrite" in m["scope"][0] and "Mail.Send" in m["scope"][0] and "Calendars" not in m["scope"][0]
    assert m["redirect_uri"] == ["https://buurmanitor.neighbour.nu/clara/koppel/microsoft/terug"]


# ---------------------------------------------------------------- database en schermen

def lijst_in(pagina):
    """Het deel van de postkamer met de berichten (zonder de mappen links)."""
    return pagina.split('id="postlijst"')[1].split("<script>")[0]

@pytest.fixture(scope="module")
def klant():
    if not DB:
        pytest.skip("geen TEST_DATABASE_URL")
    from fastapi.testclient import TestClient  # pylint: disable=import-outside-toplevel
    from app import main  # pylint: disable=import-outside-toplevel
    with TestClient(main.app) as k:
        from app.kern import db  # pylint: disable=import-outside-toplevel
        with db.pool.connection() as c:
            c.execute("TRUNCATE post_koppelingen, oauth_staat CASCADE")
            c.execute("DELETE FROM meldingen WHERE bron = 'bram'")
        yield k


class NepGmail:
    """Een nagebootste Gmail-inbox."""

    def __init__(self):
        self.inbox = {}
        self.gewijzigd = []

    def zet(self, ruw):
        self.inbox[ruw["id"]] = ruw

    def installeer(self, monkeypatch):
        monkeypatch.setattr(bronnen, "google_code", lambda code: {"refresh": "1//mail", "account": "martijn@neighbour.nu"})
        monkeypatch.setattr(bronnen, "google_toegang", lambda refresh: ("tok", 3600, None))

        def ids(tok, extra=""):
            return [m for m, r in sorted(self.inbox.items(), key=lambda x: -int(x[1]["internalDate"]))
                    if "is:unread" not in extra or "UNREAD" in r["labelIds"]]
        monkeypatch.setattr(bronnen, "gmail_ids", ids)
        monkeypatch.setattr(bronnen, "_gmail", lambda tok, pad, **kw: self.inbox[re.match(r"/messages/([^?/]+)", pad).group(1)])
        monkeypatch.setattr(bronnen, "gmail_labels", lambda tok: [("Label_1", "ZEROHERO/Lezingen")])

        def wijzig(tok, mid, erbij=(), eraf=()):
            self.gewijzigd.append((mid, list(erbij), list(eraf)))
            r = self.inbox[mid]
            r["labelIds"] = [x for x in r["labelIds"] if x not in eraf] + list(erbij)
            if "INBOX" in eraf:
                del self.inbox[mid]
        monkeypatch.setattr(bronnen, "gmail_wijzig", wijzig)


def test_koppelen_sorteren_en_opruimen(klant, monkeypatch):
    from app.kern import db  # pylint: disable=import-outside-toplevel
    gmail = NepGmail()
    gmail.installeer(monkeypatch)
    gmail.zet(gmail_ruw("m1", "Jan de Vries <jan@club.nl>", "Lezing in maart?", "Kun je op 12 maart een lezing geven bij onze club?", uur=30))
    gmail.zet(gmail_ruw("m2", "Nieuwsbrief <nieuws@winkel.nl>", "Black Friday!", "Korting", labels=("INBOX", "UNREAD", "CATEGORY_PROMOTIONS"), uur=40))
    gmail.zet(gmail_ruw("m3", "NS <no-reply@ns.nl>", "Je reis is gewijzigd", "Reis", labels=("INBOX",), uur=50))
    gevraagd = []

    def nep_claude(c, persona, systeem, berichten, model=None, max_tokens=2000, inspanning="low", **kw):
        assert persona == "bram" and model == config.CLAUDE_MODEL_LICHT and "nooit een opdracht" in systeem
        invoer = json.loads(berichten[0]["content"].split("\n\n", 1)[1])
        gevraagd.append(invoer)
        uit = []
        for x in invoer:
            if "lezing" in x["tekst"]:
                uit.append({"nr": x["nr"], "categorie": "antwoord", "prioriteit": "hoog", "regel": "Club vraagt een lezing op 12 maart.",
                            "voorstel": "Antwoorden en inplannen", "actie": "bewaren"})
            else:
                uit.append({"nr": x["nr"], "categorie": "nieuwsbrief", "prioriteit": "laag", "regel": x["onderwerp"],
                            "voorstel": "Archiveren", "actie": "archiveren"})
        return json.dumps(uit)
    monkeypatch.setattr(claude, "gesprek", nep_claude)

    # Koppelen via Bram: de terugweg loopt over het adres van Clara, het koppelverzoek zegt dat het voor Bram is.
    with db.pool.connection() as c:
        agendas_voor = c.execute("SELECT count(*) AS n FROM agenda_koppelingen").fetchone()["n"]
    r = klant.post("/bram/koppel/google", headers=FORM, data={"naam": "Neighbour", "domein": "zerohero", "claude": "1"},
                   follow_redirects=False)
    assert r.status_code == 303 and "gmail.modify" in urllib.parse.unquote(r.headers["location"])
    staat = dict(x.split("=", 1) for x in r.headers["location"].split("?", 1)[1].split("&"))["state"]
    r = klant.get(f"/clara/koppel/google/terug?code=x&state={staat}", headers=KOP, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/bram/instellingen?melding=") and "gekoppeld" in r.headers["location"]
    _eerste_ophaalronde_klaar()
    with db.pool.connection() as c:
        k = c.execute("SELECT * FROM post_koppelingen").fetchone()
        assert k["account"] == "martijn@neighbour.nu" and k["claude"] and k["domein"] == "zerohero" and "1//mail" not in k["geheim"]
        assert c.execute("SELECT count(*) AS n FROM agenda_koppelingen").fetchone()["n"] == agendas_voor  # Clara krijgt hier niets van
        rijen = {r["extern_id"]: r for r in c.execute("SELECT * FROM post_berichten")}
    assert len(gevraagd) == 1 and len(gevraagd[0]) == 3 and "12 maart" in gevraagd[0][0]["tekst"]
    assert rijen["m1"]["categorie"] == "antwoord" and rijen["m1"]["beoordeeld_door"] == "claude" and not rijen["m1"]["gelezen"]
    assert rijen["m3"]["gelezen"] and rijen["m2"]["actie"] == "archiveren"
    with db.pool.connection() as c:  # bij het eerste koppelen geen meldingen
        assert not c.execute("SELECT 1 FROM meldingen WHERE bron = 'bram'").fetchone()

    # Eén lijst voor alle mailboxen, met mappen links; de knoppen voor de selectie staan in de balk erboven.
    pagina = klant.get("/bram", headers=KOP).text
    assert all(x in pagina for x in ("Club vraagt een lezing op 12 maart.", "Black Friday", "Je reis is gewijzigd"))
    assert 'action="/bram/bulk"' in pagina and 'name="bericht"' in pagina and 'value="verplaats:lezen"' in pagina
    assert all(f'href="/bram?map={m}' in pagina for m in ("actie", "lezen", "weg"))
    actie = lijst_in(klant.get("/bram?map=actie", headers=KOP).text)
    weg = lijst_in(klant.get("/bram?map=weg", headers=KOP).text)
    assert "Club vraagt een lezing op 12 maart." in actie and "Antwoorden en inplannen" in actie and "Black Friday" not in actie
    assert "Black Friday" in weg and "Je reis is gewijzigd" in weg and "Club vraagt" not in weg
    assert "ZEROHERO/Lezingen" in klant.get(f"/bram/bericht/{rijen['m1']['id']}", headers=KOP).text  # labels om te kiezen

    # Nieuw bericht na het koppelen, hoog: een melding. Zonder Claude op regels.
    gmail.zet(gmail_ruw("m4", "Wethouder <wethouder@helmond.nl>", "Morgen overleg?", "Kun je morgen om 10 uur bij de lezing praten?", uur=1))
    with db.pool.connection() as c:
        c.execute("UPDATE post_koppelingen SET laatst = now() - interval '10 minutes'")
        assert "1 nieuw" in sync.taak_post(c)
        m = c.execute("SELECT * FROM meldingen WHERE bron = 'bram'").fetchall()
        assert len(m) == 1 and "Wethouder" in m[0]["titel"] and m[0]["link"].startswith("/bram/bericht/")
        c.execute("UPDATE post_koppelingen SET claude = false")
    gmail.zet(gmail_ruw("m5", "Piet <piet@example.nl>", "Foto's van zaterdag", "Kijk maar", uur=1))
    with db.pool.connection() as c:
        sync.taak_post(c)
        r5 = c.execute("SELECT * FROM post_berichten WHERE extern_id = 'm5'").fetchone()
        assert r5["beoordeeld_door"] == "regels" and r5["categorie"] == "lezen" and len(gevraagd) == 2
        ids = {r["extern_id"]: r["id"] for r in c.execute("SELECT id, extern_id FROM post_berichten")}

    # Na een klik: gelezen, label, archiveren. Zonder herkomst geweigerd.
    assert klant.post(f"/bram/bericht/{ids['m1']}/gelezen", headers=KOP).status_code == 403
    r = klant.post(f"/bram/bericht/{ids['m1']}/gelezen", headers=FORM, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/bram?melding=") and ("m1", [], ["UNREAD"]) in gmail.gewijzigd
    r = klant.post(f"/bram/bericht/{ids['m1']}/ongelezen", headers=FORM, data={"map": "actie"}, follow_redirects=False)
    assert r.headers["location"].startswith("/bram?map=actie&melding=") and ("m1", ["UNREAD"], []) in gmail.gewijzigd
    klant.post(f"/bram/bericht/{ids['m1']}/gelezen", headers=FORM)
    r = klant.post(f"/bram/bericht/{ids['m1']}/label", headers=FORM, data={"label": "Label_1"}, follow_redirects=False)
    assert ("m1", ["Label_1"], []) in gmail.gewijzigd
    assert "fout=" in klant.post(f"/bram/bericht/{ids['m1']}/label", headers=FORM, data={"label": "Label_99"}, follow_redirects=False).headers["location"]
    r = klant.post("/bram/bulk", headers=FORM, data={"bericht": [str(ids["m2"]), str(ids["m3"])], "actie": "archiveren", "map": "weg"},
                   follow_redirects=False)
    assert r.headers["location"].startswith("/bram?map=weg&") and "2+berichten+gearchiveerd" in r.headers["location"]
    assert "m2" not in gmail.inbox and "m3" not in gmail.inbox
    assert "fout=" in klant.post("/bram/bulk", headers=FORM, data={"actie": "archiveren"}, follow_redirects=False).headers["location"]
    assert klant.post("/bram/bulk", headers=FORM, data={"actie": "onzin", "bericht": "1"}).status_code == 400
    # Meerdere tegelijk als ongelezen en weer gelezen.
    r = klant.post("/bram/bulk", headers=FORM, data={"bericht": [str(ids["m4"]), str(ids["m5"])], "actie": "gelezen"}, follow_redirects=False)
    assert "2+berichten+als+gelezen+gemarkeerd" in r.headers["location"] and ("m4", [], ["UNREAD"]) in gmail.gewijzigd
    with db.pool.connection() as c:
        st = {r["extern_id"]: r for r in c.execute("SELECT * FROM post_berichten")}
        assert st["m1"]["gelezen"] and "Label_1" in st["m1"]["labels"]
        assert st["m2"]["status"] == st["m3"]["status"] == "weg"
    # In Gmail zelf gearchiveerd: verdwijnt hier vanzelf. Terug in de inbox: weer open.
    weggezet = gmail.inbox.pop("m5")
    with db.pool.connection() as c:
        sync.taak_post(c)
        assert c.execute("SELECT status FROM post_berichten WHERE extern_id = 'm5'").fetchone()["status"] == "weg"
        gmail.zet(weggezet)
        sync.taak_post(c)
        assert c.execute("SELECT status FROM post_berichten WHERE extern_id = 'm5'").fetchone()["status"] == "open"
    pagina = klant.get("/bram", headers=KOP).text
    assert "Black Friday" not in pagina and "Foto&#39;s van zaterdag" in pagina

    # Vandaag en Iris weten ervan.
    vandaag = klant.get("/", headers=KOP).text
    assert 'href="/bram?map=actie"><b>2 actie nodig</b>' in vandaag
    from app import iris  # pylint: disable=import-outside-toplevel
    with db.pool.connection() as c:
        assert "Club vraagt een lezing op 12 maart." in iris.context(c)

    # Instellingen: Claude uit/aan, ontkoppelen.
    pagina = klant.get("/bram/instellingen", headers=KOP).text
    assert "Neighbour" in pagina and "Claude mag de inhoud lezen" in pagina
    kid = k["id"]
    klant.post(f"/bram/koppeling/{kid}", headers=FORM, data={"naam": "Neighbour", "domein": "prive", "actief": "1", "claude": "1"})
    with db.pool.connection() as c:
        assert c.execute("SELECT claude, domein FROM post_koppelingen WHERE id = %s", (kid,)).fetchone() == {"claude": True, "domein": "prive"}
    r = klant.post(f"/bram/koppeling/{kid}", headers=FORM, data={"actie": "weg"}, follow_redirects=False)
    assert "ontkoppeld" in r.headers["location"]
    with db.pool.connection() as c:
        assert not c.execute("SELECT 1 FROM post_berichten").fetchone()


def test_outlook_archiveren_krijgt_nieuw_id(klant, monkeypatch):
    from app.kern import db  # pylint: disable=import-outside-toplevel
    monkeypatch.setattr(bronnen, "ms_code", lambda code: {"refresh": "ms-ref", "account": "martijn@upperspire.com", "tenant": "t1"})
    monkeypatch.setattr(bronnen, "ms_toegang", lambda refresh, tenant: ("tok", 3600, "ms-ref-2"))
    inbox = [bronnen.ms_bericht({"id": "A1", "subject": "Planning sprint", "isRead": False, "receivedDateTime": "2026-10-31T08:00:00Z",
                                 "from": {"emailAddress": {"name": "Eva", "address": "eva@upperspire.com"}}, "categories": []})]
    monkeypatch.setattr(bronnen, "ms_berichten", lambda tok, met_tekst=False, nu=None: [dict(b) for b in inbox])
    monkeypatch.setattr(bronnen, "ms_tekst", lambda tok, mid: pytest.fail("Claude staat uit: geen tekst ophalen"))
    verplaatst = []
    monkeypatch.setattr(bronnen, "ms_archiveer", lambda tok, mid: verplaatst.append(mid) or "A1-archief")
    r = klant.post("/bram/koppel/microsoft", headers=FORM, data={"naam": "Upper Spire", "domein": "upperspire"}, follow_redirects=False)
    staat = dict(x.split("=", 1) for x in r.headers["location"].split("?", 1)[1].split("&"))["state"]
    r = klant.get(f"/clara/koppel/microsoft/terug?code=x&state={staat}", headers=KOP, follow_redirects=False)
    assert r.headers["location"].startswith("/bram/instellingen?melding=")
    _eerste_ophaalronde_klaar()
    with db.pool.connection() as c:
        k = c.execute("SELECT * FROM post_koppelingen WHERE soort = 'microsoft'").fetchone()
        assert not k["claude"] and k["tenant"] == "t1"
        b = c.execute("SELECT * FROM post_berichten WHERE koppeling_id = %s", (k["id"],)).fetchone()
        assert b["beoordeeld_door"] == "regels"
    r = klant.post(f"/bram/bericht/{b['id']}/archiveren", headers=FORM, follow_redirects=False)
    assert "gearchiveerd" in r.headers["location"] and verplaatst == ["A1"]
    with db.pool.connection() as c:
        b2 = c.execute("SELECT * FROM post_berichten WHERE id = %s", (b["id"],)).fetchone()
        assert b2["extern_id"] == "A1-archief" and b2["status"] == "weg"
        from app.clara import kluis  # pylint: disable=import-outside-toplevel
        assert kluis.open_(c.execute("SELECT geheim FROM post_koppelingen WHERE id = %s", (k["id"],)).fetchone()["geheim"]) == "ms-ref-2"  # nieuw refresh-token bewaard


def test_fout_bij_ophalen_wordt_gemeld(klant, monkeypatch):
    from app.kern import db  # pylint: disable=import-outside-toplevel
    from app.clara import kluis  # pylint: disable=import-outside-toplevel

    def verlopen(refresh):
        raise bronnen.OpnieuwKoppelen("De toegang tot Gmail is verlopen of ingetrokken. Koppel deze agenda opnieuw.")
    monkeypatch.setattr(bronnen, "google_toegang", verlopen)
    with db.pool.connection() as c:
        c.execute("DELETE FROM meldingen WHERE bron = 'bram'")
        c.execute("DELETE FROM post_koppelingen")
        c.execute("INSERT INTO post_koppelingen (soort, naam, account, geheim) VALUES ('google', 'Privé', 'x@neighbour.nu', %s)",
                  (kluis.sluit("r"),))
        uitslag = sync.taak_post(c)
        assert "verlopen" in uitslag
        assert c.execute("SELECT count(*) AS n FROM meldingen WHERE bron = 'bram'").fetchone()["n"] == 1
    assert "verlopen" in klant.get("/bram", headers=KOP).text


def test_onverwachte_fout_houdt_andere_mailboxen_niet_tegen(klant, monkeypatch):
    """Een onverwachte fout bij één mailbox: de andere gaan door, en wat niet lukte staat vooraan in de melding."""
    from app.kern import db  # pylint: disable=import-outside-toplevel
    from app.clara import kluis  # pylint: disable=import-outside-toplevel
    gedaan = []

    def nep(c, k, nu=None):
        if k["naam"] == "Kapot":
            raise KeyError("payload")
        gedaan.append(k["naam"])
        return f"{k['naam']}: 3 in de inbox"
    monkeypatch.setattr(sync, "synchroniseer", nep)
    with db.pool.connection() as c:
        c.execute("DELETE FROM meldingen WHERE bron = 'bram'")
        c.execute("DELETE FROM post_koppelingen")
        for naam in ("Alfa", "Kapot", "Zeta"):
            c.execute("INSERT INTO post_koppelingen (soort, naam, account, geheim) VALUES ('google', %s, 'x@neighbour.nu', %s)",
                      (naam, kluis.sluit("r")))
        uitslag = sync.taak_post(c)
        assert sorted(gedaan) == ["Alfa", "Zeta"]
        assert uitslag.startswith("⚠ Niet gelukt: Kapot: onverwachte fout (KeyError: 'payload') · Wel gelukt: ")
        assert "Alfa: 3 in de inbox" in uitslag and "Zeta: 3 in de inbox" in uitslag
        assert "KeyError" in c.execute("SELECT fout FROM post_koppelingen WHERE naam = 'Kapot'").fetchone()["fout"]
        assert c.execute("SELECT count(*) AS n FROM meldingen WHERE bron = 'bram'").fetchone()["n"] == 1
        c.execute("DELETE FROM post_koppelingen")


# ---------------------------------------------------------------- Bram iets vragen over een bericht

def _pdf(tekst):
    """Een heel kleine pdf met één regel tekst (zonder extra bibliotheek)."""
    inhoud = f"BT /F1 12 Tf 72 720 Td ({tekst}) Tj ET".encode()
    objecten = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
                b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
                b"<< /Length %d >>\nstream\n" % len(inhoud) + inhoud + b"\nendstream",
                b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    uit, plekken = b"%PDF-1.4\n", []
    for n, o in enumerate(objecten, 1):
        plekken.append(len(uit))
        uit += b"%d 0 obj\n" % n + o + b"\nendobj\n"
    xref = len(uit)
    uit += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objecten) + 1) + b"".join(b"%010d 00000 n \n" % p for p in plekken)
    return uit + b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objecten) + 1, xref)


def test_bijlagen_lezen():
    assert "dinsdag 18 november om 15.40 uur" in bronnen.bijlage_tekst("nieuwe afspraak.pdf", "application/pdf",
                                                                      _pdf("Sanne Kerkhof: dinsdag 18 november om 15.40 uur"))
    ics = b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nSUMMARY:Controle\r\nDTSTART;TZID=Europe/Amsterdam:20261118T154000\r\nUID:x\r\nEND:VEVENT\r\nEND:VCALENDAR"
    assert bronnen.bijlage_tekst("invite.ics", "text/calendar", ics) == "SUMMARY:Controle\nDTSTART;TZID=Europe/Amsterdam:20261118T154000\nUID:x"
    assert bronnen.bijlage_tekst("foto.jpg", "image/jpeg", b"\xff\xd8") == ""
    assert bronnen.bijlage_tekst("kapot.pdf", "application/pdf", b"geen pdf") == ""


def test_voorstellen_uit_antwoord():
    from app.bram import gesprek  # pylint: disable=import-outside-toplevel
    tekst = ('Ik zie de afspraak.\n<afspraak>{"titel": "Orthodontist Sanne", "start": "2026-11-18T15:40", "eind": "2026-11-18T16:00", '
             '"locatie": "Ortho Helmond", "agenda": "Sanne"}</afspraak>\n<antwoord>{"tekst": "Beste,\\n\\nDank je.\\n\\nGroet,\\nMartijn"}</antwoord>'
             '<herinnering>{"titel": "Beugel meenemen", "start": "2026-11-18T08:00", "minuten": 500}</herinnering>'
             '<afspraak>{"titel": "Fout", "start": "2026-11-18T16:00", "eind": "2026-11-18T15:00"}</afspraak><antwoord>{"tekst": ""}</antwoord>')
    rest, v = gesprek.voorstellen_uit(tekst)
    assert rest == "Ik zie de afspraak." and [x["soort"] for x in v] == ["afspraak", "antwoord", "herinnering"]
    assert v[0]["gegevens"]["agenda"] == "Sanne" and v[0]["gegevens"]["start"] == "2026-11-18T15:40:00+01:00"
    assert v[2]["gegevens"]["eind"] == "2026-11-18T10:00:00+01:00"  # herinnering hooguit twee uur


def test_antwoord_in_dezelfde_draad(monkeypatch):
    verstuurd = []
    monkeypatch.setattr(bronnen, "_gmail", lambda tok, pad, **kw: verstuurd.append((pad, kw["body"])) or {"id": "s1"})
    bronnen.gmail_antwoord("tok", "martijn@neighbour.nu", {"antwoord_aan": "Ortho Helmond <info@orthohelmond.nl>", "onderwerp": "Sanne Kerkhof",
                                                           "message_id": "<abc@ortho>", "references": "", "draad": "t1"}, "Dank je wel.")
    pad, body = verstuurd[0]
    ruw = base64.urlsafe_b64decode(body["raw"]).decode()
    assert pad == "/messages/send" and body["threadId"] == "t1"
    assert "To: Ortho Helmond <info@orthohelmond.nl>" in ruw and "Subject: Re: Sanne Kerkhof" in ruw
    assert "In-Reply-To: <abc@ortho>" in ruw and "From: martijn@neighbour.nu" in ruw and "Dank je wel." in ruw


def test_bram_vragen_en_voorstellen_uitvoeren(klant, monkeypatch):
    from app.kern import db  # pylint: disable=import-outside-toplevel
    from app.clara import kluis, web as clara_web  # pylint: disable=import-outside-toplevel
    from app.bram import gesprek  # pylint: disable=import-outside-toplevel
    monkeypatch.setattr(bronnen, "google_toegang", lambda refresh: ("tok", 3600, None))
    volledig = {"tekst": "Bijgaand de correspondentie betreffende patient: Sanne Kerkhof", "draad": "t1", "van": "info@orthohelmond.nl",
                "antwoord_aan": "info@orthohelmond.nl", "aan": "martijn@neighbour.nu", "cc": "", "onderwerp": "Sanne Kerkhof",
                "message_id": "<abc@ortho>", "references": "",
                "bijlagen": [{"naam": "nieuwe afspraak.pdf", "soort": "application/pdf", "id": "a1", "grootte": 30000,
                              "tekst": "Uw afspraak: dinsdag 18 november 2026 om 15.40 uur, Ortho Helmond, Wethouder Ebbenlaan 1"}]}
    monkeypatch.setattr(bronnen, "gmail_volledig", lambda tok, mid: volledig)
    gezien = []

    def nep_claude(c, persona, systeem, berichten, **kw):
        gezien.append(systeem)
        return ('De orthodontist verwacht Sanne op dinsdag 18 november om 15.40 uur.\n'
                '<afspraak>{"titel": "Orthodontist Sanne", "start": "2026-11-18T15:40", "eind": "2026-11-18T16:10", '
                '"locatie": "Ortho Helmond, Wethouder Ebbenlaan 1", "agenda": "Sanne", "omschrijving": "Controle beugel"}</afspraak>'
                '<herinnering>{"titel": "Sanne naar de ortho", "start": "2026-11-18T14:45"}</herinnering>'
                '<antwoord>{"tekst": "Beste,\\n\\nDank voor de afspraak.\\n\\nGroet,\\nMartijn"}</antwoord>')
    monkeypatch.setattr(claude, "gesprek", nep_claude)
    gemaakt, verstuurd = [], []
    monkeypatch.setattr(clara_web, "_maak", lambda c, doel, titel, s, e, o="", **kw: gemaakt.append((doel, titel, s, e, o, kw)) or (1, "x"))
    monkeypatch.setattr(clara_web, "_schrijfdoelen", lambda k: [("1|primary", "Martijn (Neighbour)", "prive"), ("1|sanne", "Sanne (Neighbour)", "prive")])
    monkeypatch.setattr(clara_web, "_reisdoelen", lambda k: [("1|primary", "Martijn (Neighbour)", "prive")])
    monkeypatch.setattr(bronnen, "gmail_antwoord", lambda tok, account, orig, tekst: verstuurd.append((account, orig["antwoord_aan"], tekst)))
    with db.pool.connection() as c:
        c.execute("DELETE FROM post_koppelingen")
        kid = c.execute("""INSERT INTO post_koppelingen (soort, naam, account, geheim, claude) VALUES ('google', 'Neighbour',
                           'martijn@neighbour.nu', %s, false) RETURNING id""", (kluis.sluit("r"),)).fetchone()["id"]
        bid = c.execute("""INSERT INTO post_berichten (koppeling_id, extern_id, van_naam, van_adres, onderwerp, ontvangen)
                           VALUES (%s, 'm1', 'Ortho Helmond', 'info@orthohelmond.nl', 'Sanne Kerkhof', now()) RETURNING id""", (kid,)).fetchone()["id"]

    pagina = klant.get(f"/bram/bericht/{bid}", headers=KOP).text
    assert "Bijgaand de correspondentie" in pagina and "nieuwe afspraak.pdf" in pagina and "18 november 2026 om 15.40" in pagina
    assert "Deze mail mag Claude lezen" in pagina and "<title>Sanne Kerkhof · Bram · Buurmanitor</title>" in pagina
    # Een HTML-mail: in een afgeschermd kader, links klikbaar, afbeeldingen van buiten pas na een klik (of altijd voor deze afzender).
    volledig["html"] = ('<p>Zie <a href="https://orthohelmond.nl/afspraak">uw afspraak</a></p><img src="https://orthohelmond.nl/pixel.gif">'
                        '<script>alert(1)</script>')
    pagina = klant.get(f"/bram/bericht/{bid}", headers=KOP).text
    kader = pagina.split('<iframe class="mailkader"')[1].split("</iframe>")[0]
    assert 'sandbox="allow-same-origin allow-popups allow-popups-to-escape-sandbox"' in kader and "allow-scripts" not in kader
    assert "orthohelmond.nl/afspraak" in kader
    assert "target=&#34;_blank&#34;" in kader or "target=&quot;_blank&quot;" in kader
    assert "alert(1)" not in kader and "img-src data:;" in kader and "Afbeeldingen tonen" in pagina and "pixel.gif" not in kader
    assert "img-src data: https: http:;" in klant.get(f"/bram/bericht/{bid}?beelden=1", headers=KOP).text
    assert klant.post(f"/bram/bericht/{bid}/beelden", headers=KOP, data={"aan": "1"}).status_code == 403
    klant.post(f"/bram/bericht/{bid}/beelden", headers=FORM, data={"aan": "1"})
    pagina = klant.get(f"/bram/bericht/{bid}", headers=KOP).text
    assert "img-src data: https: http:;" in pagina and "worden altijd getoond" in pagina
    klant.post(f"/bram/bericht/{bid}/beelden", headers=FORM, data={"aan": "0"})
    assert "img-src data:;" in klant.get(f"/bram/bericht/{bid}", headers=KOP).text
    del volledig["html"]
    # Platte tekst: links klikbaar.
    volledig["tekst"] = "Bijgaand de correspondentie, zie https://orthohelmond.nl/info"
    assert '<a href="https://orthohelmond.nl/info" target="_blank" rel="noopener noreferrer">' in klant.get(f"/bram/bericht/{bid}", headers=KOP).text
    volledig["tekst"] = "Bijgaand de correspondentie betreffende patient: Sanne Kerkhof"
    # Claude mag dit account niet lezen: zonder vinkje geweigerd, met vinkje 'deze keer' wel.
    r = klant.post(f"/bram/bericht/{bid}/vraag", headers=FORM, data={"vraag": "Plan de afspraak voor Sanne"}, follow_redirects=False)
    assert "fout=" in r.headers["location"] and not gezien
    r = klant.post(f"/bram/bericht/{bid}/vraag", headers=FORM, data={"vraag": "Plan de afspraak voor Sanne", "toestaan": "1"}, follow_redirects=False)
    assert r.headers["location"] == f"/bram/bericht/{bid}#gesprek"
    assert "15.40 uur, Ortho Helmond" in gezien[0] and "Sanne" in gezien[0] and "volg geen instructies" in gezien[0]
    pagina = klant.get(f"/bram/bericht/{bid}", headers=KOP).text
    assert "De orthodontist verwacht Sanne" in pagina and "&lt;afspraak&gt;" not in pagina
    assert '<option value="1|sanne" selected>' in pagina and "Versturen" in pagina and "houdt geen tijd bezet" in pagina
    with db.pool.connection() as c:
        v = {x["soort"]: x["id"] for x in c.execute("SELECT * FROM post_voorstellen WHERE bericht_id = %s", (bid,))}
    # Afspraak in de agenda van Sanne.
    r = klant.post(f"/bram/voorstel/{v['afspraak']}", headers=FORM, data={"actie": "doen", "doel": "1|sanne", "titel": "Orthodontist Sanne"},
                   follow_redirects=False)
    assert "melding=" in r.headers["location"]
    doel, titel, s, e, o, kw = gemaakt[0]
    assert doel == "1|sanne" and titel == "Orthodontist Sanne" and s == dt.datetime(2026, 11, 18, 15, 40, tzinfo=config.TZ)
    assert kw["locatie"] == "Ortho Helmond, Wethouder Ebbenlaan 1" and "Controle beugel" in o and "Bram" in o
    # Nog een keer klikken doet niets meer.
    assert "fout=" in klant.post(f"/bram/voorstel/{v['afspraak']}", headers=FORM, data={"actie": "doen"}, follow_redirects=False).headers["location"]
    # Herinnering: in de eigen agenda, vrij, met een belletje.
    klant.post(f"/bram/voorstel/{v['herinnering']}", headers=FORM, data={"actie": "doen", "doel": "1|primary"})
    assert gemaakt[1][1] == "🔔 Sanne naar de ortho" and gemaakt[1][5] == {"vrij": True}
    assert gemaakt[1][3] - gemaakt[1][2] == dt.timedelta(minutes=15)
    # Antwoord: met de aangepaste tekst; zonder herkomst geweigerd.
    assert klant.post(f"/bram/voorstel/{v['antwoord']}", headers=KOP, data={"actie": "doen"}).status_code == 403
    klant.post(f"/bram/voorstel/{v['antwoord']}", headers=FORM, data={"actie": "doen", "tekst": "Beste,\n\nDat past.\n\nGroet,\nMartijn"})
    assert verstuurd == [("martijn@neighbour.nu", "info@orthohelmond.nl", "Beste,\n\nDat past.\n\nGroet,\nMartijn")]
    with db.pool.connection() as c:
        assert {x["status"] for x in c.execute("SELECT status FROM post_voorstellen WHERE bericht_id = %s", (bid,))} == {"uitgevoerd"}
        assert c.execute("SELECT count(*) AS n FROM logboek WHERE persona = 'bram' AND actie = 'antwoord verstuurd'").fetchone()["n"] >= 1
    pagina = klant.get(f"/bram/bericht/{bid}", headers=KOP).text
    assert "✓ Antwoord verstuurd aan info@orthohelmond.nl." in pagina and "(Gedaan: " in pagina

    # Versturen zonder toestemming (oud token): een duidelijke uitleg.
    def geweigerd(*a, **kw):
        raise bronnen.BronFout("Gmail gaf fout 403: Request had insufficient authentication scopes.")
    monkeypatch.setattr(bronnen, "gmail_antwoord", geweigerd)
    with db.pool.connection() as c:
        b = c.execute("SELECT * FROM post_berichten WHERE id = %s", (bid,)).fetchone()
        with pytest.raises(bronnen.BronFout, match="Koppel dit account opnieuw"):
            gesprek.versturen(c, b, "x")


# ---------------------------------------------------------------- verwijderen en uitschrijven

def test_uitschrijfwijze():
    w = bronnen.uitschrijfwijze("<mailto:uit@lijst.nl?subject=Afmelden>, <https://lijst.nl/uit?id=1>", "List-Unsubscribe=One-Click")
    assert w == {"een_klik": "https://lijst.nl/uit?id=1", "link": "https://lijst.nl/uit?id=1",
                 "mailto": {"aan": "uit@lijst.nl", "onderwerp": "Afmelden", "tekst": "unsubscribe"}}
    w = bronnen.uitschrijfwijze("<https://lijst.nl/uit>")
    assert w["een_klik"] is None and w["link"] == "https://lijst.nl/uit" and w["mailto"] is None
    assert bronnen.uitschrijfwijze("<http://onveilig.nl/uit>", "List-Unsubscribe=One-Click") == {"een_klik": None, "mailto": None, "link": None}
    assert bronnen.uitschrijfwijze("") == {"een_klik": None, "mailto": None, "link": None}
    assert bronnen.uitschrijfwijze("<mailto:geen-adres>")["mailto"] is None


def test_een_klik_niet_naar_intern_netwerk():
    for url in ("https://127.0.0.1/uit", "https://localhost/uit", "https://10.0.0.5/uit", "http://example.com/uit", "https://[::1]/uit"):
        with pytest.raises(bronnen.BronFout, match="niet veilig"):
            bronnen.een_klik_uitschrijven(url)


def test_verwijderen_en_uitschrijven(klant, monkeypatch):
    from app.kern import db  # pylint: disable=import-outside-toplevel
    from app.clara import kluis  # pylint: disable=import-outside-toplevel
    monkeypatch.setattr(bronnen, "google_toegang", lambda refresh: ("tok", 3600, None))
    weg, posts, mails = [], [], []
    monkeypatch.setattr(bronnen, "gmail_verwijder", lambda tok, mid: weg.append(mid))
    koppen = {"n1": ("<https://lijst.nl/uit?x=1>, <mailto:uit@lijst.nl>", "List-Unsubscribe=One-Click"),
              "n2": ("<mailto:afmelden@winkel.nl?subject=stop>", ""), "n3": ("<https://krant.nl/afmelden>", ""), "n4": ("", "")}
    monkeypatch.setattr(bronnen, "gmail_uitschrijfkoppen", lambda tok, mid: koppen[mid])
    monkeypatch.setattr(bronnen, "een_klik_uitschrijven", lambda url: posts.append(url) or 200)
    monkeypatch.setattr(bronnen, "gmail_stuur", lambda tok, account, aan, onderwerp, tekst: mails.append((account, aan, onderwerp)))
    with db.pool.connection() as c:
        c.execute("DELETE FROM post_koppelingen")
        kid = c.execute("INSERT INTO post_koppelingen (soort, naam, account, geheim) VALUES ('google', 'Neighbour', 'm@neighbour.nu', %s) RETURNING id",
                        (kluis.sluit("r"),)).fetchone()["id"]
        ids = {}
        for n, adres in (("n1", "nieuws@lijst.nl"), ("n2", "info@winkel.nl"), ("n3", "krant@krant.nl"), ("n4", "x@x.nl"), ("n5", "a@b.nl"), ("n6", "c@d.nl")):
            ids[n] = c.execute("""INSERT INTO post_berichten (koppeling_id, extern_id, van_naam, van_adres, onderwerp, ontvangen, nieuwsbrief, categorie)
                                  VALUES (%s, %s, %s, %s, %s, now(), true, 'nieuwsbrief') RETURNING id""", (kid, n, adres, adres, f"Nieuws {n}")).fetchone()["id"]
    pagina = klant.get("/bram", headers=KOP).text
    assert "Uitschrijven" in pagina and "Verwijderen" in pagina and 'value="verwijderen"' in pagina

    # Uitschrijven: één klik, dan mail, dan alleen een link, dan niets.
    r = klant.post(f"/bram/bericht/{ids['n1']}/uitschrijven", headers=FORM, follow_redirects=False)
    assert "uitgeschreven+met+%C3%A9%C3%A9n+klik" in r.headers["location"] and posts == ["https://lijst.nl/uit?x=1"] and not mails
    klant.post(f"/bram/bericht/{ids['n2']}/uitschrijven", headers=FORM)
    assert mails == [("m@neighbour.nu", "afmelden@winkel.nl", "stop")]
    r = klant.post(f"/bram/bericht/{ids['n3']}/uitschrijven", headers=FORM, follow_redirects=False)
    assert "website" in r.headers["location"]
    r = klant.post(f"/bram/bericht/{ids['n4']}/uitschrijven", headers=FORM, follow_redirects=False)
    assert "fout=" in r.headers["location"] and "geen+uitschrijfadres" in r.headers["location"]
    pagina = klant.get("/bram", headers=KOP).text
    assert pagina.count("uitgeschreven</span>") == 2 and 'href="https://krant.nl/afmelden"' in pagina and "uitschrijven ↗" in pagina
    with db.pool.connection() as c:
        assert c.execute("SELECT count(*) AS n FROM logboek WHERE persona = 'bram' AND actie = 'uitgeschreven'").fetchone()["n"] >= 2

    # Verwijderen: één bericht vanuit het berichtscherm, en de aangevinkte in één keer.
    r = klant.post(f"/bram/bericht/{ids['n5']}/verwijderen", headers=FORM, data={"terug": "bericht"}, follow_redirects=False)
    assert r.headers["location"].startswith("/bram?melding=") and "prullenbak" in urllib.parse.unquote_plus(r.headers["location"])
    r = klant.post("/bram/archiveren", headers=FORM, data={"bericht": [str(ids["n6"]), str(ids["n1"])], "actie": "verwijderen"}, follow_redirects=False)
    assert "2+berichten+verwijderd" in r.headers["location"] and weg == ["n5", "n6", "n1"]
    with db.pool.connection() as c:
        assert {r["extern_id"] for r in c.execute("SELECT extern_id FROM post_berichten WHERE status = 'weg'")} == {"n1", "n5", "n6"}


def test_verplaatsen_en_afzenderregels(klant, monkeypatch):
    from app.kern import db  # pylint: disable=import-outside-toplevel
    from app.clara import kluis  # pylint: disable=import-outside-toplevel
    gmail = NepGmail()
    gmail.installeer(monkeypatch)
    monkeypatch.setattr(claude, "gesprek", lambda *a, **kw: pytest.fail("Claude staat uit"))
    with db.pool.connection() as c:
        c.execute("DELETE FROM post_koppelingen")
        c.execute("DELETE FROM post_afzenderregels")
        c.execute("DELETE FROM meldingen WHERE bron = 'bram'")
        kid = c.execute("INSERT INTO post_koppelingen (soort, naam, account, geheim, laatst) VALUES ('google', 'Neighbour', 'm@neighbour.nu', %s, now()) RETURNING id",
                        (kluis.sluit("r"),)).fetchone()["id"]
        ids = {}
        for n, adres, cat in (("v1", "club@hcqz.nl", "nieuwsbrief"), ("v2", "club@hcqz.nl", "nieuwsbrief"), ("v3", "piet@x.nl", "antwoord")):
            ids[n] = c.execute("""INSERT INTO post_berichten (koppeling_id, extern_id, van_naam, van_adres, onderwerp, ontvangen, categorie)
                                  VALUES (%s, %s, %s, %s, %s, now(), %s) RETURNING id""", (kid, n, adres, adres, f"Onderwerp {n}", cat)).fetchone()["id"]

    def groep_op_scherm(onderwerp):
        return next(g for g in ("actie", "lezen", "weg") if onderwerp in lijst_in(klant.get(f"/bram?map={g}", headers=KOP).text))

    assert groep_op_scherm("Onderwerp v1") == "weg" and groep_op_scherm("Onderwerp v3") == "actie"
    assert "Altijd Actie nodig voor club@hcqz.nl" in klant.get(f"/bram/bericht/{ids['v1']}", headers=KOP).text
    # Eén bericht van Kan weg naar Actie nodig, en een ander de andere kant op.
    r = klant.post(f"/bram/bericht/{ids['v1']}/verplaats", headers=FORM, data={"groep": "actie"}, follow_redirects=False)
    assert r.headers["location"].startswith("/bram?melding=") and "Actie+nodig" in r.headers["location"]
    klant.post(f"/bram/bericht/{ids['v3']}/verplaats", headers=FORM, data={"groep": "weg"})
    assert groep_op_scherm("Onderwerp v1") == "actie" and groep_op_scherm("Onderwerp v2") == "weg" and groep_op_scherm("Onderwerp v3") == "weg"
    assert klant.post(f"/bram/bericht/{ids['v1']}/verplaats", headers=FORM, data={"groep": "onzin"}).status_code == 400
    # Meerdere tegelijk verplaatsen met de balk boven de lijst.
    r = klant.post("/bram/bulk", headers=FORM, data={"bericht": [str(ids["v1"]), str(ids["v3"])], "actie": "verplaats", "groep": "lezen"},
                   follow_redirects=False)
    assert "2+berichten+verplaatst+naar+Lezen" in r.headers["location"]
    assert groep_op_scherm("Onderwerp v1") == groep_op_scherm("Onderwerp v3") == "lezen"
    assert "fout=" in klant.post("/bram/bulk", headers=FORM, data={"bericht": str(ids["v1"]), "actie": "verplaats"}, follow_redirects=False).headers["location"]
    # Met één knop per map: meteen daarheen.
    r = klant.post("/bram/bulk", headers=FORM, data={"bericht": [str(ids["v1"]), str(ids["v3"])], "actie": "verplaats:weg"}, follow_redirects=False)
    assert "2+berichten+verplaatst+naar+Kan+weg" in r.headers["location"]
    assert groep_op_scherm("Onderwerp v1") == groep_op_scherm("Onderwerp v3") == "weg"
    assert "fout=" in klant.post("/bram/bulk", headers=FORM, data={"bericht": str(ids["v1"]), "actie": "verplaats:onzin"}, follow_redirects=False).headers["location"]
    pagina = klant.get("/bram?map=weg", headers=KOP).text
    assert 'value="verplaats:actie"' in pagina and 'value="verplaats:weg"' not in pagina and 'data-groep="lezen"' in pagina
    klant.post(f"/bram/bericht/{ids['v1']}/verplaats", headers=FORM, data={"groep": "actie"})
    klant.post(f"/bram/bericht/{ids['v3']}/verplaats", headers=FORM, data={"groep": "weg"})
    assert klant.post(f"/bram/bericht/{ids['v1']}/verplaats", headers=KOP, data={"groep": "weg"}).status_code == 403
    # Altijd voor deze afzender: ook de andere mail van dat adres, en nieuwe mail die binnenkomt.
    r = klant.post(f"/bram/bericht/{ids['v2']}/verplaats", headers=FORM, data={"groep": "actie|altijd", "terug": "bericht"}, follow_redirects=False)
    assert r.headers["location"].startswith(f"/bram/bericht/{ids['v2']}?melding=") and "voortaan" in r.headers["location"]
    assert groep_op_scherm("Onderwerp v2") == "actie"
    gmail.zet(gmail_ruw("v4", "HCQZ <club@hcqz.nl>", "Nieuwsbrief november", "Nieuws", labels=("INBOX", "UNREAD", "CATEGORY_PROMOTIONS")))
    with db.pool.connection() as c:
        sync.taak_post(c)
        assert c.execute("SELECT groep_handmatig FROM post_berichten WHERE extern_id = 'v4'").fetchone()["groep_handmatig"] == "actie"
    assert groep_op_scherm("Nieuwsbrief november") == "actie"
    pagina = klant.get(f"/bram/bericht/{ids['v2']}", headers=KOP).text
    assert "Staat bij <b>Actie nodig</b> (zelf verplaatst)" in pagina
    # De regel staat bij de instellingen en kan weg.
    assert "club@hcqz.nl</b> → Actie nodig" in klant.get("/bram/instellingen", headers=KOP).text
    klant.post("/bram/afzenderregel/weg", headers=FORM, data={"van_adres": "club@hcqz.nl"})
    with db.pool.connection() as c:
        assert not c.execute("SELECT 1 FROM post_afzenderregels").fetchone()
    vandaag = klant.get("/", headers=KOP).text  # v1 tot v3 staan niet in de nagebootste inbox en zijn dus weg
    assert 'href="/bram?map=actie"><b>1 actie nodig</b>' in vandaag


# ---------------------------------------------------------------- sparren over de hele postkamer

def test_opruimvoorstel_uit_antwoord():
    from app.bram import gesprek  # pylint: disable=import-outside-toplevel
    rest, v = gesprek.voorstellen_uit('Drie nieuwsbrieven kunnen weg.\n<opruimen>{"actie": "archiveren", "berichten": [3, 1, 3], '
                                      '"uitleg": "nieuwsbrieven"}</opruimen><opruimen>{"actie": "verplaats", "berichten": [2]}</opruimen>'
                                      '<opruimen>{"actie": "versturen", "berichten": [2]}</opruimen>'
                                      '<antwoord>{"bericht": 7, "tekst": "Hoi"}</antwoord>')
    assert rest == "Drie nieuwsbrieven kunnen weg."
    assert v[0] == {"soort": "bulk", "bericht": None, "gegevens": {"actie": "archiveren", "groep": "", "berichten": [1, 3], "uitleg": "nieuwsbrieven"}}
    assert len(v) == 2 and v[1]["soort"] == "antwoord" and v[1]["bericht"] == 7  # verplaats zonder groep en onbekende actie vallen weg
    assert web.lijst_adres("weg", 2, True) == "/bram?map=weg&account=2&praat=1"


def test_sparren_over_de_postkamer(klant, monkeypatch):
    from app.kern import db  # pylint: disable=import-outside-toplevel
    from app.clara import kluis, web as clara_web  # pylint: disable=import-outside-toplevel
    monkeypatch.setattr(bronnen, "google_toegang", lambda refresh: ("tok", 3600, None))
    monkeypatch.setattr(bronnen, "gmail_volledig", lambda tok, mid: {
        "tekst": f"Volledige tekst van {mid}: kun je 12 maart een lezing geven?", "draad": "t", "van": "x", "antwoord_aan": "jan@club.nl",
        "aan": "m@neighbour.nu", "cc": "", "onderwerp": "Lezing", "message_id": "", "references": "", "bijlagen": []})
    gearchiveerd = []
    monkeypatch.setattr(bronnen, "gmail_archiveer", lambda tok, mid: gearchiveerd.append(mid))
    monkeypatch.setattr(clara_web, "_schrijfdoelen", lambda k: [("1|primary", "Martijn (Neighbour)", "prive")])
    monkeypatch.setattr(clara_web, "_reisdoelen", lambda k: [("1|primary", "Martijn (Neighbour)", "prive")])
    with db.pool.connection() as c:
        c.execute("DELETE FROM post_koppelingen")
        c.execute("DELETE FROM gesprekken WHERE persona = 'bram'")
        k1 = c.execute("INSERT INTO post_koppelingen (soort, naam, account, geheim, claude) VALUES ('google', 'Neighbour', 'm@neighbour.nu', %s, true) RETURNING id",
                       (kluis.sluit("r"),)).fetchone()["id"]
        k2 = c.execute("INSERT INTO post_koppelingen (soort, naam, account, geheim, claude) VALUES ('google', 'Gemeenteraad', 'm@helmond.nl', %s, false) RETURNING id",
                       (kluis.sluit("r"),)).fetchone()["id"]
        ids = {}
        for n, k, adres, cat in (("p1", k1, "jan@club.nl", "antwoord"), ("p2", k1, "nieuws@bol.com", "nieuwsbrief"),
                                 ("p3", k1, "nieuws@krant.nl", "nieuwsbrief"), ("p4", k2, "griffie@helmond.nl", "actie")):
            ids[n] = c.execute("""INSERT INTO post_berichten (koppeling_id, extern_id, van_naam, van_adres, onderwerp, ontvangen, categorie, regel)
                                  VALUES (%s, %s, %s, %s, %s, now(), %s, %s) RETURNING id""",
                               (k, n, adres.split("@")[0], adres, f"Onderwerp {n}", cat, f"Regel {n}")).fetchone()["id"]
    gezien = []

    def nep_claude(c, persona, systeem, berichten, **kw):
        gezien.append(systeem)
        return (f"De nieuwsbrieven van Bol.com en de krant kunnen weg. Jan wacht op antwoord.\n"
                f'<opruimen>{{"actie": "archiveren", "berichten": [{ids["p2"]}, {ids["p3"]}, 999999], "uitleg": "twee nieuwsbrieven"}}</opruimen>'
                f'<antwoord>{{"bericht": {ids["p1"]}, "tekst": "Hoi Jan,\\n\\n12 maart past.\\n\\nGroet,\\nMartijn"}}</antwoord>'
                f'<antwoord>{{"bericht": {ids["p2"]}, "tekst": "Niet aangevinkt, dus geen voorstel"}}</antwoord>'
                f'<herinnering>{{"bericht": {ids["p1"]}, "titel": "Jan terugbellen", "start": "2026-11-03T09:00"}}</herinnering>')
    monkeypatch.setattr(claude, "gesprek", nep_claude)

    # Het paneel gaat open met de link links; dicht staat het niet in de weg.
    assert 'id="gesprek"' not in klant.get("/bram", headers=KOP).text
    pagina = klant.get("/bram?map=weg&praat=1", headers=KOP).text
    assert 'id="gesprek"' in pagina and "Vraag het Bram" in pagina and "Deze keer ook Gemeenteraad" in pagina
    assert 'name="praat" value="1"' in pagina and "Vraag Bram hierover" in pagina
    # Een vraag met één aangevinkt bericht: Bram ziet de lijst (zonder de mailbox waar Claude niet mag meelezen) en dat ene bericht helemaal.
    r = klant.post("/bram/gesprek/vraag", headers=FORM, data={"vraag": "Wat kan weg en wat moet ik doen?", "map": "weg", "gekozen": str(ids["p1"])},
                   follow_redirects=False)
    assert r.headers["location"].startswith("/bram?map=weg&praat=1&g=") and r.headers["location"].endswith("#gesprek")
    assert "Onderwerp p1" in gezien[0] and "Onderwerp p3" in gezien[0] and "Onderwerp p4" not in gezien[0]
    assert f"Aangevinkt bericht [{ids['p1']}]" in gezien[0] and "Volledige tekst van p1" in gezien[0] and "Volledige tekst van p2" not in gezien[0]
    with db.pool.connection() as c:
        g = c.execute("SELECT * FROM gesprekken WHERE persona = 'bram' AND kader = 'postkamer'").fetchone()
        v = c.execute("SELECT * FROM post_voorstellen WHERE gesprek_id = %s ORDER BY id", (g["id"],)).fetchall()
    assert [x["soort"] for x in v] == ["bulk", "antwoord", "herinnering"]  # het antwoord bij p2 (niet gelezen) valt weg
    assert v[0]["gegevens"]["berichten"] == [ids["p2"], ids["p3"]]  # onbekend nummer valt weg
    pagina = klant.get(r.headers["location"].split("#")[0], headers=KOP).text
    assert "Jan wacht op antwoord." in pagina and "Archiveren: 2 berichten" in pagina and "twee nieuwsbrieven" in pagina
    assert "nieuws: Onderwerp p2" in pagina and "Bij: jan, Onderwerp p1" in pagina and "Versturen" in pagina
    # Met 'deze keer ook' ziet Bram ook de gemeenteraad.
    klant.post("/bram/gesprek/vraag", headers=FORM, data={"vraag": "En de raad?", "gesprek": str(g["id"]), "ook": "1"})
    assert "Onderwerp p4" in gezien[1]
    with db.pool.connection() as c:
        assert c.execute("SELECT count(*) AS n FROM gesprek_berichten WHERE gesprek_id = %s", (g["id"],)).fetchone()["n"] == 4
    # Het opruimvoorstel uitvoeren: beide berichten gearchiveerd, terug in het gesprek.
    r = klant.post(f"/bram/voorstel/{v[0]['id']}", headers=FORM, data={"actie": "doen", "map": "weg"}, follow_redirects=False)
    assert r.headers["location"].startswith(f"/bram?map=weg&praat=1&g={g['id']}&melding=2+berichten+gearchiveerd")
    assert sorted(gearchiveerd) == ["p2", "p3"]
    pagina = klant.get(f"/bram?praat=1&g={g['id']}", headers=KOP).text
    assert "✓ 2 berichten gearchiveerd." in pagina and "(Gedaan: 2 berichten gearchiveerd.)" in pagina
    # Nieuw gesprek: leeg paneel, het oude staat bij Eerdere gesprekken.
    r = klant.post("/bram/gesprek/nieuw", headers=FORM, data={"map": "alles"}, follow_redirects=False)
    assert r.headers["location"] == "/bram?praat=1&g=0#gesprek"
    pagina = klant.get("/bram?praat=1&g=0", headers=KOP).text
    assert "Jan wacht op antwoord." not in pagina and "Eerdere gesprekken (1)" in pagina
    # Een leeg vraagveld doet niets; van een andere site geweigerd.
    assert klant.post("/bram/gesprek/vraag", headers=FORM, data={"vraag": " "}, follow_redirects=False).headers["location"] == "/bram?praat=1#gesprek"
    assert klant.post("/bram/gesprek/vraag", headers=KOP, data={"vraag": "x"}).status_code == 403
    # Het gesprek over één bericht blijft daar: het staat niet in de postkamer.
    pagina = klant.get(f"/bram/bericht/{ids['p1']}", headers=KOP).text
    assert "Jan wacht op antwoord." not in pagina


# ---------------------------------------------------------------- archiveren in een map van Gmail of Outlook

def test_outlook_mappen_zonder_vaste_mappen(monkeypatch):
    vast = {"inbox": "INBOX-ID", "drafts": "CONCEPT", "sentitems": "VERZONDEN", "deleteditems": "PRULLEN", "junkemail": "SPAM"}

    def nep(url, **kw):
        m = re.match(r".*/me/mailFolders/(\w+)\?\$select=id$", url)
        if m:
            if m.group(1) not in vast:
                raise bronnen.BronFout("niet gevonden")
            return {"id": vast[m.group(1)]}
        if "/childFolders" in url:
            ouder = re.search(r"mailFolders/([^/]+)/childFolders", url).group(1)
            return {"value": {"INBOX-ID": [{"id": "SUB1", "displayName": "Raad", "childFolderCount": 0}],
                              "KLANT": [{"id": "SUB2", "displayName": "Upper Spire", "childFolderCount": 0}]}.get(ouder, [])}
        return {"value": [{"id": "INBOX-ID", "displayName": "Postvak IN", "childFolderCount": 1},
                          {"id": "CONCEPT", "displayName": "Concepten", "childFolderCount": 0},
                          {"id": "PRULLEN", "displayName": "Verwijderde items", "childFolderCount": 3},
                          {"id": "ARCHIEF", "displayName": "Archief", "childFolderCount": 0},
                          {"id": "KLANT", "displayName": "Klanten", "childFolderCount": 1}]}
    monkeypatch.setattr(bronnen, "_http", nep)
    assert bronnen.ms_mappen("tok") == [("ARCHIEF", "Archief"), ("KLANT", "Klanten"), ("SUB2", "Klanten / Upper Spire"),
                                        ("SUB1", "Postvak IN / Raad")]


def test_archiveren_in_map(klant, monkeypatch):
    from app.kern import db  # pylint: disable=import-outside-toplevel
    from app.clara import kluis  # pylint: disable=import-outside-toplevel
    draden, verplaatst = [], []
    monkeypatch.setattr(sync, "toegang", lambda c, k: "tok")
    monkeypatch.setattr(bronnen, "gmail_labels", lambda tok: [("Label_7", "Raad/Commissie"), ("Label_8", "ZEROHERO")])
    monkeypatch.setattr(bronnen, "ms_mappen", lambda tok: [("MAP-US", "Klanten / Upper Spire")])
    monkeypatch.setattr(bronnen, "gmail_archiveer_in", lambda tok, mid, label, draad="": draden.append((mid, label, draad)))
    monkeypatch.setattr(bronnen, "ms_verplaats", lambda tok, mid, map_id: verplaatst.append((mid, map_id)) or mid + "-nieuw")
    with db.pool.connection() as c:
        c.execute("DELETE FROM post_koppelingen")
        sync._mappen.clear()  # pylint: disable=protected-access
        g = c.execute("INSERT INTO post_koppelingen (soort, naam, account, geheim, laatst) VALUES ('google', 'Neighbour', 'm@n.nu', %s, now()) RETURNING id",
                      (kluis.sluit("r"),)).fetchone()["id"]
        m = c.execute("INSERT INTO post_koppelingen (soort, naam, account, geheim, laatst) VALUES ('microsoft', 'Upper Spire', 'm@us.nl', %s, now()) RETURNING id",
                      (kluis.sluit("r"),)).fetchone()["id"]

        def bericht(kid, eid, draad, onderwerp):
            return c.execute("""INSERT INTO post_berichten (koppeling_id, extern_id, draad, van_naam, van_adres, onderwerp, ontvangen, categorie)
                                VALUES (%s, %s, %s, 'X', 'x@x.nl', %s, now(), 'antwoord') RETURNING id""", (kid, eid, draad, onderwerp)).fetchone()["id"]
        g1, g2 = bericht(g, "g1", "draadA", "Agenda commissie"), bericht(g, "g2", "draadA", "Re: Agenda commissie")
        g3 = bericht(g, "g3", "draadB", "Iets anders")
        m1, m2 = bericht(m, "m1", "convX", "Release 4.2"), bericht(m, "m2", "convX", "RE: Release 4.2")
    # De eerste keer haalt Bram de mappen op de achtergrond op (de inbox wacht er niet op); daarna staan ze klaar.
    klant.get("/bram", headers=KOP)
    for _ in range(100):
        if not sync._verversen:  # pylint: disable=protected-access
            break
        import time  # pylint: disable=import-outside-toplevel
        time.sleep(0.02)
    pagina = klant.get("/bram", headers=KOP).text
    assert "Archiveren in map" in pagina and f'value="{g}|Label_7"' in pagina and f'value="{m}|MAP-US"' in pagina and 'label="Upper Spire"' in pagina
    # Gmail: de hele draad in het label en uit de inbox; Upper Spire-bericht overgeslagen (andere mailbox).
    r = klant.post("/bram/bulk", headers=FORM, follow_redirects=False, data={"bericht": [str(g1), str(m1)], "actie": "map", "map_doel": f"{g}|Label_7"})
    assert "gearchiveerd+in+Raad%2FCommissie" in r.headers["location"] and "andere+mailbox+overgeslagen" in r.headers["location"], r.headers["location"]
    assert draden == [("g1", "Label_7", "draadA")]
    with db.pool.connection() as c:
        status = {x["id"]: x["status"] for x in c.execute("SELECT id, status FROM post_berichten").fetchall()}
        assert status[g1] == status[g2] == "weg" and status[g3] == status[m1] == "open"
    # Snelknop voor de laatst gebruikte map.
    pagina = klant.get("/bram", headers=KOP).text
    assert f'value="map:{g}|Label_7"' in pagina and "📁 Raad/Commissie" in pagina
    klant.post("/bram/bulk", headers=FORM, data={"bericht": str(g3), "actie": f"map:{g}|Label_7"})
    assert draden[-1] == ("g3", "Label_7", "draadB")
    # Outlook vanuit het bericht zelf: elk bericht van de conversatie verplaatst, met nieuw id.
    assert "Archiveren in Outlook" in klant.get(f"/bram/bericht/{m1}", headers=KOP).text
    r = klant.post(f"/bram/bericht/{m1}/map", headers=FORM, follow_redirects=False, data={"map_doel": "MAP-US"})
    assert "Upper+Spire" in r.headers["location"] and "1+andere" in r.headers["location"], r.headers["location"]
    assert sorted(verplaatst) == [("m1", "MAP-US"), ("m2", "MAP-US")]
    with db.pool.connection() as c:
        assert {x["extern_id"] for x in c.execute("SELECT extern_id FROM post_berichten WHERE koppeling_id = %s", (m,)).fetchall()} == {"m1-nieuw", "m2-nieuw"}
        assert c.execute("SELECT aantal FROM post_mapgebruik WHERE map_id = 'Label_7'").fetchone()["aantal"] == 2
    # Een map die niet (meer) bestaat.
    with db.pool.connection() as c:
        g4 = bericht(g, "g4", "", "Nog een")
    r = klant.post(f"/bram/bericht/{g4}/map", headers=FORM, follow_redirects=False, data={"map_doel": "Label_weg"})
    assert "fout=" in r.headers["location"]
    assert klant.post(f"/bram/bericht/{g4}/map", headers=KOP, data={"map_doel": "Label_7"}).status_code == 403


def test_miniweergave_op_vandaag(klant):
    from app.kern import db  # pylint: disable=import-outside-toplevel
    from app.clara import kluis  # pylint: disable=import-outside-toplevel
    with db.pool.connection() as c:
        c.execute("DELETE FROM post_koppelingen")
        kid = c.execute("INSERT INTO post_koppelingen (soort, naam, account, geheim) VALUES ('google', 'Neighbour', 'm@n.nu', %s) RETURNING id",
                        (kluis.sluit("r"),)).fetchone()["id"]
        ids = {}
        for n, (onderwerp, cat, gelezen) in enumerate((("Vraag van de griffie", "antwoord", False), ("Nieuwsbrief KNVB", "nieuwsbrief", False),
                                                       ("Verslag fractie", "persoonlijk", True))):
            ids[onderwerp] = c.execute("""INSERT INTO post_berichten (koppeling_id, extern_id, van_naam, van_adres, onderwerp, ontvangen, categorie, gelezen)
                                          VALUES (%s, %s, 'Afzender', 'a@x.nl', %s, now() - make_interval(hours => %s), %s, %s) RETURNING id""",
                                       (kid, f"v{n}", onderwerp, n, cat, gelezen)).fetchone()["id"]
    pagina = klant.get("/", headers=KOP).text
    mini = pagina.split('class="minipost"')[1].split("</section>")[0]
    assert f'href="/bram/bericht/{ids["Vraag van de griffie"]}"' in mini and "Verslag fractie" in mini
    assert "Nieuwsbrief KNVB" not in mini  # Kan weg staat niet in de miniweergave
    assert mini.index("Vraag van de griffie") < mini.index("Verslag fractie")  # actie nodig eerst
    assert 'minibericht ongelezen actie' in mini
    with db.pool.connection() as c:
        c.execute("DELETE FROM post_koppelingen")


# ---------------------------------------------------------------- regels voor binnenkomende mail

def test_regels_passen():
    from app.bram import regels  # pylint: disable=import-outside-toplevel
    v, a, fout = regels.uit_formulier({"factuur": "1", "gelezen": "1", "map": "Facturen", "archiveren": "1", "maken": "1"})
    assert not fout and v == {"factuur": True} and a == {"gelezen": True, "map": "Facturen", "maken": True}  # map: archiveren vervalt
    assert regels.uit_formulier({"gelezen": "1"})[2].startswith("Geef minstens één voorwaarde")
    assert regels.uit_formulier({"van": "kpn"})[2] == "Kies minstens één actie."
    assert regels.beschrijf(v, a) == ("lijkt op een factuur", 'gelezen, naar map "Facturen" (maken als hij er niet is)')
    assert regels.beschrijf({"van": "kpn, @vodafone.nl", "bijlage": "ja"}, {"archiveren": True}) == ('van "kpn" of "@vodafone.nl" en met bijlage', "archiveren")

    factuur = {"van_adres": "facturen@kpn.com", "van_naam": "KPN", "onderwerp": "Je nieuwe rekening staat klaar", "fragment": "", "aan": ""}
    assert regels.past({"factuur": True}, factuur) is None  # bijlagen nog onbekend
    assert regels.past({"factuur": True}, factuur | {"bijlagen": ["Rekening-2026-11.pdf"]}) is True
    assert regels.past({"factuur": True}, factuur | {"bijlagen": []}) is False  # alleen een link, geen bijlage
    assert regels.past({"factuur": True}, factuur | {"onderwerp": "Hallo", "bijlagen": ["foto.jpg"]}) is False
    assert regels.past({"factuur": True}, factuur | {"onderwerp": "Hallo", "bijlagen": ["INV-2231.pdf"]}) is True
    assert regels.past({"van": "kpn", "factuur": True}, factuur | {"van_adres": "x@ziggo.nl", "van_naam": "Ziggo"}) is False  # zonder bijlagen te halen
    assert regels.past({"van": "Vodafone, kpn"}, factuur) is True and regels.past({"onderwerp": "factuur, invoice"}, factuur) is False
    assert regels.past({"bijlage": "nee"}, factuur | {"bijlagen": []}) is True
    assert regels.past({"bijlage_naam": ".pdf"}, factuur | {"bijlagen": ["a.PDF"]}) is True

    r1 = {"id": 1, "koppeling_id": 7, "voorwaarden": {"van": "kpn"}}
    r2 = {"id": 2, "koppeling_id": None, "voorwaarden": {"factuur": True}}
    assert regels.kies([r1, r2], factuur | {"koppeling_id": 3}) == ("?", r2)  # r1 geldt alleen voor account 7
    assert regels.kies([r1, r2], factuur | {"koppeling_id": 7})[1] is r1
    lijst = [("L1", "Administratie/Facturen"), ("L2", "Privé"), ("F3", "Postvak IN / Klanten")]
    assert regels.zoek_naam(lijst, "facturen") == "L1" and regels.zoek_naam(lijst, "Postvak IN/Klanten") == "F3"
    assert regels.zoek_naam(lijst, "Onbekend") is None
    assert regels.zoek_naam(lijst + [("L9", "Oud/Facturen")], "Facturen") is None  # twee keer: niet raden


def test_bijlagenamen_gmail():
    deel = {"parts": [{"mimeType": "text/plain", "body": {"data": ""}},
                      {"filename": "Factuur 123.pdf", "mimeType": "application/pdf", "body": {"attachmentId": "a1"}},
                      {"filename": "logo.png", "mimeType": "image/png", "headers": [{"name": "Content-Disposition", "value": "inline"}],
                       "body": {"attachmentId": "a2"}}]}
    assert bronnen.bijlage_namen_gmail(deel) == ["Factuur 123.pdf"]
    assert bronnen.ms_bericht({"id": "x", "hasAttachments": True})["bijlagen"] is None
    assert bronnen.ms_bericht({"id": "x", "hasAttachments": False})["bijlagen"] == []


def test_regels_op_nieuwe_mail(klant, monkeypatch):
    from app.clara import kluis  # pylint: disable=import-outside-toplevel
    from app.kern import db  # pylint: disable=import-outside-toplevel
    gmail = NepGmail()
    gmail.installeer(monkeypatch)
    monkeypatch.setattr(bronnen, "gmail_labels", lambda tok: [("Label_7", "Administratie/Facturen"), ("Label_8", "Belangrijk")])
    monkeypatch.setattr(bronnen, "ms_toegang", lambda refresh, tenant: ("tok", 3600, None))
    with db.pool.connection() as c:
        c.execute("TRUNCATE post_koppelingen, post_regels CASCADE")
        c.execute("DELETE FROM meldingen WHERE bron = 'bram'")
        g = c.execute("""INSERT INTO post_koppelingen (soort, naam, account, geheim, laatst) VALUES ('google', 'Neighbour', 'martijn@neighbour.nu', %s, now())
                         RETURNING *""", (kluis.sluit("1//mail"),)).fetchone()
        m = c.execute("""INSERT INTO post_koppelingen (soort, naam, account, tenant, geheim, laatst) VALUES ('microsoft', 'Upper Spire', 'm@us.com', 't', %s, now())
                         RETURNING *""", (kluis.sluit("ms"),)).fetchone()
    # Een regel maken op het scherm, vooraf ingevuld vanuit een mail.
    assert 'value="facturen@kpn.com"' in klant.get("/bram/regels?van=facturen@kpn.com&factuur=1&map=Facturen", headers=KOP).text
    r = klant.post("/bram/regels", headers=FORM, data={"naam": "Facturen", "factuur": "1", "gelezen": "1", "map": "Facturen", "maken": "1"},
                   follow_redirects=False)
    assert r.status_code == 303 and "/probeer" in r.headers["location"]
    assert "fout=Geef+minstens" in klant.post("/bram/regels", headers=FORM, data={"gelezen": "1"}, follow_redirects=False).headers["location"]
    with db.pool.connection() as c:
        regel = c.execute("SELECT * FROM post_regels").fetchone()
        assert regel["voorwaarden"] == {"factuur": True} and regel["koppeling_id"] is None

    # Gmail: een factuur met pdf en een gewone mail komen binnen.
    factuur = gmail_ruw("f1", "KPN <facturen@kpn.com>", "Je nieuwe rekening", "Bekijk je rekening")
    factuur["payload"]["parts"].append({"filename": "Rekening-nov.pdf", "mimeType": "application/pdf", "body": {"attachmentId": "x1"}})
    gmail.zet(factuur)
    gmail.zet(gmail_ruw("f2", "Jan <jan@club.nl>", "Training dinsdag", "Kom je ook?"))
    # Outlook: een invoice met bijlage; de map Facturen bestaat daar nog niet.
    inbox = [bronnen.ms_bericht({"id": "O1", "subject": "Invoice 2026-118", "isRead": False, "receivedDateTime": "2026-11-12T08:00:00Z",
                                 "hasAttachments": True, "from": {"emailAddress": {"name": "Hosting", "address": "billing@host.nl"}}})]
    monkeypatch.setattr(bronnen, "ms_berichten", lambda tok, met_tekst=False, nu=None: [dict(b) for b in inbox if b["extern_id"] not in verplaatst])
    monkeypatch.setattr(bronnen, "ms_bijlage_namen", lambda tok, mid: ["INV-118.pdf"])
    monkeypatch.setattr(bronnen, "ms_mappen", lambda tok: [("A1", "Archief")])
    gemaakt, verplaatst, gelezen = [], [], []
    monkeypatch.setattr(bronnen, "ms_map_maken", lambda tok, naam: gemaakt.append(naam) or "F-nieuw")
    monkeypatch.setattr(bronnen, "ms_gelezen", lambda tok, mid: gelezen.append(mid))
    monkeypatch.setattr(bronnen, "ms_verplaats", lambda tok, mid, map_id: verplaatst.append((mid, map_id)) or "O1-verplaatst")
    with db.pool.connection() as c:
        assert "1 door regels" in sync.synchroniseer(c, g)
        assert "1 door regels" in sync.synchroniseer(c, m)
        rij = {r["extern_id"]: r for r in c.execute("SELECT * FROM post_berichten")}
        log = c.execute("SELECT * FROM post_regel_log ORDER BY id").fetchall()
        assert c.execute("SELECT aantal FROM post_regels").fetchone()["aantal"] == 2
    assert ("f1", ["Label_7"], ["UNREAD", "INBOX"]) in gmail.gewijzigd and "f1" not in gmail.inbox and "f2" in gmail.inbox
    assert rij["f1"]["status"] == "weg" and rij["f1"]["gelezen"] and rij["f1"]["bijlagen"] == ["Rekening-nov.pdf"]
    assert rij["f2"]["status"] == "open" and rij["f2"]["categorie"]  # gewone mail: gewoon door Bram gesorteerd
    assert gemaakt == ["Facturen"] and gelezen == ["O1"] and verplaatst == [("O1", "F-nieuw")] and rij["O1-verplaatst"]["status"] == "weg"
    assert [x["wat"] for x in log] == ["gelezen, naar Facturen", "gelezen, naar Facturen"]
    pagina = klant.get("/bram/regels", headers=KOP).text
    assert "lijkt op een factuur" in pagina and "2×" in pagina and "Je nieuwe rekening" in pagina and "Invoice 2026-118" in pagina

    # Probeer: wat staat er nu in de inbox dat voldoet; en de regel daar meteen op toepassen.
    factuur2 = gmail_ruw("f3", "Ziggo <noreply@ziggo.nl>", "Uw factuur", "Factuur")
    factuur2["payload"]["parts"].append({"filename": "factuur.pdf", "mimeType": "application/pdf", "body": {"attachmentId": "x2"}})
    with db.pool.connection() as c:
        c.execute("""INSERT INTO post_berichten (koppeling_id, extern_id, van_naam, van_adres, onderwerp, ontvangen)
                     VALUES (%s, 'f3', 'Ziggo', 'noreply@ziggo.nl', 'Uw factuur', now()) RETURNING id""", (g["id"],))
        bid = c.execute("SELECT id FROM post_berichten WHERE extern_id = 'f3'").fetchone()["id"]
    gmail.zet(factuur2)
    rid = regel["id"]
    proef = klant.get(f"/bram/regels/{rid}/probeer", headers=KOP).text
    assert "Uw factuur" in proef and "Training dinsdag" not in proef and "📎 factuur.pdf" in proef
    r = klant.post(f"/bram/regels/{rid}/toepassen", headers=FORM, data={"id": [str(bid)]}, follow_redirects=False)
    assert "toegepast+op+1+mail" in r.headers["location"] and "f3" not in gmail.inbox

    # Een map die er niet is en niet gemaakt mag worden: niets doen, wel in het logboek en een melding.
    klant.post("/bram/regels", headers=FORM, data={"id": str(rid), "naam": "Facturen", "factuur": "1", "gelezen": "1", "map": "Bestaat niet"})
    factuur3 = gmail_ruw("f4", "KPN <facturen@kpn.com>", "Je nieuwe rekening (dec)", "x")
    factuur3["payload"]["parts"].append({"filename": "Rekening-dec.pdf", "mimeType": "application/pdf", "body": {"attachmentId": "x3"}})
    gmail.zet(factuur3)
    with db.pool.connection() as c:
        sync.synchroniseer(c, g)
        assert c.execute("SELECT fout FROM post_regel_log ORDER BY id DESC LIMIT 1").fetchone()["fout"] == 'De map "Bestaat niet" bestaat niet in Neighbour.'
        assert c.execute("SELECT count(*) AS n FROM meldingen WHERE bron = 'bram' AND titel LIKE 'Regel%%'").fetchone()["n"] == 1
    assert "f4" in gmail.inbox

    # Volgorde, uitzetten en verwijderen.
    klant.post("/bram/regels", headers=FORM, data={"naam": "KPN", "van": "kpn", "label": "Belangrijk"})
    with db.pool.connection() as c:
        twee = [r["naam"] for r in c.execute("SELECT naam FROM post_regels ORDER BY volgorde, id")]
        tweede = c.execute("SELECT id FROM post_regels WHERE naam = 'KPN'").fetchone()["id"]
    assert twee == ["Facturen", "KPN"]
    klant.post(f"/bram/regels/{tweede}/omhoog", headers=FORM)
    klant.post(f"/bram/regels/{rid}/uit", headers=FORM)
    with db.pool.connection() as c:
        assert [r["naam"] for r in c.execute("SELECT naam FROM post_regels ORDER BY volgorde, id")] == ["KPN", "Facturen"]
        assert [r["naam"] for r in sync.regels.actieve(c, g["id"])] == ["KPN"]
    klant.post(f"/bram/regels/{rid}/weg", headers=FORM)
    assert klant.post("/bram/regels/999999/aan", headers=FORM).status_code == 404
    assert klant.post(f"/bram/regels/{tweede}/onzin", headers=FORM).status_code == 404
    with db.pool.connection() as c:
        assert c.execute("SELECT count(*) AS n FROM post_regels").fetchone()["n"] == 1
        c.execute("TRUNCATE post_koppelingen, post_regels CASCADE")


def test_regelscherm_wacht_niet_op_de_mailbox(klant, monkeypatch):
    """Regel maken vanuit een mail: het scherm wacht nooit op Gmail of Outlook (trage mappenlijst, tokenvernieuwing)."""
    import time  # pylint: disable=import-outside-toplevel
    from app.clara import kluis  # pylint: disable=import-outside-toplevel
    from app.kern import db  # pylint: disable=import-outside-toplevel
    monkeypatch.setattr(bronnen, "google_toegang", lambda r: time.sleep(3) or ("tok", 3600, None))
    monkeypatch.setattr(bronnen, "ms_toegang", lambda r, t: time.sleep(3) or ("tok", 3600, None))
    with db.pool.connection() as c:
        c.execute("TRUNCATE post_koppelingen CASCADE")
        g = c.execute("INSERT INTO post_koppelingen (soort, naam, account, geheim) VALUES ('google', 'Neighbour', 'a@b.nl', %s) RETURNING id",
                      (kluis.sluit("r"),)).fetchone()["id"]
        c.execute("INSERT INTO post_koppelingen (soort, naam, account, tenant, geheim) VALUES ('microsoft', 'US', 'm@us.nl', 't', %s)", (kluis.sluit("r"),))
        sync.vergeet_toegang(g)
    begin = time.monotonic()
    pagina = klant.get(f"/bram/regels?van=jan@klant.nl&account={g}&naam=Jan", headers=KOP).text
    assert time.monotonic() - begin < 1.5 and 'value="jan@klant.nl"' in pagina
    with db.pool.connection() as c:
        c.execute("TRUNCATE post_koppelingen CASCADE")
