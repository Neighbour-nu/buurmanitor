"""Een herinnering aan een klant met de factuur als bijlage.

Martijn kiest vanaf welk adres hij mailt en kijkt de tekst na. Buurmanitor haalt dan de pdf van de factuur op (uit de eigen facturen of uit
Exact, alleen lezen) en zet een conceptmail klaar in die postbus. Versturen doet Martijn zelf. Zonder pdf komt er geen concept: een herinnering
zonder bijlage gaat dus nooit ongemerkt de deur uit.
"""
import traceback
from urllib.parse import quote

from . import api, debiteuren, stukken, verkoop


def factuur(c, hid):
    """De openstaande factuur zoals op het scherm Verkoop, of None als hij er niet (meer) is."""
    f = next((x for x in debiteuren.overzicht(c)["facturen"] if str(x["hid"]) == str(hid)), None)
    return f if f and not f["credit"] else None


def _eigen(c, f):
    """De factuur als Buurmanitor hem zelf maakte."""
    nr = str(f["nummer"])
    return c.execute("SELECT * FROM adm_verkoop WHERE nummer = %s AND status = 'gemaakt' ORDER BY id DESC LIMIT 1", (int(nr),)).fetchone() if nr.isdigit() and len(nr) < 10 else None


def voorstel(c, f):
    """De mail zoals Buurmanitor hem voorstelt: {mail_van, mail_aan, onderwerp, tekst}."""
    eigen, vorige = _eigen(c, f) or {}, verkoop.laatste_van(c, str(f["klant_id"] or ""))
    eerder = c.execute("SELECT mail_van FROM adm_herinnering ORDER BY id DESC LIMIT 1").fetchone() or {}
    onderwerp, tekst = debiteuren.herinnering(f)
    tekst = tekst.replace("\n\nWilt u het bedrag", " U vindt de factuur in de bijlage.\n\nWilt u het bedrag", 1)
    return {"mail_van": eigen.get("mail_van") or vorige["mail_van"] or eerder.get("mail_van") or "",
            "mail_aan": eigen.get("mail_aan") or f["email"] or vorige["mail_aan"], "onderwerp": onderwerp, "tekst": tekst}


def eerdere(c):
    """{hid: wanneer er het laatst een herinnering is klaargezet}."""
    return {r["hid"]: r["moment"] for r in c.execute("SELECT hid, max(moment) AS moment FROM adm_herinnering GROUP BY hid")}


def _documenten(c, f):
    """De documenten in Exact bij deze factuur: op factuurnummer, anders op de boeking. Alleen van deze klant."""
    d, nr = api.divisie(c), str(f["nummer"])
    zoek = [f"SalesInvoiceNumber eq {int(nr)}"] if nr.isdigit() and len(nr) < 10 else []
    r = c.execute("""SELECT entry_id FROM exact_regels WHERE boekstuk = %s AND datum = %s AND entry_id IS NOT NULL LIMIT 1""", (f["boekstuk"], f["datum"])).fetchone()
    if r:
        zoek.append(f"FinancialTransactionEntryID eq {api.guid(r['entry_id'])}")
    for filter_ in zoek:
        docs = [x for x in api.alles(c, f"/{d}/documents/Documents", {"$select": "ID,Account", "$filter": filter_})
                if x.get("Account") and str(x["Account"]).lower() == str(f["klant_id"] or "").lower()]
        if docs:
            return docs
    return []


def pdf(c, f):
    """De pdf van de factuur als bytes. Geeft een VerkoopFout als hij er niet is of als het er meer zijn."""
    eigen = _eigen(c, f)
    if eigen and eigen["pdf"]:
        return bytes(eigen["pdf"])
    d, gevonden = api.divisie(c), {}
    for doc in _documenten(c, f):
        for b in api.alles(c, f"/{d}/documents/DocumentAttachments", {"$select": "ID,FileName,Url", "$filter": f"Document eq {api.guid(doc['ID'])}"}):
            if str(b.get("FileName") or "").lower().endswith(".pdf") and b.get("Url"):
                gevonden[str(b["ID"])] = b
    # staan er meer pdf's bij, dan alleen die met het factuurnummer in de naam
    keuze = list(gevonden.values())
    if len(keuze) > 1:
        keuze = [b for b in keuze if str(f["nummer"]) in b["FileName"]]
    if not gevonden:
        raise verkoop.VerkoopFout(f"Ik vind geen pdf van factuur {f['nummer']} in Exact.")
    if len(keuze) != 1:
        raise verkoop.VerkoopFout(f"Bij factuur {f['nummer']} staan meer pdf's in Exact en ik weet niet zeker welke de factuur is.")
    data = api.download(c, keuze[0]["Url"])
    if not data[:1024].lstrip().startswith(b"%PDF"):
        raise verkoop.VerkoopFout(f"Het bestand bij factuur {f['nummer']} in Exact is geen leesbare pdf.")
    return data


def klaarzetten(c, f, mail, door="scherm"):
    """De conceptmail met de pdf klaarzetten. Geeft (uitslag, link naar Concepten)."""
    k = dict(verkoop.afzenders(c)).get(mail["mail_van"].lower())
    if not k:
        raise verkoop.VerkoopFout("Kies vanaf welk adres je mailt.")
    if not mail["mail_aan"]:
        raise verkoop.VerkoopFout("Vul in naar wie de mail gaat.")
    verkoop._mail_goed(mail["mail_aan"])  # pylint: disable=protected-access
    if not mail["tekst"].strip() or not mail["onderwerp"].strip():
        raise verkoop.VerkoopFout("Vul het onderwerp en de tekst van de mail in.")
    try:
        bijlage = pdf(c, f)
    except api.ExactFout as e:
        raise verkoop.VerkoopFout(f"De factuur ophalen uit Exact lukte niet: {e}") from e
    v = {"nummer": f["nummer"], "titel": "", "onderwerp": mail["onderwerp"], "mail_van": mail["mail_van"], "mail_aan": mail["mail_aan"], "mail_tekst": mail["tekst"]}
    try:
        cid = verkoop.concept(c, v, bijlage)
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        raise verkoop.VerkoopFout(f"De conceptmail klaarzetten lukte niet: {str(e)[:200]}") from e
    c.execute("INSERT INTO adm_herinnering (hid, nummer, klant, mail_van, mail_aan, concept) VALUES (%s, %s, %s, %s, %s, %s)",
              (str(f["hid"]), str(f["nummer"]), f["klant"], mail["mail_van"], mail["mail_aan"], cid or ""))
    stukken.log(c, None, f"herinnering voor verkoopfactuur {f['nummer']} van {f['klant']} klaargezet als concept, met de pdf", door)
    link = (f"https://mail.google.com/mail/u/?authuser={quote(k['account'])}#drafts" if k["soort"] == "google" else "https://outlook.office.com/mail/drafts")
    return f"De herinnering voor factuur {f['nummer']} staat met de pdf klaar bij Concepten van {mail['mail_van']}. Kijk hem na en verstuur hem.", link
