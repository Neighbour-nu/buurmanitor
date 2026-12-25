"""Het scherm Lonen: loonstroken inlezen en de nettolonen overmaken met een QR-code."""
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..clara import kluis
from ..kern import db
from ..kern.web import controleer_herkomst, ctx, templates
from . import aangifte, bank, lonen, stukken
from .web_aangifte import bedrag

router = APIRouter(prefix="/administratie/lonen")


def _naar(**melding):
    q = urlencode({k: v for k, v in melding.items() if v})
    return RedirectResponse("/administratie/lonen" + (f"?{q}" if q else ""), status_code=303)


def _toon(request, sjabloon, **kw):
    r = templates.TemplateResponse(request, sjabloon, ctx(request, "administratie", **kw))
    r.headers["Cache-Control"] = "no-store"
    return r


@router.get("", response_class=HTMLResponse)
def overzicht(request: Request, melding: str = "", fout: str = ""):
    with db.pool.connection() as c:
        try:
            personen = lonen.personen(c)
        except kluis.KluisFout as e:
            personen, fout = [], fout or str(e)
        rijen, voorschot, bankstand = lonen.lijst(c), lonen.voorschotten(c), bank.stand(c)
    te_doen = [r for r in rijen if not r["klaar"]]
    return _toon(request, "administratie_lonen.html", te_doen=te_doen, klaar=[r for r in rijen if r["klaar"]][:24], personen=personen, bankstand=bankstand,
                 voorschot=voorschot, totaal=sum(r["bedrag"] for r in te_doen), melding=melding, fout=fout)


@router.post("")
async def uploaden(request: Request):
    controleer_herkomst(request)
    bestanden = [b for b in (await request.form()).getlist("bestanden") if getattr(b, "filename", "")][:12]
    if not bestanden:
        return _naar(fout="Kies eerst een loonstrook.")
    goed, fouten = [], []
    with db.pool.connection() as c:
        for b in bestanden:
            data = await b.read()
            try:
                if len(data) > stukken.MAX_GROOTTE:
                    raise lonen.LoonFout("Dit bestand is te groot.")
                goed.append(lonen.verwerk(c, data))
            except lonen.LoonFout as e:
                fouten.append(str(e))
    return _naar(melding=" ".join(goed).strip(), fout=" ".join(fouten))


async def _doe(request, actie, melding):
    controleer_herkomst(request)
    f = await request.form()
    try:
        with db.pool.connection() as c:
            actie(c, f)
    except (lonen.LoonFout, aangifte.AangifteFout, kluis.KluisFout) as e:
        return _naar(fout=str(e))
    return _naar(melding=melding)


@router.post("/persoon/{nummer}")
async def persoon(request: Request, nummer: int):
    return await _doe(request, lambda c, f: lonen.bewaar_persoon(c, nummer, str(f.get("rekening_naam") or ""), str(f.get("iban") or ""), str(f.get("kort") or "")),
                      "Opgeslagen.")


@router.post("/voorschot-geregeld")
async def voorschot_geregeld(request: Request):
    return await _doe(request, lambda c, f: lonen.voorschot_geregeld(c), "Genoteerd.")


@router.post("/{loon_id}/verreken")
async def verreken(request: Request, loon_id: int):
    return await _doe(request, lambda c, f: lonen.verreken(c, loon_id, bedrag(f.get("bedrag"))), "Aangepast.")


@router.post("/{loon_id}/weg")
async def weg(request: Request, loon_id: int):
    return await _doe(request, lambda c, f: lonen.weg(c, loon_id), "Weggehaald.")


@router.get("/{loon_id}/betalen", response_class=HTMLResponse)
def betalen(request: Request, loon_id: int):
    with db.pool.connection() as c:
        try:
            b = lonen.scherm(c, loon_id)
        except kluis.KluisFout as e:
            return _naar(fout=str(e))
    if not b:
        raise HTTPException(404)
    return _toon(request, "administratie_betalen.html", s=b["r"], b=b, titel=f"Loon {b['r']['maandnaam']}: {b['r']['naam']}", terug_adres="/administratie/lonen",
                 terug_tekst="Terug naar lonen", meld_adres=f"/administratie/lonen/{loon_id}/betalen")


@router.post("/{loon_id}/betalen")
async def gemeld(request: Request, loon_id: int):
    return await _doe(request, lambda c, f: lonen.meld(c, loon_id, f.get("gedaan") == "1"), "Genoteerd.")
