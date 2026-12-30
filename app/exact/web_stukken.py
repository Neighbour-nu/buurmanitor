"""Schermen voor de stukken: aanleveren, voorstel bekijken en aanpassen, vragen beantwoorden, boeken na akkoord."""
import asyncio
import json
import uuid
from decimal import Decimal
from urllib.parse import quote, urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..kern import config, db, planner
from ..kern.web import controleer_herkomst, ctx, templates
from . import (
    aangifte,
    api,
    betalen,
    betalingen,
    boeken,
    debiteuren,
    drive_facturen,
    herinnering,
    stripe,
    stripe_boeken,
    stukken,
    toewijzing,
    uitlezen,
    verkoop,
    verwerken,
)
from . import bank as exact_bank
from . import relatie as exact_relatie
from . import voorstel as vs

router = APIRouter()
MAX_BESTANDEN = 20


def _naar(pad, **melding):
    return RedirectResponse(pad + ("?" + urlencode({k: v for k, v in melding.items() if v}) if melding else ""), status_code=303)


def _stuk_of_404(c, sid):
    s = stukken.haal(c, sid)
    if not s:
        raise HTTPException(404)
    return s


@router.get("/administratie/stukken", response_class=HTMLResponse)
def lijst(request: Request, welke: str = "open", melding: str = "", fout: str = ""):
    welke = "alles" if welke == "alles" else "open"
    with db.pool.connection() as c:
        rijen = stukken.lijst(c, welke)
        links = api.boeking_links(c, [r["exact_boekstuk"] for r in rijen])
        tellers = stukken.tellers(c)
        log = stukken.logboek(c, aantal=40)
        regels = c.execute("SELECT * FROM adm_regels ORDER BY naam").fetchall()
        gekoppeld = api.koppeling(c) is not None
    return templates.TemplateResponse(request, "administratie_stukken.html", ctx(
        request, "administratie", rijen=rijen, tellers=tellers, log=log, welke=welke, status=stukken.STATUS, regels=regels, links=links,
        gekoppeld=gekoppeld, melding=melding, fout=fout))


@router.post("/administratie/stukken")
async def uploaden(request: Request):
    controleer_herkomst(request)
    f = await request.form()
    bestanden = [b for b in f.getlist("bestanden") if getattr(b, "filename", "")][:MAX_BESTANDEN]
    if not bestanden:
        return _naar("/administratie/stukken", fout="Kies een of meer bestanden.")
    notitie = str(f.get("notitie") or "")[:300]
    nieuw, al, fouten, lonen = 0, 0, [], []
    with db.pool.connection() as c:
        for b in bestanden:
            data = await b.read()
            try:
                _, is_nieuw = stukken.toevoegen(c, "upload", b.filename, b.content_type or "", data, ref=f"upload:{b.filename}", notitie=notitie)
            except stukken.Loonstrook as e:
                lonen.append(str(e))
                continue
            except stukken.StukFout as e:
                fouten.append(str(e))
                continue
            nieuw += is_nieuw
            al += not is_nieuw
    if nieuw:
        verwerken.op_achtergrond()
    melding = f"{nieuw} {'stuk' if nieuw == 1 else 'stukken'} ontvangen; Buurmanitor leest ze nu uit." if nieuw else ""
    if al:
        melding += f" {al} had ik al."
    melding = " ".join([melding, *lonen])
    return _naar("/administratie/stukken", melding=melding.strip(), fout=" ".join(fouten))


@router.get("/administratie/stuk/{sid}", response_class=HTMLResponse)
def stuk(request: Request, sid: int, melding: str = "", fout: str = ""):
    with db.pool.connection() as c:
        s = _stuk_of_404(c, sid)
        gg = vs.Gegevens(c)
        soort = (s["voorstel"] or {}).get("soort") or "inkoop"
        relaties = sorted(({"id": k, "code": str(i.get("Code") or "").strip(), "naam": i.get("Name") or ""} for k, i in gg.relaties.items()),
                          key=lambda r: r["naam"].casefold())
        rekeningen = [{"code": k, "naam": i.get("Description") or "", "balans": i.get("BalanceType") == "B"}
                      for k, i in sorted(gg.rekeningen.items()) if gg.is_resultaat(k) or i.get("BalanceType") == "B" and not i.get("IsBlocked")]
        codes = [{"code": k, "naam": i.get("Description") or "", "rubriek": gg.rubriek(k, soort)} for k, i in sorted(gg.codes.items())
                 if not i.get("IsBlocked")]
        rel_id = ((s["voorstel"] or {}).get("relatie") or {}).get("id")
        regel = c.execute("SELECT * FROM adm_regels WHERE relatie = %s", (rel_id,)).fetchone() if rel_id else None
        log = stukken.logboek(c, sid, 50)
        voorbeeld = boeken.voorbeeld(c, sid) if s["status"] in ("klaar", "vraag", "fout") else None
        aanvulling = exact_relatie.voorstel(c, s) if s["gelezen"] and not s["prive_betaald"] else None
        te_betalen = betalen.te_betalen(c, s)
        kaart = uitlezen.kaart(s["gelezen"] or {})
        eigen_kaart = bool(kaart) and kaart in verwerken.prive_kaarten(c)
        dubbel_nr = ((s["voorstel"] or {}).get("dubbel") or {}).get("boekstuk")
        links = api.boeking_links(c, [s["exact_boekstuk"], dubbel_nr],
                                  {s["exact_boekstuk"]: s["exact_entry"]} if s["exact_entry"] and s["exact_boekstuk"] else None)
    return templates.TemplateResponse(request, "administratie_stuk.html", ctx(
        request, "administratie", s=s, g=s["gelezen"] or {}, v=s["voorstel"] or {}, relaties=relaties, rekeningen=rekeningen, codes=codes,
        regel=regel, log=log, status=stukken.STATUS, melding=melding, fout=fout, voorbeeld=voorbeeld, aanvulling=aanvulling,
        links=links, dubbel_nr=dubbel_nr, te_betalen=te_betalen, kaart=kaart, eigen_kaart=eigen_kaart))


