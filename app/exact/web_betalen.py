"""Het betaalscherm van een inkoopfactuur: QR-code voor de bankapp en de losse gegevens om te kopiëren."""
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..kern import db
from ..kern.web import controleer_herkomst, ctx, templates
from . import betalen, stukken, taken

router = APIRouter(prefix="/administratie/stuk/{sid}/betalen")


@router.get("", response_class=HTMLResponse)
def scherm(request: Request, sid: int):
    with db.pool.connection() as c:
        s = stukken.haal(c, sid)
        if not s or not s["gelezen"]:
            raise HTTPException(404)
        b = betalen.scherm(c, sid)
    r = templates.TemplateResponse(request, "administratie_betalen.html", ctx(request, "administratie", s=s, b=b))
    r.headers["Cache-Control"] = "no-store"
    return r


@router.post("")
async def gemeld(request: Request, sid: int):
    controleer_herkomst(request)
    gedaan = (await request.form()).get("gedaan") == "1"
    with db.pool.connection() as c:
        if not stukken.haal(c, sid):
            raise HTTPException(404)
        betalen.meld(c, sid, gedaan)
        if not gedaan:
            taken.heropen(c, sid)
    taken.op_achtergrond()
    return RedirectResponse(f"/administratie/stuk/{sid}", status_code=303)
