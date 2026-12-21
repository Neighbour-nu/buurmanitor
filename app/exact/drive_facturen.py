"""Facturen uit Google Drive koppelen aan betalingen zonder factuur.

Bram zet factuurbijlagen uit de mail in een map in Google Drive (bijvoorbeeld Administratie/Facturen/{jaar}). Elk half
uur kijkt Buurmanitor welke bestanden daar nieuw zijn, haalt de tekst uit de pdf en zoekt de bedragen erin (zonder
Claude: dat is snel en kost niets). Daarna legt hij elke betaling zonder factuur naast die bestanden:
- hetzelfde bedrag in de factuur, de naam van de tegenpartij in de bestandsnaam of bovenaan de factuur, en een datum
  in de buurt van de betaling: dat telt op tot een score;
- is er precies één bestand dat sterk past (bedrag en naam), en staat automatisch koppelen aan, dan koppelt Buurmanitor
  het meteen. Het bestand wordt een stuk bij die betaling en gaat door de gewone stroom: uitlezen, voorstel, vragen,
  en boeken pas na akkoord;
- anders staan de beste kandidaten bij de betaling, met een knop Koppelen.
"""
import datetime as dt
import json
import re
from decimal import Decimal

from ..bram import betaling as bram_betaling
from ..bram import drive
from ..kern import bestanden, config, planner
from . import betalingen, stukken
from . import voorstel as vs

INST = {"koppeling": "adm_drive_koppeling", "map": "adm_drive_map", "automatisch": "adm_drive_automatisch", "laatst": "adm_drive_laatst"}
PER_RONDE = 40
MAX_GROOTTE = 10 * 1024 * 1024
STERK = 8
ALGEMEEN = {"factuur", "invoice", "nota", "pdf", "betaling", "zakelijke", "rekening", "via", "van", "voor", "kosten", "bijlage", "nederland",
            "ref", "omschrijving", "incasso", "europe", "limited", "technology", "payments", "online"}
DATUM_IN_NAAM = re.compile(r"(20\d\d)-(\d\d)-(\d\d)")


class DriveFout(Exception):
    pass


def instellingen(c):
    """Account, map en automatisch koppelen. Zonder eigen keuze: de eerste regel van Bram die bijlagen in Drive zet."""
    eigen = {r["sleutel"]: r["waarde"] for r in c.execute("SELECT sleutel, waarde FROM instellingen WHERE sleutel = ANY(%s)", (list(INST.values()),))}
    uit = {"koppeling": int(eigen[INST["koppeling"]]) if (eigen.get(INST["koppeling"]) or "").isdigit() else None,
           "map": eigen.get(INST["map"]) or "", "automatisch": eigen.get(INST["automatisch"], "1") == "1", "laatst": eigen.get(INST["laatst"])}
    if not uit["koppeling"] or not uit["map"]:
        r = c.execute("""SELECT acties FROM post_regels WHERE (acties->>'drive') IS NOT NULL AND coalesce(acties->>'drive_map', '') <> ''
                         ORDER BY (voorwaarden->>'factuur' = 'true') DESC, id LIMIT 1""").fetchone()
        if r:
            uit["koppeling"] = uit["koppeling"] or int(r["acties"]["drive"])
            uit["map"] = uit["map"] or r["acties"]["drive_map"]
            uit["uit_regel"] = True
    return uit


def bewaar_instellingen(c, koppeling, map_, automatisch):
    for sleutel, waarde in ((INST["koppeling"], str(koppeling or "")), (INST["map"], map_[:400]), (INST["automatisch"], "1" if automatisch else "0")):
        c.execute("""INSERT INTO instellingen (sleutel, waarde) VALUES (%s, %s)
                     ON CONFLICT (sleutel) DO UPDATE SET waarde = EXCLUDED.waarde""", (sleutel, waarde))


def mappen(pad, jaren):
    """De mappen om in te kijken, met hoe diep: {jaar} wordt elk jaar; bij {maand} of {afzender} kijkt hij in de map
    erboven en de mappen daaronder. Pure functie. Geeft [(pad, diepte)]."""
    uit = []
    for jaar in sorted(jaren):
        p = pad.replace("{jaar}", str(jaar))
        m = re.search(r"\{(maand|afzender|account)\}", p)
        if m:
            uit.append((p[:m.start()].rstrip("/ "), 2))
        else:
            uit.append((p, 1))
    gezien, schoon = set(), []
    for p, d in uit:
        if p not in gezien:
            gezien.add(p)
            schoon.append((p, d))
    return schoon


def _datum(naam, gewijzigd):
    m = DATUM_IN_NAAM.search(naam or "")
    if m:
        try:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    return gewijzigd.date() if gewijzigd else None


