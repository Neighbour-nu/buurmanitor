"""Het volledige mailverkeer met één afzender of domein (bijvoorbeeld ivprofessional.nl), voor Iris: ontvangen én
verzonden mail van de afgelopen weken, live opgezocht in alle gekoppelde Gmail- en Outlook-accounts. Zo ziet Iris of
Martijn al heeft gereageerd voordat ze zegt dat er een reactie nodig is.

Alleen lezen: onderwerp, datum, afzender, ontvangers en een kort fragment. Er wordt niets verstuurd, gearchiveerd of
verplaatst.
"""
import datetime as dt
import email.utils
import re
import urllib.parse

from ..clara import kluis
from ..kern import config
from . import bronnen, sync

WEKEN = 6
MAX_WEKEN = 12
MAX_PER_ACCOUNT = 60
FRAGMENT = 160

HULPMIDDEL = {
    "name": "mailverkeer",
    "description": ("Zoek het mailverkeer met één afzender of domein (bijvoorbeeld 'jan@ivprofessional.nl' of 'ivprofessional.nl') "
                    "in alle gekoppelde mailaccounts, ontvangen én verzonden, per draad op volgorde van tijd, met wie het laatste "
                    f"bericht stuurde. Standaard de afgelopen {WEKEN} weken. Gebruik dit voordat je zegt dat Martijn ergens op moet "
                    "reageren. Alleen lezen."),
    "input_schema": {"type": "object", "properties": {
        "wie": {"type": "string", "description": "Een mailadres of een domein, zoals ivprofessional.nl"},
        "weken": {"type": "integer", "description": f"Hoeveel weken terug (1 tot {MAX_WEKEN}, standaard {WEKEN})"}},
        "required": ["wie"]},
}


def zoekterm(wie):
    """Een mailadres of domein uit wat Iris (of Martijn) intypt; leeg als het geen van beide is. Pure functie."""
    t = str(wie or "").strip().lower()
    t = re.sub(r"^(mailto:|https?://)", "", t).split("/")[0].removeprefix("www.").lstrip("@")
    _, adres = email.utils.parseaddr(t)
    t = adres or t
    if re.fullmatch(r"[a-z0-9._%+'-]+@[a-z0-9.-]+\.[a-z]{2,}", t) or re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)*\.[a-z]{2,}", t):
        return t
    return ""


def past(adres, term):
    """Hoort dit adres bij de zoekterm (hetzelfde adres, of een adres in dat domein of een subdomein)? Pure functie."""
    a = (adres or "").strip().lower()
    if "@" in term:
        return a == term
    dom = a.rsplit("@", 1)[-1]
    return dom == term or dom.endswith("." + term)


def _adressen(tekst):
    return [a.lower() for _, a in email.utils.getaddresses([tekst or ""]) if a]


# ---------------------------------------------------------------- per soort account

def gmail(toegang, account, term, dagen):
    """Berichten van en aan de zoekterm in Gmail (ook verzonden, zonder spam en prullenbak)."""
    q = f"{{from:{term} to:{term} cc:{term}}} newer_than:{dagen}d"
    ids, pagina = [], None
    while len(ids) < MAX_PER_ACCOUNT:
        param = {"q": q, "maxResults": min(100, MAX_PER_ACCOUNT - len(ids))} | ({"pageToken": pagina} if pagina else {})
        j = bronnen._gmail(toegang, "/messages?" + urllib.parse.urlencode(param))  # pylint: disable=protected-access
        ids += [m["id"] for m in j.get("messages", [])]
        pagina = j.get("nextPageToken")
        if not pagina:
            break
    uit = []
    for mid in ids:
        b = bronnen.gmail_bericht(toegang, mid, account)
        uit.append(b | {"eigen": "SENT" in (b.get("labels") or []) or b["van_adres"].lower() == account.lower()})
    return uit


