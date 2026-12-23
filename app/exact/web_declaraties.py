"""Het scherm Declaraties: bonnen aanleveren die privé betaald zijn, per maand boeken en zien wat er nog overgemaakt moet worden."""
import asyncio
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..kern import db
from ..kern.web import controleer_herkomst, ctx, templates
from . import api, declaratie, stukken, uitlezen, verwerken
from . import voorstel as vs

router = APIRouter()
PAD = "/administratie/declaraties"
MAX_BESTANDEN = 30


def _naar(pad=PAD, **melding):
    q = urlencode({k: v for k, v in melding.items() if v})
    return RedirectResponse(pad + (f"?{q}" if q else ""), status_code=303)


@router.get(PAD, response_class=HTMLResponse)
def scherm(request: Request, melding: str = "", fout: str = ""):
    with db.pool.connection() as c:
        gg = vs.Gegevens(c)
        rel = declaratie.relatie(c, gg)
        maanden, eerdere = declaratie.open_(c, gg), declaratie.eerdere(c)
        links = api.boeking_links(c, [d["boekstuk"] for d in eerdere if d["boekstuk"]], {d["boekstuk"]: d["entry"] for d in eerdere if d["boekstuk"] and d["entry"]})
        relaties = sorted(({"id": k, "naam": i.get("Name") or "", "code": str(i.get("Code") or "").strip()} for k, i in gg.relaties.items()
                           if "buurman" in (i.get("Name") or "").casefold()), key=lambda r: r["naam"])
    return templates.TemplateResponse(request, "administratie_declaraties.html", ctx(
        request, "administratie", rel=rel, relaties=relaties, maanden=maanden, eerdere=eerdere, links=links, status=stukken.STATUS,
        standaard_naam=declaratie.STANDAARD_NAAM, melding=melding, fout=fout))


@router.post(PAD)
async def uploaden(request: Request):
    controleer_herkomst(request)
    f = await request.form()
    bestanden = [b for b in f.getlist("bestanden") if getattr(b, "filename", "")][:MAX_BESTANDEN]
    if not bestanden:
        return _naar(fout="Kies een of meer bonnen.")
    notitie, nieuw, al, fouten = str(f.get("notitie") or "")[:300], 0, 0, []
    with db.pool.connection() as c:
        for b in bestanden:
            try:
                sid, is_nieuw = stukken.toevoegen(c, "upload", b.filename, b.content_type or "", await b.read(), ref=f"upload:{b.filename}", notitie=notitie)
            except stukken.StukFout as e:
                fouten.append(str(e))
                continue
            if not verwerken.zet_prive(c, sid, True, "scherm"):
                fouten.append(f"{b.filename} is al geboekt, of hoort bij een betaling van de zakelijke rekening (stuk {sid}).")
                continue
            nieuw += is_nieuw
            al += not is_nieuw
    if nieuw:
        verwerken.op_achtergrond()
    melding = f"{nieuw} {'bon' if nieuw == 1 else 'bonnen'} ontvangen. Buurmanitor leest ze nu uit; ververs deze pagina over een minuut." if nieuw else ""
    if al:
        melding += f" {al} had ik al."
    return _naar(melding=melding.strip(), fout=" ".join(fouten))


@router.post(PAD + "/relatie")
async def relatie(request: Request):
    controleer_herkomst(request)
    f = await request.form()

    def doe():
        with db.pool.connection() as c:
            declaratie.kies_relatie(c, str(f.get("relatie") or ""), str(f.get("naam") or ""))
    try:
        await asyncio.to_thread(doe)
    except (declaratie.DeclaratieFout, api.ExactFout) as e:
        return _naar(fout=str(e))
    return _naar(melding="Vastgelegd: hierop worden je declaraties geboekt.")


async def _doe(request, functie, *args):
    controleer_herkomst(request)

    def doe():
        with db.pool.connection() as c:
            return functie(c, *args)
    try:
        uit = await asyncio.to_thread(doe)
    except (declaratie.DeclaratieFout, api.ExactFout) as e:
        return _naar(fout=str(e))
    return _naar(fout=uit) if uit.startswith("Niet geboekt") else _naar(melding=uit)


@router.post(PAD + "/{jaar}/{maand}/boeken")
async def boeken(request: Request, jaar: int, maand: int):
    try:
        verwacht = Decimal(str((await request.form()).get("totaal") or ""))
    except InvalidOperation:
        raise HTTPException(400) from None
    return await _doe(request, declaratie.boek, jaar, maand, verwacht)


@router.post(PAD + "/{did}/opnieuw")
async def opnieuw(request: Request, did: int):
    return await _doe(request, declaratie.opnieuw, did)


@router.post(PAD + "/{did}/loslaten")
async def loslaten(request: Request, did: int):
    return await _doe(request, declaratie.loslaten, did)


@router.post("/administratie/stuk/{sid}/prive")
async def prive(request: Request, sid: int):
    controleer_herkomst(request)
    aan = (await request.form()).get("aan") == "1"
    with db.pool.connection() as c:
        if not stukken.haal(c, sid):
            raise HTTPException(404)
        if not verwerken.zet_prive(c, sid, aan, "scherm"):
            return _naar(f"/administratie/stuk/{sid}", fout="Dat kan niet: dit stuk is al geboekt, of hoort bij een betaling van de zakelijke rekening.")
    return _naar(f"/administratie/stuk/{sid}", melding="Dit stuk gaat mee in je declaratie." if aan else "Dit is weer een gewone factuur.")


@router.post("/administratie/stuk/{sid}/afgeschreven")
async def afgeschreven(request: Request, sid: int):
    """Wat er in euro van de creditcard is afgeschreven (vreemde valuta, of fooi)."""
    controleer_herkomst(request)
    tekst = str((await request.form()).get("eur") or "").strip()
    b = uitlezen.bedrag(tekst) if tekst else None
    if tekst and (b is None or b <= 0):
        return _naar(f"/administratie/stuk/{sid}", fout="Vul een bedrag in euro in.")
    with db.pool.connection() as c:
        s = stukken.haal(c, sid)
        if not s:
            raise HTTPException(404)
        if not s["prive_betaald"] or verwerken.antwoord(c, sid, "eur", str(b) if b else "", "scherm") is None:
            return _naar(f"/administratie/stuk/{sid}", fout="Dit stuk kan niet meer aangepast worden.")
        verwerken.melden(c, sid)
    return _naar(f"/administratie/stuk/{sid}", melding="Afgeschreven bedrag bijgewerkt.")
