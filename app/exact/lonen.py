"""Nettolonen overmaken: de loonstroken (pdf van Loket.nl) uitlezen en per medewerker een QR-code voor de bankapp.

- De strook wordt hier op de server gelezen, zonder Claude. Bewaard worden alleen naam, personeelsnummer, maand en het bedrag dat
  uitbetaald moet worden. De pdf zelf (met geboortedatum en loongegevens) wordt niet bewaard.
- Op de strook staat geen rekeningnummer. Dat vult Martijn één keer per medewerker in; het staat versleuteld in de kluis.
- Al betaald? Dat ziet Buurmanitor aan de bank: zelfde bedrag en dezelfde maand in de omschrijving. Lonen zijn elke maand gelijk,
  dus het bedrag alleen zegt niets.
- Buurmanitor boekt niets: Exact zet de betaling zelf op Tussenrekening nettolonen, en ZAAM boekt de loonjournaalposten.
"""
import calendar
import datetime as dt
import io
import re
from decimal import Decimal

from ..clara import kluis
from ..kern import config
from . import betalen, btw, ophalen, stukken

NUL = Decimal(0)
AANHEF = re.compile(r"^(?:DE HEER|DHR\.?|MEVROUW|MEVR\.?|MW\.?)\s+(.+)$", re.I)
TUSSEN = {"van", "de", "den", "der", "het", "ten", "ter", "te", "op", "in", "'t"}
VOORSCHOT = re.compile(r"voorschot.{0,20}(?:salaris|loon)|(?:salaris|loon).{0,10}voorschot", re.I)
GEREGELD = "adm_loon_voorschot_geregeld"


class LoonFout(Exception):
    """Fout met een uitleg voor op het scherm."""


def _euro(tekst):
    return Decimal(tekst.replace(".", "").replace(",", "."))


def _netjes(naam):
    """'B.M. BUURMAN - VAN SCHAIK' wordt 'B.M. Buurman - van Schaik'. Pure functie."""
    uit = []
    for w in naam.split():
        k = w.lower()
        uit.append(w.upper() if re.fullmatch(r"(?:[a-z]{1,2}\.)+", k) else k if k in TUSSEN else "-".join(d[:1].upper() + d[1:] for d in k.split("-")))
    return " ".join(uit)


def kort(naam):
    """Zoals Martijn het in de omschrijving zet: 'M.J.H. Buurman' wordt 'M. Buurman'. Pure functie."""
    naam = re.split(r"\s+-\s+", naam)[0]
    m = re.match(r"([A-Z][a-z]?\.)(?:[A-Za-z]{1,2}\.)*\s+(.+)$", naam)
    return f"{m.group(1)} {m.group(2)}" if m else naam


def _paginas(data):
    """Per pagina de losse stukjes tekst, in de volgorde van de pdf."""
    from pypdf import PdfReader  # pylint: disable=import-outside-toplevel
    uit = []
    for p in PdfReader(io.BytesIO(data)).pages:
        stukjes = []
        p.extract_text(visitor_text=lambda t, *_a, s=stukjes: s.append(t.replace("\u00a0", " ").strip()))
        uit.append([s for s in stukjes if s])
    return uit


def is_loonstrook(data):
    """Is dit een loonstrook van Loket.nl? Geeft nooit een fout: een kapotte pdf is het niet."""
    if not data[:1024].lstrip().startswith(b"%PDF"):
        return False
    try:
        tekst = re.sub(r"\s", "", " ".join(" ".join(p) for p in _paginas(data)[:3])).lower()
    except Exception:  # noqa: BLE001
        return False
    return "loket.nl" in tekst and "uittebetalen" in tekst and "nettoloon" in tekst


def lees(data):
    """De stroken in een pdf: [{nummer, soort, werkgever, naam, jaar, maand, netto}]. LoonFout als er iets niet eenduidig is. Pure functie."""
    try:
        paginas = _paginas(data)
    except Exception as e:  # noqa: BLE001 (kapot of ander bestand)
        raise LoonFout("Dit bestand kan ik niet als pdf lezen.") from e
    uit = []
    for nr, p in enumerate(paginas, 1):
        code = next(((i, m) for i, t in enumerate(p) if (m := re.fullmatch(r"\d+/\d+/\d+/(\d+)/(\w+)", t))), None)
        periode = {m.groups() for t in p if (m := re.fullmatch(r"(\d\d)/(\d{4})", t))}
        bedrag = {m.group(1) for t in p if (m := re.fullmatch(r"€\s*(-?[\d.]+,\d\d)", t))}
        if not code or len(periode) != 1 or len(bedrag) != 1:
            raise LoonFout(f"Op pagina {nr} vind ik geen duidelijke periode of bedrag. Is dit een loonstrook van Loket.nl?")
        rest = p[code[0] + 1:]
        naam = next((m.group(1) for t in rest if (m := AANHEF.match(t))), "")
        maand, jaar = (int(x) for x in periode.pop())
        if not naam or not 1 <= maand <= 12:
            raise LoonFout(f"Op pagina {nr} vind ik geen naam of geen gewone maand.")
        uit.append({"nummer": int(code[1].group(1)), "soort": code[1].group(2).lower(), "werkgever": rest[0], "naam": _netjes(naam),
                    "jaar": jaar, "maand": maand, "netto": _euro(bedrag.pop())})
    if not uit:
        raise LoonFout("In dit bestand staan geen loonstroken.")
    return uit