@router.post("/administratie/stuk/{sid}/relatie-aanvullen")
async def relatie_aanvullen(request: Request, sid: int):
    """Na akkoord (de klik): lege velden van de relatie in Exact invullen met de gegevens van de factuur."""
    controleer_herkomst(request)

    def doe():
        with db.pool.connection() as c:
            _stuk_of_404(c, sid)
            return exact_relatie.aanvullen(c, sid, "scherm")
    try:
        uit = await asyncio.to_thread(doe)
    except api.ExactFout as e:
        return _naar(f"/administratie/stuk/{sid}", fout=f"Aanvullen lukte niet: {e}")
    return _naar(f"/administratie/stuk/{sid}", melding=uit)


@router.get("/administratie/stuk/{sid}/bestand")
def bestand(sid: int):
    with db.pool.connection() as c:
        s = c.execute("SELECT naam, mime, data FROM adm_stukken WHERE id = %s", (sid,)).fetchone()
    if not s or s["data"] is None:
        raise HTTPException(404)
    inline = s["mime"] == "application/pdf" or s["mime"].startswith("image/")
    return Response(bytes(s["data"]), media_type=s["mime"] if inline else "application/octet-stream",
                    headers={"Content-Disposition": f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{quote(s['naam'])}",
                             "X-Content-Type-Options": "nosniff"})


@router.post("/administratie/stuk/{sid}/antwoord")
async def antwoord(request: Request, sid: int):
    controleer_herkomst(request)
    f = await request.form()
    vraag_id, keuze = str(f.get("vraag") or ""), str(f.get("keuze") or "")
    with db.pool.connection() as c:
        s = _stuk_of_404(c, sid)
        vraag = next((v for v in s["vragen"] or [] if v["id"] == vraag_id), None)
        if not vraag or not keuze.isdigit() or int(keuze) >= len(vraag.get("opties") or []):
            return _naar(f"/administratie/stuk/{sid}", fout="Deze vraag is al beantwoord of bestaat niet.")
        verwerken.antwoord(c, sid, vraag_id, vraag["opties"][int(keuze)]["waarde"], "scherm")
        verwerken.melden(c, sid)
    return _naar(f"/administratie/stuk/{sid}", melding="Genoteerd.")


@router.post("/administratie/stuk/{sid}/aanpassen")
async def aanpassen(request: Request, sid: int):
    controleer_herkomst(request)
    f = await request.form()
    with db.pool.connection() as c:
        s = _stuk_of_404(c, sid)
        if s["status"] in ("boeken", "geboekt", "controle") or not s["gelezen"]:
            return _naar(f"/administratie/stuk/{sid}", fout="Dit stuk kan niet meer aangepast worden.")
        gg = vs.Gegevens(c)
        w = {}
        relatie = str(f.get("relatie") or "")
        if relatie == "nieuw" or relatie in gg.relaties:
            w["relatie"] = relatie
        rekening = str(f.get("rekening") or "")
        if rekening in gg.rekeningen:
            w["rekening"] = rekening
        soort = str(f.get("soort") or "")
        codes, regels = {}, []
        for i in range(20):  # lege regels slaan we over: zo haal je er een weg
            if f.get(f"tarief_{i}") is None:
                continue
            grond, btw_ = uitlezen.bedrag(f.get(f"grondslag_{i}")), uitlezen.bedrag(f.get(f"btw_{i}"))
            if grond is None:
                continue
            try:
                tarief = int(str(f.get(f"tarief_{i}") or "0"))
            except ValueError:
                tarief = 0
            if btw_ is None:
                btw_ = (grond * tarief / 100).quantize(Decimal("0.01"))
            code = str(f.get(f"code_{i}") or "")
            if code in gg.codes:
                codes[str(len(regels))] = code
            r = {"tarief": tarief, "grondslag": str(grond), "btw": str(btw_)}
            eigen, oms = str(f.get(f"rekening_{i}") or ""), str(f.get(f"omschrijving_{i}") or "").strip()[:60]
            if eigen in gg.rekeningen:
                r["rekening"] = eigen
            if oms:
                r["omschrijving"] = oms
            regels.append(r)
        w["codes"] = codes or ""
        gelezen = uitlezen.normaliseer(s["gelezen"])
        oud = [{"tarief": r["tarief"], "grondslag": str(r["grondslag"]), "btw": str(r["btw"])} for r in gelezen["btw_regels"]]
        if regels:
            w["regels"] = regels if regels != oud else ""  # weer zoals gelezen: de eigen regels vervallen
        if soort in ("inkoop", "verkoop"):
            verwerken.antwoord(c, sid, "soort", soort, "scherm")
        verwerken.handmatig(c, sid, w, "scherm")
        verwerken.melden(c, sid)
    return _naar(f"/administratie/stuk/{sid}", melding="Voorstel aangepast.")


