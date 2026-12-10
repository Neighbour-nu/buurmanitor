"""Standup: elke werkdag begint Martijn met een kort gesprek met Iris over de dag.

- Om de ingestelde tijd (standaard 08.30 op werkdagen) zet Iris de standup klaar: een opening met wat er vandaag
  speelt (agenda, taken, mail en chats, Promonitor, ZEROHERO, CRM, nieuws) en één vraag. Via Telegram komt een seintje
  met de link. Martijn kan ook zelf beginnen op /standup.
- Daarna is het een gesprek: typen of inspreken (de microfoonknop), en met de praatstand leest Iris haar antwoord voor
  en luistert ze daarna meteen naar het jouwe.
- Iris zet voorstellen klaar die pas na een klik iets doen: een nieuwe taak of een taak wijzigen (net als bij Noor,
  zelfde tabel), en feedback die ze wil onthouden (een les voor Iris, zoals bij de adviezen).
- Afronden: Iris vat de afspraken van vandaag samen; die samenvatting staat op Vandaag en gaat mee naar de standup van
  morgen.
"""
import asyncio
import datetime as dt
import json
import re

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import dubbel, iris, personas
from .advies import maken as advies
from .kern import claude, config, db, meldingen, planner
from .kern.web import DAGEN, controleer_herkomst, ctx, datum_lang, templates
from .taken import noor
from .taken import web as taken_web

router = APIRouter()

STANDAARD = {"standup_aan": "1", "standup_tijd": "08:30", "standup_dagen": "0,1,2,3,4", "standup_telegram": "1"}
LAAT = dt.timedelta(hours=4)  # na de ingestelde tijd nog zo lang klaarzetten (de server kan net herstart zijn)
BEGIN = "(Begin de standup van vandaag.)"
AFRONDEN = "Laten we afronden."
LES = re.compile(r"<les>\s*(.*?)\s*</les>", re.DOTALL)
SAMENVATTING = re.compile(r"<samenvatting>\s*(.*?)\s*</samenvatting>", re.DOTALL)

UITLEG = """# De standup
Het is het begin van Martijns werkdag en jullie doen samen de standup: een kort gesprek over de dag, zoals met een
collega bij de koffie. Martijn typt of spreekt zijn antwoorden in (dus soms wat losse spreektaal; begrijp wat hij
bedoelt). Jouw antwoorden worden soms voorgelezen: schrijf daarom in gewone zinnen, zonder tabellen, kopjes of lange
opsommingen, en houd elk antwoord kort (hooguit zes zinnen, plus eventuele voorstellen).

Zo verloopt het, in deze volgorde, maar volg Martijn als hij iets anders wil bespreken:
1. Opening: in drie tot vijf zinnen wat vandaag speelt: de afspraken, wat te laat is of vandaag af moet, mail of
   chats die om actie vragen, en wat er in Promonitor (politiek) en ZEROHERO aankomt. Sluit af met één vraag,
   bijvoorbeeld wat voor hem vandaag het belangrijkste is.
2. Prioriteiten: help kiezen wat vandaag echt moet, wat kan wachten en wat past naast de afspraken.
3. Taken: wat er uit het gesprek komt, zet je klaar als voorstel (nieuwe taak of een bestaande wijzigen, zie hieronder).
4. Feedback: vraag kort of er iets is dat jij of Buurmanitor anders moet doen. Zegt hij iets wat je moet onthouden
   (een voorkeur of werkwijze), zet het dan klaar als les.
5. Afronden: zegt Martijn dat het klaar is, of vraagt hij om af te ronden, geef dan de samenvatting.

Stel steeds hooguit één vraag tegelijk. Verzin niets wat niet in de gegevens hieronder staat.

Voorstellen (Martijn ziet ze als knop en beslist zelf; per voorstel precies één regel aan het eind van je antwoord):
Een nieuwe taak:
<taak>{"titel": "...", "beschrijving": "...", "prio": "hoog|middel|laag", "status": "nieuw|triage|gepland|actief|wachtend", "startdatum": "JJJJ-MM-DD", "starttijd": "UU:MM", "einddatum": "JJJJ-MM-DD", "eindtijd": "UU:MM", "wacht_op": "..."}</taak>
Een bestaande taak wijzigen (alleen de velden die veranderen, met het nummer uit de takenlijst):
<wijzig>{"id": 12, "status": "actief", "prio": "hoog"}</wijzig>
Iets wat je voortaan moet onthouden (in de jij-vorm aan jezelf, één zin):
<les>Noem nieuwsbrieven van leveranciers niet in de standup.</les>
Bij het afronden: de afspraken van vandaag in drie tot zes korte regels, elk beginnend met "- ":
<samenvatting>
- ...
</samenvatting>"""


