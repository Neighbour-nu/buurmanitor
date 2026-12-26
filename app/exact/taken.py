"""Taken bijwerken met wat er in Administratie gebeurt.

Voor elke open taak over een betaling, btw-aangifte of loon kijkt Buurmanitor of het al gedaan is:
- betalen: de factuur in Stukken (uit dezelfde mail, of met hetzelfde nummer of bedrag) is overgemaakt gemeld, privé betaald, in de bank te
  zien of in Exact afgeletterd; of, als de factuur niet in Stukken staat, hetzelfde maar dan direct in Exact en de bank;
- btw-aangifte en loon van een genoemde maand: ingediend, of overgemaakt.
Is het zeker, dan rondt hij de taak af en zegt hij waarom. Is het alleen waarschijnlijk, dan stelt hij een vraag op de taak. Een taak die Martijn
daarna weer openzet, of een vraag die hij met nee beantwoordt, komt niet terug. Andersom gebeurt niets: een taak afronden meldt nooit een betaling.
"""
import datetime as dt
import json
import re
import threading
from decimal import Decimal

from ..kern import config, db, planner
from . import betalingen, btw, lonen, ophalen, uitlezen

TAAK = "taken_administratie"
BETALEN = re.compile(r"\b(betaal\w*|betalen|betaling\w*|overmaken|overboeken|voldoen)\b", re.I)
FACTUUR = re.compile(r"\b(factu\w+|rekening|invoice|nota)\b", re.I)
ANDERS = re.compile(r"\b(maken|maak|sturen|stuur|versturen|opstellen|controleren|nakijken|opvragen|herinner\w*)\b", re.I)  # dan gaat de taak niet (alleen) over betalen
BEDRAG = re.compile(r"(?:€|\bEUR)\s*(\d{1,3}(?:\.\d{3})+,\d{2}|\d+,\d{2}|\d+\.\d{2}|\d+)(?![\d.,]*\d)", re.I)
GEEN_NAAM = set("""betaal betaald betalen betaling betalingen overmaken overboeken voldoen factuur facturen rekening rekeningen invoice nota bedrag voor van via het een uit met naar
    aan nog deze jouw uwe abonnement jaar maand maandelijks kosten nieuwe nieuw your the payment receipt mail stripe mollie paypal bank neighbour buurman martijn zerohero nederland netherlands online services info
    administratie noreply support billing finance facturatie herinnering eur ideal kenmerk omschrijving incasso machtiging betalingskenmerk""".split()) | set(btw.MAANDNAMEN)
DICHTBIJ = 10  # dagen tussen de mail en de factuurdatum


def _kaal(t):
    return re.sub(r"\W", "", str(t or "")).casefold()


def _namen(*teksten):
    """De woorden waaraan een leverancier te herkennen is. Pure functie."""
    return {w for t in teksten for w in betalingen._woorden(re.sub(r"[._/-]", " ", t or "")) if w not in GEEN_NAAM and not re.search(r"\d", w)}  # pylint: disable=protected-access


def _nummer_in(nummer, tekst):
    """Staat dit factuurnummer in de (kale) tekst? Alleen nummers die lang genoeg zijn om iets te zeggen. Pure functie."""
    n = _kaal(nummer)
    return len(n) >= 5 and bool(re.search(r"\d", n)) and n in tekst