@router.post("/administratie/stuk/{sid}/splitsen")
async def splitsen(request: Request, sid: int):
    """De posten op de factuur verdelen over hun eigen rekeningen."""
    controleer_herkomst(request)
    with db.pool.connection() as c:
        _stuk_of_404(c, sid)
        if not verwerken.splitsen(c, sid, "scherm"):
            return _naar(f"/administratie/stuk/{sid}", fout="Er zijn geen posten om te verdelen.")
        verwerken.melden(c, sid)
    return _naar(f"/administratie/stuk/{sid}", melding="De posten staan nu apart. Controleer de rekeningen.")


@router.post("/administratie/stuk/{sid}/verschil")
async def verschil(request: Request, sid: int):
    """Wat het verschil tussen de factuur en de betaling is: als eigen regel meeboeken, of niet."""
    controleer_herkomst(request)
    f = await request.form()
    keuze = str(f.get("keuze") or "")
    if keuze == "rekening":
        keuze = f"rekening:{f.get('rekening') or ''}"
    with db.pool.connection() as c:
        _stuk_of_404(c, sid)
        if not verwerken.verschil(c, sid, keuze, "scherm"):
            return _naar(f"/administratie/stuk/{sid}", fout="Deze keuze kan niet voor dit verschil.")
    return _naar(f"/administratie/stuk/{sid}", melding="Verschil verwerkt in het voorstel." if keuze else "Kies opnieuw wat het verschil is.")


@router.post("/administratie/stuk/{sid}/boeken")
async def boeken_(request: Request, sid: int):
    controleer_herkomst(request)

    def doe():
        with db.pool.connection() as c:
            _stuk_of_404(c, sid)
            return verwerken.boek(c, sid, "scherm")
    uit = await asyncio.to_thread(doe)
    goed = uit.startswith("geboekt")
    return _naar(f"/administratie/stuk/{sid}", **({"melding": uit} if goed else {"fout": uit}))


@router.post("/administratie/stuk/{sid}/negeren")
async def negeren(request: Request, sid: int):
    controleer_herkomst(request)
    with db.pool.connection() as c:
        _stuk_of_404(c, sid)
        gelukt = verwerken.negeren(c, sid, "scherm")
        verwerken.melden(c, sid)
    return _naar(f"/administratie/stuk/{sid}", **({"melding": "Dit stuk wordt niet geboekt."} if gelukt else {"fout": "Dat kan niet meer."}))


@router.post("/administratie/stuk/{sid}/terug")
async def terug(request: Request, sid: int):
    controleer_herkomst(request)
    with db.pool.connection() as c:
        _stuk_of_404(c, sid)
        status = verwerken.terugzetten(c, sid, "scherm")
        verwerken.melden(c, sid)
    if status == "nieuw":
        verwerken.op_achtergrond()
    return _naar(f"/administratie/stuk/{sid}", melding=f"Weer in behandeling: {stukken.STATUS.get(status, status)}.")


@router.post("/administratie/stuk/{sid}/opnieuw")
async def opnieuw(request: Request, sid: int):
    """Opnieuw uitlezen (bijvoorbeeld als Claude iets verkeerd las). Antwoorden en aanpassingen vervallen."""
    controleer_herkomst(request)
    with db.pool.connection() as c:
        s = _stuk_of_404(c, sid)
        if s["status"] in ("boeken", "geboekt", "controle"):
            return _naar(f"/administratie/stuk/{sid}", fout="Dit stuk is al geboekt.")
        stukken.bewaar(c, sid, status="nieuw", gelezen=None, voorstel=None, vragen=[], waarschuwingen=[], fout="")
        stukken.log(c, sid, "opnieuw uitlezen", "scherm")
    verwerken.op_achtergrond()
    return _naar(f"/administratie/stuk/{sid}", melding="Buurmanitor leest het stuk opnieuw uit. Ververs over een minuut.")


@router.post("/administratie/regel/{relatie}")
async def regel(request: Request, relatie: str):
    """Automatisch boeken aan of uit voor een relatie, of wat Buurmanitor onthield vergeten."""
    controleer_herkomst(request)
    f = await request.form()
    terug_naar = str(f.get("terug") or "/administratie/stukken")
    if not terug_naar.startswith("/administratie/"):
        terug_naar = "/administratie/stukken"
    with db.pool.connection() as c:
        if f.get("actie") == "vergeten":
            c.execute("DELETE FROM adm_regels WHERE relatie::text = %s", (relatie,))
            stukken.log(c, None, f"keuzes voor relatie {relatie} vergeten", "scherm")
        else:
            aan = f.get("automatisch") == "1"
            c.execute("UPDATE adm_regels SET automatisch = %s, bijgewerkt = now() WHERE relatie::text = %s", (aan, relatie))
            stukken.log(c, None, f"automatisch boeken {'aan' if aan else 'uit'} voor relatie {relatie}", "scherm")
    return _naar(terug_naar, melding="Bijgewerkt.")