def outlook(toegang, account, term, dagen, nu=None):
    """Berichten van en aan de zoekterm in Outlook (alle mappen, ook Verzonden items)."""
    nu = nu or dt.datetime.now(bronnen.UTC)
    van = nu - dt.timedelta(days=dagen)
    param = {"$search": f'"participants:{term}"', "$top": str(MAX_PER_ACCOUNT), "$select": bronnen.VELDEN + ",sentDateTime"}
    j = bronnen._graph(toegang, "/me/messages?" + urllib.parse.urlencode(param),  # pylint: disable=protected-access
                       {"ConsistencyLevel": "eventual"})
    uit = []
    for m in j.get("value", []):
        b = bronnen.ms_bericht(m)
        if b["ontvangen"] < van:
            continue
        uit.append(b | {"eigen": bool(account) and b["van_adres"].lower() == account.lower()})
    return uit


# ---------------------------------------------------------------- samen

def verkeer(c, wie, weken=WEKEN, nu=None):
    """Alle berichten met de zoekterm uit alle actieve mailaccounts. Geeft (term, berichten, fouten)."""
    term = zoekterm(wie)
    if not term:
        return "", [], []
    dagen = 7 * max(1, min(int(weken or WEKEN), MAX_WEKEN))
    berichten, fouten = [], []
    for k in sync.koppelingen(c, alleen_actief=True):
        try:
            tok = sync.toegang(c, k)
            lijst = gmail(tok, k["account"], term, dagen) if k["soort"] == "google" else outlook(tok, k["account"], term, dagen, nu)
        except (bronnen.BronFout, kluis.KluisFout) as e:
            fouten.append(f"{k['naam']}: kon niet zoeken ({str(e)[:120]})")
            continue
        for b in lijst:
            betrokken = [b["van_adres"].lower()] + _adressen(b["aan"])
            if any(past(a, term) for a in betrokken):  # de zoekmachine van Gmail/Outlook is ruim; alleen echte treffers
                berichten.append(b | {"account": k["naam"], "draad": f"{k['id']}:{b['draad'] or b['extern_id']}"})
    return term, berichten, fouten


def tekst(term, berichten, fouten, weken=WEKEN):
    """Het verkeer per draad, oudste bericht eerst, met wie het laatst iets stuurde. Pure functie."""
    if not term:
        return "Geef een mailadres of een domein, zoals jan@ivprofessional.nl of ivprofessional.nl."
    kop = f"Mailverkeer met {term}, de afgelopen {weken} weken (ontvangen en verzonden, alle accounts):"
    if not berichten:
        return "\n".join([kop, "- geen berichten gevonden"] + [f"- {f}" for f in fouten])
    draden = {}
    for b in berichten:
        draden.setdefault(b["draad"], []).append(b)
    volgorde = sorted(draden.values(), key=lambda d: max(x["ontvangen"] for x in d), reverse=True)
    uit = [kop, f"{len(berichten)} berichten in {len(volgorde)} gesprekken; nieuwste gesprek eerst."]
    for d in volgorde:
        d.sort(key=lambda x: x["ontvangen"])
        uit.append(f"\nOnderwerp: {d[-1]['onderwerp'] or '(geen onderwerp)'} ({d[-1]['account']})")
        for b in d:
            wanneer = b["ontvangen"].astimezone(config.TZ).strftime("%d-%m %H.%M")
            wie = f"Martijn aan {b['aan'][:80]}" if b["eigen"] else f"van {b['van_naam'] or b['van_adres']} <{b['van_adres']}>"
            frag = " ".join((b["fragment"] or "").split())[:FRAGMENT]
            uit.append(f"- {wanneer} {wie}: {frag}")
        laatste = d[-1]
        uit.append("  Laatste bericht: " + (f"van Martijn ({laatste['ontvangen'].astimezone(config.TZ):%d-%m}), dus hij heeft al gereageerd."
                                           if laatste["eigen"] else
                                           f"van {laatste['van_naam'] or laatste['van_adres']} "
                                           f"({laatste['ontvangen'].astimezone(config.TZ):%d-%m}); Martijn heeft hier (nog) niet op gereageerd."))
    uit += [f"(Let op: {f})" for f in fouten]
    return "\n".join(uit)


def uitvoeren(c, invoer):
    weken = invoer.get("weken") or WEKEN
    try:
        weken = max(1, min(int(weken), MAX_WEKEN))
    except (TypeError, ValueError):
        weken = WEKEN
    term, berichten, fouten = verkeer(c, invoer.get("wie", ""), weken)
    return tekst(term, berichten, fouten, weken)