def lees_taak(t):
    """Waar de taak over gaat: {soort, zwak, bedrag, tekst, namen, dag, mail}. None als hij niet over een betaling gaat. Pure functie."""
    titel, oms = t["titel"] or "", t["beschrijving"] or ""
    onderwerp = t.get("mail_onderwerp") or ""
    sterk = bool(BETALEN.search(titel)) or bool(t["betaallink"]) or "\nBetaallink: " in oms or "\nGeen betaallink gevonden" in oms
    if t["reeks_id"] or not (sterk or FACTUUR.search(titel)):
        return None
    m = re.search(r"^Bedrag: (.+)$", oms, re.M)
    gevonden = BEDRAG.search(m[1] if m else "") or BEDRAG.search(titel) or BEDRAG.search(oms)
    bedrag = None
    if gevonden:
        g = gevonden[1]
        bedrag = Decimal(g.replace(".", "").replace(",", ".") if "," in g else g)
    domein = (t.get("mail_adres") or "").rsplit("@", 1)[-1].split(".")
    dag = (t.get("mail_ontvangen") or t["aangemaakt"]).astimezone(config.TZ).date()
    return {"zwak": not sterk or bool(ANDERS.search(titel)), "bedrag": bedrag, "tekst": _kaal(f"{titel} {oms} {onderwerp}"), "dag": dag, "mail": t["bericht_id"],
            "namen": _namen(titel, onderwerp, t.get("mail_van"), domein[-2] if len(domein) >= 2 else "")}


class Boeken:
    """Alles uit Administratie wat nodig is om taken na te lopen, in een keer opgehaald."""

    def __init__(self, c):
        self.stukken = []
        for s in c.execute("""SELECT id, ref, status, gelezen, voorstel, exact_boekstuk, prive_betaald, overgemaakt FROM adm_stukken
                              WHERE gelezen IS NOT NULL AND status NOT IN ('nieuw', 'genegeerd', 'dubbel') ORDER BY id"""):
            g = uitlezen.normaliseer(s["gelezen"])
            if ((s["voorstel"] or {}).get("soort") or g.get("soort")) != "inkoop" or g.get("creditnota"):
                continue
            self.stukken.append(dict(s, g=g, naam=g["tegenpartij"]["naam"] or "", totaal=g["totaal"], nummer=g["factuurnummer"] or "",
                                     datum=dt.date.fromisoformat(g["factuurdatum"]) if g["factuurdatum"] else None))
        self.bank = sorted((r for r in ophalen.bank_regels(c) if r["bedrag"] and r["bedrag"] < 0), key=lambda r: r["datum"])
        self.gebruikt = {r["adm_klaar"] for r in c.execute("SELECT adm_klaar FROM takenbord WHERE adm_klaar LIKE 'bank:%%'")}
        self.open = betalingen._open_posten(c, "open_inkoop")  # pylint: disable=protected-access
        stand = c.execute("SELECT bijgewerkt FROM exact_sync WHERE bron = 'open_inkoop'").fetchone()
        inkoop = [k for k, i in btw.stam(c, "dagboek").items() if btw._int(i.get("Type")) == 22]  # pylint: disable=protected-access
        # alleen boekingen van voor de laatste lijst met openstaande posten: anders lijkt een nieuwe factuur al betaald
        self.geboekt = c.execute("""SELECT DISTINCT boekstuk, uw_ref, relatie_naam, datum FROM exact_regels WHERE regel > 0 AND dagboek = ANY(%s) AND boekstuk IS NOT NULL
                                    AND bijgewerkt < %s""", (inkoop, stand["bijgewerkt"])).fetchall() if stand and inkoop else []
        self.aangifte = betalingen.periode(c)["laatst"]
        self.lonen = lonen.lijst(c)

    def afgeletterd(self, boekstuk):
        """Staat dit inkoopboekstuk in Exact, en is het niet meer open?"""
        return bool(boekstuk) and any(b["boekstuk"] == boekstuk for b in self.geboekt) and not any(int(p.get("EntryNumber") or 0) == boekstuk for p in self.open)

    def in_bank(self, totaal, vanaf, nummers, namen, naam_vast=True):
        """(regel, zeker) van de oudste nog niet gebruikte betaling die past, of (None, False)."""
        for r in self.bank:
            if r["datum"] < vanaf or f"bank:{r['id']}" in self.gebruikt:
                continue
            tekst = f"{r.get('relatie_naam') or ''} {r['omschrijving'] or ''}"
            op_nummer = any(_nummer_in(n, _kaal(tekst)) for n in nummers)
            if op_nummer and (totaal is None or r["bedrag"] == -totaal):
                return r, True
            if totaal is not None and r["bedrag"] == -totaal and namen & _namen(tekst):
                return r, naam_vast
        return None, False


