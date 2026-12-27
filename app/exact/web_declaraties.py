"""Het scherm Declaraties: bonnen aanleveren die privé betaald zijn, per maand boeken en zien wat er nog overgemaakt moet worden."""
import asyncio
import re
import uuid
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from ..clara import kluis
from ..kern import db
from ..kern.web import controleer_herkomst, ctx, templates
from . import api, betalen, declaratie, stukken, taken, uitlezen, verwerken
from . import voorstel as vs

router = APIRouter()
PAD = "/administratie/declaraties"
MAX_BESTANDEN = 200
STAPEL = 3  # bij meer bonnen tegelijk: één Telegram-bericht voor de hele stapel


def _naar(pad=PAD, anker="", **melding):
    q = urlencode({k: v for k, v in melding.items() if v})
    return RedirectResponse(pad + (f"?{q}" if q else "") + (f"#{anker}" if anker else ""), status_code=303)


@router.get(PAD, response_class=HTMLResponse)
def scherm(request: Request, melding: str = "", fout: str = ""):
    with db.pool.connection() as c:
        gg = vs.Gegevens(c)
        rel = declaratie.relatie(c, gg)
        kaarten = verwerken.prive_kaarten(c)
        maanden, eerdere = declaratie.open_(c, gg), declaratie.eerdere(c)
        links = api.boeking_links(c, [d["boekstuk"] for d in eerdere if d["boekstuk"]], {d["boekstuk"]: d["entry"] for d in eerdere if d["boekstuk"] and d["entry"]})
        relaties = sorted(({"id": k, "naam": i.get("Name") or "", "code": str(i.get("Code") or "").strip()} for k, i in gg.relaties.items()
                           if "buurman" in (i.get("Name") or "").casefold()), key=lambda r: r["naam"])
        try:
            rek = declaratie.rekening(c)
        except kluis.KluisFout as e:
            rek, fout = None, fout or str(e)
    open_betalen = declaratie.over_te_maken(eerdere)
    wacht = [s for m in maanden for s in m["wacht"]]
    vragen = declaratie.met_buren([s for s in wacht if s["status"] != "nieuw"])
    rekeningen = [{"code": k, "naam": i.get("Description") or ""} for k, i in sorted(gg.rekeningen.items())
                  if gg.is_resultaat(k) or i.get("BalanceType") == "B" and not i.get("IsBlocked")] if vragen else []
    return templates.TemplateResponse(request, "administratie_declaraties.html", ctx(
        request, "administratie", kaarten=kaarten, max_samen=declaratie.MAX_SAMEN, rek=rek and rek | {"iban": betalen.iban_leesbaar(rek["iban"])}, open_betalen=open_betalen, te_betalen=sum(d["totaal"] for d in open_betalen), vragen=vragen, bezig=sum(s["status"] == "nieuw" for s in wacht), rekeningen=rekeningen, stapel=STAPEL, rel=rel, relaties=relaties, maanden=maanden, eerdere=eerdere, links=links, status=stukken.STATUS,
        standaard_naam=declaratie.STANDAARD_NAAM, melding=melding, fout=fout))


async def _bestanden(f):
    """De geüploade bestanden, met zips uitgepakt: ([(naam, mime, data)], fouten)."""
    uit, fouten = [], []
    for b in f.getlist("bestanden"):
        if not getattr(b, "filename", ""):
            continue
        if len(uit) >= MAX_BESTANDEN:
            fouten.append(f"{b.filename} is niet meegenomen: hooguit {MAX_BESTANDEN} bestanden per keer.")
            continue
        data = await b.read()
        if not b.filename.lower().endswith(".zip"):
            uit.append((b.filename, b.content_type or "", data))
            continue
        try:
            inhoud, over = await asyncio.to_thread(stukken.uitpakken, b.filename, data)
        except stukken.StukFout as e:
            fouten.append(str(e))
            continue
        uit += [(n, "", d) for n, d in inhoud]
        if over or not inhoud:
            fouten.append(f"In {b.filename}: {over} {'bestand' if over == 1 else 'bestanden'} overgeslagen, want dat zijn geen bonnen (pdf, xml of foto) of ze zijn te groot.")
    return uit, fouten


