"""Bram leest mail: Gmail (Google Workspace) en Outlook (Microsoft 365).

Bram gebruikt dezelfde apps bij Google en Microsoft als Clara, met hetzelfde terugkeeradres, maar vraagt een eigen
toestemming voor mail en bewaart een eigen token per account. Clara krijgt dus nooit toegang tot je mail.

- Gmail: gmail.modify (lezen, labels zetten, gelezen markeren en archiveren) en gmail.send (een antwoord versturen,
  alleen na een klik van Martijn). Niet definitief verwijderen.
- Outlook: Mail.ReadWrite (lezen, categorie, gelezen, verplaatsen naar Archief), Mail.Send (antwoord versturen, na een
  klik) en MailboxSettings.Read (de lijst categorieën).
"""
import base64
import datetime as dt
import email.utils
import html
import re
import urllib.error
import urllib.parse
import urllib.request

from email.utils import getaddresses, parseaddr
from ..clara.bronnen import (MS_LOGIN, BronFout, NietGevonden, OpnieuwKoppelen, _http,  # noqa: F401
                             _id_token_gegevens, terugadres)
from ..kern import config

UTC = dt.timezone.utc
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
GRAPH = "https://graph.microsoft.com/v1.0"
GOOGLE_SCOPES = "openid email https://www.googleapis.com/auth/gmail.modify https://www.googleapis.com/auth/gmail.send"
MS_SCOPES = "offline_access openid email User.Read Mail.ReadWrite Mail.Send MailboxSettings.Read"
TEKST_MAX = 4000  # zoveel tekst van een mail gaat (alleen als het mag) naar Claude; hij wordt niet bewaard
DAGEN_TERUG = 30
MAX_BERICHTEN = 100


# ---------------------------------------------------------------- koppelen

DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"


def google_url(staat, drive=False, account=""):
    """Met drive: ook toegang tot Google Drive (voor regels die bijlagen opslaan). include_granted_scopes: een eerder
    gegeven toestemming voor Drive blijft gelden als je het account later gewoon opnieuw koppelt."""
    velden = {"client_id": config.GOOGLE_CLIENT_ID, "redirect_uri": terugadres("google"), "response_type": "code",
              "scope": GOOGLE_SCOPES + (f" {DRIVE_SCOPE}" if drive else ""), "access_type": "offline",
              "prompt": "consent select_account", "state": staat, "include_granted_scopes": "true"}
    if account:
        velden["login_hint"] = account
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(velden)


def google_code(code):
    j = _http("https://oauth2.googleapis.com/token", data={
        "code": code, "client_id": config.GOOGLE_CLIENT_ID, "client_secret": config.GOOGLE_CLIENT_SECRET,
        "redirect_uri": terugadres("google"), "grant_type": "authorization_code"}, soort="Google")
    if not j.get("refresh_token"):
        raise BronFout("Google gaf geen blijvende toegang terug. Probeer het opnieuw; kies dan het account en sta alles toe.")
    if "gmail.modify" not in (j.get("scope") or "gmail.modify"):
        raise BronFout("Google gaf geen toegang tot Gmail. Koppel opnieuw en vink de toegang tot Gmail aan.")
    return {"refresh": j["refresh_token"], "account": _id_token_gegevens(j.get("id_token", "")).get("email", ""),
            "drive": DRIVE_SCOPE in (j.get("scope") or "").split()}


def google_toegang(refresh):
    j = _http("https://oauth2.googleapis.com/token", data={
        "refresh_token": refresh, "client_id": config.GOOGLE_CLIENT_ID, "client_secret": config.GOOGLE_CLIENT_SECRET,
        "grant_type": "refresh_token"}, soort="Gmail")
    return j["access_token"], j.get("expires_in", 3600), None


def ms_url(staat):
    return f"{MS_LOGIN}/organizations/oauth2/v2.0/authorize?" + urllib.parse.urlencode({
        "client_id": config.MS_CLIENT_ID, "response_type": "code", "redirect_uri": terugadres("microsoft"),
        "response_mode": "query", "scope": MS_SCOPES, "state": staat, "prompt": "select_account"})


def ms_code(code):
    j = _http(f"{MS_LOGIN}/organizations/oauth2/v2.0/token", data={
        "client_id": config.MS_CLIENT_ID, "client_secret": config.MS_CLIENT_SECRET, "code": code,
        "redirect_uri": terugadres("microsoft"), "grant_type": "authorization_code", "scope": MS_SCOPES}, soort="Microsoft")
    if not j.get("refresh_token"):
        raise BronFout("Microsoft gaf geen blijvende toegang terug. Probeer het opnieuw.")
    g = _id_token_gegevens(j.get("id_token", ""))
    return {"refresh": j["refresh_token"], "account": g.get("email") or g.get("preferred_username", ""), "tenant": g.get("tid", "")}


def ms_toegang(refresh, tenant):
    j = _http(f"{MS_LOGIN}/{tenant or 'organizations'}/oauth2/v2.0/token", data={
        "client_id": config.MS_CLIENT_ID, "client_secret": config.MS_CLIENT_SECRET, "refresh_token": refresh,
        "grant_type": "refresh_token", "scope": MS_SCOPES}, soort="Outlook")
    return j["access_token"], j.get("expires_in", 3600), j.get("refresh_token")


# ---------------------------------------------------------------- hulpjes