# ---------------------------------------------------------------- instellingen

def instellingen(c):
    rijen = c.execute("SELECT sleutel, waarde FROM instellingen WHERE sleutel = ANY(%s)", (list(STANDAARD),)).fetchall()
    return STANDAARD | {r["sleutel"]: r["waarde"] for r in rijen}


def tijd_van(inst):
    try:
        u, m = str(inst["standup_tijd"]).split(":")
        return dt.time(int(u), int(m))
    except (ValueError, TypeError):
        return dt.time(8, 30)


def dagen_van(inst):
    return {int(d) for d in str(inst["standup_dagen"] or "").split(",") if d.strip().isdigit() and 0 <= int(d) <= 6}


def aan_de_beurt(inst, nu, er_al):
    """Moet de standup nu klaargezet worden? Pure functie."""
    if inst["standup_aan"] != "1" or er_al or nu.weekday() not in dagen_van(inst):
        return False
    start = dt.datetime.combine(nu.date(), tijd_van(inst), tzinfo=nu.tzinfo)
    return start <= nu < start + LAAT


# ---------------------------------------------------------------- het gesprek

def context(c, nu):
    """Alles wat Iris voor de standup weet, als tekst."""
    delen = [iris.context(c)]
    taken = noor.open_taken(c)
    delen.append("# Het takenbord met nummers (gebruik deze bij een wijziging)\n" + noor.taken_tekst(taken, nu.date()))
    for bron, kop in (("politiek", "Promonitor (politiek)"), ("zerohero", "ZEROHERO")):
        try:
            tekst = advies.VERZAMELAARS[bron](c, nu, 7)
        except Exception as e:  # noqa: BLE001  (een werkruimte die niet bereikbaar is: de standup gaat door)
            tekst = f"{kop}: nu niet beschikbaar ({type(e).__name__})."
        if tekst:
            delen.append(tekst)
    vorige = c.execute("""SELECT datum, samenvatting FROM standups WHERE datum < %s AND samenvatting <> ''
                          ORDER BY datum DESC LIMIT 1""", (nu.date(),)).fetchone()
    if vorige:
        delen.append(f"# Wat jullie in de vorige standup ({datum_lang(vorige['datum'])}) afspraken\n{vorige['samenvatting']}")
    return "\n\n".join(delen), {t["id"] for t in taken}


def uit_antwoord(tekst, bekend):
    """Haal lessen, de samenvatting en taakvoorstellen uit het antwoord van Iris. Pure functie.
    Geeft (tekst voor op het scherm, taakvoorstellen, lessen, samenvatting)."""
    lessen = [" ".join(m.split())[:300] for m in LES.findall(tekst) if m.strip()]
    s = SAMENVATTING.search(tekst)
    samenvatting = s.group(1).strip()[:2000] if s else ""
    tekst = SAMENVATTING.sub("", LES.sub("", tekst))
    tekst, voorstellen = noor.voorstellen_uit(tekst, bekend)
    if samenvatting:
        tekst = (tekst + "\n\n" if tekst else "") + "De afspraken van vandaag:\n" + samenvatting
    return tekst.strip(), voorstellen, lessen, samenvatting