def verwerk(c, data, door="scherm"):
    """De stroken opslaan. Geeft een melding voor op het scherm."""
    stroken = lees(data)
    k = c.execute("SELECT divisie_naam FROM exact_koppeling WHERE id = 1").fetchone()

    def kaal(t):
        return re.sub(r"\W", "", t or "").lower()
    if k and k["divisie_naam"] and any(kaal(s["werkgever"]) != kaal(k["divisie_naam"]) for s in stroken):
        raise LoonFout(f"Deze loonstrook is niet van {k['divisie_naam']}.")
    nieuw = 0
    for s in stroken:
        c.execute("""INSERT INTO adm_loon_persoon (nummer, naam, kort, rekening_naam) VALUES (%s, %s, %s, %s)
                     ON CONFLICT (nummer) DO UPDATE SET naam = EXCLUDED.naam""", (s["nummer"], s["naam"], kort(s["naam"]), s["naam"]))
        nieuw += c.execute("""INSERT INTO adm_loon (nummer, jaar, maand, soort, netto) VALUES (%(nummer)s, %(jaar)s, %(maand)s, %(soort)s, %(netto)s)
                              ON CONFLICT DO NOTHING""", s).rowcount
    maanden = ", ".join(sorted({f"{btw.MAANDNAMEN[s['maand'] - 1]} {s['jaar']}" for s in stroken}))
    if nieuw:
        stukken.log(c, None, f"loonstroken {maanden}: {nieuw} ingelezen", door)
    al = len(stroken) - nieuw
    return (f"{nieuw} {'loonstrook' if nieuw == 1 else 'loonstroken'} van {maanden} ingelezen." if nieuw else "") + (f" {al} had ik al." if al else "")


def omschrijving(r):
    return f"Salaris {r['kort']} {btw.MAANDNAMEN[r['maand'] - 1]} {r['jaar']}"


def _bij(r, b, anderen):
    """Hoort bankregel b bij dit loon? Pure functie."""
    if b["bedrag"] != -(r["netto"] - r["verrekend"]):
        return False
    tekst = f"{b.get('relatie_naam') or ''} {b['omschrijving'] or ''}".casefold()
    if r["kort"].casefold() not in tekst and any(a.casefold() in tekst for a in anderen):
        return False
    maanden = {i for i, m in enumerate(btw.MAANDNAMEN, 1) if re.search(rf"\b{m}\b", tekst)}
    jaren = {int(j) for j in re.findall(r"\b(20\d\d)\b", tekst)}
    begin = dt.date(r["jaar"], r["maand"], 1)
    if maanden:
        return maanden == {r["maand"]} and (r["jaar"] in jaren if jaren else abs((b["datum"] - begin).days) < 120)
    eind = begin + dt.timedelta(days=calendar.monthrange(r["jaar"], r["maand"])[1] + 14)
    return begin <= b["datum"] <= eind and bool(re.search(r"salaris|loon", tekst))


def lijst(c, loon_id=None):
    """De lonen, nieuwste eerst, met wat ervan te betalen is en of de bank al een betaling laat zien."""
    rijen = [dict(r) for r in c.execute("""SELECT l.*, p.naam, p.kort, p.rekening_naam, p.iban <> '' AS heeft_iban FROM adm_loon l JOIN adm_loon_persoon p USING (nummer)
                                           ORDER BY l.jaar DESC, l.maand DESC, l.nummer, l.id""").fetchall()]
    bank = ophalen.bank_regels(c) if rijen else []
    namen, gebruikt = {r["kort"] for r in rijen}, set()
    for r in rijen:
        r["maandnaam"], r["bedrag"] = f"{btw.MAANDNAMEN[r['maand'] - 1]} {r['jaar']}", r["netto"] - r["verrekend"]
        r["bank"] = next((b for b in bank if b["id"] not in gebruikt and _bij(r, b, namen - {r["kort"]})), None)
        if r["bank"]:
            gebruikt.add(r["bank"]["id"])
        r["klaar"] = bool(r["bank"] or r["overgemaakt"] or r["bedrag"] <= 0)
        r["meer"] = sum(1 for x in rijen if (x["nummer"], x["jaar"], x["maand"]) == (r["nummer"], r["jaar"], r["maand"])) > 1
    return [r for r in rijen if r["id"] == loon_id] if loon_id else rijen


def open_aantal(c):
    return sum(not r["klaar"] for r in lijst(c))