# ---------------------------------------------------------------- betalingen zonder factuur

def _regel_id(regel):
    try:
        return str(uuid.UUID(regel))
    except ValueError:
        raise HTTPException(404) from None


@router.get("/administratie/betalingen", response_class=HTMLResponse)
def betalingen_lijst(request: Request, melding: str = "", fout: str = ""):
    with db.pool.connection() as c:
        per = betalingen.periode(c)
        start = per["start"]
        o = betalingen.overzicht(c, start)
        bijgewerkt = c.execute("SELECT max(bijgewerkt) AS t FROM exact_stam WHERE soort IN ('open_inkoop', 'open_verkoop')").fetchone()["t"]
        dubbel = betalingen.dubbel_geboekt(c)
        vrij = drive_facturen.vrije_bestanden(c)
        for r in o["ontbreekt"]:
            r["drive"] = [] if r["stuk"] else drive_facturen.kandidaten(r, vrij)
        drive_inst = drive_facturen.instellingen(c)
        drive_tellers = c.execute("SELECT count(*) AS n, count(stuk_id) AS gekoppeld FROM adm_drive").fetchone()
        google = c.execute("SELECT id, naam, account, drive FROM post_koppelingen WHERE soort = 'google' AND actief ORDER BY id").fetchall()
        drive_taak = c.execute("SELECT laatst, resultaat, fout FROM taken WHERE naam = 'administratie_drive'").fetchone()
        links = api.boeking_links(c, [r["declaraties"][0]["boekstuk"] if r["hoe"] == "declaratie" else (r.get("factuur") or {}).get("EntryNumber") or (r["stuk"] or {}).get("exact_boekstuk")
                                      for r in o["afletteren"]])
        bankstand = exact_bank.stand(c)
    return templates.TemplateResponse(request, "administratie_betalingen.html", ctx(
        request, "administratie", bankstand=bankstand, o=o, start=start, bijgewerkt=bijgewerkt, status=stukken.STATUS, melding=melding, fout=fout,
        dubbel=dubbel, drive_inst=drive_inst, drive_tellers=drive_tellers, google=google, drive_taak=drive_taak, links=links, per=per,
        redenen=betalingen.REDENEN))


@router.post("/administratie/betaling/{regel}/niet-dubbel")
async def betaling_niet_dubbel(request: Request, regel: str):
    """Deze betaling en deze factuur zijn twee verschillende dingen (bijvoorbeeld de premie van december en die van januari)."""
    controleer_herkomst(request)
    regel = _regel_id(regel)
    boekstuk = str((await request.form()).get("boekstuk") or "")
    if not boekstuk.isdigit():
        raise HTTPException(400)
    with db.pool.connection() as c:
        c.execute("INSERT INTO adm_niet_dubbel (regel, boekstuk) VALUES (%s, %s) ON CONFLICT DO NOTHING", (regel, boekstuk))
        stukken.log(c, None, f"betaling {regel} en boekstuk {boekstuk}: niet dubbel", "scherm")
    return _naar("/administratie/betalingen", melding=f"Boekstuk {boekstuk} is niet dubbel met deze betaling. De melding is weg.")


@router.post("/administratie/btw-ingediend")
async def btw_ingediend(request: Request):
    """Martijn vinkt aan dat de btw-aangifte over een maand is ingediend (of zet dat terug)."""
    controleer_herkomst(request)
    f = await request.form()
    try:
        jaar, maand = int(f.get("jaar") or 0), int(f.get("maand") or 0)
    except ValueError:
        raise HTTPException(400) from None
    if not (2000 <= jaar <= 2100 and 1 <= maand <= 12):
        raise HTTPException(400)
    with db.pool.connection() as c:
        if f.get("actie") == "terug":
            aangifte.terugzetten(c, jaar, maand)
            melding = "Teruggezet."
        else:
            aangifte.indienen(c, jaar, maand)
            melding = "Genoteerd. De betalingen van die maand verdwijnen uit de lijst."
    return _naar("/administratie/betalingen", melding=melding)


@router.post("/administratie/drive/instellingen")
async def drive_instellingen(request: Request):
    controleer_herkomst(request)
    f = await request.form()
    try:
        koppeling = int(f.get("koppeling") or 0) or None
    except ValueError:
        koppeling = None
    with db.pool.connection() as c:
        drive_facturen.bewaar_instellingen(c, koppeling, str(f.get("map") or "").strip(), f.get("automatisch") == "1")
    _drive_op_achtergrond()
    return _naar("/administratie/betalingen", melding="Opgeslagen. Buurmanitor kijkt nu in de map; ververs over een minuut.")


