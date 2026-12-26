"""Taken: een kanbanbord met zes kolommen (Nieuw, Triage, Gepland, Actief, Wachtend op, Afgerond).

Een taak heeft een korte titel, een beschrijving, een prioriteit en eventueel een start- en een einddatum (met of
zonder tijd). Staat er een datum bij, dan zet Buurmanitor de taak standaard in Google Taken (zie google.py; een taak
met een begintijd als afspraak in de agenda), of, als je dat zo instelt, als afspraak in de agenda zoals vroeger. Hij
past het aan of haalt het weg als de taak verandert. Een taak kan ook uit een mail in Post komen.
"""
import asyncio
import datetime as dt
import json
import re
import threading

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from urllib.parse import urlencode

from ..clara import bronnen as agenda_bronnen, kluis, sync as agenda_sync, web as clara_web
from ..kern import bestanden, claude, config, db, planner
from ..kern.web import DAGEN, controleer_herkomst, ctx, templates
from . import bijlagen, google, noor, reeksen

router = APIRouter()
STATUSSEN = (("nieuw", "Nieuw"), ("triage", "Triage"), ("gepland", "Gepland"), ("actief", "Actief"),
             ("wachtend", "Wachtend op"), ("afgerond", "Afgerond"))
STATUS_NAMEN = dict(STATUSSEN)
PRIO = (("hoog", "Hoog"), ("middel", "Middel"), ("laag", "Laag"))
PRIO_NAMEN = dict(PRIO)
MARKER = "[taak:"
AFGEROND_DAGEN = 30  # zo lang blijven afgeronde taken op het bord; daarna gaan ze vanzelf naar het archief
ARCHIEF_PER_PAGINA = 100


def _terug(pad, **melding):
    pad, _, anker = pad.partition("#")
    if melding:
        pad += ("&" if "?" in pad else "?") + urlencode(melding)
    return RedirectResponse(pad + (f"#{anker}" if anker else ""), status_code=303)


def _datum(tekst):
    try:
        return dt.date.fromisoformat(str(tekst or "").strip()[:10]) if str(tekst or "").strip() else None
    except ValueError:
        return None


def _tijd(tekst):
    try:
        return dt.time.fromisoformat(str(tekst or "").strip()[:5]) if str(tekst or "").strip() else None
    except ValueError:
        return None


def _afspraak_gepland(t, tz):
    """De afspraak zoals hij gepland is (zonder te kijken of de taak af is)."""
    s, e = t.get("startdatum"), t.get("einddatum")
    if t.get("starttijd") or t.get("eindtijd"):
        dag = s or e
        begin_tijd = t.get("starttijd") or ((dt.datetime.combine(dag, t["eindtijd"]) - dt.timedelta(hours=1)).time()
                                            if t.get("eindtijd") else dt.time(9, 0))
        start = dt.datetime.combine(dag, begin_tijd, tzinfo=tz)
        eind = dt.datetime.combine(e or dag, t["eindtijd"], tzinfo=tz) if t.get("eindtijd") else start + dt.timedelta(hours=1)
        if eind <= start:
            eind = start + dt.timedelta(hours=1)
        return {"titel": "📋 " + t["titel"], "start": start, "eind": eind, "heledag": False}
    if s and e:
        s, e = min(s, e), max(s, e)
        return {"titel": "📋 " + t["titel"], "start": dt.datetime.combine(s, dt.time(0), tzinfo=tz),
                "eind": dt.datetime.combine(e + dt.timedelta(days=1), dt.time(0), tzinfo=tz), "heledag": True}
    if s:
        return {"titel": "📋 " + t["titel"], "start": dt.datetime.combine(s, dt.time(0), tzinfo=tz),
                "eind": dt.datetime.combine(s + dt.timedelta(days=1), dt.time(0), tzinfo=tz), "heledag": True}
    return {"titel": "⏰ Deadline: " + t["titel"], "start": dt.datetime.combine(e, dt.time(0), tzinfo=tz),
            "eind": dt.datetime.combine(e + dt.timedelta(days=1), dt.time(0), tzinfo=tz), "heledag": True}


def afspraak(t, tz=config.TZ):
    """De afspraak die bij een taak hoort, of None als er geen (meer) is. Pure functie.
    Met een tijd: een gewone afspraak (bijvoorbeeld 9.00-12.00 aan het rapport werken). Zonder tijd: een afspraak voor
    de hele dag, of voor alle dagen van start tot en met einde. Alleen een einddatum: een deadline op die dag.

    Is de taak afgerond, dan hoort er geen afspraak meer bij: die gaat uit de agenda. Zet je de taak terug (bijvoorbeeld
    naar Actief), dan komt de afspraak terug."""
    if t.get("status") == "afgerond" or (not t.get("startdatum") and not t.get("einddatum")):
        return None
    return _afspraak_gepland(t, tz)


def _spec(a, doel):
    return json.dumps({"titel": a["titel"], "start": a["start"].isoformat(), "eind": a["eind"].isoformat(), "heledag": a["heledag"],
                       "doel": doel}, sort_keys=True) if a else ""


def _weg_uit_agenda(c, t):
    """De afspraak of de Google-taak bij deze taakrij weghalen."""
    if not t["agenda_extern"]:
        return
    if t.get("agenda_soort") == "google_taak":
        google.verwijder(c, t)
    else:
        k = c.execute("SELECT * FROM agenda_koppelingen WHERE id = %s", (t["agenda_koppeling"],)).fetchone()
        if k:
            try:
                (agenda_bronnen.google_verwijder if k["soort"] == "google" else agenda_bronnen.ms_verwijder)(
                    agenda_sync.toegang(c, k), t["agenda_id"], t["agenda_extern"])
            except agenda_bronnen.NietGevonden:
                pass
    c.execute("""UPDATE takenbord SET agenda_koppeling = NULL, agenda_id = '', agenda_extern = '', agenda_spec = '',
                 agenda_soort = CASE WHEN agenda_soort = 'google_weg' THEN agenda_soort ELSE 'afspraak' END WHERE id = %s""", (t["id"],))


def gewenste_vorm(t, inst):
    """'afspraak', 'google' of None. Een afgeronde taak die in Google staat, blijft daar (afgevinkt); een taak die je in
    Google verwijderde, komt er pas weer in als je hem op het bord terugzet."""
    if t.get("zonder_agenda"):
        return None  # een doorlopende herhalende taak: alleen op het bord
    if t["status"] == "afgerond":
        if t.get("agenda_soort") == "google_taak" and t["agenda_extern"] and inst["taken_vorm"] == "google_taken":
            return "google"
        return None
    return google.vorm(t, inst, afspraak)