def bericht(**kw):
    """Eén bericht in de vorm die Bram bewaart (zonder de tekst zelf)."""
    b = {"extern_id": "", "draad": "", "van_naam": "", "van_adres": "", "aan": "", "onderwerp": "", "fragment": "",
         "ontvangen": None, "gelezen": False, "labels": [], "link": "", "nieuwsbrief": False, "bron_categorie": "",
         "tekst": "", "bijlagen": None}
    b.update(kw)
    b["onderwerp"] = (b["onderwerp"] or "").strip()[:300] or "(geen onderwerp)"
    b["fragment"] = re.sub(r"\s+", " ", html.unescape(b["fragment"] or "")).strip()[:300]
    b["van_adres"] = (b["van_adres"] or "").strip().lower()[:200]
    b["van_naam"] = (b["van_naam"] or "").strip().strip('"')[:120] or b["van_adres"]
    b["tekst"] = (b["tekst"] or "")[:TEKST_MAX]
    return b


def html_naar_tekst(h):
    h = re.sub(r"(?is)<(script|style|head)[^>]*>.*?</\1>", " ", h or "")
    h = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", h)
    t = html.unescape(re.sub(r"<[^>]+>", " ", h))
    return re.sub(r"[ \t\r\f\v]+", " ", re.sub(r"\n\s*\n+", "\n\n", t)).strip()


def _b64(data):
    return base64.urlsafe_b64decode((data or "") + "=" * (-len(data or "") % 4)).decode("utf-8", "replace")


# ---------------------------------------------------------------- Gmail

def _gmail(toegang, pad, **kw):
    return _http(f"{GMAIL}{pad}", headers={"Authorization": f"Bearer {toegang}"}, soort="Gmail", **kw)


def gmail_ids(toegang, extra=""):
    """De id's van berichten in de Inbox van de laatste weken (nieuwste eerst)."""
    q = f"in:inbox newer_than:{DAGEN_TERUG}d {extra}".strip()
    ids, pagina = [], None
    while len(ids) < MAX_BERICHTEN:
        param = {"q": q, "maxResults": min(100, MAX_BERICHTEN - len(ids))} | ({"pageToken": pagina} if pagina else {})
        j = _gmail(toegang, "/messages?" + urllib.parse.urlencode(param))
        ids += [m["id"] for m in j.get("messages", [])]
        pagina = j.get("nextPageToken")
        if not pagina:
            break
    return ids


def _gmail_tekst(deel):
    """De leesbare tekst uit een Gmail-bericht: text/plain als die er is, anders text/html zonder opmaak."""
    platte, opgemaakt = [], []

    def loop(d):
        soort = d.get("mimeType", "")
        data = (d.get("body") or {}).get("data")
        if data and soort == "text/plain":
            platte.append(_b64(data))
        elif data and soort == "text/html":
            opgemaakt.append(html_naar_tekst(_b64(data)))
        for p in d.get("parts") or []:
            loop(p)
    loop(deel or {})
    return "\n".join(platte) if platte else "\n".join(opgemaakt)


INLINE_MAX = 600 * 1024        # per ingesloten afbeelding
INLINE_TOTAAL = 3 * 1024 * 1024


def _gmail_html(deel):
    """De HTML van een Gmail-bericht en de ingesloten afbeeldingen (content-id, bijlage-id of data, soort, grootte)."""
    stukken, ingesloten = [], []

    def loop(d):
        soort = (d.get("mimeType") or "").lower()
        body = d.get("body") or {}
        if soort == "text/html" and body.get("data") and not d.get("filename"):
            stukken.append(_b64(body["data"]))
        koppen = {h["name"].lower(): h["value"] for h in d.get("headers") or []}
        cid = (koppen.get("content-id") or "").strip().strip("<>")
        if cid and soort.startswith("image/"):
            ingesloten.append({"cid": cid, "id": body.get("attachmentId", ""), "data": body.get("data", ""), "soort": soort,
                               "grootte": int(body.get("size") or 0)})
        for p in d.get("parts") or []:
            loop(p)
    loop(deel or {})
    return "\n".join(stukken), ingesloten


def _data_url(soort, ruw):
    return f"data:{soort};base64," + base64.b64encode(ruw).decode()


def gmail_bericht(toegang, mid, account, met_tekst=False, met_bijlagen=False):
    """Eén bericht. Met met_bijlagen (of met_tekst) ook de namen van de bijlagen, voor de regels van Bram; anders zijn
    die onbekend (None)."""
    if met_tekst or met_bijlagen:
        m = _gmail(toegang, f"/messages/{mid}?format=full")
    else:
        kop = "&".join(f"metadataHeaders={h}" for h in ("From", "To", "Cc", "Subject", "Date", "List-Unsubscribe"))
        m = _gmail(toegang, f"/messages/{mid}?format=metadata&{kop}")
    koppen = {h["name"].lower(): h["value"] for h in (m.get("payload") or {}).get("headers", [])}
    naam, adres = email.utils.parseaddr(koppen.get("from", ""))
    labels = m.get("labelIds") or []
    try:
        ontvangen = dt.datetime.fromtimestamp(int(m.get("internalDate", "0")) / 1000, UTC)
    except ValueError:
        ontvangen = dt.datetime.now(UTC)
    cat = next((x.removeprefix("CATEGORY_").lower() for x in labels if x.startswith("CATEGORY_")), "")
    return bericht(extern_id=m["id"], draad=m.get("threadId", ""), van_naam=naam, van_adres=adres,
                   aan=", ".join(filter(None, [koppen.get("to", ""), koppen.get("cc", "")]))[:500],
                   onderwerp=koppen.get("subject", ""), fragment=m.get("snippet", ""), ontvangen=ontvangen,
                   gelezen="UNREAD" not in labels, labels=[x for x in labels if not x.startswith("CATEGORY_")],
                   link=f"https://mail.google.com/mail/u/?authuser={urllib.parse.quote(account)}#all/{m['id']}",
                   nieuwsbrief=bool(koppen.get("list-unsubscribe")) or cat in ("promotions", "social"),
                   bron_categorie=cat, tekst=_gmail_tekst(m.get("payload")) if met_tekst else "",
                   bijlagen=bijlage_namen_gmail(m.get("payload")) if (met_tekst or met_bijlagen) else None)