def antwoord(c, standup, nu=None):
    """Iris aan het woord: de opening (nog geen berichten) of een antwoord op Martijn."""
    nu = nu or dt.datetime.now(config.TZ)
    gid = standup["gesprek_id"]
    weet, bekend = context(c, nu)
    les = advies.lessen_tekst(c)
    systeem = "\n\n".join(x for x in (personas.systeemtekst(personas.get("iris")), UITLEG, les, "# Wat je nu weet\n" + weet) if x)
    historie = c.execute("SELECT rol, tekst FROM gesprek_berichten WHERE gesprek_id = %s ORDER BY id", (gid,)).fetchall()
    berichten = [{"role": "user", "content": BEGIN}] + [{"role": b["rol"], "content": b["tekst"]} for b in historie if (b["tekst"] or "").strip()]
    lijst, doe = iris.hulpmiddelen(c)
    tekst = claude.gesprek(c, "iris", systeem, berichten[-40:] if len(berichten) <= 40 else berichten[:1] + berichten[-39:], max_tokens=1800,
                           hulpmiddelen=lijst, uitvoeren=doe)
    tekst = tekst.replace(" — ", ", ").replace("—", ", ").replace(" – ", ", ")
    tekst, voorstellen, lessen, samenvatting = uit_antwoord(tekst, bekend)
    voorstellen, al = dubbel.zeef(voorstellen, lambda v: dubbel.taak(c, v), lambda v: v["gegevens"].get("titel", "") if v["soort"] == "nieuw" else "", lambda v: v["gegevens"].get("beschrijving", "") if v["soort"] == "nieuw" else "")
    tekst = dubbel.erbij(tekst, al)
    c.execute("INSERT INTO gesprek_berichten (gesprek_id, rol, tekst) VALUES (%s, 'assistant', %s)",
              (gid, tekst or "Ik heb een voorstel klaargezet."))
    for v in voorstellen:
        c.execute("INSERT INTO taak_voorstellen (gesprek_id, soort, taak_id, gegevens) VALUES (%s, %s, %s, %s)",
                  (gid, v["soort"], v["taak_id"], json.dumps(noor._json(v["gegevens"]))))  # pylint: disable=protected-access
    for t in lessen:
        c.execute("INSERT INTO standup_lessen (gesprek_id, tekst) VALUES (%s, %s)", (gid, t))
    if samenvatting:
        c.execute("UPDATE standups SET samenvatting = %s, afgerond = now() WHERE id = %s", (samenvatting, standup["id"]))
    c.execute("UPDATE gesprekken SET bijgewerkt = now() WHERE id = %s", (gid,))
    return tekst


def van_vandaag(c, nu):
    return c.execute("SELECT * FROM standups WHERE datum = %s", (nu.date(),)).fetchone()


def openen(c, nu=None):
    """De standup van vandaag klaarzetten (als die er nog niet is), met de opening van Iris. Geeft de rij."""
    nu = nu or dt.datetime.now(config.TZ)
    s = van_vandaag(c, nu)
    if s and s["gesprek_id"]:
        return s
    gid = c.execute("INSERT INTO gesprekken (persona, titel, kader) VALUES ('iris', %s, 'standup') RETURNING id",
                    (f"Standup {datum_lang(nu.date())}",)).fetchone()["id"]
    s = c.execute("""INSERT INTO standups (datum, gesprek_id) VALUES (%s, %s)
                     ON CONFLICT (datum) DO UPDATE SET gesprek_id = EXCLUDED.gesprek_id RETURNING *""", (nu.date(), gid)).fetchone()
    try:
        antwoord(c, s, nu)
    except claude.ClaudeFout as e:
        c.execute("INSERT INTO gesprek_berichten (gesprek_id, rol, tekst) VALUES (%s, 'assistant', %s)",
                  (gid, f"(Ik kan de standup nu niet voorbereiden: {e}. Typ gerust iets, dan probeer ik het opnieuw.)"))
    return s


def status(c, nu):
    """Voor op Vandaag: is er een standup, hoe ver is hij, en wat is afgesproken."""
    s = van_vandaag(c, nu)
    if not s:
        return {"stand": "nog niet", "tijd": tijd_van(instellingen(c))}
    n = c.execute("SELECT count(*) AS n FROM gesprek_berichten WHERE gesprek_id = %s AND rol = 'user'", (s["gesprek_id"],)).fetchone()["n"] \
        if s["gesprek_id"] else 0
    return {"stand": "afgerond" if s["afgerond"] else ("bezig" if n else "klaar"), "samenvatting": s["samenvatting"], "beurten": n}


@planner.taak("standup", elke=dt.timedelta(minutes=5))
def taak_standup(c):
    nu = dt.datetime.now(config.TZ)
    inst = instellingen(c)
    if not aan_de_beurt(inst, nu, van_vandaag(c, nu)):
        return "niet aan de beurt"
    s = openen(c, nu)
    if inst["standup_telegram"] == "1" and not s["gemeld"]:
        opening = c.execute("SELECT tekst FROM gesprek_berichten WHERE gesprek_id = %s AND rol = 'assistant' ORDER BY id LIMIT 1",
                            (s["gesprek_id"],)).fetchone()
        tekst = (f"☕ Goedemorgen! Je standup met Iris staat klaar.\n\n{(opening or {}).get('tekst', '')[:1500]}\n\n"
                 f"Doe mee: https://{config.PORTAL_HOST}/standup")
        if meldingen.telegram(tekst):
            c.execute("UPDATE standups SET gemeld = now() WHERE id = %s", (s["id"],))
    return "standup klaargezet"


