"""Het scherm 'Privégebruik auto's': de gegevens voor vak 1d in de aangifte over december."""
import datetime as dt
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..kern import config, db
from ..kern.web import controleer_herkomst, ctx, templates
from . import aangifte, autos
from .web_aangifte import bedrag

router = APIRouter(prefix="/administratie/autos")


def _controleer(jaar):
    if not 2000 <= jaar <= 2100:
        raise HTTPException(404)


@router.get("")
def dit_jaar():
    """In januari gaat het nog om het jaar ervoor: de aangifte over december."""
    nu = dt.datetime.now(config.TZ)
    return RedirectResponse(f"/administratie/autos/{nu.year - (nu.month == 1)}", status_code=303)


@router.get("/{jaar}", response_class=HTMLResponse)
def scherm(request: Request, jaar: int, melding: str = "", fout: str = ""):
    _controleer(jaar)
    with db.pool.connection() as c:
        a = autos.scherm(c, jaar)
    return templates.TemplateResponse(request, "administratie_autos.html", ctx(
        request, "administratie", a=a, melding=melding, fout=fout, soorten=autos.SOORTEN, manieren=autos.MANIEREN))


async def _doe(request, jaar, actie, melding, naar=""):
    controleer_herkomst(request)
    _controleer(jaar)
    f = await request.form()
    try:
        with db.pool.connection() as c:
            tekst = actie(c, f)
        q = {"melding": melding or tekst}
    except aangifte.AangifteFout as e:
        q, naar = {"fout": str(e)}, ""
    return RedirectResponse((naar or f"/administratie/autos/{jaar}") + "?" + urlencode(q), status_code=303)


def _datum(tekst):
    try:
        return dt.date.fromisoformat(str(tekst)) if tekst else None
    except ValueError:
        raise aangifte.AangifteFout(f"'{tekst}' is geen datum.") from None


def _km(tekst):
    t = str(tekst or "").replace(".", "").replace(" ", "")
    if not t:
        return None
    if not t.isdecimal() or len(t) > 7:
        raise aangifte.AangifteFout(f"'{tekst}' is geen aantal kilometers.")
    return int(t)


def _velden(f):
    def leeg_of(naam):
        return bedrag(f.get(naam)) if str(f.get(naam) or "").strip() else None
    return {"naam": str(f.get("naam") or "").strip()[:80], "bestuurder": str(f.get("bestuurder") or "").strip()[:80], "waarde": leeg_of("waarde"),
            "soort": str(f.get("soort") or ""), "btw_aanschaf": bedrag(f.get("btw_aanschaf")), "van": _datum(f.get("van")), "tot": _datum(f.get("tot")),
            "manier": str(f.get("manier") or ""), "km_totaal": _km(f.get("km_totaal")), "km_prive": _km(f.get("km_prive")),
            "btw_kosten": leeg_of("btw_kosten"), "bijdrage": bedrag(f.get("bijdrage"))}


@router.post("/{jaar}/nieuw")
async def nieuw(request: Request, jaar: int):
    return await _doe(request, jaar, lambda c, f: autos.nieuw(c, f.get("kenteken")), "")


@router.post("/{jaar}/meenemen")
async def meenemen(request: Request, jaar: int):
    return await _doe(request, jaar, lambda c, f: f"€ {autos.meenemen(c, jaar)} staat nu bij 1d in de aangifte.", "", f"/administratie/aangifte/{jaar}/12")


@router.post("/{jaar}/{auto_id}")
async def bewaar(request: Request, jaar: int, auto_id: int):
    return await _doe(request, jaar, lambda c, f: autos.bewaar(c, jaar, auto_id, _velden(f)), "Opgeslagen.")


@router.post("/{jaar}/{auto_id}/weg")
async def weg(request: Request, jaar: int, auto_id: int):
    return await _doe(request, jaar, lambda c, f: autos.weg(c, auto_id), "Weggehaald.")
