"""Het scherm 'Btw-aangifte invullen': welke bedragen in welk vak bij Mijn Belastingdienst Zakelijk."""
from decimal import Decimal, InvalidOperation
from urllib.parse import quote, urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..kern import db
from ..kern.web import controleer_herkomst, ctx, templates
from . import aangifte, betalingen

router = APIRouter(prefix="/administratie/aangifte")
MAX_PDF = 5 * 1024 * 1024


def _naar(jaar, maand, **melding):
    q = urlencode({k: v for k, v in melding.items() if v})
    return RedirectResponse(f"/administratie/aangifte/{jaar}/{maand}" + (f"?{q}" if q else ""), status_code=303)


def _controleer(jaar, maand):
    if not (2000 <= jaar <= 2100 and 1 <= maand <= 12):
        raise HTTPException(404)


def bedrag(tekst):
    """'1.234,56', '1234.56', '€ 12' of leeg. Pure functie; AangifteFout als het geen bedrag is."""
    t = str(tekst or "").replace("€", "").replace(" ", "").replace("\u00a0", "")
    if not t:
        return Decimal(0)
    if "," in t:
        t = t.replace(".", "").replace(",", ".")
    try:
        d = Decimal(t)
    except InvalidOperation:
        raise aangifte.AangifteFout(f"'{tekst}' is geen bedrag.") from None
    if not d.is_finite() or abs(d) >= Decimal(10) ** 9:
        raise aangifte.AangifteFout(f"'{tekst}' is geen bedrag.")
    return d


@router.get("")
def volgende():
    with db.pool.connection() as c:
        return _naar(*betalingen.periode(c)["volgende"])


@router.post("/pdf")
async def pdf_uploaden(request: Request):
    """De kopie van een verzonden aangifte. De maand staat in de pdf zelf."""
    controleer_herkomst(request)
    bestand = (await request.form()).get("bestand")

    def fout(tekst):
        return RedirectResponse("/administratie?" + urlencode({"fout": tekst}) + "#btw", status_code=303)
    if not bestand or not getattr(bestand, "filename", ""):
        return fout("Kies eerst de pdf van je aangifte.")
    data = await bestand.read()
    if len(data) > MAX_PDF:
        return fout("Dat bestand is te groot voor een btw-aangifte.")
    try:
        with db.pool.connection() as c:
            jaar, maand, anders = aangifte.uit_pdf(c, data, bestand.filename)
    except aangifte.AangifteFout as e:
        return fout(str(e))
    if anders:
        return _naar(jaar, maand, melding="Ingelezen en vastgelegd.", fout="Ingediend is iets anders dan Buurmanitor had. " + "; ".join(anders)
                     + ". Wat niet klopt met Exact, zie je bij de volgende aangifte als correctie.")
    return _naar(jaar, maand, melding="Ingelezen en vastgelegd. Alle bedragen kloppen met die van Buurmanitor.")


@router.get("/archief", response_class=HTMLResponse)
def archief(request: Request, melding: str = "", fout: str = ""):
    """Alle ingediende aangiftes terugzien, met de pdf van de Belastingdienst."""
    with db.pool.connection() as c:
        jaren = aangifte.archief(c)
    return templates.TemplateResponse(request, "administratie_aangifte_archief.html", ctx(
        request, "administratie", jaren=jaren, melding=melding, fout=fout, heel=lambda x: f"{x:,}".replace(",", ".")))


@router.post("/archief/pdf")
async def archief_pdf(request: Request):
    """Een of meer pdf's van eerder verzonden aangiftes. Een fout in de ene houdt de andere niet tegen."""
    controleer_herkomst(request)
    gedaan, anders, fouten = [], [], []
    for b in (await request.form()).getlist("bestand"):
        if not getattr(b, "filename", ""):
            continue
        data = await b.read()
        try:
            if len(data) > MAX_PDF:
                raise aangifte.AangifteFout("Dit bestand is te groot voor een btw-aangifte.")
            with db.pool.connection() as c:
                jaar, maand, verschil = aangifte.uit_pdf(c, data, b.filename, voor_archief=True)
        except aangifte.AangifteFout as e:
            fouten.append(f"{b.filename[:60]}: {e}")
            continue
        gedaan.append((jaar, maand))
        if verschil:
            anders.append((jaar, maand))

    def namen(maanden):
        return ", ".join(aangifte.naam(*m) for m in sorted(set(maanden)))
    melding = f"Ingelezen: {namen(gedaan)}." if gedaan else ""
    if anders:
        melding += f" Anders dan Buurmanitor had: {namen(anders)}. De bedragen uit de pdf gelden nu."
    if not gedaan and not fouten:
        fouten.append("Kies eerst een of meer pdf's.")
    q = urlencode({k: v for k, v in {"melding": melding, "fout": " ".join(fouten)[:1500]}.items() if v})
    return RedirectResponse(f"/administratie/aangifte/archief?{q}", status_code=303)