def lees_bestand(naam, mime, data):
    """Tekst bovenaan, alle bedragen en het totaal uit een pdf (of e-factuur). Pure functie. Foto's: niets."""
    tekst = ""
    try:
        if mime == "application/pdf" or naam.lower().endswith(".pdf"):
            tekst = bestanden.tekst_uit("x.pdf", data)
        elif naam.lower().endswith(".xml"):
            tekst = data[:200_000].decode("utf-8", "ignore")
    except Exception:  # noqa: BLE001 (een kapotte pdf: dan alleen op naam)
        tekst = ""
    bedragen = set()
    for m in bram_betaling.BEDRAG.finditer(tekst):
        ruw = (m.group(1) or m.group(2) or "").replace(" ", "")
        try:
            waarde = Decimal(ruw.replace(".", "").replace(",", ".")) if "," in ruw else Decimal(ruw)
        except ArithmeticError:
            continue
        bedragen.add(f"{abs(waarde):.2f}")
    ubl_totaal = None
    for m in re.finditer(r"<cbc:(PayableAmount|TaxInclusiveAmount)[^>]*>([\d.]+)<", tekst):
        bedragen.add(f"{Decimal(m.group(2)):.2f}")
        ubl_totaal = ubl_totaal or f"{Decimal(m.group(2)):.2f}"
    totaal = bram_betaling.bedrag(tekst) if not ubl_totaal else None
    totaal = ubl_totaal or (totaal.replace("€", "").replace(".", "").replace(",", ".").strip() if totaal else None)
    kop = schoon(re.sub(r"\[pagina \d+\]|\s+", " ", tekst[:1500]).strip())[:1000]
    return kop, sorted(bedragen), totaal


def schoon(tekst):
    """Tekst zonder NUL-tekens en andere stuurtekens (sommige pdf's hebben die; PostgreSQL weigert ze). Pure functie."""
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", tekst or "")


def bijwerken(c, nu=None):
    """Nieuwe bestanden in de Drive-map lezen. Geeft een korte uitslag."""
    from ..bram import sync  # pylint: disable=import-outside-toplevel
    inst = instellingen(c)
    if not inst["koppeling"] or not inst["map"]:
        return "Drive: nog geen map ingesteld"
    k = c.execute("SELECT * FROM post_koppelingen WHERE id = %s", (inst["koppeling"],)).fetchone()
    if not k or k["soort"] != "google" or not k["drive"]:
        raise DriveFout("Het Google-account voor Drive is niet (meer) gekoppeld of heeft geen toestemming voor Drive.")
    tok = sync.toegang(c, k)
    nu = nu or dt.datetime.now(config.TZ)
    jaren = {nu.year, (nu - dt.timedelta(days=100)).year}
    bekend = {r["id"] for r in c.execute("SELECT id FROM adm_drive")}
    nieuw = gevonden = 0
    for pad, diepte in mappen(inst["map"], jaren):
        mid = drive.zoek_map(tok, pad)
        if not mid:
            continue
        for f in drive.lijst(tok, mid, diepte):
            gevonden += 1
            if f["id"] in bekend or nieuw >= PER_RONDE:
                continue
            naam, mime = f.get("name") or "", f.get("mimeType") or ""
            if not stukken.bruikbaar(naam, mime):
                continue
            gewijzigd = dt.datetime.fromisoformat(f["modifiedTime"].replace("Z", "+00:00")) if f.get("modifiedTime") else None
            kop, bedragen_, totaal, fout = "", [], None, ""
            naam = schoon(naam)
            if int(f.get("size") or 0) <= MAX_GROOTTE:
                try:
                    kop, bedragen_, totaal = lees_bestand(naam, mime, drive.downloaden(tok, f["id"]))
                except drive.BronFout as e:
                    fout = str(e)[:300]
                except Exception as e:  # noqa: BLE001 (één vreemd bestand mag de rest niet tegenhouden)
                    fout = f"niet te lezen: {str(e)[:200]}"
            c.execute("""INSERT INTO adm_drive (id, naam, mime, map, grootte, gewijzigd, datum, kop, bedragen, totaal, fout)
                         VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (id) DO NOTHING""",
                      (f["id"], naam[:300], mime, pad, int(f.get("size") or 0), gewijzigd, _datum(naam, gewijzigd), kop,
                       json.dumps(bedragen_), totaal, fout))
            nieuw += 1
    c.execute("""INSERT INTO instellingen (sleutel, waarde) VALUES (%s, %s)
                 ON CONFLICT (sleutel) DO UPDATE SET waarde = EXCLUDED.waarde""", (INST["laatst"], nu.isoformat()))
    return f"Drive: {gevonden} bestanden, {nieuw} nieuw gelezen"