def _dag(d):
    return f"{d:%d-%m-%Y}"


def stuk_betaald(b, s):
    """(zeker, uitleg, sleutel) als deze factuur betaald is, anders None."""
    if s["prive_betaald"]:
        return True, "privé betaald, de factuur gaat mee in je declaratie", f"stuk:{s['id']}:prive"
    if s["overgemaakt"]:
        return True, f"je gaf op {_dag(s['overgemaakt'].astimezone(config.TZ))} aan dat je hem hebt overgemaakt", f"stuk:{s['id']}:overgemaakt"
    if s["g"].get("al_betaald") or (s["ref"] or "").startswith("bank:"):
        return True, "de factuur was al betaald", f"stuk:{s['id']}:betaald"
    if b.afgeletterd(s["exact_boekstuk"]):
        return True, f"in Exact staat boekstuk {s['exact_boekstuk']} niet meer open", f"stuk:{s['id']}:exact"
    if s["totaal"]:
        # dezelfde leverancier, hetzelfde bedrag, kort ervoor: dan kan de betaling ook bij die vorige factuur horen
        eerder = any(x["id"] != s["id"] and x["totaal"] == s["totaal"] and x["nummer"] != s["nummer"] and _namen(x["naam"]) & _namen(s["naam"]) and x["datum"] and s["datum"]
                     and 0 <= (s["datum"] - x["datum"]).days <= 45 for x in b.stukken)
        vanaf = s["datum"] - dt.timedelta(days=3) if s["datum"] else dt.date.min
        r, zeker = b.in_bank(s["totaal"], vanaf, [s["nummer"]], _namen(s["naam"]), not eerder and bool(s["datum"]))
        if r:
            return zeker, f"op {_dag(r['datum'])} ging precies dit bedrag naar {r.get('relatie_naam') or s['naam']}", f"bank:{r['id']}"
    if s["g"].get("incasso"):
        return False, "op de factuur staat dat het bedrag automatisch wordt afgeschreven", f"stuk:{s['id']}:incasso"
    return None


def stukken_bij(b, w):
    """De facturen in Stukken waar deze taak over gaat."""
    if w["mail"]:
        uit = [s for s in b.stukken if (s["ref"] or "").startswith(f"mail:{w['mail']}:")]
        if uit:
            return uit
    uit = [s for s in b.stukken if _nummer_in(s["nummer"], w["tekst"]) and _namen(s["naam"]) & w["namen"]]
    if uit:
        return uit
    uit = [s for s in b.stukken if w["bedrag"] and s["totaal"] == w["bedrag"] and _namen(s["naam"]) & w["namen"] and s["datum"] and abs((s["datum"] - w["dag"]).days) <= DICHTBIJ]
    return uit if len(uit) == 1 else []