def agenda_bijwerken(c, tid):
    """De afspraak of Google-taak bij een taak maken, vernieuwen of weghalen. Fouten komen bij de taak te staan (de taak
    zelf blijft)."""
    t = c.execute("SELECT * FROM takenbord WHERE id = %s", (tid,)).fetchone()
    if not t:
        return ""
    inst = google.instellingen(c)
    vorm = gewenste_vorm(t, inst)
    try:
        if t["agenda_extern"] and ((t["agenda_soort"] == "google_taak") != (vorm == "google") or not vorm):
            _weg_uit_agenda(c, t)  # van vorm veranderd (of nergens meer): eerst weg op de oude plek
            t = c.execute("SELECT * FROM takenbord WHERE id = %s", (tid,)).fetchone()
        if vorm == "google":
            return google.bijwerken(c, t, inst)
        if vorm != "afspraak":
            c.execute("UPDATE takenbord SET agenda_fout = '' WHERE id = %s AND agenda_fout <> ''", (tid,))
            return ""
    except (agenda_bronnen.BronFout, kluis.KluisFout) as e:
        c.execute("UPDATE takenbord SET agenda_fout = %s WHERE id = %s", (str(e)[:300], tid))
        return f"maar Google Taken lukte niet: {e}" if vorm == "google" else f"maar de agenda lukte niet: {e}"
    a = afspraak(t)
    doelen = [w for w, _l, _d in clara_web._reisdoelen(agenda_sync.koppelingen(c, alleen_actief=True))]  # pylint: disable=protected-access
    doel = t["doel"] if t["doel"] in doelen else (doelen[0] if doelen else "")
    spec = _spec(a, doel)
    if spec == t["agenda_spec"] and (t["agenda_extern"] or not a):
        return ""
    try:
        _weg_uit_agenda(c, t)
        if not doel:
            c.execute("UPDATE takenbord SET agenda_fout = %s WHERE id = %s",
                      ("Er is geen eigen agenda met schrijfrechten om de taak in te zetten.", tid))
            return ""
        oms = (f"{MARKER}{tid}] Taak uit Buurmanitor ({STATUS_NAMEN[t['status']]}, prioriteit {PRIO_NAMEN[t['prio']].lower()})."
               + (f"\n\n{t['beschrijving']}" if t["beschrijving"] else ""))
        kid, extern = clara_web._maak(c, doel, a["titel"], a["start"], a["eind"], oms, bijwerken=False,  # pylint: disable=protected-access
                                      heledag=a["heledag"])
        c.execute("""UPDATE takenbord SET agenda_soort = 'afspraak', agenda_koppeling = %s, agenda_id = %s, agenda_extern = %s,
                     agenda_spec = %s, agenda_fout = '', doel = %s WHERE id = %s""", (kid, doel.split("|", 1)[1], extern, spec, doel, tid))
        agenda_sync.synchroniseer(c, c.execute("SELECT * FROM agenda_koppelingen WHERE id = %s", (kid,)).fetchone(), forceer=True)
        return "in de agenda gezet"
    except (agenda_bronnen.BronFout, kluis.KluisFout) as e:
        c.execute("UPDATE takenbord SET agenda_fout = %s WHERE id = %s", (str(e)[:300], tid))
        return f"maar de agenda lukte niet: {e}"


def agenda_op_achtergrond(tids, weg=None):
    """De afspraken bij deze taken bijwerken zonder dat het scherm erop wacht (bijvoorbeeld na een sjabloon met veel
    taken). Met weg: eerst de afspraak van deze (al verwijderde) taakrijen weghalen."""
    tids = [t for t in tids if t]
    if not tids and not weg:
        return

    def werk():
        try:
            with db.achtergrond.connection() as c:
                for t in weg or []:
                    _weg_uit_agenda(c, t)
                for tid in tids:
                    agenda_bijwerken(c, tid)
        except Exception:  # noqa: BLE001  (de planner trekt het later recht)
            pass
    threading.Thread(target=werk, name="taken-agenda", daemon=True).start()


def gelijktrekken(c):
    """Alle taken nalopen: afspraken en Google-taken maken, aanpassen of weghalen waar dat nodig is (bijvoorbeeld na het
    wisselen tussen afspraken en Google Taken). Afgeronde taken van meer dan 30 dagen geleden blijven met rust."""
    rijen = c.execute("""SELECT id, agenda_spec, agenda_extern FROM takenbord WHERE gearchiveerd IS NULL
                           AND (status <> 'afgerond' OR (agenda_extern <> '' AND coalesce(afgerond, bijgewerkt) > now() - interval '30 days'))
                         ORDER BY id""").fetchall()
    gedaan = fouten = mis = 0
    for r in rijen:
        uitslag = agenda_bijwerken(c, r["id"])
        na = c.execute("SELECT agenda_spec, agenda_extern, agenda_fout FROM takenbord WHERE id = %s", (r["id"],)).fetchone()
        gedaan += bool(na and (na["agenda_spec"], na["agenda_extern"]) != (r["agenda_spec"], r["agenda_extern"]))
        fouten += bool(na and na["agenda_fout"])
        mis = mis + 1 if uitslag.startswith("maar") else 0
        if mis >= 3:  # Google of de agenda doet het (nog) niet: later opnieuw, niet alles één voor één laten mislukken
            raise Onderbroken(f"Gestopt na drie keer mis: {na['agenda_fout']}")
    return f"{len(rijen)} taken nagekeken, {gedaan} gezet, aangepast of weggehaald" + (f", {fouten} met een fout" if fouten else "")


class Onderbroken(Exception):
    pass


@planner.taak("takenagenda", elke=dt.timedelta(hours=6))
def taak_takenagenda(c):
    """De agenda en Google Taken gelijktrekken met het bord (ook als dat bij het opslaan niet lukte)."""
    try:
        uitslag = gelijktrekken(c)
    except Onderbroken as e:
        return str(e)
    google.zet(c, "taken_vorm_toegepast", google.instellingen(c)["taken_vorm"])
    return uitslag


@planner.taak("takengoogle", elke=dt.timedelta(minutes=10))
def taak_takengoogle(c):
    """Wat je in Google Taken afvinkt, hernoemt of verplaatst, komt op het bord. Is de vorm net gewisseld (bijvoorbeeld van
    afspraken naar Google Taken), dan eerst alles gelijktrekken."""
    inst = google.instellingen(c)
    voor = ""
    toegepast = c.execute("SELECT waarde FROM instellingen WHERE sleutel = 'taken_vorm_toegepast'").fetchone()
    if not toegepast or toegepast["waarde"] != inst["taken_vorm"]:
        try:
            voor = gelijktrekken(c) + "; "
        except Onderbroken as e:
            return str(e)  # de volgende ronde opnieuw
        google.zet(c, "taken_vorm_toegepast", inst["taken_vorm"])
    bekeken, aangepast = google.ophalen(c)
    mis = 0
    for r in c.execute("""SELECT id FROM takenbord WHERE (agenda_soort IN ('google_taak', 'google_weg') AND bijgewerkt > now() - interval '15 minutes')
                          OR (agenda_fout <> '' AND status <> 'afgerond' AND gearchiveerd IS NULL) ORDER BY id LIMIT 200""").fetchall():
        uitslag = agenda_bijwerken(c, r["id"])  # wat Google veranderde verwerken, en wat eerder misging opnieuw proberen
        mis = mis + 1 if uitslag.startswith("maar") else 0
        if mis >= 3:  # Google doet het (nog) niet: niet alles één voor één laten mislukken
            break
    return voor + f"Google Taken: {bekeken} bekeken, {aangepast} op het bord aangepast"