def _woorden(tekst):
    return {w for w in vs.naam_sleutel(tekst).split() if len(w) >= 3 and w not in ALGEMEEN and not w.isdigit()}


def score(r, b):
    """Hoe goed past bestand b bij bankregel r? (score, redenen). Pure functie."""
    punten, redenen = 0, []
    bedrag = f"{abs(Decimal(str(r['bedrag']))):.2f}"
    if b.get("totaal") is not None and f"{Decimal(str(b['totaal'])):.2f}" == bedrag:
        punten += 6
        redenen.append("totaal gelijk aan de betaling")
    elif bedrag in (b.get("bedragen") or []):
        punten += 5
        redenen.append("bedrag staat in de factuur")
    bank = _woorden(f"{r.get('relatie_naam') or ''} {r.get('omschrijving') or ''}")
    if bank & _woorden(b.get("naam")):
        punten += 3
        redenen.append("naam in de bestandsnaam")
    elif bank & _woorden((b.get("kop") or "")[:500]):
        punten += 3
        redenen.append("naam bovenaan de factuur")
    if b.get("datum"):
        dagen = (r["datum"] - b["datum"]).days
        if -10 <= dagen <= 60:
            punten += 1
        elif abs(dagen) > 120:
            punten -= 2
    return punten, redenen


def kandidaten(r, bestanden_):
    """De bestanden die bij deze betaling kunnen horen, beste eerst (alleen met enige score). Pure functie."""
    uit = []
    for b in bestanden_:
        s, redenen = score(r, b)
        if s >= 3:
            uit.append({**b, "score": s, "redenen": redenen})
    return sorted(uit, key=lambda x: (-x["score"], x["naam"]))[:3]


def vrije_bestanden(c):
    return [dict(b) for b in c.execute("SELECT * FROM adm_drive WHERE stuk_id IS NULL AND fout = ''")]


def koppelen(c, fid, regel_id, door="scherm"):
    """Een bestand uit Drive als stuk bij een betaling. Geeft het stuk-id."""
    from ..bram import sync  # pylint: disable=import-outside-toplevel
    from . import verwerken  # pylint: disable=import-outside-toplevel
    b = c.execute("SELECT * FROM adm_drive WHERE id = %s", (fid,)).fetchone()
    r = betalingen.betaling(c, regel_id)
    if not b or not r:
        raise DriveFout("Dit bestand of deze betaling bestaat niet (meer).")
    inst = instellingen(c)
    k = c.execute("SELECT * FROM post_koppelingen WHERE id = %s", (inst["koppeling"],)).fetchone()
    if not k:
        raise DriveFout("Het Google-account voor Drive is niet meer gekoppeld.")
    data = drive.downloaden(sync.toegang(c, k), fid)
    sid, nieuw = stukken.toevoegen(c, "drive", b["naam"], b["mime"], data, ref=f"bank:{regel_id}", notitie=betalingen.notitie(r))
    if not nieuw:
        verwerken.koppel_betaling(c, sid, regel_id, door)
    c.execute("UPDATE adm_drive SET stuk_id = %s WHERE id = %s", (sid, fid))
    stukken.log(c, sid, f"uit Google Drive gekoppeld aan de betaling: {b['naam']}", door, drive=fid)
    return sid, nieuw


def automatisch(c, start):
    """Sterke en eenduidige combinaties meteen koppelen. Geeft het aantal."""
    vrij = vrije_bestanden(c)
    if not vrij:
        return 0
    gekoppeld = 0
    gebruikt = set()
    for r in betalingen.overzicht(c, start)["ontbreekt"]:
        if r["stuk"] or r["hint"]:
            continue
        k = [x for x in kandidaten(r, vrij) if x["id"] not in gebruikt]
        if not k or k[0]["score"] < STERK or (len(k) > 1 and k[1]["score"] > k[0]["score"] - 3):
            continue
        try:
            koppelen(c, k[0]["id"], r["id"], "automatisch")
        except (DriveFout, drive.BronFout, stukken.StukFout):
            continue
        gebruikt.add(k[0]["id"])
        gekoppeld += 1
    return gekoppeld


@planner.taak("administratie_drive", elke=dt.timedelta(minutes=30))
def ronde(c):
    from . import verwerken  # pylint: disable=import-outside-toplevel
    from .web import venster  # pylint: disable=import-outside-toplevel
    try:
        uit = bijwerken(c)
    except (DriveFout, drive.BronFout) as e:
        return f"Drive: {e}"
    if instellingen(c)["automatisch"]:
        n = automatisch(c, venster()[1])
        if n:
            verwerken.op_achtergrond()
            uit += f"; {n} automatisch gekoppeld aan een betaling"
    return uit
