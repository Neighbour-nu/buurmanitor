"""Suggesties van de adviseur: elke dag een paar korte ideeën voor nieuwe content (artikel, bericht, video, podcast).

- Elke ochtend (vanaf 07.00, als het maandbudget het toelaat) maakt de adviseur vijf suggesties. Op Vandaag kan het
  ook met de hand ('Nieuwe suggesties').
- Martijn geeft per suggestie aan of hij hem interessant vindt (👍) of niet (👎, met eventueel een reden). Dat oordeel
  gaat mee in de opdracht voor de volgende suggesties: zo leert de adviseur wat hij wil.
- Een interessante suggestie blijft staan tot Martijn hem afvinkt. Een artikel werk je uit bij Artikelen (het idee staat
  dan al klaar); een bericht, video of podcast bespreek je verder met de adviseur.
"""
import datetime as dt
import threading
import traceback
from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from ..kern import planner
from . import claude_api, opmaak
from .adviseur import ROL, _blok, _content, _json_of_reparatie, _lijst, _markt, doelen
from .main import controleer_herkomst, q, q1

router = APIRouter()

MIGRATIES = [
    """CREATE TABLE IF NOT EXISTS advies_suggestie_rondes (
        id serial PRIMARY KEY, aangemaakt timestamptz NOT NULL DEFAULT now(), bijgewerkt timestamptz NOT NULL DEFAULT now(),
        automatisch boolean NOT NULL DEFAULT false, status text NOT NULL DEFAULT 'bezig', fout text,
        tokens_in int NOT NULL DEFAULT 0, tokens_out int NOT NULL DEFAULT 0, zoekopdrachten int NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS advies_suggesties (
        id serial PRIMARY KEY, ronde_id int, aangemaakt timestamptz NOT NULL DEFAULT now(),
        soort text NOT NULL DEFAULT 'artikel', titel text NOT NULL, idee text, waarom text, kanaal text,
        oordeel text CHECK (oordeel IN ('ja', 'nee')), reden text, beoordeeld timestamptz, klaar timestamptz)""",
    "CREATE INDEX IF NOT EXISTS advies_suggesties_aangemaakt ON advies_suggesties (aangemaakt DESC)",
]

SOORTEN = {"artikel": ("📝", "Artikel"), "bericht": ("💬", "Bericht"), "video": ("🎬", "Video"), "podcast": ("🎙️", "Podcast")}
AANTAL = 5
VERS = dt.timedelta(days=7)  # onbeoordeelde suggesties blijven een week staan

OPDRACHT = ROL + """

Je opdracht nu: geef """ + str(AANTAL) + """ korte suggesties voor nieuwe content die Martijn de komende dagen kan maken. Een mix van soorten:
- artikel: een eigen stuk voor zerohero.one (keepersverhaal, analyse, portret, uitleg)
- bericht: een post voor LinkedIn, Instagram of de nieuwsbrief
- video: een YouTube-video of korte video (Keepersjournaal, Reel, Short)
- podcast: een onderwerp of gast voor een aflevering van de Keepersjournaal-podcast

Werk zo:
- Haak aan bij de actualiteit: de nieuwssignalen hieronder en wat je zelf op het web vindt over de komende dagen en weken
  (wedstrijden en toernooien in alle keeperssporten, jubilea, prijzen, discussies in het vak). Sportoverstijgend is het
  onderscheidend vermogen: niet alleen voetbal.
- Het moet bijdragen aan het doel (autoriteit in het keepersvak; lezingen, kaarten voor het congres, boeken, abonnees).
- Kijk naar het oordeel van Martijn over eerdere suggesties: doe meer van wat hij interessant vond en vermijd wat hij
  afwees (let op zijn redenen). Herhaal geen eerdere suggestie en niets wat hij al maakte.
- Kort en concreet: een titel van hooguit 80 tekens, een idee van een of twee zinnen, en waarom nu in één zin.
- Schrijf tijdens het zoeken geen tussentekst: je enige uitvoer is het JSON-object.

Antwoord met alleen één JSON-object, zonder tekst ervoor of erna, en zonder dubbele aanhalingstekens binnen teksten:
{"suggesties": [{"soort": "artikel|bericht|video|podcast", "titel": "...", "idee": "...", "waarom": "waarom nu, met datum of aanleiding", "kanaal": "bijvoorbeeld zerohero.one, LinkedIn, YouTube"}]}"""


def _schoon(t, n):
    return opmaak.zonder_streepjes(str(t or "")).strip()[:n]