def uit_formulier(f):
    """De velden van een taak uit het formulier, gecontroleerd. Pure functie."""
    status = str(f.get("status") or "nieuw")
    prio = str(f.get("prio") or "middel")
    return {"titel": str(f.get("titel") or "").strip()[:160], "beschrijving": str(f.get("beschrijving") or "").strip()[:8000],
            "prio": prio if prio in PRIO_NAMEN else "middel", "status": status if status in STATUS_NAMEN else "nieuw",
            "wacht_op": str(f.get("wacht_op") or "").strip()[:200],
            "startdatum": _datum(f.get("startdatum")), "starttijd": _tijd(f.get("starttijd")),
            "einddatum": _datum(f.get("einddatum")), "eindtijd": _tijd(f.get("eindtijd")), "doel": str(f.get("doel") or ""),
            "project_id": int(f.get("project")) if str(f.get("project") or "").isdigit() else None,
            "betaallink": str(f.get("betaallink") or "").strip()[:1000] if re.match(r"^https?://", str(f.get("betaallink") or "").strip()) else ""}


def uit_bericht(b):
    """Een voorstel voor een taak uit een mail in Post. Pure functie."""
    van = b.get("van_naam") or b.get("van_adres") or "onbekend"
    regel = b.get("regel") or ""
    return {"titel": (b.get("onderwerp") or "Mail")[:160], "prio": "hoog" if b.get("prioriteit") == "hoog" else "middel",
            "beschrijving": f"Uit de mail van {van}" + (f" ({b['van_adres']})" if b.get("van_adres") and b.get("van_naam") else "")
                            + f": {b.get('onderwerp') or ''}" + (f"\n\nBram: {regel}" if regel else "")
                            + (f"\n\n{b['fragment']}" if b.get("fragment") else ""),
            "bericht_id": b["id"]}


# De volgorde in een kolom: wat je zelf hebt gesleept, in jouw volgorde. Een nieuwe taak (nog zonder plek) met hoge
# prioriteit komt daarboven, andere nieuwe taken eronder; daarbinnen op prioriteit en datum.
VOLGORDE = """CASE WHEN t.volgorde IS NOT NULL THEN 1 WHEN t.prio = 'hoog' THEN 0 ELSE 2 END, t.volgorde,
              CASE t.prio WHEN 'hoog' THEN 0 WHEN 'middel' THEN 1 ELSE 2 END,
              coalesce(t.einddatum, t.startdatum, '9999-12-31'::date), t.aangemaakt, t.id"""


def zet_volgorde(c, status, ids):
    """Deze taken van deze kolom krijgen de plekken 1, 2, 3 ... in deze volgorde."""
    c.execute("""UPDATE takenbord t SET volgorde = v.plek FROM unnest(%s::int[]) WITH ORDINALITY AS v(id, plek)
                 WHERE t.id = v.id AND t.status = %s""", (list(ids), status))


def nieuw(c, velden, bericht_id=None):
    velden = {"betaallink": "", **velden}
    return c.execute("""INSERT INTO takenbord (titel, beschrijving, prio, status, wacht_op, startdatum, starttijd, einddatum, eindtijd, doel,
                                           bericht_id, betaallink, project_id, afgerond)
                        VALUES (%(titel)s, %(beschrijving)s, %(prio)s, %(status)s, %(wacht_op)s, %(startdatum)s, %(starttijd)s,
                                %(einddatum)s, %(eindtijd)s, %(doel)s, %(bericht_id)s, %(betaallink)s,
                                (SELECT id FROM crm_projecten WHERE id = %(project_id)s),
                                CASE WHEN %(status)s = 'afgerond' THEN now() END) RETURNING id""",
                     {"wacht_op": "", "startdatum": None, "starttijd": None, "einddatum": None, "eindtijd": None, "doel": "",
                      "status": "nieuw", "project_id": None, **velden, "bericht_id": bericht_id}).fetchone()["id"]


# ---------------------------------------------------------------- schermen

def _terug_adres(f, standaard):
    """Terug naar Vandaag als de knop daar stond, anders naar het bord. Pure functie."""
    return "/#taken" if str(f.get("terug") or "") == "/" else standaard


def _paneel(c, g=None):
    """Het gesprek met Noor: het gekozen gesprek, anders het laatste, met de open en uitgevoerde voorstellen."""
    if g:
        gs = c.execute("SELECT * FROM gesprekken WHERE id = %s AND persona = 'noor'", (g,)).fetchone()
    elif g is None:
        gs = c.execute("SELECT * FROM gesprekken WHERE persona = 'noor' AND NOT gearchiveerd ORDER BY bijgewerkt DESC LIMIT 1").fetchone()
    else:
        gs = None
    uit = {"gesprek": gs, "berichten": [], "voorstellen": [], "klaar": [],
           "eerdere": c.execute("""SELECT id, titel, bijgewerkt FROM gesprekken WHERE persona = 'noor' AND NOT gearchiveerd
                                   ORDER BY bijgewerkt DESC LIMIT 10""").fetchall()}
    if gs:
        uit["berichten"] = c.execute("SELECT * FROM gesprek_berichten WHERE gesprek_id = %s ORDER BY id", (gs["id"],)).fetchall()
        rijen = c.execute("""SELECT v.*, t.titel AS taak_titel, t.startdatum, t.starttijd, t.einddatum, t.eindtijd FROM taak_voorstellen v
                             LEFT JOIN takenbord t ON t.id = v.taak_id WHERE v.gesprek_id = %s ORDER BY v.id""", (gs["id"],)).fetchall()
        for v in rijen:
            if v["status"] == "open":
                taak = {"titel": v["taak_titel"], "startdatum": v["startdatum"], "starttijd": v["starttijd"],
                        "einddatum": v["einddatum"], "eindtijd": v["eindtijd"]}
                uit["voorstellen"].append(dict(v, tekst=noor.beschrijf(v["soort"], noor.gegevens_terug(v["gegevens"]), taak)))
            elif v["status"] == "uitgevoerd":
                uit["klaar"].append(v)
    return uit


