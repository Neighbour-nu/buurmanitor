"""Relaties verrijken: Buurmanitor zoekt op het web naar openbare, zakelijke informatie over een contactpersoon of
organisatie (LinkedIn, Instagram, X, Facebook, website, functie, bij welke organisaties iemand werkt; bij een organisatie
ook een korte omschrijving, plaats en sector).

Wat hij vindt is een voorstel met de bron erbij. Pas als Martijn op 'Overnemen' klikt, komt het in het profiel. Zo komt
er nooit ongemerkt het LinkedIn-profiel van een naamgenoot in te staan.

Grenzen (ook in de opdracht aan Claude): alleen openbare, zakelijke of publieke profielen die bij deze persoon of
organisatie horen; nooit een huisadres, privételefoon, geboortedatum, familie, gezondheid of andere privézaken.

Automatisch (elk uur een paar, tot een maximum per dag): organisaties, en contactpersonen met een zakelijk mailadres of
een kans of project. Contacten met alleen een privémailadres (gmail en dergelijke) verrijkt hij alleen als Martijn
zelf op 'Zoek online' klikt.
"""
import datetime as dt
import json
import re
import threading
from urllib.parse import urlparse

from ..kern import claude, config, planner

PER_DAG = 10  # standaard; in te stellen bij CRM > Instellingen
OPNIEUW_NA = dt.timedelta(days=180)
PROFIELEN = {  # veld: (naam, domeinen waar de link op moet staan)
    "linkedin": ("LinkedIn", ("linkedin.com",)),
    "instagram": ("Instagram", ("instagram.com",)),
    "x": ("X", ("x.com", "twitter.com")),
    "facebook": ("Facebook", ("facebook.com", "fb.com")),
    "youtube": ("YouTube", ("youtube.com",)),
    "tiktok": ("TikTok", ("tiktok.com",)),
    "website": ("Website", ()),
}
VELDEN_CONTACT = set(PROFIELEN) - {"youtube", "tiktok"} | {"functie", "organisatie"}
VELDEN_ORG = set(PROFIELEN) | {"omschrijving", "plaats", "sector"}
VELDNAMEN = {k: v[0] for k, v in PROFIELEN.items()} | {"functie": "Functie", "organisatie": "Werkt bij", "omschrijving": "Omschrijving",
                                                      "plaats": "Plaats", "sector": "Sector"}

OPDRACHT = """Je zoekt voor het CRM van Martijn Buurman openbare, zakelijke informatie over één relatie: een contactpersoon of een
organisatie. Gebruik web_search (hooguit vijf zoekopdrachten).

Regels:
- Neem alleen iets op als je zeker genoeg bent dat het bij DEZE relatie hoort: dezelfde naam én iets dat het bevestigt
  (dezelfde organisatie, hetzelfde maildomein, dezelfde plaats of hetzelfde vak). Bij twijfel: weglaten.
- Alleen openbare, zakelijke of publieke informatie. Nooit een huisadres, privételefoonnummer, geboortedatum, familie,
  relaties, gezondheid, geloof, politieke voorkeur of andere privézaken.
- Profiellinks altijd als volledige https-link naar het profiel zelf (niet naar een zoekpagina of een losse post).
- Geef bij elk gegeven de bron (de pagina waar je het zag).

Velden voor een contactpersoon: linkedin, instagram, x, facebook, website, functie (korte functietitel),
organisatie (naam van een organisatie waar de persoon nu werkt of actief is; één per regel, hooguit drie).
Velden voor een organisatie: website, linkedin, instagram, x, facebook, youtube, tiktok, omschrijving (één of twee
zinnen, Nederlands), plaats (vestigingsplaats), sector (een paar woorden).

Antwoord met een korte zin wat je vond, en daarna precies één blok:
<verrijking>[{"veld": "linkedin", "waarde": "https://www.linkedin.com/in/...", "bron": "https://...", "zekerheid": "hoog",
"toelichting": "zelfde naam en werkgever"}]</verrijking>
zekerheid is "hoog" of "middel". Vond je niets betrouwbaars, geef dan <verrijking>[]</verrijking>."""


# ---------------------------------------------------------------- pure functies

def schone_url(url):
    """Een https-link of ''. Pure functie."""
    url = str(url or "").strip()
    if url.startswith("http://"):
        url = "https://" + url[7:]
    if not url.startswith("https://") or len(url) > 400 or any(ch in url for ch in ' <>"\''):
        return ""
    host = urlparse(url).netloc
    return url.rstrip("/") if re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}(:\d+)?", host.lower()) else ""


