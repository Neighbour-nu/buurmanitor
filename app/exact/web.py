"""De pagina Administratie en het koppelen met Exact. De stukken (aanleveren en boeken) staan in web_stukken."""
import asyncio
import datetime as dt
import secrets
import threading
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..clara import kluis
from ..kern import config, db, planner
from ..kern.web import controleer_herkomst, ctx, templates
from . import afletteren, api, bank as exact_bank, betalingen, btw, dashboard, ophalen, stukken

router = APIRouter()
INSTELLINGEN = "/administratie/instellingen"
MAX_EXCEL = 5 * 1024 * 1024


def _terug(_pad="/administratie", **melding):
    return RedirectResponse(_pad + ("?" + urlencode({k: v for k, v in melding.items() if v}) if melding else ""),
                            status_code=303)


def _op_achtergrond():
    """'Nu bijwerken': de planner-taak onder zijn eigen slot, zodat hij nooit dubbel draait."""
    threading.Thread(target=lambda: planner.draai(db.achtergrond, "administratie", forceer=True), daemon=True,
                     name="administratie-bijwerken").start()


def venster(vandaag=None):
    """De vorige twee maanden en de huidige maand: [(jaar, maand), ...] en de eerste dag daarvan."""
    vandaag = vandaag or dt.datetime.now(config.TZ).date()
    maanden = []
    for terug in (2, 1, 0):
        m = vandaag.month - terug
        j = vandaag.year
        while m < 1:
            m += 12
            j -= 1
        maanden.append((j, m))
    return maanden, dt.date(maanden[0][0], maanden[0][1], 1)


@router.get("/administratie", response_class=HTMLResponse)
def administratie(request: Request, jaar: int = 0, alles: int = 0, melding: str = "", fout: str = ""):
    """Het dashboard, met de btw-aangiften en open bankregels van de vorige twee maanden en de huidige maand. Met alles=1 het hele jaar."""
    maanden, start = venster()
    jaar = jaar or maanden[-1][0]
    with db.pool.connection() as c:
        k = api.koppeling(c)
        if alles:
            vergelijking = btw.vergelijking(c, jaar)
        else:
            per_jaar = {j: {r["maand"]: r for r in btw.vergelijking(c, j)} for j in sorted({j for j, _ in maanden})}
            vergelijking = [dict(per_jaar[j][m], jaar=j) for j, m in maanden if m in per_jaar[j]]
        laatst, nu = betalingen.periode(c)["laatst"], dt.datetime.now(config.TZ)
        pdfs = {(r["jaar"], r["maand"]) for r in c.execute("SELECT jaar, maand FROM adm_aangifte WHERE pdf IS NOT NULL")}
        for m in vergelijking:
            m["jaar"] = m.get("jaar") or jaar
            m["ingediend"], m["loopt"] = (m["jaar"], m["maand"]) <= laatst, (m["jaar"], m["maand"]) >= (nu.year, nu.month)
            m["pdf"] = (m["jaar"], m["maand"]) in pdfs
        bank_alle = ophalen.bank_open(c)
        bank = bank_alle if alles else [r for r in bank_alle if r["datum"] >= start]
        dagboeken = {s: g for s, g in btw.stam(c, "dagboek").items() if btw._int(g.get("Type")) in (12, 16)}  # pylint: disable=protected-access
        d = dashboard.scherm(c)
    return templates.TemplateResponse(request, "administratie.html", ctx(
        request, "administratie", d=d, geld=dashboard.bedrag, k=k, jaar=jaar, alles=alles, start=start, vergelijking=vergelijking, bank=bank[:60], bank_aantal=len(bank),
        bank_ouder=len(bank_alle) - len(bank), dagboeken=dagboeken, melding=melding, fout=fout))