@router.get("/taken", response_class=HTMLResponse)
def bord(request: Request, bewerk: int = 0, nieuw_: int = 0, bericht: int = 0, wacht: int = 0,
         melding: str = "", fout: str = "", praat: int = 0, g: int | None = None, reeks: str = "", project: int = 0, signal: int = 0):
    nieuw_ = nieuw_ or int(request.query_params.get("nieuw") or 0)
    vandaag = dt.datetime.now(config.TZ).date()
    with db.pool.connection() as c:
        taken = c.execute("""SELECT t.*, b.onderwerp AS mail_onderwerp, b.van_naam AS mail_van, p.titel AS project, """ + bijlagen.SUBQUERY + """ FROM takenbord t
                             LEFT JOIN post_berichten b ON b.id = t.bericht_id LEFT JOIN crm_projecten p ON p.id = t.project_id
                             WHERE t.gearchiveerd IS NULL AND (%(p)s = 0 OR t.project_id = %(p)s)
                             ORDER BY """ + VOLGORDE, {"p": project}).fetchall()
        projecten = c.execute("""SELECT id, titel FROM crm_projecten WHERE status NOT IN ('afgerond', 'gestopt') OR id = %s
                                 ORDER BY titel""", (project,)).fetchall()
        in_archief = c.execute("SELECT count(*) AS n FROM takenbord WHERE gearchiveerd IS NOT NULL").fetchone()["n"]
        doelen = clara_web._reisdoelen(agenda_sync.koppelingen(c, alleen_actief=True))  # pylint: disable=protected-access
        inst = google.instellingen(c)
        formulier = None
        if bewerk:
            formulier = c.execute("SELECT t.*, " + bijlagen.SUBQUERY + " FROM takenbord t WHERE t.id = %s", (bewerk,)).fetchone()
            if not formulier:
                raise HTTPException(404)
        elif nieuw_:
            formulier = {"id": 0, "titel": "", "beschrijving": "", "prio": "middel", "status": "nieuw", "wacht_op": "", "startdatum": None,
                         "starttijd": None, "einddatum": None, "eindtijd": None, "doel": "", "bericht_id": None, "agenda_fout": "",
                         "project_id": project or None}
            if bericht:
                al = c.execute("SELECT * FROM takenbord WHERE bericht_id = %s ORDER BY id DESC LIMIT 1", (bericht,)).fetchone()
                b = None if al else c.execute("SELECT * FROM post_berichten WHERE id = %s", (bericht,)).fetchone()
                if al:  # van deze mail is al een taak: die openen in plaats van een dubbele te maken
                    formulier, melding = al, "Van deze mail is al een taak gemaakt; die staat hieronder open."
                elif b:
                    formulier |= uit_bericht(b)
            elif signal:  # een taak uit een Signal-bericht (vanuit de chat onder Post > Signal)
                from ..signaal import verwerken as signaal  # pylint: disable=import-outside-toplevel
                b = c.execute("SELECT * FROM signal_berichten WHERE id = %s", (signal,)).fetchone()
                ch = c.execute("SELECT * FROM signal_chats WHERE id = %s", (b["chat_id"],)).fetchone() if b else None
                if b and ch:
                    formulier |= signaal.taak_uit_bericht(b, ch)
        mail = c.execute("SELECT id, onderwerp, van_naam FROM post_berichten WHERE id = %s", (formulier["bericht_id"],)).fetchone() \
            if formulier and formulier.get("bericht_id") else None
        paneel = _paneel(c, g) if praat else None
        lijst_reeksen = reeksen.overzicht(c, vandaag)
        reeksform = None
        if reeks == "nieuw":
            reeksform = {"id": 0, "titel": "", "beschrijving": "", "prio": "middel", "status": "gepland", "soort": "week", "dagen": [],
                         "doorlopend": False, "interval": 1, "begindatum": vandaag, "einddatum": None, "starttijd": None, "eindtijd": None, "doel": ""}
        elif reeks.isdigit():
            reeksform = next((r for r in lijst_reeksen if r["id"] == int(reeks)), None)
    # Taken uit een herhalende reeks: alleen de komende week op het bord (de rest staat al wel in de agenda).
    horizon = vandaag + dt.timedelta(days=7)
    later = [t for t in taken if t["reeks_id"] and t["status"] != "afgerond" and (t["startdatum"] or vandaag) > horizon]
    zichtbaar = [t for t in taken if t not in later]
    from .. import dubbel  # pylint: disable=import-outside-toplevel
    dubbelen = dubbel.dubbele_taken(taken)
    kolommen = [(s, naam, [t for t in zichtbaar if t["status"] == s]) for s, naam in STATUSSEN]
    # Afgerond: het laatst afgeronde bovenaan.
    kolommen[-1][2].sort(key=lambda t: t["afgerond"] or t["bijgewerkt"], reverse=True)
    return templates.TemplateResponse("taken.html", ctx(
        request, "taken", kolommen=kolommen, formulier=formulier, statussen=STATUSSEN, prios=PRIO, prio_namen=PRIO_NAMEN,
        doelen=doelen, vandaag=vandaag, DAGEN=DAGEN, melding=melding, fout=fout, wacht=wacht, mail=mail, in_archief=in_archief, tz=config.TZ,
        afgerond_dagen=AFGEROND_DAGEN, praat=praat, paneel=paneel, sleutel_ok=bool(config.ANTHROPIC_API_KEY),
        reeksen=lijst_reeksen, reeksform=reeksform, vorm=inst["taken_vorm"], tijd_afspraak=inst["taken_tijd_afspraak"] == "1", later=len(later), dagcodes=reeksen.DAGCODES, projecten=projecten,
        project=next((p for p in projecten if p["id"] == project), None), dubbelen=dubbelen, statusnamen=STATUS_NAMEN, grootte=bijlagen.grootte_tekst))


@router.post("/taken/nieuw")
async def taak_nieuw(request: Request):
    controleer_herkomst(request)
    f = await request.form()
    velden = uit_formulier(f)
    if not velden["titel"]:
        return _terug(_terug_adres(f, "/taken?nieuw=1"), fout="Geef de taak een korte titel.")
    bericht_id = int(f.get("bericht_id")) if str(f.get("bericht_id") or "").isdigit() else None
    nieuwe, overgeslagen = await bijlagen.lees(f)

    def doe():
        with db.pool.connection() as c:
            al = c.execute("SELECT id FROM takenbord WHERE bericht_id = %s", (bericht_id,)).fetchone() if bericht_id else None
            if al:  # dubbel geklikt of het formulier nog eens verstuurd
                return al["id"], None, 0
            tid = nieuw(c, velden, bericht_id)
            n = bijlagen.opslaan(c, tid, nieuwe)
            return tid, agenda_bijwerken(c, tid), n
    tid, agenda, n = await asyncio.to_thread(doe)
    if agenda is None:
        return _terug(f"/taken?bewerk={tid}#formulier", melding="Van deze mail stond al een taak; er is geen tweede gemaakt.")
    extra = bijlagen.melding(n, overgeslagen)
    return _terug(_terug_adres(f, f"/taken#taak-{tid}"), melding=f"Taak '{velden['titel']}' staat bij {STATUS_NAMEN[velden['status']]}"
                  + (f", {agenda}" if agenda else "") + (f"; {extra}" if extra else "") + ".")