def bewijs_betaling(b, w):
    """{zeker, uitleg, sleutel, stuk} voor een taak over een betaling."""
    stukken = stukken_bij(b, w)
    if stukken:
        los = [stuk_betaald(b, s) for s in stukken]
        uit = {"stuk": stukken[0]["id"], "zeker": False, "uitleg": "", "sleutel": ""}
        if all(los):  # bij meer facturen in een mail: pas klaar als ze allemaal betaald zijn
            uit |= {"zeker": all(x[0] for x in los) and not w["zwak"], "uitleg": "; ".join(dict.fromkeys(x[1] for x in los)), "sleutel": los[0][2]}
        return uit
    for e in b.geboekt:
        if _nummer_in(e["uw_ref"], w["tekst"]) and _namen(e["relatie_naam"]) & w["namen"] and b.afgeletterd(e["boekstuk"]):
            return {"stuk": None, "zeker": not w["zwak"], "uitleg": f"in Exact staat boekstuk {e['boekstuk']} van {e['relatie_naam']} niet meer open", "sleutel": f"exact:{e['boekstuk']}"}
    vanaf = w["dag"] - dt.timedelta(days=3)
    if w["bedrag"]:
        r, zeker = b.in_bank(w["bedrag"], vanaf, [], w["namen"])
    else:  # geen bedrag bekend: alleen een vraag, op de naam van de ontvanger
        r, zeker = next((x for x in b.bank if x["datum"] >= vanaf and f"bank:{x['id']}" not in b.gebruikt and w["namen"] & _namen(x.get("relatie_naam"))), None), False
    if not r:
        return None
    return {"stuk": None, "zeker": zeker and bool(w["mail"]) and not w["zwak"], "sleutel": f"bank:{r['id']}",
            "uitleg": f"op {_dag(r['datum'])} ging {_euro(-r['bedrag'])} naar {r.get('relatie_naam') or (r['omschrijving'] or '')[:40]}"}


def _euro(x):
    from .dashboard import bedrag  # pylint: disable=import-outside-toplevel
    return bedrag(x)


def bewijs_maand(b, t):
    """Een taak over de btw-aangifte of het loon van een genoemde maand, of None."""
    titel = (t["titel"] or "").casefold()
    maanden = [i for i, m in enumerate(btw.MAANDNAMEN, 1) if re.search(rf"\b{m}\b", titel)]
    is_btw, is_loon = bool(re.search(r"\bbtw|omzetbelasting", titel)), bool(re.search(r"\b(loon|lonen|salaris\w*)\b", titel))
    if len(maanden) != 1 or is_btw == is_loon or t["reeks_id"]:
        return None
    gemaakt = t["aangemaakt"].astimezone(config.TZ).date()
    jaar = re.search(r"\b(20\d\d)\b", titel)
    j, m = int(jaar[1]) if jaar else gemaakt.year - (maanden[0] > gemaakt.month), maanden[0]
    naam = f"{btw.MAANDNAMEN[m - 1]} {j}"
    if is_btw:
        if (j, m) > tuple(b.aangifte):
            return None
        betalen = bool(BETALEN.search(titel))
        return {"stuk": None, "zeker": not betalen and bool(re.search(r"aangifte|indienen", titel)), "uitleg": f"de btw-aangifte van {naam} is ingediend", "sleutel": f"btw:{j}-{m}"}
    rijen = [r for r in b.lonen if (r["jaar"], r["maand"]) == (j, m)]
    if not rijen or not all(r["klaar"] for r in rijen):
        return None
    return {"stuk": None, "zeker": bool(BETALEN.search(titel)), "uitleg": f"de lonen van {naam} zijn overgemaakt", "sleutel": f"loon:{j}-{m}"}


def bijwerken(c):
    """Alle open taken nalopen. Geeft (afgerond, vragen)."""
    from ..taken import web as taken_web  # pylint: disable=import-outside-toplevel
    taken = c.execute("""SELECT t.*, p.onderwerp AS mail_onderwerp, p.van_naam AS mail_van, p.van_adres AS mail_adres, p.ontvangen AS mail_ontvangen
                         FROM takenbord t LEFT JOIN post_berichten p ON p.id = t.bericht_id
                         WHERE t.status <> 'afgerond' AND t.gearchiveerd IS NULL AND t.adm_klaar = '' ORDER BY t.aangemaakt, t.id""").fetchall()
    b, klaar, vragen = None, [], 0
    for t in taken:
        w = lees_taak(t)
        if not w and not re.search(r"btw|omzetbelasting|loon|lonen|salaris", t["titel"] or "", re.I):
            continue
        b = b or Boeken(c)
        x = bewijs_maand(b, t) or (bewijs_betaling(b, w) if w else None) or {"stuk": None, "zeker": False, "uitleg": "", "sleutel": ""}
        if x["sleutel"] in (t["adm_nee"] or []):
            x |= {"zeker": False, "uitleg": "", "sleutel": ""}
        if x["zeker"]:
            if rond_af(c, t["id"], x["sleutel"], x["uitleg"], x["stuk"]):
                klaar.append(t["id"])
                b.gebruikt.add(x["sleutel"])
            continue
        vragen += bool(x["sleutel"])
        if (x["uitleg"], x["sleutel"], x["stuk"]) != (t["adm_hint"], t["adm_hint_sleutel"], t["adm_stuk"]):
            c.execute("UPDATE takenbord SET adm_hint = %s, adm_hint_sleutel = %s, adm_stuk = %s WHERE id = %s", (x["uitleg"][:400], x["sleutel"], x["stuk"], t["id"]))
    taken_web.agenda_op_achtergrond(klaar)
    return len(klaar), vragen


