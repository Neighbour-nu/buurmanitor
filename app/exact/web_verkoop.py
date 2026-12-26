"""Het scherm Factureren: verkoopfacturen opstellen (ook uit een offerte), het voorbeeld bekijken en akkoord geven."""
import asyncio
import datetime as dt
from collections import Counter
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..kern import config, db, planner
from ..kern.web import controleer_herkomst, ctx, templates
from . import btw, uitlezen, verkoop
from . import voorstel as vs

router = APIRouter(prefix="/administratie/facturen")
KLANTVELDEN = ("naam", "contactpersoon", "email", "adres", "postcode", "plaats", "land", "kvk", "btw_nummer")


def _naar(pad="", **melding):
    q = urlencode({k: v for k, v in melding.items() if v})
    return RedirectResponse("/administratie/facturen" + pad + (f"?{q}" if q else ""), status_code=303)


def _klanten(gg):
    """[(id, naam)] van de klanten, en van de overige relaties."""
    tel = Counter(i.get("Name") for i in gg.relaties.values())

    def naam(i):  # staat een naam er vaker in, dan met nummer en plaats erbij
        return i["Name"] + (f" (nr. {str(i.get('Code') or '').strip()}{', ' + i['City'] if i.get('City') else ''})" if tel[i["Name"]] > 1 else "")
    rijen = sorted(((k, naam(i)) for k, i in gg.relaties.items() if i.get("Name")), key=lambda r: r[1].casefold())
    return [r for r in rijen if gg.relaties[r[0]].get("IsSales")], [r for r in rijen if not gg.relaties[r[0]].get("IsSales")]


@router.get("", response_class=HTMLResponse)
def overzicht(request: Request, melding: str = "", fout: str = ""):
    with db.pool.connection() as c:
        klanten, overig = _klanten(vs.Gegevens(c))
        return templates.TemplateResponse(request, "administratie_facturen.html", ctx(
            request, "administratie", l=verkoop.lijst(c), offertes=verkoop.offertes(c), klanten=klanten, overig=overig, stand=verkoop.exact_stand(c), melding=melding, fout=fout))


@router.post("/offerte")
async def offerte(request: Request):
    controleer_herkomst(request)
    f = await request.form()
    toelichting, nieuw, al, fouten = str(f.get("tekst") or ""), 0, 0, []
    with db.pool.connection() as c:
        for b in [b for b in f.getlist("bestanden") if getattr(b, "filename", "")][:20]:
            try:
                _, is_nieuw = verkoop.aanleveren(c, "upload", b.filename, b.content_type or "", await b.read(), toelichting)
                nieuw, al = nieuw + is_nieuw, al + (not is_nieuw)
            except verkoop.VerkoopFout as e:
                fouten.append(str(e))
    if not nieuw and not al and not fouten:
        fouten.append("Kies eerst een bestand.")
    if nieuw:
        verkoop.op_achtergrond()
    melding = f"{nieuw} {'offerte' if nieuw == 1 else 'offertes'} ontvangen. Het lezen duurt ongeveer een minuut; ververs daarna deze pagina." if nieuw else ""
    return _naar(melding=(melding + (" Een offerte had ik al." if al else "")).strip(), fout=" ".join(fouten))


@router.post("/opdracht")
async def opdracht(request: Request):
    controleer_herkomst(request)
    f = await request.form()
    with db.pool.connection() as c:
        try:
            verkoop.aanleveren(c, "tekst", tekst=str(f.get("tekst") or ""))
        except verkoop.VerkoopFout as e:
            return _naar(fout=str(e))
    verkoop.op_achtergrond()
    return _naar(melding="Genoteerd. Over ongeveer een minuut staat het voorbeeld hier; ververs dan deze pagina.")


@router.post("/nieuw")
async def nieuw(request: Request):
    controleer_herkomst(request)
    f = await request.form()
    with db.pool.connection() as c:
        try:
            kopie = str(f.get("kopie") or "")
            relatie = str(f.get("relatie") or "")
            if relatie and relatie not in btw.stam(c, "relatie"):
                relatie = ""
            vid = verkoop.nieuw(c, relatie, int(kopie) if kopie.isdigit() else 0)
        except verkoop.VerkoopFout as e:
            return _naar(fout=str(e))
    return _naar(f"/{vid}")


@router.post("/verversen")
async def verversen(request: Request):
    controleer_herkomst(request)
    uit = await asyncio.to_thread(planner.draai, db.achtergrond, "administratie_facturen", True, verkoop.proef)
    if uit is None:
        return _naar(fout="Buurmanitor is al bezig. Probeer het over een minuut opnieuw.")
    if uit.startswith(("fout: ", "Exact: ")):
        return _naar(fout=uit)
    return _naar(melding=f"Opgehaald uit Exact: {uit}.")