@router.post("/taken/{tid:int}")
async def taak_opslaan(request: Request, tid: int):
    controleer_herkomst(request)
    f = await request.form()
    velden = uit_formulier(f)
    if not velden["titel"]:
        return _terug(f"/taken?bewerk={tid}", fout="Geef de taak een korte titel.")
    nieuwe, overgeslagen = await bijlagen.lees(f)

    def doe():
        with db.pool.connection() as c:
            if not c.execute("SELECT 1 FROM takenbord WHERE id = %s", (tid,)).fetchone():
                raise HTTPException(404)
            bijlagen.opslaan(c, tid, nieuwe)
            c.execute("""UPDATE takenbord SET titel = %(titel)s, beschrijving = %(beschrijving)s, prio = %(prio)s, wacht_op = %(wacht_op)s,
                         startdatum = %(startdatum)s, starttijd = %(starttijd)s, einddatum = %(einddatum)s, eindtijd = %(eindtijd)s,
                         doel = %(doel)s, project_id = (SELECT id FROM crm_projecten WHERE id = %(project_id)s), betaallink = %(betaallink)s,
                         afgerond = CASE WHEN %(status)s = 'afgerond' THEN coalesce(afgerond, now()) END,
                         gearchiveerd = CASE WHEN %(status)s = 'afgerond' THEN gearchiveerd END,
                         status = %(status)s, bijgewerkt = now() WHERE id = %(id)s""", velden | {"id": tid})
            uit = agenda_bijwerken(c, tid)
            reeksen.na_afronden(c, tid)
            return uit
    agenda = await asyncio.to_thread(doe)
    extra = bijlagen.melding(len(nieuwe), overgeslagen)
    if overgeslagen:  # terug naar het formulier, zodat je ziet wat er niet bij kwam
        return _terug(f"/taken?bewerk={tid}#formulier", melding="Opgeslagen" + (f", {agenda}" if agenda else "") + f"; {extra}.")
    return _terug(f"/taken#taak-{tid}", melding="Opgeslagen" + (f", {agenda}" if agenda else "") + (f"; {extra}" if extra else "") + ".")


@router.get("/taken/bijlage/{bid:int}/{naam}")
def bijlage_openen(bid: int, naam: str):  # pylint: disable=unused-argument
    """Een bijlage openen (pdf, afbeelding, tekst) of downloaden (al het andere). De naam in het adres is alleen voor de browser."""
    with db.pool.connection() as c:
        b = c.execute("SELECT naam, type, inhoud FROM taak_bestanden WHERE id = %s", (bid,)).fetchone()
    if not b:
        raise HTTPException(404, "Deze bijlage bestaat niet (meer).")
    return Response(bytes(b["inhoud"]), media_type=b["type"], headers=bijlagen.koppen(b["naam"], b["type"]))


@router.post("/taken/bijlage/{bid:int}/weg")
async def bijlage_weg(request: Request, bid: int):
    controleer_herkomst(request)

    def doe():
        with db.pool.connection() as c:
            return c.execute("DELETE FROM taak_bestanden WHERE id = %s RETURNING taak_id, naam", (bid,)).fetchone()
    b = await asyncio.to_thread(doe)
    if not b:
        return _terug("/taken", fout="Deze bijlage was al weg.")
    return _terug(f"/taken?bewerk={b['taak_id']}#formulier", melding=f"Bijlage '{b['naam']}' verwijderd.")


@router.post("/taken/{tid:int}/status")
async def taak_status(request: Request, tid: int):
    """Naar een andere kolom (slepen op het bord, of de keuzelijst op de kaart)."""
    controleer_herkomst(request)
    f = await request.form()
    status = str(f.get("status", ""))
    if status not in STATUS_NAMEN:
        raise HTTPException(400)

    def doe():
        with db.pool.connection() as c:
            return _naar_kolom(c, tid, status)
    t = await asyncio.to_thread(doe)
    return _na_verplaatsen(f, t, status)


def _naar_kolom(c, tid, status):
    """Naar een andere kolom. In de nieuwe kolom heeft de taak nog geen eigen plek (tot je hem daar versleept)."""
    t = c.execute("""UPDATE takenbord SET bijgewerkt = now(), volgorde = CASE WHEN status = %s THEN volgorde END, status = %s,
                     afgerond = CASE WHEN %s = 'afgerond' THEN coalesce(afgerond, now()) END,
                     gearchiveerd = CASE WHEN %s = 'afgerond' THEN gearchiveerd END
                     WHERE id = %s RETURNING *""", (status, status, status, status, tid)).fetchone()
    if not t:
        raise HTTPException(404)
    agenda_bijwerken(c, tid)
    reeksen.na_afronden(c, tid)
    return t


def _na_verplaatsen(f, t, status):
    if status == "wachtend" and not t["wacht_op"]:
        return _terug(f"/taken?bewerk={t['id']}&wacht=1#formulier", melding=f"'{t['titel']}' staat bij Wachtend op. Op wie wacht je?")
    return _terug(_terug_adres(f, f"/taken#taak-{t['id']}"), melding=f"'{t['titel']}' staat nu bij {STATUS_NAMEN[status]}.")


@router.post("/taken/volgorde")
async def taak_volgorde(request: Request):
    """Slepen op het bord: id is de gesleepte taak, status de kolom waar hij nu staat en ids de kaarten van die kolom in de
    nieuwe volgorde. Binnen een kolom (via fetch) geen nieuwe pagina; naar een andere kolom wel, met een melding."""
    controleer_herkomst(request)
    f = await request.form()
    status = str(f.get("status", ""))
    if status not in STATUS_NAMEN or not str(f.get("id", "")).isdigit():
        raise HTTPException(400)
    tid = int(f["id"])
    ids = [int(x) for x in f.getlist("ids") if str(x).isdigit()][:500]

    def doe():
        with db.pool.connection() as c:
            t = c.execute("SELECT * FROM takenbord WHERE id = %s", (tid,)).fetchone()
            if not t:
                raise HTTPException(404)
            ander = t["status"] != status
            if ander:
                t = _naar_kolom(c, tid, status)
            if status != "afgerond":
                zet_volgorde(c, status, ids or [tid])
            return t, ander
    t, ander = await asyncio.to_thread(doe)
    if not ander and request.headers.get("x-stil") == "1":
        return Response(status_code=204)
    return _na_verplaatsen(f, t, status)


@router.post("/taken/{tid:int}/bovenaan")
async def taak_bovenaan(request: Request, tid: int):
    """Bovenaan in de eigen kolom (voor de telefoon en het toetsenbord, waar slepen lastig is)."""
    controleer_herkomst(request)

    def doe():
        with db.pool.connection() as c:
            t = c.execute("SELECT * FROM takenbord WHERE id = %s", (tid,)).fetchone()
            if not t:
                raise HTTPException(404)
            rij = [r["id"] for r in c.execute("SELECT t.id FROM takenbord t WHERE t.status = %s AND t.gearchiveerd IS NULL ORDER BY " + VOLGORDE,
                                              (t["status"],)).fetchall()]
            zet_volgorde(c, t["status"], [tid] + [x for x in rij if x != tid])
            return t
    t = await asyncio.to_thread(doe)
    return _terug(f"/taken#kolom-{t['status']}", melding=f"'{t['titel']}' staat nu bovenaan bij {STATUS_NAMEN[t['status']]}.")


@router.post("/taken/{tid:int}/administratie")
async def taak_administratie(request: Request, tid: int):
    """Het antwoord op de vraag van Buurmanitor of deze taak al gedaan is (gezien in Administratie)."""
    controleer_herkomst(request)
    f = await request.form()

    def doe():
        from ..exact import taken as exact_taken  # pylint: disable=import-outside-toplevel
        with db.pool.connection() as c:
            return exact_taken.antwoord(c, tid, f.get("ja") == "1")
    uit = await asyncio.to_thread(doe)
    return _terug("/taken", **({"melding": uit} if uit else {"fout": "Deze vraag is al beantwoord."}))