def _bewaar(bestanden, notitie, bundel, laatste):
    """De bonnen opslaan met het kenmerk privé betaald. Geeft (nieuw, al, fouten)."""
    nieuw, al, fouten = 0, 0, []
    with db.pool.connection() as c:
        if bundel:
            c.execute("INSERT INTO adm_bundel (id) VALUES (%s) ON CONFLICT DO NOTHING", (bundel,))
        for naam, mime, data in bestanden:
            try:
                sid, is_nieuw = stukken.toevoegen(c, "upload", naam, mime, data, ref=f"upload:{naam}", notitie=notitie)
            except stukken.StukFout as e:
                fouten.append(str(e))
                continue
            if bundel and is_nieuw:
                c.execute("UPDATE adm_stukken SET bundel = %s WHERE id = %s", (bundel, sid))
            if not verwerken.zet_prive(c, sid, True, "scherm"):
                fouten.append(f"{naam} is al geboekt, of hoort bij een betaling van de zakelijke rekening (stuk {sid}).")
                continue
            nieuw += is_nieuw
            al += not is_nieuw
        if bundel and laatste:
            c.execute("UPDATE adm_bundel SET klaar = true WHERE id = %s", (bundel,))
    return nieuw, al, fouten


@router.post(PAD)
async def uploaden(request: Request):
    """Bonnen aanleveren. Het scherm stuurt een stapel in kleine porties (deel=1, met een bundelnummer); zonder javascript komt alles in één keer."""
    controleer_herkomst(request)
    f = await request.form()
    deel = f.get("deel") == "1"
    bestanden, fouten = await _bestanden(f)
    if not bestanden and not fouten and not deel:
        return _naar(fout="Kies een of meer bonnen.")
    bundel = str(f.get("bundel") or "")
    if not re.fullmatch(r"[a-z0-9]{8,40}", bundel):
        bundel = uuid.uuid4().hex if len(bestanden) > STAPEL else ""
    nieuw, al, meer = await asyncio.to_thread(_bewaar, bestanden, str(f.get("notitie") or "")[:300], bundel, not deel or f.get("laatste") == "1")
    fouten += meer
    if nieuw or f.get("laatste") == "1":
        verwerken.op_achtergrond()
    if deel:
        return JSONResponse({"nieuw": nieuw, "al": al, "fouten": fouten})
    melding = f"{nieuw} {'bon' if nieuw == 1 else 'bonnen'} ontvangen. Buurmanitor leest ze nu uit." if nieuw else ""
    if al:
        melding += f" {al} had ik al."
    return _naar(melding=melding.strip(), fout=" ".join(fouten[:8]) + (f" En nog {len(fouten) - 8}." if len(fouten) > 8 else ""))


@router.post(PAD + "/antwoord")
async def antwoord(request: Request):
    """Een vraag bij een bon beantwoorden vanuit de lijst, zo nodig ook voor de andere bonnen van dezelfde leverancier met dezelfde vraag."""
    controleer_herkomst(request)
    f = await request.form()

    def doe():
        with db.pool.connection() as c:
            return declaratie.antwoord(c, int(str(f.get("stuk") or "0")), str(f.get("vraag") or ""), str(f.get("waarde") or ""), f.get("ook") == "1")
    try:
        n = await asyncio.to_thread(doe)
    except ValueError:
        raise HTTPException(400) from None
    except declaratie.DeclaratieFout as e:
        return _naar(fout=str(e))
    return _naar(melding="Genoteerd." if n == 1 else f"Genoteerd voor {n} bonnen.", anker="vragen")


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
    except (declaratie.DeclaratieFout, api.ExactFout, kluis.KluisFout) as e:
        return _naar(fout=str(e))
    return _naar(fout=uit) if uit.startswith("Niet geboekt") else _naar(melding=uit)