@router.post("/verzonden")
async def verzonden(request: Request):
    """Nu kijken bij Verzonden, in plaats van wachten op de volgende ronde."""
    controleer_herkomst(request)
    uit = await asyncio.to_thread(planner.draai, db.achtergrond, "administratie_verzonden", True)
    if uit is None:
        return _naar(fout="Buurmanitor kijkt op dit moment al. Ververs de pagina over een minuut.")
    return _naar(**({"fout": uit} if uit.startswith("fout: ") else {"melding": f"Gekeken bij Verzonden: {uit}."}))


@router.get("/offerte/{oid}/bestand")
def offerte_bestand(oid: int):
    with db.pool.connection() as c:
        o = c.execute("SELECT mime, data FROM adm_offerte WHERE id = %s", (oid,)).fetchone()
    if not o or not o["data"]:
        raise HTTPException(404)
    return Response(bytes(o["data"]), media_type=o["mime"], headers={"Content-Disposition": "inline", "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})


@router.post("/offerte/{oid}/opnieuw")
async def offerte_opnieuw(request: Request, oid: int):
    controleer_herkomst(request)
    with db.pool.connection() as c:
        c.execute("UPDATE adm_offerte SET status = 'nieuw', fout = '' WHERE id = %s AND status = 'fout'", (oid,))
    verkoop.op_achtergrond()
    return _naar(melding="Ik lees hem opnieuw. Ververs de pagina over ongeveer een minuut.")


@router.post("/offerte/{oid}/weg")
async def offerte_weg(request: Request, oid: int):
    controleer_herkomst(request)
    with db.pool.connection() as c:
        try:
            verkoop.offerte_weg(c, oid)
        except verkoop.VerkoopFout as e:
            return _naar(fout=str(e))
    return _naar(melding="Weggehaald. Facturen die al gemaakt zijn, blijven staan.")


def _of_404(c, vid):
    v = verkoop.haal(c, vid)
    if not v:
        raise HTTPException(404, "Deze factuur bestaat niet (meer).")
    return v


@router.get("/{vid}", response_class=HTMLResponse)
def factuur(request: Request, vid: int, melding: str = "", fout: str = ""):
    with db.pool.connection() as c:
        gg = vs.Gegevens(c)
        art = verkoop.artikelen(c)
        v = verkoop.voorbeeld(c, _of_404(c, vid), gg, art)
        o = c.execute("SELECT id, naam, waarschuwingen, data IS NOT NULL AS bestand FROM adm_offerte WHERE id = %s", (v["offerte_id"],)).fetchone() if v["offerte_id"] else None
        afzenders = [a for a, _ in verkoop.afzenders(c)]
        codes = [(k, i.get("Description") or k) for k, i in sorted(gg.codes.items()) if not i.get("IsBlocked") and gg.code_type(k) != "V"]
        klanten, overig = _klanten(gg)
        adres = gg.relaties.get(v["relatie"]) or {}
        laatst = verkoop.laatst_gefactureerd(c) if v["lijkt"] else {}
        lijkt = [dict(gg.relaties[i], id=i, laatst=laatst.get(str(gg.relaties[i].get("Code") or "").strip())) for i in v["lijkt"]]
    v["heeft_pdf"] = bool(v.pop("pdf", None))
    return templates.TemplateResponse(request, "administratie_factuur.html", ctx(
        request, "administratie", vandaag=dt.datetime.now(config.TZ).date(), vooruit=dt.timedelta(days=verkoop.VOORUIT), v=v, o=o, lijkt=lijkt, art=list(art.values()), codes=codes, klanten=klanten, overig=overig, afzenders=afzenders, sjablonen=verkoop.SJABLONEN, omschrijving_max=verkoop.OMSCHRIJVING_MAX, adres=adres,
        vast=v["status"] in ("gemaakt", "bezig", "controle") or v["exact_id"] or v["voor_ids"] is not None, melding=melding, fout=fout))


@router.post("/{vid}")
async def opslaan(request: Request, vid: int):
    controleer_herkomst(request)
    f = await request.form()

    def t(n, maximum=200):
        return str(f.get(n) or "").strip()[:maximum]
    regels = [{"artikel": a.strip()[:40], "omschrijving": o.strip()[:100], "aantal": n.strip()[:20], "prijs": p.strip()[:20], "btw": b.strip()[:5]}
              for a, o, n, p, b in zip(*(map(str, f.getlist(k)) for k in ("artikel", "omschrijving", "aantal", "prijs", "btw")))]
    regels = [r for r in regels if r["artikel"] or r["omschrijving"] or r["aantal"] or r["prijs"]][:40]
    datum = uitlezen.datum(t("datum"))
    with db.pool.connection() as c:
        v = _of_404(c, vid)
        relatie = t("relatie")
        if relatie and relatie not in btw.stam(c, "relatie"):
            return _naar(f"/{vid}", fout="Die klant ken ik niet.")
        van = t("mail_van")
        if van and van != v["mail_van"] and van not in dict(verkoop.afzenders(c)):
            return _naar(f"/{vid}", fout="Dat afzendadres is niet gekoppeld bij Post.")
        klant = v["klant"] if relatie else {k: t(f"klant_{k}", 100) for k in KLANTVELDEN}
        if not relatie and v["klant"].get("nieuw") and klant["naam"] == v["klant"].get("naam"):
            klant["nieuw"] = True  # hij zei al dat dit echt een nieuwe klant is
        try:
            verkoop.bewaar(c, vid, {
                "relatie": relatie, "klant": klant, "regels": regels, "titel": t("titel", 80), "wanneer": "" if datum else t("wanneer", 80), "datum": datum,
                "referentie": t("referentie", 60), "opmerking": t("opmerking", 1000).replace("\r\n", "\n"), "sjabloon": t("sjabloon") if t("sjabloon") in verkoop.SJABLONEN else "", "mail_van": van, "mail_aan": t("mail_aan", 300), "mail_tekst": t("mail_tekst", 5000).replace("\r\n", "\n")})
        except verkoop.VerkoopFout as e:
            return _naar(f"/{vid}", fout=str(e))
    return _naar(f"/{vid}", melding="Opgeslagen. Kijk het voorbeeld na.")


@router.post("/{vid}/akkoord")
async def akkoord(request: Request, vid: int):
    controleer_herkomst(request)
    f = await request.form()
    try:
        verwacht = Decimal(str(f.get("verwacht"))) if f.get("verwacht") else None
    except InvalidOperation:
        raise HTTPException(400) from None
    datum = uitlezen.datum(str(f.get("factuurdatum") or ""))

    def doe():
        with db.pool.connection() as c:
            v = _of_404(c, vid)
            if verwacht is None and not v["exact_id"] and v["voor_ids"] is None:
                raise verkoop.VerkoopFout("Bekijk eerst het voorbeeld.")
            return verkoop.maken(c, vid, verwacht, factuurdatum=datum)
    try:
        return _naar(f"/{vid}", melding=await asyncio.to_thread(doe))
    except verkoop.VerkoopFout as e:
        return _naar(f"/{vid}", fout=str(e))


@router.post("/{vid}/afronden")
async def afronden(request: Request, vid: int):
    controleer_herkomst(request)
    f = await request.form()
    van, aan = str(f.get("mail_van") or "").strip()[:200], str(f.get("mail_aan") or "").strip()[:300]

    def doe():
        with db.pool.connection() as c:
            _of_404(c, vid)
            return verkoop.andere_mail(c, vid, van, aan) if f.get("opnieuw") else verkoop.afronden(c, vid)
    try:
        return _naar(f"/{vid}", melding=await asyncio.to_thread(doe))
    except verkoop.VerkoopFout as e:
        return _naar(f"/{vid}", fout=str(e))


@router.post("/{vid}/klant")
async def klant_kiezen(request: Request, vid: int):
    controleer_herkomst(request)
    f = await request.form()
    with db.pool.connection() as c:
        _of_404(c, vid)
        try:
            verkoop.kies_klant(c, vid, "" if f.get("nieuw") else str(f.get("relatie") or "-"))
        except verkoop.VerkoopFout as e:
            return _naar(f"/{vid}", fout=str(e))
    return _naar(f"/{vid}", melding="De klant is gekozen. Kijk het voorbeeld na.")


@router.post("/{vid}/verstuurd")
async def verstuurd(request: Request, vid: int):
    controleer_herkomst(request)
    f = await request.form()
    datum = uitlezen.datum(str(f.get("datum") or ""))
    if not datum and not f.get("niet"):
        return _naar(f"/{vid}", fout="Vul in wanneer je de factuur verstuurd hebt.")
    with db.pool.connection() as c:
        try:
            verkoop.zelf_verstuurd(c, vid, None if f.get("niet") else datum)
        except verkoop.VerkoopFout as e:
            return _naar(f"/{vid}", fout=str(e))
    return _naar(f"/{vid}", melding="Bijgewerkt.")


@router.post("/{vid}/weg")
async def weg(request: Request, vid: int):
    controleer_herkomst(request)
    with db.pool.connection() as c:
        try:
            verkoop.weg(c, vid)
        except verkoop.VerkoopFout as e:
            return _naar(f"/{vid}", fout=str(e))
    return _naar(melding="De factuur is weggehaald. Er stond nog niets in Exact.")


@router.get("/{vid}/pdf")
def pdf(vid: int):
    with db.pool.connection() as c:
        v = _of_404(c, vid)
    if not v["pdf"]:
        raise HTTPException(404)
    return Response(bytes(v["pdf"]), media_type="application/pdf", headers={
        "Content-Disposition": f'inline; filename="Factuur {v["nummer"]}.pdf"', "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})