def bijlage_namen_gmail(deel):
    """De namen van de echte bijlagen (geen afbeeldingen die in de tekst van de mail staan). Pure functie."""
    uit = []

    def loop(d):
        koppen = {h["name"].lower(): h["value"] for h in d.get("headers") or []}
        if d.get("filename") and not (koppen.get("content-disposition", "").lower().startswith("inline")
                                      and (d.get("mimeType") or "").startswith("image/")):
            uit.append(d["filename"][:200])
        for p in d.get("parts") or []:
            loop(p)
    loop(deel or {})
    return uit


def gmail_bijlage_namen(toegang, mid):
    return bijlage_namen_gmail(_gmail(toegang, f"/messages/{mid}?format=full").get("payload"))


def ms_bijlage_namen(toegang, mid):
    j = _graph(toegang, f"/me/messages/{urllib.parse.quote(mid)}/attachments?$select=name,isInline")
    return [x.get("name", "")[:200] for x in j.get("value", []) if not x.get("isInline") and x.get("name")]


def gmail_labels(toegang):
    """Je eigen labels (geen systeemlabels zoals INBOX), als (id, naam)."""
    j = _gmail(toegang, "/labels")
    return sorted(((x["id"], x["name"]) for x in j.get("labels", []) if x.get("type") == "user"), key=lambda x: x[1].lower())


def gmail_wijzig(toegang, mid, erbij=(), eraf=()):
    _gmail(toegang, f"/messages/{mid}/modify", body={"addLabelIds": list(erbij), "removeLabelIds": list(eraf)})


def gmail_archiveer(toegang, mid):
    gmail_wijzig(toegang, mid, eraf=["INBOX"])


def gmail_gelezen(toegang, mid):
    gmail_wijzig(toegang, mid, eraf=["UNREAD"])


def gmail_ongelezen(toegang, mid):
    gmail_wijzig(toegang, mid, erbij=["UNREAD"])


def gmail_label(toegang, mid, label_id):
    gmail_wijzig(toegang, mid, erbij=[label_id])


def ms_map_maken(toegang, naam):
    """Een nieuwe map in Outlook, naast Postvak IN. Geeft het id."""
    return _graph(toegang, "/me/mailFolders", body={"displayName": naam}, methode="POST").get("id", "")


def gmail_label_maken(toegang, naam):
    return _gmail(toegang, "/labels", body={"name": naam, "labelListVisibility": "labelShow", "messageListVisibility": "show"}).get("id", "")


def gmail_archiveer_in(toegang, mid, label_id, draad=""):
    """Archiveren in een map (in Gmail: een label): het label erbij en uit de inbox; met de draad de hele conversatie."""
    wijziging = {"addLabelIds": [label_id], "removeLabelIds": ["INBOX"]}
    if draad:
        _gmail(toegang, f"/threads/{draad}/modify", body=wijziging)
    else:
        _gmail(toegang, f"/messages/{mid}/modify", body=wijziging)


# ---------------------------------------------------------------- Outlook

def _graph(toegang, pad, koppen=None, **kw):
    return _http(f"{GRAPH}{pad}", headers={"Authorization": f"Bearer {toegang}", **(koppen or {})}, soort="Outlook", **kw)


VELDEN = ("id,conversationId,subject,from,toRecipients,ccRecipients,receivedDateTime,bodyPreview,isRead,webLink,"
          "categories,inferenceClassification,hasAttachments")