def canoniek(veld, url):
    """Eén vorm per profiel: https://www.linkedin.com/in/... (ook voor nl.linkedin.com, m.facebook.com, twitter.com),
    zonder ?-parameters en zonder / aan het eind. Websites blijven zoals ze zijn. Pure functie."""
    url = schone_url(url)
    if not url or veld not in PROFIELEN or not PROFIELEN[veld][1]:
        return url
    deel = urlparse(url)
    if not _op_domein(url, PROFIELEN[veld][1]):
        return url
    basis = PROFIELEN[veld][1][0]
    return f"https://www.{basis}{deel.path.rstrip('/')}"


def gelijk(veld, a, b):
    """Zijn twee waarden hetzelfde (profiellinks in hun vaste vorm, tekst zonder hoofdletters)? Pure functie."""
    return canoniek(veld, a).lower() == canoniek(veld, b).lower() if veld in PROFIELEN else str(a).strip().lower() == str(b).strip().lower()


def _op_domein(url, domeinen):
    host = urlparse(url).netloc.lower().removeprefix("www.").removeprefix("m.").removeprefix("nl.")
    return any(host == d or host.endswith("." + d) for d in domeinen)


def uit_antwoord(tekst, soort):
    """De voorstellen uit het antwoord van Claude, gecontroleerd. soort: 'contact' of 'organisatie'. Pure functie."""
    m = re.findall(r"<verrijking>(.*?)</verrijking>", tekst or "", re.S)
    if not m:
        return []
    try:
        lijst = json.loads(m[-1].strip() or "[]")
    except ValueError:
        return []
    toegestaan = VELDEN_CONTACT if soort == "contact" else VELDEN_ORG
    uit, gezien = [], set()
    for x in lijst if isinstance(lijst, list) else []:
        if not isinstance(x, dict):
            continue
        veld = str(x.get("veld") or "").strip().lower()
        waarde = " ".join(str(x.get("waarde") or "").split())
        if veld not in toegestaan or not waarde:
            continue
        if veld in PROFIELEN:
            waarde = schone_url(waarde)
            if not waarde or (PROFIELEN[veld][1] and not _op_domein(waarde, PROFIELEN[veld][1])):
                continue
            waarde = canoniek(veld, waarde)
            if veld == "website" and any(_op_domein(waarde, d) for _, d in PROFIELEN.values() if d):
                continue  # een sociaal profiel is geen website
        else:
            waarde = waarde[:300 if veld == "omschrijving" else 120]
        sleutel = (veld, waarde.lower())
        if sleutel in gezien:
            continue
        gezien.add(sleutel)
        uit.append({"veld": veld, "waarde": waarde, "bron": schone_url(x.get("bron")),
                    "zekerheid": "hoog" if str(x.get("zekerheid")).lower() == "hoog" else "middel",
                    "toelichting": " ".join(str(x.get("toelichting") or "").split())[:200]})
    return uit


def vraag_contact(p, organisaties):
    """Wat Claude over een contactpersoon weet. Pure functie."""
    regels = [f"Contactpersoon: {p['naam'] or '(naam onbekend)'}"]
    if p.get("email"):
        regels.append(f"Maildomein: {p['email'].rsplit('@', 1)[-1]}")
    if p.get("functie"):
        regels.append(f"Functie (bekend): {p['functie']}")
    if organisaties:
        regels.append("Organisaties (bekend): " + ", ".join(o["naam"] + (f" ({o['domein']})" if o.get("domein") else "") for o in organisaties))
    al = {k: v for k, v in (p.get("profielen") or {}).items() if v}
    if al:
        regels.append("Al bekend (niet opnieuw zoeken): " + ", ".join(f"{k} {v}" for k, v in al.items()))
    return "\n".join(regels)


def vraag_organisatie(o):
    regels = [f"Organisatie: {o['naam']}"]
    if o.get("domein"):
        regels.append(f"Maildomein: {o['domein']}")
    if o.get("website"):
        regels.append(f"Website (bekend): {o['website']}")
    al = {k: v for k, v in (o.get("profielen") or {}).items() if v}
    if al:
        regels.append("Al bekend (niet opnieuw zoeken): " + ", ".join(f"{k} {v}" for k, v in al.items()))
    return "\n".join(regels)


# ---------------------------------------------------------------- met de database