@router.get(INSTELLINGEN, response_class=HTMLResponse)
def instellingen(request: Request, melding: str = "", fout: str = ""):
    """De koppelingen, het ophalen, en hoe leveranciers en btw-codes herkend worden."""
    maanden, start = venster()
    jaar, vandaag = maanden[-1][0], dt.datetime.now(config.TZ).date()
    with db.pool.connection() as c:
        k = api.koppeling(c)
        taak = c.execute("SELECT laatst, resultaat, fout, bezig_sinds FROM taken WHERE naam = 'administratie'").fetchone()
        tellers = c.execute("""SELECT (SELECT count(*) FROM exact_regels WHERE regel > 0 AND datum >= %(start)s) AS regels,
                                      (SELECT max(datum) FROM exact_regels WHERE datum <= %(vandaag)s) AS laatste_boeking,
                                      (SELECT count(*) FROM exact_stam WHERE soort = 'relatie') AS relaties,
                                      (SELECT count(*) FROM exact_stam WHERE soort = 'rekening') AS rekeningen,
                                      (SELECT count(*) FROM mollie_items WHERE soort = 'betaling' AND moment >= %(start)s) AS mollie_betalingen,
                                      (SELECT count(*) FROM mollie_items WHERE soort = 'uitbetaling' AND moment >= %(start)s) AS mollie_uitbetalingen,
                                      (SELECT max(moment) FROM mollie_items) AS mollie_laatst""", {"start": start, "vandaag": vandaag}).fetchone()
        return templates.TemplateResponse(request, "administratie_instellingen.html", ctx(
            request, "administratie", bankstand=exact_bank.stand(c), aflet=afletteren.stand(c), k=k, taak=taak, t=tellers, jaar=jaar, start=start, raar=dashboard.rare_datums(c, vandaag),
            leveranciers=btw.leveranciers(c, jaar), codes=btw.codes_overzicht(c), ingesteld=api.ingesteld(), kluis_actief=kluis.actief(),
            mollie=bool(config.MOLLIE_TOKEN), terugadres=api.terugadres(), rubrieken=btw.RUBRIEKEN + ["5b"], melding=melding, fout=fout))


@router.get("/administratie/btw/{jaar}/{maand}", response_class=HTMLResponse)
def btw_maand(request: Request, jaar: int, maand: int):
    """Alle regels van één maand met hun rubriek."""
    if not 1 <= maand <= 12:
        raise HTTPException(404)
    with db.pool.connection() as c:
        regels = btw.regels_maand(c, jaar, maand)
    totalen = {}
    for r in regels:
        t = totalen.setdefault(r["rubriek"], {"grondslag": btw.NUL, "btw": btw.NUL, "aantal": 0})
        t["grondslag"] += r["grondslag"]
        t["btw"] += r["btw"]
        t["aantal"] += 1
    return templates.TemplateResponse(request, "administratie_btw_maand.html", ctx(
        request, "administratie", jaar=jaar, maand=maand, regels=regels, totalen=totalen,
        maandnaam=btw.MAANDNAMEN[maand - 1]))


@router.post("/exact/koppelen")
async def koppelen(request: Request):
    controleer_herkomst(request)
    if not kluis.actief():
        return _terug(INSTELLINGEN, fout="Er is nog geen kluissleutel. Draai op de server: bash ~/buurmanitor/app/deploy/clara.sh")
    if not api.ingesteld():
        return _terug(INSTELLINGEN, fout="De client-ID en het client secret van Exact staan nog niet op de server. "
                           "Draai: bash ~/buurmanitor/app/deploy/administratie.sh")
    staat = secrets.token_urlsafe(24)
    with db.pool.connection() as c:
        c.execute("DELETE FROM oauth_staat WHERE aangemaakt < now() - interval '1 hour'")
        c.execute("INSERT INTO oauth_staat (staat, soort) VALUES (%s, 'exact')", (staat,))
    return RedirectResponse(api.auth_url(staat), status_code=303)


@router.get("/exact/terug")
async def terug(code: str = "", state: str = "", error: str = "", error_description: str = ""):
    with db.pool.connection() as c:
        geldig = c.execute("""DELETE FROM oauth_staat WHERE staat = %s AND soort = 'exact'
                              AND aangemaakt > now() - interval '20 minutes' RETURNING 1""", (state or "",)).fetchone()
    if error:
        return _terug(INSTELLINGEN, fout=f"Koppelen met Exact is niet gelukt: {(error_description or error)[:300]}")
    if not geldig or not code:
        return _terug(INSTELLINGEN, fout="Dit koppelverzoek is verlopen of onbekend. Klik opnieuw op 'Koppelen met Exact'.")
    try:
        tokens = await asyncio.to_thread(api.code_inwisselen, code)
        with db.pool.connection() as c:
            api.bewaar(c, tokens)
            d, naam = await asyncio.to_thread(ophalen.divisie_kiezen, c)
    except (api.ExactFout, kluis.KluisFout) as e:
        return _terug(INSTELLINGEN, fout=str(e))
    _op_achtergrond()
    return _terug(INSTELLINGEN, melding=f"Gekoppeld met Exact, administratie {d}{' (' + naam + ')' if naam else ''}. "
                          "Buurmanitor haalt nu alles op; de eerste keer duurt dat een paar minuten.")