def ms_berichten(toegang, met_tekst=False, nu=None):
    """De berichten in de Postvak IN van de laatste weken (nieuwste eerst)."""
    nu = nu or dt.datetime.now(UTC)
    van = (nu - dt.timedelta(days=DAGEN_TERUG)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    param = {"$top": "50", "$orderby": "receivedDateTime desc", "$filter": f"receivedDateTime ge {van}",
             "$select": VELDEN + (",body" if met_tekst else "")}
    koppen = {"Prefer": 'outlook.body-content-type="text"'} if met_tekst else None
    url, uit = "/me/mailFolders/inbox/messages?" + urllib.parse.urlencode(param), []
    while url and len(uit) < MAX_BERICHTEN:
        j = _graph(toegang, url, koppen)
        uit += [ms_bericht(m) for m in j.get("value", [])]
        volgende = j.get("@odata.nextLink") or ""
        url = volgende.removeprefix(GRAPH) if volgende else None
    return uit[:MAX_BERICHTEN]


def ms_bericht(m):
    van = (m.get("from") or {}).get("emailAddress") or {}
    ontvangers = [(r.get("emailAddress") or {}).get("address", "") for r in (m.get("toRecipients") or []) + (m.get("ccRecipients") or [])]
    try:
        ontvangen = dt.datetime.fromisoformat((m.get("receivedDateTime") or "").replace("Z", "+00:00"))
    except ValueError:
        ontvangen = dt.datetime.now(UTC)
    adres = van.get("address", "")
    return bericht(extern_id=m["id"], draad=m.get("conversationId", ""), van_naam=van.get("name", ""), van_adres=adres,
                   aan=", ".join(filter(None, ontvangers))[:500], onderwerp=m.get("subject", ""),
                   fragment=m.get("bodyPreview", ""), ontvangen=ontvangen, gelezen=bool(m.get("isRead")),
                   labels=m.get("categories") or [], link=m.get("webLink", ""),
                   nieuwsbrief=m.get("inferenceClassification") == "other",
                   bron_categorie=m.get("inferenceClassification", ""),
                   tekst=((m.get("body") or {}).get("content") or "") if "body" in m else "",
                   bijlagen=None if m.get("hasAttachments") else [])


def ms_tekst(toegang, mid):
    j = _graph(toegang, f"/me/messages/{urllib.parse.quote(mid)}?$select=body", {"Prefer": 'outlook.body-content-type="text"'})
    return ((j.get("body") or {}).get("content") or "")[:TEKST_MAX]


def gmail_tekst(toegang, mid):
    return _gmail_tekst(_gmail(toegang, f"/messages/{mid}?format=full").get("payload"))[:TEKST_MAX]


def ms_categorieen(toegang):
    j = _graph(toegang, "/me/outlook/masterCategories")
    return sorted(((x["displayName"], x["displayName"]) for x in j.get("value", [])), key=lambda x: x[1].lower())


def ms_archiveer(toegang, mid):
    """Naar de map Archief. Outlook geeft het bericht daarbij een nieuw id."""
    return _graph(toegang, f"/me/messages/{mid}/move", body={"destinationId": "archive"}, methode="POST").get("id", "")


# Vaste mappen van Outlook die geen archiefmap zijn. In het Postvak IN zelf kan niet worden 'gearchiveerd', in de
# submappen ervan wel. Archief telt wel mee.
MS_GEEN_ARCHIEF = ("inbox", "drafts", "sentitems", "deleteditems", "junkemail", "outbox", "conversationhistory", "scheduled",
                   "syncissues", "searchfolders", "clutter", "msgfolderroot")


def ms_mappen(toegang):
    """Alle mappen van de mailbox waarin je kunt archiveren, als (id, naam) met het pad ('Klanten / Upper Spire')."""
    vast = {}
    for naam in MS_GEEN_ARCHIEF:
        try:
            vast[_graph(toegang, f"/me/mailFolders/{naam}?$select=id").get("id")] = naam
        except BronFout:
            continue
    uit = []

    def lees(pad, voor, diepte):
        url = pad
        while url:
            j = _graph(toegang, url)
            for f in j.get("value", []):
                naam = f"{voor} / {f.get('displayName', '')}" if voor else f.get("displayName", "")
                soort = vast.get(f["id"])
                if soort is None:
                    uit.append((f["id"], naam))
                if f.get("childFolderCount") and diepte < 4 and soort in (None, "inbox"):
                    lees(f"/me/mailFolders/{f['id']}/childFolders?$top=200&$select=id,displayName,childFolderCount", naam, diepte + 1)
            volgende = j.get("@odata.nextLink") or ""
            url = volgende.removeprefix(GRAPH) if volgende else None
    lees("/me/mailFolders?$top=200&$select=id,displayName,childFolderCount", "", 0)
    return sorted(uit, key=lambda x: x[1].lower())


def ms_verplaats(toegang, mid, map_id):
    """Naar een map. Outlook geeft het bericht daarbij een nieuw id."""
    return _graph(toegang, f"/me/messages/{mid}/move", body={"destinationId": map_id}, methode="POST").get("id", "")


def ms_gelezen(toegang, mid):
    _graph(toegang, f"/me/messages/{mid}", body={"isRead": True}, methode="PATCH")


def ms_ongelezen(toegang, mid):
    _graph(toegang, f"/me/messages/{mid}", body={"isRead": False}, methode="PATCH")


def ms_label(toegang, mid, categorie, huidige=()):
    _graph(toegang, f"/me/messages/{mid}", body={"categories": sorted(set(huidige) | {categorie})}, methode="PATCH")


# ---------------------------------------------------------------- één bericht helemaal lezen, en antwoorden

BIJLAGE_MAX = 3_000_000  # grotere bijlagen leest Bram niet
BIJLAGE_TEKST = 6000


def bijlage_tekst(naam, soort, data):
    """De leesbare tekst van een bijlage: pdf, agenda-uitnodiging (ics), tekst of html. Anders leeg."""
    naam_l, soort = (naam or "").lower(), (soort or "").lower()
    try:
        if soort == "application/pdf" or naam_l.endswith(".pdf"):
            import io  # pylint: disable=import-outside-toplevel
            from pypdf import PdfReader  # pylint: disable=import-outside-toplevel
            lezer = PdfReader(io.BytesIO(data))
            tekst = "\n".join((p.extract_text() or "") for p in lezer.pages[:10])
        elif soort in ("text/calendar", "application/ics") or naam_l.endswith(".ics"):
            tekst = data.decode("utf-8", "replace")
            tekst = "\n".join(r for r in tekst.splitlines() if r.split(":", 1)[0].split(";", 1)[0] in (
                "SUMMARY", "DTSTART", "DTEND", "LOCATION", "DESCRIPTION", "ORGANIZER", "TZID", "UID", "METHOD"))
        elif soort == "text/html" or naam_l.endswith((".html", ".htm")):
            tekst = html_naar_tekst(data.decode("utf-8", "replace"))
        elif soort.startswith("text/") or naam_l.endswith((".txt", ".csv")):
            tekst = data.decode("utf-8", "replace")
        else:
            return ""
    except Exception:  # noqa: BLE001  (een kapotte bijlage mag het lezen van de mail niet tegenhouden)
        return ""
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n\n", tekst)).strip()[:BIJLAGE_TEKST]


def _gmail_bijlagen(deel):
    uit = []

    def loop(d):
        body = d.get("body") or {}
        if d.get("filename") and body.get("attachmentId"):
            uit.append({"naam": d["filename"], "soort": d.get("mimeType", ""), "id": body["attachmentId"],
                        "grootte": int(body.get("size") or 0)})
        for p in d.get("parts") or []:
            loop(p)
    loop(deel or {})
    return uit


def gmail_volledig(toegang, mid, met_bijlagen=True):
    """De hele mail: tekst, de koppen om te antwoorden en de bijlagen (met hun tekst als die te lezen is)."""
    m = _gmail(toegang, f"/messages/{mid}?format=full")
    koppen = {h["name"].lower(): h["value"] for h in (m.get("payload") or {}).get("headers", [])}
    bijlagen = _gmail_bijlagen(m.get("payload"))
    for b in bijlagen:
        b["tekst"] = ""
        if met_bijlagen and b["grootte"] <= BIJLAGE_MAX:
            j = _gmail(toegang, f"/messages/{mid}/attachments/{b['id']}")
            b["tekst"] = bijlage_tekst(b["naam"], b["soort"], base64.urlsafe_b64decode((j.get("data") or "") + "=" * (-len(j.get("data") or "") % 4)))
    opmaak, ingesloten = _gmail_html(m.get("payload"))
    cid, totaal = {}, 0
    for x in ingesloten if opmaak else []:
        if not x["grootte"] or x["grootte"] > INLINE_MAX or totaal + x["grootte"] > INLINE_TOTAAL or f"cid:{x['cid']}" not in opmaak:
            continue
        data = x["data"] or (_gmail(toegang, f"/messages/{mid}/attachments/{x['id']}").get("data") if x["id"] else "")
        if data:
            cid[x["cid"]] = _data_url(x["soort"], base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)))
            totaal += x["grootte"]
    return {"tekst": _gmail_tekst(m.get("payload"))[:12000], "html": opmaak, "cid": cid, "bijlagen": bijlagen, "draad": m.get("threadId", ""),
            "van": koppen.get("from", ""), "antwoord_aan": koppen.get("reply-to") or koppen.get("from", ""),
            "aan": koppen.get("to", ""), "cc": koppen.get("cc", ""), "onderwerp": koppen.get("subject", ""),
            "message_id": koppen.get("message-id", ""), "references": koppen.get("references", "")}