@router.post("/taken/{tid:int}/weg")
async def taak_weg(request: Request, tid: int):
    controleer_herkomst(request)
    f = await request.form()
    terug = "/taken/archief" if str(f.get("terug") or "").startswith("/taken/archief") else "/taken"

    def doe():
        with db.pool.connection() as c:
            t = c.execute("SELECT * FROM takenbord WHERE id = %s", (tid,)).fetchone()
            if not t:
                raise HTTPException(404)
            try:
                _weg_uit_agenda(c, t)
            except (agenda_bronnen.BronFout, kluis.KluisFout):
                pass
            c.execute("DELETE FROM takenbord WHERE id = %s", (tid,))
            if t["reeks_id"]:
                reeksen.na_weghalen(c, t["reeks_id"])  # doorlopend: meteen de volgende keer
            return t
    t = await asyncio.to_thread(doe)
    return _terug(terug, melding=f"Taak '{t['titel']}' verwijderd" + (" (ook uit de agenda)" if t["agenda_extern"] else "") + ".")


# ---------------------------------------------------------------- instellen: afspraken of Google Taken

@router.get("/taken/instellingen", response_class=HTMLResponse)
def instellingen_scherm(request: Request, melding: str = "", fout: str = ""):
    with db.pool.connection() as c:
        inst = google.instellingen(c)
        accounts = [k for k in agenda_sync.koppelingen(c, alleen_actief=True) if k["soort"] == "google" and k["schrijven"]]
        tellers = c.execute("""SELECT count(*) FILTER (WHERE agenda_soort = 'google_taak' AND agenda_extern <> '') AS google,
                               count(*) FILTER (WHERE agenda_soort = 'afspraak' AND agenda_extern <> '') AS afspraken,
                               count(*) FILTER (WHERE agenda_fout <> '' AND status <> 'afgerond') AS fouten,
                               max(agenda_fout) FILTER (WHERE agenda_fout <> '' AND status <> 'afgerond') AS fout
                               FROM takenbord WHERE gearchiveerd IS NULL""").fetchone()
        taak = c.execute("SELECT * FROM taken WHERE naam = 'takengoogle'").fetchone()
    return templates.TemplateResponse("taken_instellingen.html", ctx(
        request, "taken", inst=inst, vormen=google.VORMEN, accounts=accounts, tellers=tellers, taak=taak, melding=melding, fout=fout))


@router.post("/taken/instellingen")
async def instellingen_opslaan(request: Request):
    """Opslaan en daarna op de achtergrond alles gelijktrekken: bijvoorbeeld de afspraken van taken uit de agenda halen en
    ze als taak in Google Taken zetten."""
    controleer_herkomst(request)
    f = await request.form()
    vorm = str(f.get("taken_vorm") or "")
    if vorm not in dict(google.VORMEN):
        raise HTTPException(400)
    with db.pool.connection() as c:
        google.zet(c, "taken_vorm", vorm)
        google.zet(c, "taken_tijd_afspraak", "1" if f.get("taken_tijd_afspraak") else "0")
        google.zet(c, "taken_google_alle", "1" if f.get("taken_google_alle") else "0")
        google.zet(c, "taken_google_lijst", (str(f.get("taken_google_lijst") or "").strip() or "Buurmanitor")[:100])
        google.zet(c, "taken_google_account", str(f.get("taken_google_account") or "")[:20])

    def werk():
        try:
            with db.achtergrond.connection() as c:
                gelijktrekken(c)
                google.zet(c, "taken_vorm_toegepast", vorm)
        except Exception:  # noqa: BLE001  (de planner probeert het over tien minuten opnieuw)
            pass
    threading.Thread(target=werk, name="taken-gelijktrekken", daemon=True).start()
    return _terug("/taken/instellingen", melding="Opgeslagen. Buurmanitor zet de taken nu op de nieuwe plek; dat duurt even. "
                                                 "Ververs deze pagina over een minuut.")


# ---------------------------------------------------------------- archief

def archiveren(c, ids=None):
    """Afgeronde taken naar het archief: deze ids, of (zonder ids) alle afgeronde taken op het bord. Geeft het aantal."""
    if ids is None:
        return c.execute("UPDATE takenbord SET gearchiveerd = now() WHERE status = 'afgerond' AND gearchiveerd IS NULL").rowcount
    return c.execute("UPDATE takenbord SET gearchiveerd = now() WHERE status = 'afgerond' AND gearchiveerd IS NULL AND id = ANY(%s)",
                     (list(ids),)).rowcount


@planner.taak("takenarchief", elke=dt.timedelta(hours=6))
def taak_takenarchief(c):
    """Wat al een maand afgerond is, gaat vanzelf van het bord naar het archief."""
    n = c.execute("""UPDATE takenbord SET gearchiveerd = now() WHERE status = 'afgerond' AND gearchiveerd IS NULL
                     AND coalesce(afgerond, bijgewerkt) < now() - make_interval(days => %s)""", (AFGEROND_DAGEN,)).rowcount
    return f"{n} afgeronde ta{'ken' if n != 1 else 'ak'} gearchiveerd" if n else "niets te archiveren"


@router.post("/taken/archiveren")
async def taken_archiveren(request: Request):
    """De hele kolom Afgerond naar het archief."""
    controleer_herkomst(request)

    def doe():
        with db.pool.connection() as c:
            return archiveren(c)
    n = await asyncio.to_thread(doe)
    return _terug("/taken", melding=f"{n} afgeronde ta{'ken' if n != 1 else 'ak'} naar het archief." if n else "Er was niets te archiveren.")


@router.post("/taken/{tid:int}/archief")
async def taak_archief(request: Request, tid: int):
    """Eén taak naar het archief (actie=in, alleen als hij afgerond is) of terug op het bord (actie=uit)."""
    controleer_herkomst(request)
    f = await request.form()
    terug = str(f.get("actie")) == "uit"

    def doe():
        with db.pool.connection() as c:
            t = c.execute("SELECT * FROM takenbord WHERE id = %s", (tid,)).fetchone()
            if not t:
                raise HTTPException(404)
            if terug:
                c.execute("UPDATE takenbord SET gearchiveerd = NULL WHERE id = %s", (tid,))
            else:
                archiveren(c, [tid])
            return t
    t = await asyncio.to_thread(doe)
    if terug:
        return _terug(f"/taken#taak-{tid}", melding=f"'{t['titel']}' staat weer op het bord, bij {STATUS_NAMEN[t['status']]}.")
    if t["status"] != "afgerond":
        return _terug("/taken", fout="Alleen afgeronde taken kunnen naar het archief.")
    return _terug("/taken#kolom-afgerond", melding=f"'{t['titel']}' staat in het archief.")