def feedback_tekst():
    """Het oordeel van Martijn over eerdere suggesties, voor in de opdracht."""
    rijen = q("""SELECT soort, titel, oordeel, reden FROM advies_suggesties WHERE oordeel IS NOT NULL
                 ORDER BY beoordeeld DESC LIMIT 40""")
    eerder = q("""SELECT soort, titel FROM advies_suggesties WHERE aangemaakt > now() - interval '30 days' AND oordeel IS NULL
                  ORDER BY id DESC LIMIT 40""")
    delen = []
    if rijen:
        delen.append("Wat Martijn van eerdere suggesties vond:\n" + "\n".join(
            f"- {'interessant' if r['oordeel'] == 'ja' else 'niet interessant'}: [{r['soort']}] {r['titel']}"
            + (f" (reden: {r['reden']})" if r["reden"] else "") for r in rijen))
    if eerder:
        delen.append("Eerder voorgesteld (nog niet beoordeeld, niet herhalen):\n" + "\n".join(f"- [{r['soort']}] {r['titel']}" for r in eerder))
    return "\n\n".join(delen) or "(nog geen oordelen over eerdere suggesties)"


def lees(o):
    """De suggesties uit het antwoord, opgeschoond. Pure functie (op de streepjesfilter na)."""
    uit = []
    for s in _lijst((o or {}).get("suggesties")):
        if not isinstance(s, dict) or not str(s.get("titel") or "").strip():
            continue
        soort = str(s.get("soort") or "artikel").lower().strip()
        uit.append({"soort": soort if soort in SOORTEN else "artikel", "titel": _schoon(s.get("titel"), 120),
                    "idee": _schoon(s.get("idee"), 600), "waarom": _schoon(s.get("waarom"), 300), "kanaal": _schoon(s.get("kanaal"), 60)})
    return uit[:AANTAL + 2]


def _werk(rid):
    try:
        vandaag = dt.date.today()
        user = (f"Vandaag is het {vandaag.strftime('%d-%m-%Y')}.\n\n<doelen>\n{doelen()}\n</doelen>\n\n"
                f"<feedback>\n{feedback_tekst()}\n</feedback>\n\n<gegevens>\n"
                + _blok("Content gemaakt in de cockpit", _content) + "\n\n"
                + _blok("Nieuwssignalen uit de inbox", _markt) + "\n</gegevens>")
        tekst, usage, _bronnen = claude_api.gesprek(OPDRACHT, [{"role": "user", "content": user}], max_tokens=8000, zoeken=3,
                                                    timeout=600, inspanning="low")
        bekend = {r["t"] for r in q("SELECT lower(titel) AS t FROM advies_suggesties WHERE aangemaakt > now() - interval '60 days'")}
        alle = lees(_json_of_reparatie(tekst, "suggesties"))
        suggesties = [s for s in alle if s["titel"].lower() not in bekend]  # geen herhaling, ook als de adviseur het toch doet
        if not alle:
            raise ValueError("geen bruikbare suggesties in het antwoord")
        for s in suggesties:
            q("""INSERT INTO advies_suggesties (ronde_id, soort, titel, idee, waarom, kanaal) VALUES (%s, %s, %s, %s, %s, %s) RETURNING 1""",
              (rid, s["soort"], s["titel"], s["idee"] or None, s["waarom"] or None, s["kanaal"] or None))
        q("""UPDATE advies_suggestie_rondes SET status = 'klaar', fout = NULL, bijgewerkt = now(), tokens_in = %s, tokens_out = %s,
             zoekopdrachten = %s WHERE id = %s RETURNING 1""",
          (usage.get("input_tokens", 0), usage.get("output_tokens", 0), usage.get("zoekopdrachten", 0), rid))
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        q("UPDATE advies_suggestie_rondes SET status = 'fout', fout = %s, bijgewerkt = now() WHERE id = %s RETURNING 1", (str(e)[:400], rid))


def start(automatisch=False, achtergrond=True):
    """Een nieuwe ronde suggesties (niet als er al een bezig is). Geeft het id van de ronde."""
    bezig = q1("SELECT id FROM advies_suggestie_rondes WHERE status = 'bezig' AND bijgewerkt > now() - interval '10 minutes' ORDER BY id DESC LIMIT 1")
    if bezig:
        return bezig["id"]
    rid = q1("INSERT INTO advies_suggestie_rondes (automatisch) VALUES (%s) RETURNING id", (automatisch,))["id"]
    if achtergrond:
        threading.Thread(target=_werk, args=(rid,), name="suggesties", daemon=True).start()
    else:
        _werk(rid)
    return rid


