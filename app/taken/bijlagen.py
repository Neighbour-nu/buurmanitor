"""Bijlagen bij taken: bestanden die je zelf bij een taak opslaat (een offerte, een brief, een foto van een bon).

Ze staan in de database (tabel taak_bestanden), zodat ze met de dagelijkse back-up meegaan en met de taak verdwijnen
als je die verwijdert. Openen kan alleen via Buurmanitor (achter de inlog). Wat een browser veilig kan laten zien
(pdf, afbeeldingen, platte tekst) opent in een nieuw tabblad; al het andere wordt gedownload.
"""
import re
import unicodedata
from urllib.parse import quote

MAX_BESTAND = 25 * 1024 * 1024  # 25 MB per bestand
MAX_PER_KEER = 10
VEILIG_TONEN = {"application/pdf", "image/png", "image/jpeg", "image/gif", "image/webp", "text/plain"}
TYPES = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
         ".webp": "image/webp", ".txt": "text/plain", ".md": "text/plain", ".csv": "text/csv", ".eml": "message/rfc822",
         ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
         ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
         ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
         ".zip": "application/zip", ".heic": "image/heic"}

SUBQUERY = """(SELECT coalesce(json_agg(json_build_object('id', tb.id, 'naam', tb.naam, 'grootte', tb.grootte) ORDER BY tb.id), '[]')
               FROM taak_bestanden tb WHERE tb.taak_id = t.id) AS bestanden"""


def schone_naam(naam):
    """Een bestandsnaam zonder map, stuurtekens of rare tekens (wel spaties, accenten en leestekens). Pure functie."""
    naam = unicodedata.normalize("NFC", str(naam or "")).replace("\\", "/").rsplit("/", 1)[-1]
    naam = re.sub(r"[\x00-\x1f\x7f<>:\"|?*]", "", naam).strip(" .")
    return naam[:150] or "bestand"


def soort(naam, opgegeven=""):
    """Het type van een bestand: liefst uit de extensie (de browser geeft vaak niets of iets algemeens). Pure functie."""
    ext = "." + naam.rsplit(".", 1)[-1].lower() if "." in naam else ""
    return TYPES.get(ext) or (opgegeven if opgegeven and "/" in opgegeven and len(opgegeven) < 100 else "application/octet-stream")


def grootte_tekst(n):
    """1,2 MB, 340 kB. Pure functie."""
    if n >= 1024 * 1024:
        return f"{n / 1024 / 1024:.1f} MB".replace(".", ",")
    return f"{max(1, round(n / 1024))} kB"


async def lees(f):
    """De meegestuurde bestanden uit een formulier (veld 'bijlage'). Geeft (bestanden, overgeslagen)."""
    uit, overgeslagen = [], []
    for b in f.getlist("bijlage"):
        if not hasattr(b, "read") or not getattr(b, "filename", ""):
            continue
        if len(uit) >= MAX_PER_KEER:
            overgeslagen.append(f"{b.filename} (hooguit {MAX_PER_KEER} per keer)")
            continue
        inhoud = await b.read(MAX_BESTAND + 1)
        naam = schone_naam(b.filename)
        if len(inhoud) > MAX_BESTAND:
            overgeslagen.append(f"{naam} (groter dan 25 MB)")
        elif not inhoud:
            overgeslagen.append(f"{naam} (leeg)")
        else:
            uit.append({"naam": naam, "type": soort(naam, b.content_type or ""), "inhoud": inhoud})
    return uit, overgeslagen


def opslaan(c, tid, bestanden):
    for b in bestanden:
        c.execute("INSERT INTO taak_bestanden (taak_id, naam, type, grootte, inhoud) VALUES (%s, %s, %s, %s, %s)",
                  (tid, b["naam"], b["type"], len(b["inhoud"]), b["inhoud"]))
    return len(bestanden)


def melding(n, overgeslagen):
    """De zin over de bijlagen achter 'Opgeslagen'. Pure functie."""
    delen = []
    if n:
        delen.append(f"{n} {'bijlage' if n == 1 else 'bijlagen'} toegevoegd")
    if overgeslagen:
        delen.append("niet toegevoegd: " + ", ".join(overgeslagen))
    return "; ".join(delen)


def koppen(naam, type_):
    """HTTP-koppen om een bijlage te openen of te downloaden. Pure functie."""
    tonen = type_ in VEILIG_TONEN
    k = {"Content-Disposition": f"{'inline' if tonen else 'attachment'}; filename*=UTF-8''{quote(naam)}",
         "X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=3600"}
    if type_ != "application/pdf":  # de pdf-viewer van de browser werkt niet met een strenge CSP
        k["Content-Security-Policy"] = "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; sandbox"
    return k