@router.get("/taken/archief", response_class=HTMLResponse)
def archief(request: Request, q: str = "", pagina: int = 1, melding: str = "", fout: str = ""):
    q = q.strip()[:100]
    pagina = max(1, pagina)
    zoek = f"%{q}%"
    with db.pool.connection() as c:
        rijen = c.execute("""SELECT t.*, b.onderwerp AS mail_onderwerp, """ + bijlagen.SUBQUERY + """ FROM takenbord t
                             LEFT JOIN post_berichten b ON b.id = t.bericht_id WHERE t.gearchiveerd IS NOT NULL AND (%s = '' OR t.titel ILIKE %s OR t.beschrijving ILIKE %s OR t.wacht_op ILIKE %s)
                             ORDER BY coalesce(t.afgerond, t.gearchiveerd) DESC, t.id DESC LIMIT %s OFFSET %s""",
                          (q, zoek, zoek, zoek, ARCHIEF_PER_PAGINA + 1, (pagina - 1) * ARCHIEF_PER_PAGINA)).fetchall()
        totaal = c.execute("SELECT count(*) AS n FROM takenbord WHERE gearchiveerd IS NOT NULL").fetchone()["n"]
    meer = len(rijen) > ARCHIEF_PER_PAGINA
    rijen = rijen[:ARCHIEF_PER_PAGINA]
    maanden = []
    for t in rijen:
        d = (t["afgerond"] or t["gearchiveerd"]).astimezone(config.TZ)
        sleutel = (d.year, d.month)
        if not maanden or maanden[-1][0] != sleutel:
            maanden.append((sleutel, []))
        maanden[-1][1].append(t)
    return templates.TemplateResponse("taken_archief.html", ctx(
        request, "taken", maanden=maanden, q=q, pagina=pagina, meer=meer, totaal=totaal, melding=melding, fout=fout,
        prio_namen=PRIO_NAMEN, afgerond_dagen=AFGEROND_DAGEN, MAANDEN=MAANDEN, tz=config.TZ))


MAANDEN = ("januari", "februari", "maart", "april", "mei", "juni", "juli", "augustus", "september", "oktober", "november", "december")


# ---------------------------------------------------------------- Noor

def _gesprek_adres(gid):
    return "/taken?praat=1" + (f"&g={gid}" if gid else "") + "#noor"


BESTAND_MAX = 15 * 1024 * 1024
BIJLAGE_MAX = 80_000  # tekens, alle bestanden samen (ruim 25 pagina's)
STANDAARD_VRAAG = "Haal mijn taken uit dit bestand en doe een voorstel."


def bestanden_lezen(bestanden_in):
    """[(naam, inhoud)] naar (bijlage voor Claude, regel voor op het scherm, foutmelding). Pure functie, op de extractie na."""
    delen, namen, fouten, ruimte = [], [], [], BIJLAGE_MAX
    for naam, inhoud in bestanden_in:
        laag = naam.lower()
        if laag.endswith(bestanden.NIET_LEESBAAR_MELDEN):
            fouten.append(f"{naam}: dit oude formaat kan ik niet lezen; sla het op als .docx, .xlsx, .pptx of PDF.")
            continue
        if not laag.endswith(bestanden.LEESBAAR):
            fouten.append(f"{naam}: dit soort bestand kan ik niet lezen (wel Word, PDF, Excel, PowerPoint, tekst, csv of e-mail).")
            continue
        if len(inhoud) > BESTAND_MAX:
            fouten.append(f"{naam}: groter dan 15 MB.")
            continue
        try:
            tekst = bestanden.tekst_uit(naam, inhoud).replace("\x00", "")
        except Exception:  # noqa: BLE001  (een kapot of beveiligd bestand)
            fouten.append(f"{naam}: dit bestand kon ik niet openen (beschadigd of met een wachtwoord?).")
            continue
        if not bestanden.heeft_tekst(tekst):
            fouten.append(f"{naam}: er staat geen leesbare tekst in (een scan of foto?).")
            continue
        if ruimte <= 0:
            fouten.append(f"{naam}: niet meegenomen, de andere bestanden zijn samen al groot genoeg.")
            continue
        stuk = tekst[:ruimte]
        ruimte -= len(stuk)
        delen.append(f'<bestand naam="{naam}">\n{stuk}' + ("\n[afgekapt: de rest van het bestand is niet meegenomen]" if len(stuk) < len(tekst) else "")
                     + "\n</bestand>")
        namen.append(naam + (" (alleen het begin)" if len(stuk) < len(tekst) else ""))
    return "\n\n".join(delen), ("📎 " + ", ".join(namen)) if namen else "", " ".join(fouten)


@router.post("/taken/gesprek/vraag")
async def noor_vraag(request: Request):
    controleer_herkomst(request)
    f = await request.form()
    vraag = str(f.get("vraag") or "").strip()
    gid = int(f.get("gesprek") or 0) or None
    ingestuurd = [(b.filename, await b.read(BESTAND_MAX + 1)) for b in f.getlist("bestand") if getattr(b, "filename", "")]
    bijlage, regel, fout = await asyncio.to_thread(bestanden_lezen, ingestuurd) if ingestuurd else ("", "", "")
    if ingestuurd and not bijlage:
        return _terug(_gesprek_adres(gid), fout=fout or "Er kwam geen tekst uit het bestand.")
    if bijlage and not vraag:
        vraag = STANDAARD_VRAAG
    if not vraag:
        return _terug(_gesprek_adres(gid))
    zichtbaar = vraag + (f"\n\n{regel}" if regel else "")
    with db.pool.connection() as c:
        if gid and not c.execute("SELECT 1 FROM gesprekken WHERE id = %s AND persona = 'noor'", (gid,)).fetchone():
            gid = None
        if not gid:
            titel = ("Taken uit " + regel[2:]) if bijlage and vraag == STANDAARD_VRAAG else " ".join(vraag.split())
            gid = c.execute("INSERT INTO gesprekken (persona, titel, kader) VALUES ('noor', %s, 'taken') RETURNING id",
                            (titel[:80],)).fetchone()["id"]
        c.execute("INSERT INTO gesprek_berichten (gesprek_id, rol, tekst, bijlage) VALUES (%s, 'user', %s, %s)",
                  (gid, zichtbaar, bijlage or None))
        c.execute("UPDATE gesprekken SET gearchiveerd = false WHERE id = %s", (gid,))

    def antwoorden():
        with db.pool.connection() as c:
            try:
                noor.antwoord(c, gid)
            except claude.ClaudeFout as e:
                c.execute("INSERT INTO gesprek_berichten (gesprek_id, rol, tekst) VALUES (%s, 'assistant', %s)",
                          (gid, f"(Ik kan nu niet antwoorden: {e})"))
    await asyncio.to_thread(antwoorden)
    return _terug(_gesprek_adres(gid), **({"fout": fout} if fout else {}))


@router.post("/taken/gesprek/nieuw")
async def noor_nieuw(request: Request):
    controleer_herkomst(request)
    return _terug("/taken?praat=1&g=0#noor")