@router.post("/administratie/drive/zoeken")
async def drive_zoeken(request: Request):
    controleer_herkomst(request)
    _drive_op_achtergrond()
    return _naar("/administratie/betalingen", melding="Buurmanitor kijkt nu in Google Drive. Ververs over een minuut.")


def _drive_op_achtergrond():
    import threading  # pylint: disable=import-outside-toplevel

    from ..kern import planner  # pylint: disable=import-outside-toplevel
    threading.Thread(target=lambda: planner.draai(db.achtergrond, "administratie_drive", forceer=True), daemon=True,
                     name="administratie-drive").start()


@router.post("/administratie/betaling/{regel}/drive/{fid}")
async def betaling_drive(request: Request, regel: str, fid: str):
    controleer_herkomst(request)
    regel = _regel_id(regel)

    def doe():
        with db.pool.connection() as c:
            return drive_facturen.koppelen(c, fid[:100], regel, "scherm")
    try:
        sid, nieuw = await asyncio.to_thread(doe)
    except (drive_facturen.DriveFout, drive_facturen.drive.BronFout, stukken.StukFout) as e:
        return _naar("/administratie/betalingen", fout=str(e))
    if nieuw:
        verwerken.op_achtergrond()
    return _naar("/administratie/betalingen", melding=f"Gekoppeld (stuk {sid}). Buurmanitor leest de factuur uit; daarna zie je het voorstel.")


@router.post("/administratie/betaling/{regel}/factuur")
async def betaling_factuur(request: Request, regel: str):
    controleer_herkomst(request)
    regel = _regel_id(regel)
    f = await request.form()
    b = f.get("bestand")
    if not b or not getattr(b, "filename", ""):
        return _naar("/administratie/betalingen", fout="Kies eerst het bestand met de factuur.")
    data = await b.read()
    with db.pool.connection() as c:
        r = betalingen.betaling(c, regel)
        if not r:
            return _naar("/administratie/betalingen", fout="Deze betaling staat niet meer open in Exact.")
        try:
            sid, nieuw = stukken.toevoegen(c, "upload", b.filename, b.content_type or "", data, ref=f"bank:{regel}",
                                           notitie=betalingen.notitie(r))
        except stukken.StukFout as e:
            return _naar("/administratie/betalingen", fout=str(e))
        if not nieuw:
            verwerken.koppel_betaling(c, sid, regel)
    if nieuw:
        verwerken.op_achtergrond()
    return _naar("/administratie/betalingen", melding=f"Factuur ontvangen (stuk {sid}). Buurmanitor leest hem uit; daarna zie je het voorstel "
                                                      "bij Stukken en in Telegram.")


@router.post("/administratie/betaling/{regel}/geen")
async def betaling_geen(request: Request, regel: str):
    controleer_herkomst(request)
    regel = _regel_id(regel)
    f = await request.form()
    reden = str(f.get("reden") or "")
    if reden not in betalingen.REDENEN:
        return _naar("/administratie/betalingen", fout="Kies een reden waarom er geen factuur nodig is.")
    notitie = str(f.get("notitie") or "")[:200]
    if reden == "anders" and not notitie.strip():
        return _naar("/administratie/betalingen", fout="Bij 'Anders' graag een korte toelichting.")
    with db.pool.connection() as c:
        c.execute("""INSERT INTO adm_bank (regel, status, notitie, reden) VALUES (%s, 'geen_factuur', %s, %s)
                     ON CONFLICT (regel) DO UPDATE SET status = EXCLUDED.status, notitie = EXCLUDED.notitie, reden = EXCLUDED.reden,
                       bijgewerkt = now()""", (regel, notitie, reden))
        stukken.log(c, None, f"betaling {regel}: geen factuur nodig ({betalingen.REDENEN[reden][0]})", "scherm")
    return _naar("/administratie/betalingen", melding=f"Gemarkeerd: {betalingen.REDENEN[reden][0]}.")


@router.post("/administratie/betaling/{regel}/exact-factuur")
async def betaling_exact_factuur(request: Request, regel: str):
    """Een betaling koppelen aan een openstaande factuur die al in Exact staat (bijvoorbeeld een verkoopfactuur die in
    Exact is gemaakt). Buurmanitor legt het vast en zet hem bij 'alleen nog afletteren'; afletteren gebeurt in Exact."""
    controleer_herkomst(request)
    regel = _regel_id(regel)
    f = await request.form()
    hid = str(f.get("hid") or "")
    with db.pool.connection() as c:
        r = betalingen.betaling(c, regel)
        if not r:
            return _naar("/administratie/betalingen", fout="Deze betaling staat niet meer open in Exact.")
        soort = "open_inkoop" if r["bedrag"] < 0 else "open_verkoop"
        post = c.execute("SELECT gegevens FROM exact_stam WHERE soort = %s AND sleutel = %s", (soort, hid)).fetchone()
        if not post:
            return _naar("/administratie/betalingen", fout="Die factuur staat niet (meer) open in Exact. Klik bij Administratie op Nu bijwerken.")
        p = post["gegevens"]
        c.execute("""INSERT INTO adm_bank (regel, status, factuur) VALUES (%s, 'factuur', %s)
                     ON CONFLICT (regel) DO UPDATE SET status = 'factuur', factuur = EXCLUDED.factuur, reden = '', bijgewerkt = now()""",
                  (regel, json.dumps(p)))
        stukken.log(c, None, f"betaling {regel} gekoppeld aan factuur {betalingen.factuurnummer(p)} van {p.get('AccountName')}", "scherm")
    return _naar("/administratie/betalingen", melding=f"Gekoppeld aan factuur {betalingen.factuurnummer(p)} van {p.get('AccountName')}. "
                                                      "Hij staat nu bij 'alleen nog afletteren'.")