def voorschotten(c):
    """Voorschotten op het salaris uit het laatste jaar die nog niet verrekend of afgevinkt zijn: {regels, open} of None."""
    r = c.execute("SELECT waarde FROM instellingen WHERE sleutel = %s", (GEREGELD,)).fetchone()
    vanaf = max(dt.datetime.now(config.TZ).date() - dt.timedelta(days=365), dt.date.fromisoformat(r["waarde"]) + dt.timedelta(days=1) if r else dt.date.min)
    regels = [b for b in ophalen.bank_regels(c) if b["datum"] >= vanaf and b["bedrag"] < 0 and VOORSCHOT.search(b["omschrijving"] or "")]
    if not regels:
        return None
    eerste = min(b["datum"] for b in regels)
    af = c.execute("SELECT coalesce(sum(verrekend), 0) AS s FROM adm_loon WHERE make_date(jaar, maand, 1) >= %s", (eerste.replace(day=1),)).fetchone()["s"]
    rest = -sum(b["bedrag"] for b in regels) - af
    return {"regels": regels, "open": rest} if rest > 0 else None


def voorschot_geregeld(c):
    c.execute("INSERT INTO instellingen (sleutel, waarde) VALUES (%s, %s) ON CONFLICT (sleutel) DO UPDATE SET waarde = EXCLUDED.waarde",
              (GEREGELD, dt.datetime.now(config.TZ).date().isoformat()))
    stukken.log(c, None, "voorschot salaris: aangegeven dat het geregeld is", "scherm")


def personen(c):
    uit = []
    for r in c.execute("SELECT * FROM adm_loon_persoon ORDER BY nummer").fetchall():
        iban = kluis.open_(r["iban"]) if r["iban"] else ""
        uit.append(dict(r) | {"iban": betalen.iban_leesbaar(iban)})
    return uit


def bewaar_persoon(c, nummer, rekening_naam, iban, kort_):
    iban = re.sub(r"\s", "", iban or "").upper()
    if not betalen.iban_goed(iban) or iban[:2] not in betalen.SEPA:
        raise LoonFout("Dit rekeningnummer klopt niet. Kijk het nog eens na.")
    if not rekening_naam.strip() or not kort_.strip():
        raise LoonFout("Vul ook de naam in.")
    n = c.execute("UPDATE adm_loon_persoon SET rekening_naam = %s, iban = %s, kort = %s WHERE nummer = %s",
                  (rekening_naam.strip()[:70], kluis.sluit(iban), kort_.strip()[:60], nummer)).rowcount
    if not n:
        raise LoonFout("Deze medewerker ken ik niet.")
    stukken.log(c, None, f"rekeningnummer voor het loon van medewerker {nummer} vastgelegd", "scherm")


def verreken(c, loon_id, bedrag):
    r = next(iter(lijst(c, loon_id)), None)
    if not r:
        raise LoonFout("Dit loon ken ik niet.")
    if r["klaar"] and r["bedrag"] > 0:
        raise LoonFout("Dit loon is al overgemaakt.")
    if not 0 <= bedrag <= r["netto"]:
        raise LoonFout("Verrekenen kan tot en met het nettoloon.")
    c.execute("UPDATE adm_loon SET verrekend = %s WHERE id = %s", (bedrag, loon_id))
    stukken.log(c, None, f"loon {r['maandnaam']} medewerker {r['nummer']}: € {bedrag} voorschot verrekend", "scherm")


def meld(c, loon_id, gedaan):
    c.execute("UPDATE adm_loon SET overgemaakt = CASE WHEN %s THEN now() END WHERE id = %s", (gedaan, loon_id))
    stukken.log(c, None, f"loon {loon_id}: {'overgemaakt gemeld' if gedaan else 'toch niet overgemaakt'}", "scherm")


def weg(c, loon_id):
    c.execute("DELETE FROM adm_loon WHERE id = %s", (loon_id,))


def scherm(c, loon_id):
    """Voor het betaalscherm (zelfde sjabloon als bij facturen), of None."""
    r = next(iter(lijst(c, loon_id)), None)
    if not r:
        return None
    geheim = c.execute("SELECT iban FROM adm_loon_persoon WHERE nummer = %s", (r["nummer"],)).fetchone()["iban"]
    iban, stop, let_op = kluis.open_(geheim) if geheim else "", [], []
    if not iban:
        stop.append("Vul eerst bij Lonen het rekeningnummer in.")
    if r["bedrag"] <= 0:
        stop.append("Er is niets uit te betalen.")
    if r["bank"]:
        let_op.append(f"Dit loon is al betaald: op {r['bank']['datum']:%d-%m-%Y} ging precies dit bedrag van je rekening.")
    elif r["overgemaakt"]:
        let_op.append(f"Je gaf op {r['overgemaakt'].astimezone(config.TZ):%d-%m-%Y} aan dat je dit loon hebt overgemaakt.")
    if r["meer"]:
        let_op.append(f"Er zijn meer loonstroken van {r['naam']} over {r['maandnaam']}. Is dit een extra strook, of vervangt hij de andere?")
    oms = omschrijving(r)
    return {"r": r, "naam": r["rekening_naam"], "iban": iban, "iban_leesbaar": betalen.iban_leesbaar(iban), "bedrag": r["bedrag"], "omschrijving": oms,
            "kenmerk": False, "stop": stop, "let_op": let_op, "bekend": "", "vervalt": None, "te_laat": False,
            "qr": "" if stop else betalen.qr_svg(betalen.epc(r["rekening_naam"], iban, r["bedrag"], oms))}