@router.post(PAD + "/rekening")
async def rekening(request: Request):
    f = await request.form()
    return await _doe(request, lambda c: declaratie.bewaar_rekening(c, str(f.get("naam") or ""), str(f.get("iban") or "")) or "Rekeningnummer opgeslagen.")


@router.post(PAD + "/kaarten")
async def kaarten(request: Request):
    """De laatste vier cijfers van je eigen kaarten: facturen die daarmee betaald zijn, komen vanzelf hier."""
    nummers = re.findall(r"\w+", str((await request.form()).get("kaarten") or ""))
    if any(not re.fullmatch(r"[0-9]{4}", n) for n in nummers):
        return _naar(fout="Vul per kaart alleen de laatste vier cijfers in, met een spatie ertussen.")

    def doe(c):
        n = verwerken.zet_kaarten(c, nummers)
        return "Opgeslagen." + (f" {n} {'factuur staat' if n == 1 else 'facturen staan'} nu ook bij je declaraties." if n else "")
    return await _doe(request, doe)


@router.post("/administratie/stuk/{sid}/kaart")
async def eigen_kaart(request: Request, sid: int):
    """'Dit is mijn eigen kaart': dit stuk en alles wat er verder mee betaald is, naar Declaraties."""
    controleer_herkomst(request)

    def doe():
        with db.pool.connection() as c:
            s = stukken.haal(c, sid)
            nummer = uitlezen.kaart(s["gelezen"] or {}) if s else ""
            if not nummer:
                raise HTTPException(404)
            return nummer, verwerken.zet_kaarten(c, [*verwerken.prive_kaarten(c), nummer])
    nummer, n = await asyncio.to_thread(doe)
    taken.op_achtergrond()
    return _naar(f"/administratie/stuk/{sid}", melding=f"Onthouden: wat met kaart {nummer} betaald is, gaat voortaan vanzelf naar je declaraties."
                 + (f" Dat geldt nu voor {n} {'open factuur' if n == 1 else 'open facturen'}." if n else ""))


def _ids(tekst):
    return [int(x) for x in str(tekst or "").split(",") if x.isdecimal() and len(x) < 10]


@router.get(PAD + "/overmaken", response_class=HTMLResponse)
def overmaken(request: Request, ids: str = "", kies: list[str] = Query(default=[])):  # noqa: B008
    """Eén QR-code voor alle opgespaarde declaraties, of alleen de gekozen (ids uit een link, kies uit de vinkjes)."""
    ids = ids or ",".join(kies)
    with db.pool.connection() as c:
        try:
            b = declaratie.betaalscherm(c, _ids(ids))
        except kluis.KluisFout as e:
            return _naar(fout=str(e))
    if not b:
        return _naar(melding="Er is niets meer over te maken.")
    lijst = ",".join(map(str, b["ids"]))
    r = templates.TemplateResponse(request, "administratie_betalen.html", ctx(
        request, "administratie", s={"id": 0, "naam": "", "overgemaakt": b["gemeld"]}, b=b, titel=f"Declaratie overmaken: {b['omschrijving'].replace(' ', ' en ')}",
        terug_adres=PAD, terug_tekst="Terug naar declaraties", meld_adres=f"{PAD}/overmaken?ids={lijst}"))
    r.headers["Cache-Control"] = "no-store"
    return r


@router.post(PAD + "/overmaken")
async def overgemaakt(request: Request, ids: str = ""):
    gedaan = (await request.form()).get("gedaan") == "1"
    return await _doe(request, lambda c: declaratie.meld_overgemaakt(c, _ids(ids), gedaan) or "Genoteerd.")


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
    taken.op_achtergrond()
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