@router.post("/administratie/betaling/{regel}/terug")
async def betaling_terug(request: Request, regel: str):
    controleer_herkomst(request)
    regel = _regel_id(regel)
    with db.pool.connection() as c:
        c.execute("DELETE FROM adm_bank WHERE regel = %s", (regel,))
    return _naar("/administratie/betalingen", melding="De betaling staat weer bij 'factuur ontbreekt' (koppeling of reden weggehaald).")


# ---------------------------------------------------------------- toewijzingsregels voor Exact

@router.get("/administratie/toewijzing", response_class=HTMLResponse)
def toewijzing_lijst(request: Request, melding: str = "", fout: str = ""):
    with db.pool.connection() as c:
        toewijzing.bijwerken(c)
        rijen = toewijzing.lijst(c)
        gg = vs.Gegevens(c)
        rekeningen = [{"code": k, "naam": i.get("Description") or ""} for k, i in sorted(gg.rekeningen.items()) if not i.get("IsBlocked")]
        codes = [{"code": k, "naam": i.get("Description") or ""} for k, i in sorted(gg.codes.items()) if not i.get("IsBlocked")]
    return templates.TemplateResponse(request, "administratie_toewijzing.html", ctx(
        request, "administratie", rijen=rijen, rekeningen=rekeningen, codes=codes, melding=melding, fout=fout))


@router.post("/administratie/toewijzing/{tid}")
async def toewijzing_actie(request: Request, tid: int):
    controleer_herkomst(request)
    f = await request.form()
    actie = str(f.get("actie") or "")
    status = {"akkoord": "akkoord", "afwijzen": "afgewezen", "gemaakt": "gemaakt", "terug": "voorstel"}.get(actie)
    if not status:
        raise HTTPException(400)
    with db.pool.connection() as c:
        gg = vs.Gegevens(c)
        r = c.execute("SELECT * FROM adm_toewijzing WHERE id = %s", (tid,)).fetchone()
        if not r:
            raise HTTPException(404)
        woorden = str(f.get("woorden") or r["woorden"]).strip()[:60] or r["woorden"]
        rekening = str(f.get("rekening") or r["rekening"])
        code = str(f.get("btw_code") if f.get("btw_code") is not None else r["btw_code"])
        if rekening not in gg.rekeningen or (code and code not in gg.codes):
            return _naar("/administratie/toewijzing", fout="Die rekening of btw-code bestaat niet in Exact.")
        c.execute("UPDATE adm_toewijzing SET status = %s, woorden = %s, rekening = %s, btw_code = %s, bijgewerkt = now() WHERE id = %s",
                  (status, woorden, rekening, code, tid))
        stukken.log(c, None, f"toewijzingsregel '{woorden}': {status}", "scherm", rekening=rekening, btw_code=code)
    return _naar("/administratie/toewijzing", melding="Bijgewerkt.")


# ---------------------------------------------------------------- openstaande verkoopfacturen

@router.get("/administratie/debiteuren", response_class=HTMLResponse)
def debiteuren_lijst(request: Request, melding: str = "", fout: str = ""):
    with db.pool.connection() as c:
        o = debiteuren.overzicht(c)
        herinnerd = herinnering.eerdere(c)
        links = api.boeking_links(c, [f["boekstuk"] for f in o["facturen"] + o["afgedaan"]]
                                  + [(f["afgehandeld"].get("info") or {}).get("boekstuk") for f in o["afgedaan"]])
        bijgewerkt = c.execute("""SELECT greatest((SELECT max(bijgewerkt) FROM exact_stam WHERE soort = 'open_verkoop'),
                                    (SELECT bijgewerkt FROM exact_sync WHERE bron = 'open_verkoop')) AS t""").fetchone()["t"]
    return templates.TemplateResponse(request, "administratie_debiteuren.html", ctx(
        request, "administratie", o=o, links=links, herinnerd=herinnerd, bijgewerkt=bijgewerkt, melding=melding, fout=fout))


def _herinnering_scherm(request, c, f, m=None, **extra):
    return templates.TemplateResponse(request, "administratie_herinnering.html", ctx(
        request, "administratie", f=f, m=m or herinnering.voorstel(c, f), eerder=herinnering.eerdere(c).get(str(f["hid"])),
        afzenders=[a for a, _ in verkoop.afzenders(c)], **extra))


@router.get("/administratie/debiteuren/{hid}/herinnering", response_class=HTMLResponse)
def debiteur_herinnering(request: Request, hid: str):
    with db.pool.connection() as c:
        f = herinnering.factuur(c, hid[:40])
        if not f:
            return _naar("/administratie/debiteuren", fout="Deze factuur staat niet (meer) open.")
        return _herinnering_scherm(request, c, f)