def gmail_antwoord(toegang, account, origineel, tekst):
    """Antwoord op een Gmail-bericht, in dezelfde draad, aan de afzender (of het Reply-To-adres)."""
    from email.message import EmailMessage  # pylint: disable=import-outside-toplevel
    m = EmailMessage()
    m["From"] = account
    m["To"] = origineel["antwoord_aan"]
    onderwerp = origineel["onderwerp"] or ""
    m["Subject"] = onderwerp if onderwerp.lower().startswith(("re:", "antw:")) else f"Re: {onderwerp}"
    if origineel.get("message_id"):
        m["In-Reply-To"] = origineel["message_id"]
        m["References"] = (origineel.get("references", "") + " " + origineel["message_id"]).strip()
    m.set_content(tekst)
    raw = base64.urlsafe_b64encode(m.as_bytes()).decode()
    return _gmail(toegang, "/messages/send", body={"raw": raw, "threadId": origineel.get("draad", "")}).get("id", "")


def ms_volledig(toegang, mid, met_bijlagen=True):
    q = urllib.parse.quote(mid)
    m = _graph(toegang, f"/me/messages/{q}?$select=subject,from,replyTo,toRecipients,ccRecipients,body,hasAttachments,conversationId")
    adres = lambda x: f"{(x.get('emailAddress') or {}).get('name', '')} <{(x.get('emailAddress') or {}).get('address', '')}>"  # noqa: E731
    body = m.get("body") or {}
    opmaak = (body.get("content") or "") if (body.get("contentType") or "").lower() == "html" else ""
    tekst = html_naar_tekst(opmaak) if opmaak else (body.get("content") or "")
    bijlagen, cid, totaal = [], {}, 0
    if m.get("hasAttachments") or "cid:" in opmaak:
        for a in _graph(toegang, f"/me/messages/{q}/attachments?$select=id,name,contentType,size,isInline").get("value", []):
            b = {"naam": a.get("name", ""), "soort": a.get("contentType", ""), "id": a.get("id", ""), "grootte": int(a.get("size") or 0), "tekst": ""}
            bestand = "fileAttachment" in a.get("@odata.type", "fileAttachment")
            if a.get("isInline") and bestand and (b["soort"] or "").startswith("image/") and "cid:" in opmaak:
                if b["grootte"] <= INLINE_MAX and totaal + b["grootte"] <= INLINE_TOTAAL:
                    j = _graph(toegang, f"/me/messages/{q}/attachments/{urllib.parse.quote(b['id'])}")
                    if j.get("contentBytes") and j.get("contentId"):
                        cid[j["contentId"].strip("<>")] = f"data:{b['soort']};base64,{j['contentBytes']}"
                        totaal += b["grootte"]
                continue  # een ingesloten afbeelding is geen bijlage om te lezen
            if met_bijlagen and b["grootte"] <= BIJLAGE_MAX and bestand:
                j = _graph(toegang, f"/me/messages/{q}/attachments/{urllib.parse.quote(b['id'])}")
                if j.get("contentBytes"):
                    b["tekst"] = bijlage_tekst(b["naam"], b["soort"], base64.b64decode(j["contentBytes"]))
            bijlagen.append(b)
    van = adres(m.get("from") or {})
    return {"tekst": tekst[:12000], "html": opmaak, "cid": cid, "bijlagen": bijlagen, "draad": m.get("conversationId", ""),
            "van": van, "antwoord_aan": ", ".join(adres(x) for x in m.get("replyTo") or []) or van,
            "aan": ", ".join(adres(x) for x in m.get("toRecipients") or []), "cc": ", ".join(adres(x) for x in m.get("ccRecipients") or []),
            "onderwerp": m.get("subject", "")}