def _bekend(c, soort, rid, veld, waarde):
    """Staat dit al in het profiel, of is het al voorgesteld (open, overgenomen of afgewezen)?"""
    kolom = "contact_id" if soort == "contact" else "organisatie_id"
    return any(gelijk(veld, x["waarde"], waarde) for x in c.execute(
        f"SELECT waarde FROM crm_verrijkingen WHERE {kolom} = %s AND veld = %s", (rid, veld)).fetchall())


def verrijk(c, soort, rid, gesprek=None):
    """Zoek online naar één contact ('contact') of organisatie ('organisatie') en bewaar wat er gevonden is als voorstellen.
    Geeft het aantal nieuwe voorstellen; een fout komt bij de relatie te staan (verrijk_fout)."""
    gesprek = gesprek or claude.gesprek
    tabel = "crm_contacten" if soort == "contact" else "crm_organisaties"
    r = c.execute(f"SELECT * FROM {tabel} WHERE id = %s", (rid,)).fetchone()
    if not r:
        return 0
    if soort == "contact":
        orgs = c.execute("""SELECT o.naam, o.domein FROM crm_contact_organisaties k JOIN crm_organisaties o ON o.id = k.organisatie_id
                            WHERE k.contact_id = %s ORDER BY o.naam""", (rid,)).fetchall()
        vraag = vraag_contact(r, orgs)
    else:
        vraag = vraag_organisatie(r)
    try:
        tekst = gesprek(c, "iris", OPDRACHT, [{"role": "user", "content": vraag}], max_tokens=1500, timeout=180,
                        hulpmiddelen=[claude.WEBZOEKEN])
    except claude.ClaudeFout as e:
        c.execute(f"UPDATE {tabel} SET verrijkt = now(), verrijk_fout = %s WHERE id = %s", (str(e)[:300], rid))
        return 0
    n = 0
    for v in uit_antwoord(tekst, soort):
        if soort == "contact" and v["veld"] == "organisatie" and any(o["naam"].lower() == v["waarde"].lower() for o in orgs):
            continue
        huidig = (r.get("profielen") or {}).get(v["veld"]) or (r.get(v["veld"]) if v["veld"] in ("functie", "website", "omschrijving", "plaats", "sector") else "")
        if huidig and (gelijk(v["veld"], huidig, v["waarde"]) or v["veld"] in PROFIELEN):
            continue  # al bekend; en een tweede profiel van dezelfde soort is bijna altijd een naamgenoot
        if _bekend(c, soort, rid, v["veld"], v["waarde"]):
            continue
        c.execute("""INSERT INTO crm_verrijkingen (contact_id, organisatie_id, veld, waarde, bron, toelichting, zekerheid)
                     VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                  (rid if soort == "contact" else None, rid if soort != "contact" else None, v["veld"], v["waarde"], v["bron"],
                   v["toelichting"], v["zekerheid"]))
        n += 1
    c.execute(f"UPDATE {tabel} SET verrijkt = now(), verrijk_fout = '' WHERE id = %s", (rid,))
    return n


def overnemen(c, vid):
    """Een voorstel overnemen in het profiel. Geeft (pad naar de relatie, melding)."""
    v = c.execute("SELECT * FROM crm_verrijkingen WHERE id = %s AND status = 'open'", (vid,)).fetchone()
    if not v:
        return "/crm/relaties", "Dit voorstel was al afgehandeld."
    if v["contact_id"]:
        rid, tabel, pad = v["contact_id"], "crm_contacten", f"/crm/contact/{v['contact_id']}"
    else:
        rid, tabel, pad = v["organisatie_id"], "crm_organisaties", f"/crm/organisatie/{v['organisatie_id']}"
    veld, waarde = v["veld"], v["waarde"]
    if veld == "organisatie":
        from .web import _organisatie  # pylint: disable=import-outside-toplevel
        oid = _organisatie(c, waarde)
        c.execute("INSERT INTO crm_contact_organisaties (contact_id, organisatie_id) VALUES (%s, %s) ON CONFLICT DO NOTHING", (rid, oid))
        c.execute("UPDATE crm_contacten SET organisatie_id = %s WHERE id = %s AND organisatie_id IS NULL", (oid, rid))
    elif veld == "website" and tabel == "crm_organisaties":
        c.execute("UPDATE crm_organisaties SET website = %s WHERE id = %s", (waarde, rid))
    elif veld in PROFIELEN:
        c.execute(f"UPDATE {tabel} SET profielen = profielen || jsonb_build_object(%s::text, %s::text) WHERE id = %s", (veld, waarde, rid))
    elif veld in ("functie", "omschrijving", "plaats", "sector"):
        c.execute(f"UPDATE {tabel} SET {veld} = %s WHERE id = %s", (waarde, rid))
    c.execute("UPDATE crm_verrijkingen SET status = 'overgenomen' WHERE id = %s", (vid,))
    return pad, f"{VELDNAMEN.get(veld, veld)} overgenomen."


def afwijzen(c, vid):
    v = c.execute("UPDATE crm_verrijkingen SET status = 'afgewezen' WHERE id = %s RETURNING contact_id, organisatie_id", (vid,)).fetchone()
    if not v:
        return "/crm/relaties"
    return f"/crm/contact/{v['contact_id']}" if v["contact_id"] else f"/crm/organisatie/{v['organisatie_id']}"


def open_voorstellen(c, soort, rid):
    kolom = "contact_id" if soort == "contact" else "organisatie_id"
    return c.execute(f"SELECT * FROM crm_verrijkingen WHERE {kolom} = %s AND status = 'open' ORDER BY zekerheid, veld, id",
                     (rid,)).fetchall()


def per_dag(c):
    r = c.execute("SELECT waarde FROM instellingen WHERE sleutel = 'crm_verrijken_per_dag'").fetchone()
    try:
        return max(0, min(50, int(r["waarde"]))) if r else PER_DAG
    except (TypeError, ValueError):
        return PER_DAG


def wachtrij(c, aantal):
    """Wie er automatisch aan de beurt is: eerst organisaties en contacten met een kans of project, dan de rest met een
    zakelijk adres; nooit verborgen contacten of contacten met alleen een privémailadres."""
    grens = dt.datetime.now(config.TZ) - OPNIEUW_NA
    orgs = c.execute("""SELECT 'organisatie' AS soort, o.id FROM crm_organisaties o
                        WHERE (o.verrijkt IS NULL OR o.verrijkt < %s)
                          AND EXISTS (SELECT 1 FROM crm_contact_organisaties k JOIN crm_contacten p ON p.id = k.contact_id
                                      WHERE k.organisatie_id = o.id AND NOT p.verborgen)
                        ORDER BY o.verrijkt NULLS FIRST, o.id LIMIT %s""", (grens, aantal)).fetchall()
    contacten = c.execute("""SELECT 'contact' AS soort, p.id FROM crm_contacten p
                             WHERE NOT p.verborgen AND p.naam <> '' AND (p.verrijkt IS NULL OR p.verrijkt < %s)
                               AND (p.organisatie_id IS NOT NULL
                                    OR EXISTS (SELECT 1 FROM crm_kansen k WHERE k.contact_id = p.id)
                                    OR EXISTS (SELECT 1 FROM crm_projecten j WHERE j.contact_id = p.id))
                             ORDER BY (EXISTS (SELECT 1 FROM crm_kansen k WHERE k.contact_id = p.id AND k.gesloten IS NULL)) DESC,
                                      p.verrijkt NULLS FIRST, p.mails DESC, p.id LIMIT %s""", (grens, aantal)).fetchall()
    lijst = []
    for i in range(max(len(orgs), len(contacten))):  # om en om
        lijst += [x for x in (contacten[i] if i < len(contacten) else None, orgs[i] if i < len(orgs) else None) if x]
    return lijst[:aantal]


@planner.taak("crm_verrijken", elke=dt.timedelta(hours=1))
def taak_verrijken(c):
    max_dag = per_dag(c)
    vandaag = dt.datetime.now(config.TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    gedaan = c.execute("""SELECT (SELECT count(*) FROM crm_contacten WHERE verrijkt >= %s) +
                                 (SELECT count(*) FROM crm_organisaties WHERE verrijkt >= %s) AS n""", (vandaag, vandaag)).fetchone()["n"]
    ruimte = min(3, max_dag - gedaan)  # hooguit drie per uur, zodat het over de dag verspreid wordt
    if ruimte <= 0:
        return f"vandaag al {gedaan} verrijkt (max {max_dag})"
    n = sum(verrijk(c, x["soort"], x["id"]) for x in wachtrij(c, ruimte))
    return f"{n} nieuwe voorstellen"


def op_achtergrond(pool, soort, rid):
    """Voor de knop 'Zoek online': op de achtergrond, want zoeken op het web duurt een halve tot hele minuut."""
    def doe():
        with pool.connection() as c:
            verrijk(c, soort, rid)
    threading.Thread(target=doe, daemon=True, name=f"verrijk-{soort}-{rid}").start()