@router.get("/{jaar}/{maand}/pdf")
def pdf(jaar: int, maand: int):
    with db.pool.connection() as c:
        r = c.execute("SELECT pdf, bestandsnaam FROM adm_aangifte WHERE jaar = %s AND maand = %s", (jaar, maand)).fetchone()
    if not r or r["pdf"] is None:
        raise HTTPException(404)
    return Response(bytes(r["pdf"]), media_type="application/pdf", headers={
        "Content-Disposition": f"inline; filename*=UTF-8''{quote(r['bestandsnaam'] or 'btw-aangifte.pdf')}", "X-Content-Type-Options": "nosniff"})


@router.get("/{jaar}/{maand}", response_class=HTMLResponse)
def scherm(request: Request, jaar: int, maand: int, melding: str = "", fout: str = ""):
    _controleer(jaar, maand)
    with db.pool.connection() as c:
        a = aangifte.scherm(c, jaar, maand)
    return templates.TemplateResponse(request, "administratie_aangifte.html", ctx(
        request, "administratie", a=a, melding=melding, fout=fout, namen=aangifte.NAMEN, rubrieken=aangifte.RUBRIEKEN,
        met_btw=aangifte.MET_BTW))


async def _doe(request, jaar, maand, actie, melding):
    controleer_herkomst(request)
    _controleer(jaar, maand)
    f = await request.form()
    try:
        with db.pool.connection() as c:
            actie(c, f)
    except aangifte.AangifteFout as e:
        return _naar(jaar, maand, fout=str(e))
    return _naar(jaar, maand, melding=melding)


@router.post("/{jaar}/{maand}/correctie")
async def correctie(request: Request, jaar: int, maand: int):
    def actie(c, f):
        try:
            van = int(f.get("van_jaar") or 0), int(f.get("van_maand") or 0)
        except ValueError:
            raise HTTPException(400) from None
        aangifte.neem_mee(c, jaar, maand, *van, set(f.getlist("rubriek")))
    return await _doe(request, jaar, maand, actie, "Meegenomen. De bedragen hieronder zijn bijgewerkt.")


@router.post("/{jaar}/{maand}/extra")
async def extra(request: Request, jaar: int, maand: int):
    return await _doe(request, jaar, maand, lambda c, f: aangifte.voeg_toe(
        c, jaar, maand, str(f.get("rubriek") or ""), bedrag(f.get("omzet")), bedrag(f.get("btw")), str(f.get("omschrijving") or "")), "Toegevoegd.")


@router.post("/{jaar}/{maand}/extra/{extra_id}/weg")
async def extra_weg(request: Request, jaar: int, maand: int, extra_id: int):
    return await _doe(request, jaar, maand, lambda c, f: aangifte.haal_weg(c, jaar, maand, extra_id), "Weggehaald.")


@router.post("/{jaar}/{maand}/ingediend")
async def ingediend(request: Request, jaar: int, maand: int):
    def actie(c, f):
        cijfers = {r: {"omzet": bedrag(f.get(f"omzet_{r}")), "btw": bedrag(f.get(f"btw_{r}"))} for r in aangifte.RUBRIEKEN}
        aangifte.indienen(c, jaar, maand, cijfers)
    return await _doe(request, jaar, maand, actie, "Vastgelegd. Komt er later nog iets bij in deze maand, dan zie je dat bij de volgende aangifte.")


@router.post("/{jaar}/{maand}/terug")
async def terug(request: Request, jaar: int, maand: int):
    return await _doe(request, jaar, maand, lambda c, f: aangifte.terugzetten(c, jaar, maand), "Teruggezet: deze aangifte staat weer open.")