def ms_antwoord(toegang, mid, tekst):
    """Antwoord aan de afzender; Outlook zet de oorspronkelijke mail eronder en bewaart het in Verzonden items."""
    _graph(toegang, f"/me/messages/{urllib.parse.quote(mid)}/reply", body={"comment": tekst}, methode="POST")


# ---------------------------------------------------------------- verwijderen en uitschrijven (na een klik)

def gmail_verwijder(toegang, mid):
    """Naar de prullenbak (Gmail haalt hem daar na 30 dagen zelf weg). Niet definitief."""
    _gmail(toegang, f"/messages/{mid}/trash", body={})


def ms_verwijder(toegang, mid):
    """Naar Verwijderde items. Outlook geeft het bericht daarbij een nieuw id."""
    return _graph(toegang, f"/me/messages/{urllib.parse.quote(mid)}/move", body={"destinationId": "deleteditems"}, methode="POST").get("id", "")


def gmail_uitschrijfkoppen(toegang, mid):
    m = _gmail(toegang, f"/messages/{mid}?format=metadata&metadataHeaders=List-Unsubscribe&metadataHeaders=List-Unsubscribe-Post")
    koppen = {h["name"].lower(): h["value"] for h in (m.get("payload") or {}).get("headers", [])}
    return koppen.get("list-unsubscribe", ""), koppen.get("list-unsubscribe-post", "")


def ms_uitschrijfkoppen(toegang, mid):
    m = _graph(toegang, f"/me/messages/{urllib.parse.quote(mid)}?$select=internetMessageHeaders")
    koppen = {(h.get("name") or "").lower(): h.get("value", "") for h in m.get("internetMessageHeaders") or []}
    return koppen.get("list-unsubscribe", ""), koppen.get("list-unsubscribe-post", "")


def uitschrijfwijze(kop, post_kop=""):
    """Hoe je je uitschrijft volgens de koppen List-Unsubscribe (RFC 2369) en List-Unsubscribe-Post (RFC 8058).
    Geeft {"een_klik": url, "mailto": {...}, "link": url}; wat er niet is, is None. Pure functie."""
    adressen = re.findall(r"<([^>]+)>", kop or "") or [x.strip() for x in (kop or "").split(",") if x.strip()]
    webs = [a for a in adressen if a.lower().startswith("https://")]
    mail = next((a for a in adressen if a.lower().startswith("mailto:")), None)
    uit = {"een_klik": None, "mailto": None, "link": webs[0] if webs else None}
    if webs and "list-unsubscribe=one-click" in (post_kop or "").lower().replace(" ", ""):
        uit["een_klik"] = webs[0]
    if mail:
        deel = urllib.parse.urlsplit(mail)
        q = urllib.parse.parse_qs(deel.query)
        adres = urllib.parse.unquote(deel.path)
        if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", adres):
            uit["mailto"] = {"aan": adres, "onderwerp": (q.get("subject") or ["unsubscribe"])[0][:200],
                             "tekst": (q.get("body") or ["unsubscribe"])[0][:1000]}
    return uit


class _GeenDoorverwijzing(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):  # noqa: D102
        return None


def _openbaar_adres(url):
    """Alleen https naar een openbaar adres: nooit naar de server zelf of het interne netwerk (n8n, de database)."""
    import ipaddress  # pylint: disable=import-outside-toplevel
    import socket  # pylint: disable=import-outside-toplevel
    deel = urllib.parse.urlsplit(url)
    if deel.scheme != "https" or not deel.hostname:
        return False
    try:
        adressen = {x[4][0] for x in socket.getaddrinfo(deel.hostname, deel.port or 443)}
    except OSError:
        return False
    return bool(adressen) and all(ipaddress.ip_address(a.split("%")[0]).is_global for a in adressen)