@router.post("/exact/ontkoppelen")
async def ontkoppelen(request: Request):
    controleer_herkomst(request)
    with db.pool.connection() as c:
        c.execute("DELETE FROM exact_koppeling")
    return _terug(INSTELLINGEN, melding="De koppeling met Exact is verwijderd uit Buurmanitor. Opgehaalde gegevens blijven staan. "
                          "Trek de toegang ook in bij Exact (Import/Export > Appmachtigingen) als je wilt.")


@router.post("/administratie/bijwerken")
async def bijwerken(request: Request):
    controleer_herkomst(request)
    _op_achtergrond()
    return _terug(INSTELLINGEN, melding="Buurmanitor haalt nu op uit Exact en Mollie. Ververs de pagina over een minuut.")


@router.post("/administratie/bank-ophalen")
async def bank_ophalen(request: Request):
    """Opent Exact, waar Martijn zelf op Ophalen klikt, en kijkt daarna elke minuut of de betalingen er zijn."""
    controleer_herkomst(request)
    with db.pool.connection() as c:
        k = api.koppeling(c)
    if not (k and k["divisie"]):
        return _terug(INSTELLINGEN, fout="Koppel eerst met Exact.")
    exact_bank.meekijken()
    return RedirectResponse(exact_bank.exact_adres(k["divisie"]), status_code=303)


@router.post("/administratie/proef-afletteren")
async def proef_afletteren(request: Request):
    """Alleen lezen: komt Buurmanitor bij de afgeletterde sets (MatchSets) in Exact?"""
    controleer_herkomst(request)

    def doe():
        with db.pool.connection() as c:
            return afletteren.proef(c)
    await asyncio.to_thread(doe)
    return RedirectResponse(f"{INSTELLINGEN}#afletteren", status_code=303)


@router.post("/administratie/petra")
async def petra_uploaden(request: Request):
    controleer_herkomst(request)
    f = await request.form()
    bestand = f.get("bestand")
    try:
        jaar = int(f.get("jaar") or dt.datetime.now(config.TZ).date().year)
    except ValueError:
        jaar = dt.datetime.now(config.TZ).date().year
    if not bestand or not getattr(bestand, "filename", ""):
        return _terug(fout="Kies Petra's Excel-bestand.")
    inhoud = await bestand.read()
    if len(inhoud) > MAX_EXCEL:
        return _terug(fout="Dat bestand is te groot voor een btw-overzicht.")
    try:
        cijfers = await asyncio.to_thread(btw.lees_petra, inhoud)
    except Exception as e:  # noqa: BLE001 (een kapot of ander bestand: netjes melden)
        return _terug(fout=f"Dit bestand kan ik niet lezen als btw-overzicht: {str(e)[:200]}")
    if not cijfers:
        return _terug(fout="In dit bestand staan geen cijfers per maand.")
    with db.pool.connection() as c:
        btw.bewaar_petra(c, jaar, cijfers, bestand.filename)
    return RedirectResponse(f"/administratie?{urlencode({'jaar': jaar, 'alles': 1, 'melding': f'Petra’s cijfers van {len(cijfers)} maanden ingelezen.'})}#btw",
                            status_code=303)


@router.post("/administratie/btwcode")
async def btwcode(request: Request):
    controleer_herkomst(request)
    f = await request.form()
    code, rubriek = str(f.get("code", "")).strip()[:20], str(f.get("rubriek", "")).strip().lower()
    if not code:
        raise HTTPException(400)
    with db.pool.connection() as c:
        if rubriek in btw.RUBRIEKEN or rubriek == "5b":
            c.execute("""INSERT INTO exact_btw_rubriek (btw_code, rubriek) VALUES (%s, %s)
                         ON CONFLICT (btw_code) DO UPDATE SET rubriek = EXCLUDED.rubriek""", (code, rubriek))
        else:
            c.execute("DELETE FROM exact_btw_rubriek WHERE btw_code = %s", (code,))
    return RedirectResponse(f"{INSTELLINGEN}?melding=" + f"Rubriek voor btw-code {code} bijgewerkt.".replace(" ", "+") + "#codes",
                            status_code=303)