@planner.taak("doellijn_suggesties", elke=dt.timedelta(minutes=30))
def taak_suggesties(c):  # pylint: disable=unused-argument
    from . import rekening  # pylint: disable=import-outside-toplevel
    nu = dt.datetime.now().astimezone()
    if nu.hour < 7 or not claude_api.actief() or not rekening.automatisch_toegestaan(q):
        return "niet nu"
    if q1("SELECT 1 AS x FROM advies_suggestie_rondes WHERE aangemaakt::date = current_date AND status <> 'fout'"):
        return "vandaag al gedaan"
    start(automatisch=True, achtergrond=False)
    return "suggesties gemaakt"


def voor_vandaag():
    """Voor op Vandaag: de nieuwe (nog niet beoordeelde) suggesties, de interessante die nog open staan, en de stand."""
    nieuw = q("""SELECT * FROM advies_suggesties WHERE oordeel IS NULL AND klaar IS NULL AND aangemaakt > now() - %s
                 ORDER BY id DESC LIMIT 12""", (VERS,))
    bewaard = q("SELECT * FROM advies_suggesties WHERE oordeel = 'ja' AND klaar IS NULL ORDER BY beoordeeld DESC LIMIT 20")
    ronde = q1("SELECT * FROM advies_suggestie_rondes ORDER BY id DESC LIMIT 1")
    if ronde and ronde["status"] == "bezig" and (dt.datetime.now(dt.timezone.utc) - ronde["bijgewerkt"]).total_seconds() > 900:
        ronde = dict(ronde, status="fout", fout="Geen antwoord binnen een kwartier.")
    return {"nieuw": nieuw, "bewaard": bewaard, "ronde": ronde, "soorten": SOORTEN, "actief": claude_api.actief()}


def uitwerken_link(s):
    """Waar je een suggestie uitwerkt: een artikel bij Artikelen (idee staat klaar), de rest in gesprek met de adviseur."""
    if s["soort"] == "artikel":
        return "/artikelen?" + urlencode({"idee_titel": s["titel"], "idee": f"{s['titel']}\n\n{s.get('idee') or ''}",
                                          "idee_aanwijzing": f"Suggestie van de adviseur. Waarom nu: {s.get('waarom') or ''}"}) + "#idee"
    return f"/suggestie/{s['id']}/bespreek"


@router.post("/suggesties/nieuw")
def nieuw(request: Request):
    controleer_herkomst(request)
    start()
    return RedirectResponse("/#suggesties", status_code=303)


@router.post("/suggestie/{sid}/oordeel")
def oordeel(request: Request, sid: int, oordeel: str = Form(...), reden: str = Form("")):
    """👍 interessant of 👎 niet interessant (met eventueel een reden). Het oordeel leert de adviseur wat Martijn wil."""
    controleer_herkomst(request)
    if oordeel not in ("ja", "nee"):
        raise HTTPException(400)
    r = q1("UPDATE advies_suggesties SET oordeel = %s, reden = %s, beoordeeld = now() WHERE id = %s RETURNING id",
           (oordeel, _schoon(reden, 300) or None, sid))
    if not r:
        raise HTTPException(404)
    return RedirectResponse("/#suggesties", status_code=303)


@router.post("/suggestie/{sid}/klaar")
def klaar(request: Request, sid: int):
    """Een interessante suggestie afvinken (gemaakt, of toch niet): weg van Vandaag, het oordeel blijft."""
    controleer_herkomst(request)
    if not q1("UPDATE advies_suggesties SET klaar = now() WHERE id = %s RETURNING id", (sid,)):
        raise HTTPException(404)
    return RedirectResponse("/#suggesties", status_code=303)


@router.post("/suggestie/{sid}/bespreek")
def bespreek(request: Request, sid: int):
    """Een suggestie verder uitwerken met de adviseur (bericht, video, podcast)."""
    controleer_herkomst(request)
    s = q1("SELECT * FROM advies_suggesties WHERE id = %s", (sid,))
    if not s:
        raise HTTPException(404)
    from .adviseur import nieuw_gesprek  # pylint: disable=import-outside-toplevel
    soort = SOORTEN.get(s["soort"], ("", s["soort"]))[1].lower()
    vraag = (f"Je stelde dit voor als {soort}: '{s['titel']}'. {s['idee'] or ''} Waarom nu: {s['waarom'] or ''}\n\n"
             f"Help me dit uit te werken: hoe pak ik het aan, wat is de opbouw, en wat heb ik nodig?")
    gid = nieuw_gesprek(vraag, titel=s["titel"][:80])
    return RedirectResponse(f"/adviseur/gesprek/{gid}", status_code=303)

