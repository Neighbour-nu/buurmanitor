"""Aangeleverde stukken: facturen en bonnetjes die Buurmanitor uitleest, voorstelt en (na akkoord) in Exact boekt.

Een stuk komt binnen via een upload, een mailregel van Bram, een foto of bestand in Telegram, of de digitale postbus
van Exact. Hetzelfde bestand komt er maar één keer in (op de inhoud). De status loopt zo:

    nieuw -> (uitlezen en voorstel) -> vraag      : Buurmanitor heeft een vraag aan Martijn
                                     -> klaar      : voorstel staat klaar, wacht op akkoord
                                     -> dubbel     : staat al in Exact (bijvoorbeeld door Petra geboekt)
    klaar -> boeken (bezig) -> geboekt, of controle (geboekt maar het terugkijken wijkt af), of fout
    elk moment: genegeerd (Martijn: niet boeken)
"""
import hashlib
import io
import json
import os
import zipfile

from ..kern import config

STATUS = {
    "nieuw": "nieuw, wordt uitgelezen",
    "vraag": "vraag aan jou",
    "klaar": "wacht op akkoord",
    "boeken": "wordt geboekt",
    "geboekt": "geboekt",
    "controle": "geboekt, nakijken",
    "dubbel": "staat al in Exact",
    "genegeerd": "niet geboekt",
    "fout": "fout",
}
OPEN = ("nieuw", "vraag", "klaar", "boeken", "fout", "controle")
MAX_GROOTTE = 15 * 1024 * 1024
ZIP_MAX, ZIP_TOTAAL = 200, 300 * 1024 * 1024
BRONNEN = ("upload", "mail", "telegram", "postbus", "drive")
SOORTEN = {".pdf": "application/pdf", ".xml": "application/xml", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
           ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif"}


class StukFout(Exception):
    pass


class Loonstrook(StukFout):
    """Geen stuk om te boeken, maar een loonstrook: die is meteen verwerkt en gaat niet naar Claude. De tekst is de melding."""


def mime_van(naam, mime=""):
    """Het soort bestand op de naam, anders wat de afzender opgaf. Pure functie."""
    ext = os.path.splitext((naam or "").lower())[1]
    if ext in SOORTEN:
        return SOORTEN[ext]
    m = (mime or "").split(";")[0].strip().lower()
    return "application/xml" if m == "text/xml" else m


def bruikbaar(naam, mime=""):
    """Kan Buurmanitor dit uitlezen? pdf, e-factuur (xml) of een foto. Pure functie."""
    m = mime_van(naam, mime)
    return m in ("application/pdf", "application/xml") or m in ("image/jpeg", "image/png", "image/webp", "image/gif")


def uitpakken(naam, data):
    """De bruikbare bestanden in een zip: ([(naam, data)], aantal overgeslagen). StukFout als de zip niet te lezen is. Pure functie."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            items = [i for i in z.infolist() if not i.is_dir() and "__MACOSX" not in i.filename and not os.path.basename(i.filename).startswith(".")]
            goed = [i for i in items if bruikbaar(i.filename) and i.file_size <= MAX_GROOTTE]
            if len(goed) > ZIP_MAX or sum(i.file_size for i in goed) > ZIP_TOTAAL:
                raise StukFout(f"{naam} is te groot om in één keer uit te pakken. Maak er kleinere zips van (hooguit {ZIP_MAX} bestanden).")
            return [(os.path.basename(i.filename), z.read(i)) for i in goed], len(items) - len(goed)
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError, EOFError, ValueError) as e:  # RuntimeError: met wachtwoord
        raise StukFout(f"{naam} kan ik niet uitpakken. Is het een gewone zip zonder wachtwoord?") from e


def toevoegen(c, bron, naam, mime, data, ref="", notitie="", exact_document=None):
    """Een stuk in de inbox. Geeft (id, nieuw): bestond hetzelfde bestand al, dan het bestaande id en nieuw=False."""
    if bron not in BRONNEN:
        raise StukFout(f"Onbekende bron: {bron}")
    if not data:
        raise StukFout("Het bestand is leeg.")
    if len(data) > MAX_GROOTTE:
        raise StukFout(f"{naam} is te groot (meer dan {MAX_GROOTTE // 1024 // 1024} MB).")
    mime = mime_van(naam, mime)
    if not bruikbaar(naam, mime):
        raise StukFout(f"{naam}: alleen pdf, e-factuur (xml) of een foto kan ik uitlezen.")
    if mime == "application/pdf":
        from . import lonen  # pylint: disable=import-outside-toplevel  (lonen gebruikt deze module)
        if lonen.is_loonstrook(data):
            try:
                raise Loonstrook(f"{lonen.verwerk(c, data, bron)} Overmaken doe je bij Administratie > Lonen.".strip())
            except lonen.LoonFout as e:
                raise StukFout(f"{naam} is een loonstrook. {e}") from e
    h = hashlib.sha256(data).hexdigest()
    r = c.execute("""INSERT INTO adm_stukken (bron, ref, hash, naam, mime, data, notitie, exact_document)
                     VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (hash) DO NOTHING RETURNING id""",
                  (bron, ref[:300], h, (naam or "stuk").replace("\x00", "")[:200], mime, data, (notitie or "").replace("\x00", "")[:500],
                   exact_document)).fetchone()
    if r:
        log(c, r["id"], f"binnengekomen via {bron}: {naam}")
        return r["id"], True
    return c.execute("SELECT id FROM adm_stukken WHERE hash = %s", (h,)).fetchone()["id"], False


def haal(c, sid, met_data=False):
    velden = "*" if met_data else ", ".join(v for v in KOLOMMEN if v != "data")
    return c.execute(f"SELECT {velden} FROM adm_stukken WHERE id = %s", (sid,)).fetchone()


KOLOMMEN = ("id", "bron", "ref", "hash", "naam", "mime", "data", "notitie", "ontvangen", "status", "gelezen", "voorstel", "vragen",
            "waarschuwingen", "fout", "exact_document", "exact_entry", "exact_boekstuk", "telegram_bericht", "geboekt", "bijgewerkt", "prive_betaald",
            "declaratie_id", "overgemaakt", "bundel")


def bewaar(c, sid, **velden):
    """Velden van een stuk bijwerken (json-velden worden omgezet)."""
    if not velden:
        return
    zet, waarden = [], []
    for k, w in velden.items():
        assert k in KOLOMMEN and k not in ("id", "hash", "data"), k
        zet.append(f"{k} = %s")
        if k in ("gelezen", "voorstel", "vragen", "waarschuwingen") and w is not None:
            w = json.dumps(w, default=str, ensure_ascii=False).replace("\\u0000", "")
        elif isinstance(w, str):
            w = w.replace("\x00", "")
        waarden.append(w)
    c.execute(f"UPDATE adm_stukken SET {', '.join(zet)}, bijgewerkt = now() WHERE id = %s", (*waarden, sid))


def claim(c, sid, van, naar):
    """Status van 'van' (een van) naar 'naar', alleen als hij nog zo staat. Voorkomt dubbel boeken bij twee klikken."""
    van = [van] if isinstance(van, str) else list(van)
    return c.execute("UPDATE adm_stukken SET status = %s, bijgewerkt = now() WHERE id = %s AND status = ANY(%s) RETURNING id",
                     (naar, sid, van)).fetchone() is not None


def log(c, sid, wat, door="buurmanitor", **gegevens):
    c.execute("INSERT INTO adm_log (stuk_id, wat, door, gegevens) VALUES (%s, %s, %s, %s)",
              (sid, wat[:500], door, json.dumps(gegevens, default=str, ensure_ascii=False)))


def logboek(c, sid=None, aantal=100):
    return c.execute("""SELECT l.*, s.naam FROM adm_log l LEFT JOIN adm_stukken s ON s.id = l.stuk_id
                        WHERE %s::int IS NULL OR l.stuk_id = %s ORDER BY l.id DESC LIMIT %s""", (sid, sid, aantal)).fetchall()


def lijst(c, welke="open", aantal=200):
    statussen = list(OPEN) if welke == "open" else list(STATUS)
    return c.execute("""SELECT id, bron, naam, mime, ontvangen, status, gelezen, voorstel, vragen, fout, exact_boekstuk, geboekt, prive_betaald
                        FROM adm_stukken WHERE status = ANY(%s) ORDER BY (status = 'vraag') DESC, (status = 'klaar') DESC, ontvangen DESC
                        LIMIT %s""", (statussen, aantal)).fetchall()


def tellers(c):
    return {r["status"]: r["n"] for r in c.execute("SELECT status, count(*) AS n FROM adm_stukken GROUP BY status")}


def link(sid):
    return f"https://{config.PORTAL_HOST}/administratie/stuk/{sid}"