def toepassen(c, v):
    """Een voorstel van Noor uitvoeren (na de klik). Geeft de uitslag in één zin."""
    g = noor.gegevens_terug(v["gegevens"])
    if v["soort"] == "nieuw":
        velden = {"titel": "", "beschrijving": "", "prio": "middel", "status": "nieuw", "wacht_op": "", "startdatum": None, "starttijd": None,
                  "einddatum": None, "eindtijd": None, "doel": ""} | g
        if velden["startdatum"] or velden["einddatum"]:
            velden["status"] = velden["status"] if velden["status"] != "nieuw" else "gepland"
        tid = nieuw(c, velden)
        agenda = agenda_bijwerken(c, tid)
        return tid, f"Taak '{velden['titel']}' staat bij {STATUS_NAMEN[velden['status']]}" + (f", {agenda}" if agenda else "") + "."
    t = c.execute("SELECT * FROM takenbord WHERE id = %s", (v["taak_id"],)).fetchone()
    if not t:
        return None, "Die taak bestaat niet meer."
    sets = ", ".join(f"{k} = %({k})s" for k in g)
    status = g.get("status", t["status"])
    c.execute(f"""UPDATE takenbord SET {sets + ', ' if sets else ''}bijgewerkt = now(),
                  afgerond = CASE WHEN %(_status)s = 'afgerond' THEN coalesce(afgerond, now()) END WHERE id = %(_id)s""",
              g | {"_status": status, "_id": t["id"]})
    agenda = agenda_bijwerken(c, t["id"])
    reeksen.na_afronden(c, t["id"])
    return t["id"], f"'{g.get('titel') or t['titel']}' bijgewerkt" + (f", {agenda}" if agenda else "") + "."


@router.post("/taken/voorstellen/{gid:int}/alle")
async def noor_alle_voorstellen(request: Request, gid: int):
    """Alle open voorstellen van dit gesprek in één keer uitvoeren (bijvoorbeeld de taken uit een bestand)."""
    controleer_herkomst(request)

    def doe():
        uitslagen = []
        with db.pool.connection() as c:
            for v in c.execute("SELECT * FROM taak_voorstellen WHERE gesprek_id = %s AND status = 'open' ORDER BY id", (gid,)).fetchall():
                tid, uitslag = toepassen(c, v)
                c.execute("UPDATE taak_voorstellen SET status = 'uitgevoerd', uitslag = %s, taak_id = coalesce(taak_id, %s) WHERE id = %s",
                          (uitslag[:500], tid, v["id"]))
                uitslagen.append(uitslag)
            if uitslagen:
                c.execute("INSERT INTO gesprek_berichten (gesprek_id, rol, tekst) VALUES (%s, 'assistant', %s)",
                          (gid, f"(Gedaan: {len(uitslagen)} voorstellen uitgevoerd.)"))
                c.execute("INSERT INTO logboek (persona, actie, details) VALUES ('noor', 'voorstellen uitgevoerd', %s)",
                          (json.dumps({"gesprek": gid, "aantal": len(uitslagen)}),))
        return uitslagen
    uitslagen = await asyncio.to_thread(doe)
    if not uitslagen:
        return _terug(_gesprek_adres(gid), fout="Er stonden geen open voorstellen meer.")
    return _terug(_gesprek_adres(gid), melding=f"{len(uitslagen)} voorstellen uitgevoerd: " + " ".join(uitslagen))


@router.post("/taken/voorstel/{vid:int}")
async def noor_voorstel(request: Request, vid: int):
    controleer_herkomst(request)
    f = await request.form()
    with db.pool.connection() as c:
        v = c.execute("SELECT * FROM taak_voorstellen WHERE id = %s AND status = 'open'", (vid,)).fetchone()
        if not v:
            return _terug("/taken?praat=1#noor", fout="Dit voorstel is al afgehandeld.")
        if f.get("actie") == "weg":
            c.execute("UPDATE taak_voorstellen SET status = 'afgewezen' WHERE id = %s", (vid,))
            return _terug(_gesprek_adres(v["gesprek_id"]))

    def doe():
        with db.pool.connection() as c:
            tid, uitslag = toepassen(c, v)
            c.execute("UPDATE taak_voorstellen SET status = 'uitgevoerd', uitslag = %s, taak_id = coalesce(taak_id, %s) WHERE id = %s",
                      (uitslag[:500], tid, vid))
            c.execute("INSERT INTO gesprek_berichten (gesprek_id, rol, tekst) VALUES (%s, 'assistant', %s)", (v["gesprek_id"], f"(Gedaan: {uitslag})"))
            c.execute("INSERT INTO logboek (persona, actie, details) VALUES ('noor', 'voorstel uitgevoerd', %s)",
                      (json.dumps({"soort": v["soort"], "taak": tid, "uitslag": uitslag[:200]}),))
            return uitslag
    uitslag = await asyncio.to_thread(doe)
    return _terug(_gesprek_adres(v["gesprek_id"]), melding=uitslag)


# ---------------------------------------------------------------- herhalende taken

@router.post("/taken/reeks/{rid}")
async def reeks_opslaan(request: Request, rid: str):
    """Een herhalende taak maken (rid 'nieuw') of wijzigen. De taken en afspraken voor de komende weken komen meteen."""
    controleer_herkomst(request)
    if rid != "nieuw" and not rid.isdigit():
        raise HTTPException(404)
    f = await request.form()
    vandaag = dt.datetime.now(config.TZ).date()
    velden, fout = reeksen.uit_formulier(f, vandaag)
    if fout:
        return _terug(f"/taken?reeks={rid}#reeks", fout=fout)

    def doe():
        with db.pool.connection() as c:
            if rid.isdigit() and not c.execute("SELECT 1 FROM takenreeksen WHERE id = %s", (int(rid),)).fetchone():
                raise HTTPException(404)
            return reeksen.opslaan(c, velden, int(rid) if rid.isdigit() else None, vandaag)
    nr, aantal = await asyncio.to_thread(doe)
    if velden["doorlopend"]:
        return _terug("/taken#reeksen", melding=f"Doorlopende taak '{velden['titel']}' {'gewijzigd' if rid.isdigit() else 'gemaakt'}: "
                      "er staat steeds één taak op het bord, de volgende komt als je hem afvinkt.")
    return _terug("/taken#reeksen", melding=f"Herhalende taak '{velden['titel']}' {'gewijzigd' if rid.isdigit() else 'gemaakt'}: "
                  f"{aantal} keer gepland voor de komende {reeksen.HORIZON_DAGEN // 7} weken, met een afspraak in je agenda.")


@router.post("/taken/reeks/{rid:int}/{actie}")
async def reeks_actie(request: Request, rid: int, actie: str):
    """Stoppen (vanaf vandaag, wat al was blijft) of helemaal verwijderen (ook alle open taken en hun afspraken)."""
    controleer_herkomst(request)
    if actie not in ("stop", "weg"):
        raise HTTPException(404)

    def doe():
        with db.pool.connection() as c:
            r = c.execute("SELECT * FROM takenreeksen WHERE id = %s", (rid,)).fetchone()
            if not r:
                raise HTTPException(404)
            if actie == "stop":
                return r, reeksen.stoppen(c, rid)
            n = reeksen.toekomst_weg(c, rid, dt.date.min)
            c.execute("DELETE FROM takenreeksen WHERE id = %s", (rid,))
            return r, n
    r, n = await asyncio.to_thread(doe)
    wat = "gestopt" if actie == "stop" else "verwijderd"
    return _terug("/taken#reeksen", melding=f"Herhalende taak '{r['titel']}' {wat}; {n} open taken (en hun afspraken) weggehaald.")