@router.post("/administratie/debiteuren/{hid}/herinnering", response_class=HTMLResponse)
async def debiteur_herinnering_klaarzetten(request: Request, hid: str):
    """De conceptmail met de factuur klaarzetten. Gaat het mis, dan blijft staan wat Martijn invulde."""
    controleer_herkomst(request)
    form = await request.form()
    m = {k: str(form.get(k) or "").replace("\r\n", "\n").strip()[:n] for k, n in (("mail_van", 200), ("mail_aan", 300), ("onderwerp", 150), ("tekst", 5000))}

    def doe():
        with db.pool.connection() as c:
            f = herinnering.factuur(c, hid[:40])
            if not f:
                return _naar("/administratie/debiteuren", fout="Deze factuur staat niet (meer) open.")
            try:
                klaar, link = herinnering.klaarzetten(c, f, m)
            except verkoop.VerkoopFout as e:
                return _herinnering_scherm(request, c, f, m, fout=str(e))
            return _herinnering_scherm(request, c, f, m, klaar=klaar, link=link)
    return await asyncio.to_thread(doe)


@router.get("/administratie/debiteuren/{hid}/factuur.pdf")
def debiteur_factuur(hid: str):
    with db.pool.connection() as c:
        f = herinnering.factuur(c, hid[:40])
        if not f:
            raise HTTPException(404)
        try:
            data = herinnering.pdf(c, f)
        except (verkoop.VerkoopFout, api.ExactFout) as e:
            raise HTTPException(404, str(e)) from e
    return Response(data, media_type="application/pdf", headers={
        "Content-Disposition": "inline; filename*=UTF-8''" + quote(f"Factuur {f['nummer']}.pdf", safe=""), "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})


@router.post("/administratie/debiteuren/verversen")
async def debiteuren_verversen(request: Request):
    """Onder het slot van de gewone administratieronde, zodat ze nooit tegelijk ophalen."""
    controleer_herkomst(request)
    uit = await asyncio.to_thread(planner.draai, db.achtergrond, "administratie", True, debiteuren.verversen)
    if uit is None:
        return _naar("/administratie/debiteuren", fout="Buurmanitor is al aan het ophalen. Probeer het over een minuut opnieuw.")
    if uit.startswith("fout: "):
        return _naar("/administratie/debiteuren", fout="Verversen lukte niet: " + uit.removeprefix("fout: "))
    return _naar("/administratie/debiteuren", melding=uit)


@router.post("/administratie/debiteuren/koppel-zekere")
async def debiteuren_koppel_zekere(request: Request):
    controleer_herkomst(request)
    with db.pool.connection() as c:
        n = debiteuren.koppel_zekere(c)
    return _naar("/administratie/debiteuren", melding=f"{n} {'factuur' if n == 1 else 'facturen'} gekoppeld op ordernummer. Afletteren gebeurt nog in Exact.")


@router.post("/administratie/debiteuren/{hid}/koppelen")
async def debiteur_koppelen(request: Request, hid: str):
    controleer_herkomst(request)
    f = await request.form()
    with db.pool.connection() as c:
        try:
            uit = debiteuren.koppelen(c, hid[:40], str(f.get("bron") or ""), str(f.get("ref") or "")[:100])
        except ValueError as e:
            return _naar("/administratie/debiteuren", fout=str(e))
    return _naar("/administratie/debiteuren", melding=uit + " Afletteren gebeurt nog in Exact.")


@router.post("/administratie/debiteuren/{hid}/geen-match")
async def debiteur_geen_match(request: Request, hid: str):
    controleer_herkomst(request)
    f = await request.form()
    with db.pool.connection() as c:
        try:
            uit = debiteuren.afwijzen(c, hid[:40], str(f.get("bron") or ""), str(f.get("ref") or "")[:100])
        except ValueError as e:
            return _naar("/administratie/debiteuren", fout=str(e))
    return _naar("/administratie/debiteuren", melding=uit)


@router.post("/administratie/debiteuren/{hid}/suggesties-terug")
async def debiteur_suggesties_terug(request: Request, hid: str):
    controleer_herkomst(request)
    with db.pool.connection() as c:
        uit = debiteuren.afwijzing_terug(c, hid[:40])
    return _naar("/administratie/debiteuren", melding=uit)


@router.post("/administratie/debiteuren/{hid}/terug")
async def debiteur_terug(request: Request, hid: str):
    controleer_herkomst(request)
    with db.pool.connection() as c:
        r = c.execute("SELECT status FROM adm_debiteur WHERE hid = %s", (hid[:40],)).fetchone()
        if r and r["status"] == "oninbaar":
            return _naar("/administratie/debiteuren", fout="Deze factuur is afgeschreven met een creditnota in Exact; dat draai je in Exact terug.")
        c.execute("DELETE FROM adm_debiteur WHERE hid = %s", (hid[:40],))
        stukken.log(c, None, f"koppeling van verkoopfactuur (HID {hid[:40]}) weggehaald", "scherm")
    return _naar("/administratie/debiteuren", melding="Ontkoppeld.")


@router.get("/administratie/debiteuren/{hid}/afschrijven", response_class=HTMLResponse)
def debiteur_afschrijven(request: Request, hid: str, rekening: str = "", met_btw: str = "1", reden: str = "", soort: str = "",
                          fout: str = ""):
    with db.pool.connection() as c:
        v, probleem = debiteuren.afschrijf_voorstel(c, hid[:40], rekening, met_btw == "1", reden[:60], soort)
        gg = vs.Gegevens(c)
        rekeningen = [{"code": k, "naam": i.get("Description") or ""} for k, i in sorted(gg.rekeningen.items())
                      if gg.is_resultaat(k) and i.get("BalanceType") != "B"]
        links = api.boeking_links(c, [v["boekstuk_factuur"]] if v else [])
    return templates.TemplateResponse(request, "administratie_afschrijven.html", ctx(
        request, "administratie", v=v, probleem=probleem, hid=hid, rekeningen=rekeningen, met_btw=met_btw == "1", reden=reden, links=links,
        fout=fout, soorten=debiteuren.SOORTEN))


@router.post("/administratie/debiteuren/{hid}/afschrijven")
async def debiteur_afschrijven_boeken(request: Request, hid: str):
    """Na akkoord: de creditnota boeken in Exact."""
    controleer_herkomst(request)
    f = await request.form()
    rekening, met_btw, reden = str(f.get("rekening") or ""), f.get("met_btw") == "1", str(f.get("reden") or "")[:60]
    soort = str(f.get("soort") or "oninbaar")

    def doe():
        with db.pool.connection() as c:
            return debiteuren.afschrijven(c, hid[:40], rekening, met_btw, reden, soort)
    try:
        uit = await asyncio.to_thread(doe)
    except api.ExactFout as e:
        return _naar(f"/administratie/debiteuren/{quote(hid[:40])}/afschrijven", fout=f"Exact gaf een fout: {e}", rekening=rekening,
                     met_btw="1" if met_btw else "0", reden=reden, soort=soort)
    if not uit.startswith("Afgeschreven"):
        return _naar(f"/administratie/debiteuren/{quote(hid[:40])}/afschrijven", fout=uit, rekening=rekening, met_btw="1" if met_btw else "0",
                     reden=reden, soort=soort)
    return _naar("/administratie/debiteuren", melding=uit + " Letter de creditnota in Exact af tegen de factuur.")

# ---------------------------------------------------------------- Stripe (kaartverkoop via Ticket Tailor)

@router.get("/administratie/stripe", response_class=HTMLResponse)
def stripe_lijst(request: Request, melding: str = "", fout: str = ""):
    with db.pool.connection() as c:
        uitbetalingen = stripe_boeken.verrijk(c, stripe.overzicht(c))
        links = api.boeking_links(c, [u["bank"]["boekstuk"] for u in uitbetalingen if u["bank"]] + [u["verkoop"] for u in uitbetalingen if u["verkoop"]],
                                  {u["verkoop"]: u["boek_info"]["entry"] for u in uitbetalingen if u["verkoop"] and (u["boek_info"] or {}).get("entry")})
    return templates.TemplateResponse(request, "administratie_stripe.html", ctx(
        request, "administratie", uitbetalingen=uitbetalingen, links=links, actief=bool(config.STRIPE_SLEUTEL), melding=melding, fout=fout))


@router.post("/administratie/stripe/{uid}/boeken")
async def stripe_boeken_(request: Request, uid: str):
    """Na akkoord: de kaartverkoop in deze uitbetaling boeken in Exact."""
    controleer_herkomst(request)

    def doe():
        with db.pool.connection() as c:
            return stripe_boeken.boek(c, uid[:80])
    uit = await asyncio.to_thread(doe)
    return _naar("/administratie/stripe", **({"melding": uit} if uit.startswith("Geboekt") else {"fout": uit}))


@router.get("/administratie/stripe/{uid}/specificatie")
def stripe_specificatie(uid: str):
    """De specificatie (pdf) die bij de boeking in Exact komt, vooraf te bekijken."""
    with db.pool.connection() as c:
        u = next((x for x in stripe_boeken.verrijk(c, stripe.overzicht(c)) if x["id"] == uid), None)
    if not u or not u["boeking"]:
        raise HTTPException(404)
    return Response(stripe_boeken.specificatie(u, u["boeking"]), media_type="application/pdf",
                    headers={"Content-Disposition": f"inline; filename=stripe-{u['aankomst']:%Y-%m-%d}.pdf", "X-Content-Type-Options": "nosniff"})


@router.post("/administratie/stripe/verversen")
async def stripe_verversen(request: Request):
    controleer_herkomst(request)
    if not config.STRIPE_SLEUTEL:
        return _naar("/administratie/stripe", fout="Er is nog geen Stripe-sleutel.")

    def doe():
        with db.achtergrond.connection() as c:
            return stripe.ophalen(c)
    try:
        uit = await asyncio.to_thread(doe)
    except stripe.StripeFout as e:
        return _naar("/administratie/stripe", fout=f"Ophalen lukte niet: {e}")
    return _naar("/administratie/stripe", melding=f"Opgehaald uit Stripe: {uit}.")