# ---------------------------------------------------------------- het scherm

def _terug(pad="/standup", **melding):
    from urllib.parse import urlencode  # pylint: disable=import-outside-toplevel
    pad, _, anker = pad.partition("#")
    if melding:
        pad += ("&" if "?" in pad else "?") + urlencode(melding)
    return RedirectResponse(pad + f"#{anker or 'laatste'}", status_code=303)


@router.get("/standup", response_class=HTMLResponse)
def scherm(request: Request, d: str = ""):
    nu = dt.datetime.now(config.TZ)
    with db.pool.connection() as c:
        inst = instellingen(c)
        if d:
            try:
                s = c.execute("SELECT * FROM standups WHERE datum = %s", (dt.date.fromisoformat(d),)).fetchone()
            except ValueError:
                raise HTTPException(404) from None
        else:
            s = van_vandaag(c, nu)
        gid = s["gesprek_id"] if s else None
        berichten = c.execute("SELECT * FROM gesprek_berichten WHERE gesprek_id = %s ORDER BY id", (gid,)).fetchall() if gid else []
        rijen = c.execute("""SELECT v.*, t.titel AS taak_titel, t.startdatum, t.starttijd, t.einddatum, t.eindtijd FROM taak_voorstellen v
                             LEFT JOIN takenbord t ON t.id = v.taak_id WHERE v.gesprek_id = %s ORDER BY v.id""", (gid,)).fetchall() if gid else []
        voorstellen = [dict(v, tekst=noor.beschrijf(v["soort"], noor.gegevens_terug(v["gegevens"]),
                                                    {"titel": v["taak_titel"]} | {k: v[k] for k in ("startdatum", "starttijd", "einddatum", "eindtijd")}))
                       for v in rijen if v["status"] == "open"]
        klaar = [v for v in rijen if v["status"] == "uitgevoerd"]
        lessen = c.execute("SELECT * FROM standup_lessen WHERE gesprek_id = %s ORDER BY id", (gid,)).fetchall() if gid else []
        eerder = c.execute("SELECT * FROM standups WHERE datum < %s ORDER BY datum DESC LIMIT 10", (nu.date(),)).fetchall()
    return templates.TemplateResponse("standup.html", ctx(
        request, "standup", s=s, nu=nu, berichten=berichten, voorstellen=voorstellen, klaar=klaar, lessen=lessen, eerder=eerder,
        inst=inst, DAGEN=DAGEN, dagen=dagen_van(inst), vandaag=not d or (s and s["datum"] == nu.date()),
        sleutel_ok=bool(config.ANTHROPIC_API_KEY), melding=request.query_params.get("melding", ""), fout=request.query_params.get("fout", "")))


def _van_vandaag_of_404(c):
    s = van_vandaag(c, dt.datetime.now(config.TZ))
    if not s or not s["gesprek_id"]:
        raise HTTPException(404)
    return s


@router.post("/standup/begin")
async def begin(request: Request):
    controleer_herkomst(request)

    def doe():
        with db.pool.connection() as c:
            openen(c)
    await asyncio.to_thread(doe)
    return _terug()


@router.post("/standup")
async def zeg(request: Request):
    """Martijn zegt iets (getypt of ingesproken); Iris antwoordt."""
    controleer_herkomst(request)
    f = await request.form()
    tekst = str(f.get("tekst") or "").strip()[:8000]
    afronden = f.get("afronden") == "1"
    if afronden and not tekst:
        tekst = AFRONDEN
    if not tekst:
        return _terug()

    def doe():
        with db.pool.connection() as c:
            s = van_vandaag(c, dt.datetime.now(config.TZ)) or openen(c)
            c.execute("INSERT INTO gesprek_berichten (gesprek_id, rol, tekst) VALUES (%s, 'user', %s)", (s["gesprek_id"], tekst))
            try:
                antwoord(c, s)
            except claude.ClaudeFout as e:
                c.execute("INSERT INTO gesprek_berichten (gesprek_id, rol, tekst) VALUES (%s, 'assistant', %s)",
                          (s["gesprek_id"], f"(Ik kan nu niet antwoorden: {e})"))
    await asyncio.to_thread(doe)
    return _terug()