def rond_af(c, tid, sleutel, uitleg, stuk=None):
    r = c.execute("""UPDATE takenbord SET status = 'afgerond', afgerond = now(), bijgewerkt = now(), volgorde = NULL, adm_klaar = %s, adm_info = %s, adm_hint = '',
                     adm_hint_sleutel = '', adm_stuk = coalesce(%s, adm_stuk) WHERE id = %s AND status <> 'afgerond' RETURNING titel""",
                  (sleutel, uitleg[:400], stuk, tid)).fetchone()
    if r:
        c.execute("INSERT INTO logboek (persona, actie, details) VALUES ('noor', 'taak afgerond via Administratie', %s)",
                  (json.dumps({"taak": tid, "titel": r["titel"], "waarom": uitleg[:300]}),))
    return bool(r)


def antwoord(c, tid, ja):
    """Martijn beantwoordt de vraag op de taak. Geeft de tekst voor op het scherm, of None als er geen vraag (meer) is."""
    from ..taken import web as taken_web  # pylint: disable=import-outside-toplevel
    t = c.execute("SELECT * FROM takenbord WHERE id = %s", (tid,)).fetchone()
    if not t or not t["adm_hint_sleutel"] or t["status"] == "afgerond":
        return None
    if ja:
        rond_af(c, tid, t["adm_hint_sleutel"], t["adm_hint"])
        taken_web.agenda_op_achtergrond([tid])
        return f"'{t['titel']}' is afgerond."
    c.execute("UPDATE takenbord SET adm_nee = adm_nee || %s::jsonb, adm_hint = '', adm_hint_sleutel = '' WHERE id = %s", (json.dumps([t["adm_hint_sleutel"]]), tid))
    return f"'{t['titel']}' blijft open."


def heropen(c, sid):
    """'Toch niet overgemaakt' bij een factuur: de taak die daardoor was afgerond, komt terug op het bord."""
    from ..taken import web as taken_web  # pylint: disable=import-outside-toplevel
    ids = [r["id"] for r in c.execute("""UPDATE takenbord SET status = CASE WHEN startdatum IS NULL AND einddatum IS NULL THEN 'nieuw' ELSE 'gepland' END, afgerond = NULL,
                                         gearchiveerd = NULL, bijgewerkt = now(), adm_klaar = '', adm_info = '' WHERE status = 'afgerond' AND adm_klaar = %s RETURNING id""",
                                      (f"stuk:{sid}:overgemaakt",)).fetchall()]
    taken_web.agenda_op_achtergrond(ids)
    return len(ids)


@planner.taak(TAAK, elke=dt.timedelta(minutes=10))
def ronde(c):
    klaar, vragen = bijwerken(c)
    return f"{klaar} taken afgerond, {vragen} vragen"


def op_achtergrond():
    """Meteen na een klik in Administratie, zodat de taak niet op de volgende ronde wacht."""
    threading.Thread(target=lambda: planner.draai(db.achtergrond, TAAK, forceer=True), daemon=True, name="taken-administratie").start()