def een_klik_uitschrijven(url):
    """Uitschrijven met één klik (RFC 8058): een POST met List-Unsubscribe=One-Click, zonder doorverwijzingen te volgen."""
    if not _openbaar_adres(url):
        raise BronFout("Dit uitschrijfadres is niet veilig of niet bereikbaar; uitschrijven kan via de link in de mail.")
    opener = urllib.request.build_opener(_GeenDoorverwijzing)
    verzoek = urllib.request.Request(url, data=b"List-Unsubscribe=One-Click", method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "Buurmanitor/1.0 (Bram)"})
    try:
        with opener.open(verzoek, timeout=15) as r:
            return r.status
    except urllib.error.HTTPError as e:
        if 300 <= e.code < 400:
            return e.code  # doorverwijzing na het uitschrijven: het verzoek is aangekomen
        raise BronFout(f"De afzender weigerde het uitschrijven (fout {e.code}); probeer de link in de mail.") from e
    except (urllib.error.URLError, TimeoutError) as e:
        raise BronFout(f"Het uitschrijfadres is niet bereikbaar ({getattr(e, 'reason', e)}).") from e


def gmail_stuur(toegang, account, aan, onderwerp, tekst):
    from email.message import EmailMessage  # pylint: disable=import-outside-toplevel
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = account, aan, onderwerp
    m.set_content(tekst)
    return _gmail(toegang, "/messages/send", body={"raw": base64.urlsafe_b64encode(m.as_bytes()).decode()}).get("id", "")


def gmail_concept(toegang, ruw):
    """Een mail (MIME-bytes) als concept klaarzetten; versturen doet Martijn zelf. Geeft het id van het concept."""
    return _gmail(toegang, "/drafts", body={"message": {"raw": base64.urlsafe_b64encode(ruw).decode()}}).get("id", "")


def gmail_afzenders(toegang):
    """De adressen waar dit Gmail-account vanaf mag mailen (het hoofdadres en bevestigde aliassen). Alleen lezen."""
    return [s["sendAsEmail"].lower() for s in _gmail(toegang, "/settings/sendAs").get("sendAs", [])
            if s.get("sendAsEmail") and (s.get("isPrimary") or s.get("verificationStatus", "accepted") == "accepted")]


def ms_adres(toegang):
    """Het mailadres van deze Outlook-postbus (dat kan afwijken van de inlognaam)."""
    return (_graph(toegang, "/me?$select=mail").get("mail") or "").lower()


def ms_concept(toegang, aan, onderwerp, tekst, naam, pdf):
    """Een mail met een pdf als concept klaarzetten in Outlook; versturen doet Martijn zelf. Geeft het id van het concept."""
    return _graph(toegang, "/me/messages", body={
        "subject": onderwerp, "body": {"contentType": "Text", "content": tekst}, "toRecipients": [{"emailAddress": {"address": a}} for a in aan],
        "attachments": [{"@odata.type": "#microsoft.graph.fileAttachment", "name": naam, "contentType": "application/pdf",
                         "contentBytes": base64.b64encode(pdf).decode()}]}).get("id", "")


def _over_factuur(nummer, onderwerp, bijlagen):
    """Is dit de mail met deze factuur? Het nummer staat in de naam van een bijlage, of in het onderwerp met een pdf erbij. Pure functie."""
    return any(nummer in (n or "") for n in bijlagen) or (nummer in (onderwerp or "") and any((n or "").lower().endswith(".pdf") for n in bijlagen))


def gmail_verzonden(toegang, account, nummer, vanaf):
    """De eerste verzonden mail met deze factuur als bijlage: {moment, van, aan, link} of None. Leest alleen."""
    q = f'in:sent has:attachment after:{int(vanaf.timestamp())} {{filename:"Factuur {nummer}.pdf" filename:{nummer} filename:inv{nummer}.pdf subject:{nummer}}}'
    uit = []
    for m in _gmail(toegang, "/messages?" + urllib.parse.urlencode({"q": q, "maxResults": 10})).get("messages", []):
        b = _gmail(toegang, f"/messages/{m['id']}?format=full")
        koppen = {h["name"].lower(): h["value"] for h in (b.get("payload") or {}).get("headers", [])}
        if "SENT" in (b.get("labelIds") or []) and _over_factuur(nummer, koppen.get("subject"), [x["naam"] for x in _gmail_bijlagen(b.get("payload"))]):
            uit.append({"moment": dt.datetime.fromtimestamp(int(b["internalDate"]) / 1000, UTC), "van": parseaddr(koppen.get("from", ""))[1].lower(),
                        "aan": ", ".join(a for _, a in getaddresses([koppen.get("to", "")]) if a),
                        "link": f"https://mail.google.com/mail/u/?authuser={urllib.parse.quote(account)}#all/{b['id']}"})
    return min(uit, key=lambda x: x["moment"], default=None)


def ms_verzonden(toegang, account, nummer, vanaf, ontvangers=()):
    """Hetzelfde voor Outlook. Staat het nummer niet in het onderwerp, dan kijken we alleen bij mail aan de ontvanger naar de bijlagen."""
    url = "/me/mailFolders/sentitems/messages?" + urllib.parse.urlencode({
        "$filter": f"sentDateTime ge {vanaf.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}", "$orderby": "sentDateTime asc", "$top": "100",
        "$select": "id,subject,sentDateTime,toRecipients,hasAttachments,webLink"})
    for _ in range(5):
        j = _graph(toegang, url)
        for m in j.get("value", []):
            aan = [(r.get("emailAddress") or {}).get("address", "") for r in m.get("toRecipients") or []]
            if not m.get("hasAttachments") or not (nummer in (m.get("subject") or "") or {a.lower() for a in aan} & set(ontvangers)):
                continue
            if _over_factuur(nummer, m.get("subject"), [b.get("name") for b in _graph(toegang, f"/me/messages/{m['id']}/attachments?$select=name").get("value", [])]):
                return {"moment": dt.datetime.fromisoformat(m["sentDateTime"].replace("Z", "+00:00")), "van": account.lower(), "aan": ", ".join(aan), "link": m.get("webLink") or ""}
        if not j.get("@odata.nextLink"):
            break
        url = j["@odata.nextLink"].removeprefix(GRAPH)
    return None