def _voorstel_uitvoeren(c, v):
    tid, uitslag = taken_web.toepassen(c, v)
    c.execute("UPDATE taak_voorstellen SET status = 'uitgevoerd', uitslag = %s, taak_id = coalesce(taak_id, %s) WHERE id = %s",
              (uitslag[:500], tid, v["id"]))
    return uitslag


@router.post("/standup/voorstel/{vid:int}")
async def voorstel(request: Request, vid: int):
    controleer_herkomst(request)
    f = await request.form()

    def doe():
        with db.pool.connection() as c:
            s = _van_vandaag_of_404(c)
            v = c.execute("SELECT * FROM taak_voorstellen WHERE id = %s AND gesprek_id = %s AND status = 'open'", (vid, s["gesprek_id"])).fetchone()
            if not v:
                return None
            if f.get("actie") == "weg":
                c.execute("UPDATE taak_voorstellen SET status = 'afgewezen' WHERE id = %s", (vid,))
                return ""
            return _voorstel_uitvoeren(c, v)
    uitslag = await asyncio.to_thread(doe)
    if uitslag is None:
        return _terug(fout="Dit voorstel is al afgehandeld.")
    return _terug(**({"melding": uitslag} if uitslag else {}))


@router.post("/standup/les/{lid:int}")
async def les(request: Request, lid: int):
    """Feedback onthouden: een les voor Iris (staat daarna bij Iris > Instellen, uit te zetten of aan te passen)."""
    controleer_herkomst(request)
    f = await request.form()
    with db.pool.connection() as c:
        s = _van_vandaag_of_404(c)
        r = c.execute("SELECT * FROM standup_lessen WHERE id = %s AND gesprek_id = %s AND status = 'open'", (lid, s["gesprek_id"])).fetchone()
        if not r:
            return _terug(fout="Deze les is al afgehandeld.")
        if f.get("actie") == "weg":
            c.execute("UPDATE standup_lessen SET status = 'weg' WHERE id = %s", (lid,))
            return _terug()
        tekst = " ".join(str(f.get("tekst") or r["tekst"]).split())[:300] or r["tekst"]
        c.execute("INSERT INTO iris_lessen (tekst, bron) VALUES (%s, 'standup')", (tekst,))
        c.execute("UPDATE standup_lessen SET status = 'onthouden', tekst = %s WHERE id = %s", (tekst, lid))
    return _terug(melding="Onthouden. Je vindt het bij Iris > Instellen, bij de lessen.")


@router.post("/standup/alles")
async def alles(request: Request):
    """Alle open voorstellen van vandaag uitvoeren (taken) en alle lessen onthouden."""
    controleer_herkomst(request)

    def doe():
        with db.pool.connection() as c:
            s = _van_vandaag_of_404(c)
            n = 0
            for v in c.execute("SELECT * FROM taak_voorstellen WHERE gesprek_id = %s AND status = 'open' ORDER BY id", (s["gesprek_id"],)).fetchall():
                _voorstel_uitvoeren(c, v)
                n += 1
            for r in c.execute("SELECT * FROM standup_lessen WHERE gesprek_id = %s AND status = 'open' ORDER BY id", (s["gesprek_id"],)).fetchall():
                c.execute("INSERT INTO iris_lessen (tekst, bron) VALUES (%s, 'standup')", (r["tekst"],))
                c.execute("UPDATE standup_lessen SET status = 'onthouden' WHERE id = %s", (r["id"],))
                n += 1
            return n
    n = await asyncio.to_thread(doe)
    return _terug(**({"melding": f"{n} voorstellen uitgevoerd."} if n else {"fout": "Er stonden geen open voorstellen meer."}))


@router.post("/standup/instellingen")
async def instellingen_opslaan(request: Request):
    controleer_herkomst(request)
    f = await request.form()
    tijd = str(f.get("tijd") or "08:30")
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", tijd):
        return _terug("/standup#instellen", fout="Geef een tijd als 08:30.")
    dagen = ",".join(str(d) for d in range(7) if f.get(f"dag{d}"))
    waarden = {"standup_aan": "1" if f.get("aan") else "0", "standup_tijd": tijd, "standup_dagen": dagen,
               "standup_telegram": "1" if f.get("telegram") else "0"}
    with db.pool.connection() as c:
        for k, w in waarden.items():
            c.execute("""INSERT INTO instellingen (sleutel, waarde) VALUES (%s, %s)
                         ON CONFLICT (sleutel) DO UPDATE SET waarde = EXCLUDED.waarde, bijgewerkt = now()""", (k, w))
    return _terug("/standup#instellen", melding="Opgeslagen.")