def ms_stuur(toegang, aan, onderwerp, tekst):
    _graph(toegang, "/me/sendMail", body={"message": {"subject": onderwerp, "body": {"contentType": "Text", "content": tekst},
                                                      "toRecipients": [{"emailAddress": {"address": aan}}]}, "saveToSentItems": True}, methode="POST")


# ---------------------------------------------------------------- bijlagen voor regels (opslaan, doorsturen)

BIJLAGE_REGEL_MAX = 25 * 1024 * 1024  # grotere bijlagen slaat een regel over (Gmail en Outlook sturen ze meestal als link)


def _echte_bijlage(naam, soort, inline):
    """Een bijlage om op te slaan: geen afbeelding die in de tekst van de mail staat. Pure functie."""
    return bool(naam) and not (inline and (soort or "").startswith("image/"))


def gmail_bijlagen_data(toegang, mid):
    """De echte bijlagen van een Gmail-bericht met hun inhoud: [{naam, soort, grootte, data}]."""
    m = _gmail(toegang, f"/messages/{mid}?format=full")
    uit = []

    def loop(d):
        koppen = {h["name"].lower(): h["value"] for h in d.get("headers") or []}
        body = d.get("body") or {}
        inline = koppen.get("content-disposition", "").lower().startswith("inline")
        if d.get("filename") and _echte_bijlage(d["filename"], d.get("mimeType"), inline):
            grootte = int(body.get("size") or 0)
            item = {"naam": d["filename"][:200], "soort": d.get("mimeType") or "application/octet-stream", "grootte": grootte, "data": None}
            if grootte <= BIJLAGE_REGEL_MAX:
                ruw = body.get("data") or (_gmail(toegang, f"/messages/{mid}/attachments/{body['attachmentId']}").get("data")
                                           if body.get("attachmentId") else "")
                item["data"] = base64.urlsafe_b64decode((ruw or "") + "=" * (-len(ruw or "") % 4))
            uit.append(item)
        for p in d.get("parts") or []:
            loop(p)
    loop(m.get("payload") or {})
    return uit


def ms_bijlagen_data(toegang, mid):
    """De echte bijlagen (bestanden, geen ingesloten afbeeldingen of doorgestuurde mails) van een Outlook-bericht."""
    q = urllib.parse.quote(mid)
    uit = []
    for a in _graph(toegang, f"/me/messages/{q}/attachments?$select=id,name,contentType,size,isInline").get("value", []):
        if "fileAttachment" not in a.get("@odata.type", "fileAttachment") or not _echte_bijlage(a.get("name"), a.get("contentType"), a.get("isInline")):
            continue
        item = {"naam": a["name"][:200], "soort": a.get("contentType") or "application/octet-stream", "grootte": int(a.get("size") or 0), "data": None}
        if item["grootte"] <= BIJLAGE_REGEL_MAX:
            j = _graph(toegang, f"/me/messages/{q}/attachments/{urllib.parse.quote(a['id'])}")
            item["data"] = base64.b64decode(j.get("contentBytes") or "")
        uit.append(item)
    return uit


def doorstuur_mime(account, aan, b, bijlagen, regelnaam):
    """Een mail met de bijlagen, voor bijvoorbeeld het inboxadres van je boekhouding. Geeft de MIME-bytes. Pure functie."""
    from email.message import EmailMessage  # pylint: disable=import-outside-toplevel
    m = EmailMessage()
    m["From"], m["To"] = account, ", ".join(aan)
    onderwerp = (b.get("onderwerp") or "").strip()
    m["Subject"] = onderwerp if onderwerp.lower().startswith(("fwd:", "fw:", "doorst:")) else f"Fwd: {onderwerp}"
    ontvangen = b.get("ontvangen")
    m.set_content("\n".join([
        f"Doorgestuurd door de regel '{regelnaam}' in Buurmanitor.", "",
        f"Van: {b.get('van_naam') or ''} <{b.get('van_adres') or ''}>".replace(" <>", ""),
        f"Datum: {ontvangen:%d-%m-%Y %H.%M}" if isinstance(ontvangen, dt.datetime) else "",
        f"Onderwerp: {onderwerp}", "", "Bijlagen: " + ", ".join(x["naam"] for x in bijlagen)]))
    for x in bijlagen:
        hoofd, _, sub = (x["soort"] or "application/octet-stream").partition("/")
        m.add_attachment(x["data"], maintype=hoofd or "application", subtype=sub or "octet-stream", filename=x["naam"])
    return m.as_bytes()


def gmail_stuur_mime(toegang, ruw):
    return _gmail(toegang, "/messages/send", body={"raw": base64.urlsafe_b64encode(ruw).decode()}).get("id", "")


MS_MIME_MAX = 3_500_000  # Microsoft Graph neemt een mail met bijlagen in één keer aan tot ongeveer 4 MB


def ms_stuur_mime(toegang, ruw):
    data = base64.b64encode(ruw)
    if len(data) > MS_MIME_MAX:
        raise BronFout("De bijlagen zijn te groot om via Outlook door te sturen (hooguit ongeveer 3 MB samen).")
    _graph(toegang, "/me/sendMail", koppen={"Content-Type": "text/plain"}, data=data, methode="POST")
