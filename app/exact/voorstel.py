"""Het boekingsvoorstel bij een uitgelezen stuk, en de vragen aan Martijn als iets niet zeker is.

Het voorstel wordt elke keer opnieuw opgebouwd uit de gelezen gegevens en de antwoorden die Martijn al gaf. Zo kan
een antwoord ('dit is verkoop', 'nieuwe relatie aanmaken') de rest van het voorstel veranderen zonder dat er iets
blijft hangen. Volgorde van kiezen voor rekening en btw-code:
  1. wat Martijn eerder voor deze relatie koos (adm_regels);
  2. hoe deze relatie in Exact geboekt is (Petra, laatste twee jaar), als dat een vast patroon is;
  3. anders een vraag, met de rekeningen die Claude op basis van de factuur voorstelt.
Bij twijfel altijd een vraag: buitenland, representatie, privé, bedragen die niet kloppen, een mogelijk dubbele factuur.
"""
import datetime as dt
import re
import uuid
from collections import Counter
from decimal import Decimal

from . import btw

NUL = Decimal("0.00")
VAST = 60  # vanaf dit percentage van de boekingen telt een patroon als vast
ZONDER_BTW_TYPES = {10, 12, 14, 16, 20, 22, 24}  # kas, bank, creditcard, PSP, debiteuren, crediteuren, btw: geen kosten of omzet
VORMEN = re.compile(r"\b(b\.?\s?v\.?|n\.?\s?v\.?|v\.?o\.?f\.?|bvba|gmbh|ltd|limited|inc|llc|s\.?a\.?r?\.?l?|holding|the)\b|[^\w\s]", re.IGNORECASE)


def naam_sleutel(naam):
    """'KPN B.V.' -> 'kpn'. Pure functie."""
    return re.sub(r"\s+", " ", VORMEN.sub(" ", (naam or "").casefold())).strip()


def btw_sleutel(nummer):
    return re.sub(r"[^0-9A-Z]", "", (nummer or "").upper())


def _perc(info):
    p = Decimal(str((info or {}).get("Percentage") or 0))
    return round(p * 100 if p and p < 1 else p)


class Gegevens:
    """Stamgegevens uit Exact, één keer gelezen per voorstel."""

    def __init__(self, c):
        self.rekeningen = btw.stam(c, "rekening")
        self.codes = btw.stam(c, "btwcode")
        self.dagboeken = btw.stam(c, "dagboek")
        self.relaties = btw.stam(c, "relatie")
        self.overschrijven = {r["btw_code"]: r["rubriek"] for r in c.execute("SELECT btw_code, rubriek FROM exact_btw_rubriek")}
        self.regels = {str(r["relatie"]): r for r in c.execute("SELECT * FROM adm_regels")}
        self.gebruik = Counter()
        for r in c.execute("""SELECT dagboek, btw_code, count(*) AS n FROM exact_regels
                              WHERE btw_code <> '' AND datum >= now() - interval '2 years' GROUP BY dagboek, btw_code"""):
            soort = self.soort_dagboek(r["dagboek"])
            if soort:
                self.gebruik[(soort, r["btw_code"])] += r["n"]

    def soort_dagboek(self, code):
        t = btw._int((self.dagboeken.get(code) or {}).get("Type"))  # pylint: disable=protected-access
        return {22: "inkoop", 20: "verkoop"}.get(t)

    def dagboek(self, soort):
        type_ = 22 if soort == "inkoop" else 20
        kandidaten = sorted(k for k, i in self.dagboeken.items() if btw._int(i.get("Type")) == type_)  # pylint: disable=protected-access
        voorkeur = "60" if soort == "inkoop" else "70"
        return voorkeur if voorkeur in kandidaten else (kandidaten[0] if kandidaten else "")

    def rekening_naam(self, code):
        return (self.rekeningen.get(code) or {}).get("Description") or ""

    def is_resultaat(self, code):
        i = self.rekeningen.get(code)
        return bool(i) and btw._int(i.get("Type")) not in ZONDER_BTW_TYPES and not i.get("IsBlocked")  # pylint: disable=protected-access

    def code_info(self, code):
        return self.codes.get(code) or {}

    def code_type(self, code):
        """'I' inclusief, 'E' exclusief, 'N' geen btw, 'V' verlegd (Exact rekent de btw zelf)."""
        i = self.code_info(code)
        oms = (i.get("Description") or "").lower()
        if i.get("Charged") or "verlegd" in oms or "verwerving" in oms:
            return "V"
        t = str(i.get("Type") or "").upper()[:1]
        if t in ("I", "E"):
            return t if _perc(i) else "N"
        return "N" if not _perc(i) else "E"

    def rubriek(self, code, soort):
        return btw.rubriek_van(code, self.code_info(code), soort, self.overschrijven)

    def code_voor(self, tarief, soort, voorkeur=""):
        """De btw-code voor een tarief: de voorkeur als die past, anders de meest gebruikte passende code."""
        if voorkeur and voorkeur in self.codes and self.code_type(voorkeur) != "V" and _perc(self.code_info(voorkeur)) == tarief \
                and not self.code_info(voorkeur).get("IsBlocked"):
            return voorkeur
        passend = [k for k, i in self.codes.items() if not i.get("IsBlocked") and self.code_type(k) != "V" and _perc(i) == tarief
                   and self.rubriek(k, soort) not in ("1d", "3a", "3b", "4a", "4b")
                   and str(i.get("VATTransactionType") or "B").upper()[:1] in ("B", "S" if soort == "verkoop" else "P")]
        if not passend:
            return ""
        return min(passend, key=lambda k: (-self.gebruik[(soort, k)], k))

    def verlegd_code(self, rubriek):
        """De code voor btw verlegd uit de EU (4b) of van buiten de EU (4a)."""
        passend = [k for k, i in self.codes.items() if not i.get("IsBlocked") and self.rubriek(k, "inkoop") == rubriek]
        return min(passend, key=lambda k: (-self.gebruik[("inkoop", k)], k)) if passend else ""

    def rekening_met(self, *woorden, balans=None):
        for k, i in sorted(self.rekeningen.items()):
            oms = (i.get("Description") or "").casefold()
            if any(w in oms for w in woorden) and not i.get("IsBlocked") and (balans is None or (i.get("BalanceType") == "B") == balans):
                return k
        return ""

    def rekeningschema(self, soort):
        """Voor Claude: de resultaatrekeningen (kosten of omzet), als 'code: omschrijving'."""
        regels = []
        for k, i in sorted(self.rekeningen.items()):
            if not self.is_resultaat(k) or i.get("BalanceType") == "B":
                continue
            omzet = btw._int(i.get("Type")) == 110  # pylint: disable=protected-access
            if (soort == "verkoop") == omzet:
                regels.append(f"{k}: {i.get('Description') or ''}")
        return "\n".join(regels)


# ---------------------------------------------------------------- relatie

def relatie_zoeken(gg, tp):
    """De relatie in Exact bij de tegenpartij: op btw-nummer, anders op naam. Geeft (gevonden of None, kandidaten)."""
    nummer = btw_sleutel(tp.get("btw_nummer"))
    if len(nummer) >= 8:
        for rid, i in gg.relaties.items():
            if btw_sleutel(i.get("VATNumber")) == nummer:
                return _rel(rid, i), []
    sleutel = naam_sleutel(tp.get("naam"))
    if not sleutel:
        return None, []
    precies = [(rid, i) for rid, i in gg.relaties.items() if naam_sleutel(i.get("Name")) == sleutel]
    if len(precies) == 1:
        return _rel(*precies[0]), []
    if len(precies) > 1:  # dezelfde naam twee keer: die met de meeste boekingen staat bovenaan de vraag
        return None, [_rel(*x) for x in precies[:4]]
    deel = [(rid, i) for rid, i in gg.relaties.items()
            if len(sleutel) >= 4 and (sleutel in naam_sleutel(i.get("Name")) or (len(naam_sleutel(i.get("Name"))) >= 4
                                                                                   and naam_sleutel(i.get("Name")) in sleutel))]
    return None, [_rel(*x) for x in deel[:4]]


def _rel(rid, i):
    return {"id": rid, "code": str(i.get("Code") or "").strip(), "naam": i.get("Name") or ""}


def post_sleutel(omschrijving):
    """'Brandstofvoorschot jan 2027' -> 'brandstofvoorschot': waaraan een post de volgende keer herkend wordt. Pure functie."""
    maanden = {m.casefold() for m in btw.MAANDEN} | {m.casefold() for m in btw.MAANDNAMEN}
    return " ".join(w for w in re.findall(r"[^\W\d_]{3,}", (omschrijving or "").casefold()) if w not in maanden)


def patroon(c, gg, relatie_code, soort):
    """Hoe deze relatie de laatste twee jaar geboekt is: [(rekening, btw-code, boekingen)] en het aantal boekingen."""
    dagboeken = [k for k in gg.dagboeken if gg.soort_dagboek(k) == soort]
    if not relatie_code or not dagboeken:
        return [], 0
    rijen = c.execute("""WITH koppen AS (SELECT DISTINCT entry_id FROM exact_regels
                                          WHERE relatie_code = %s AND dagboek = ANY(%s) AND datum >= now() - interval '2 years')
                         SELECT r.entry_id, r.rekening, r.btw_code FROM exact_regels r JOIN koppen USING (entry_id)
                         WHERE r.regel > 0""", (relatie_code, dagboeken)).fetchall()
    rijen = [r for r in rijen if gg.is_resultaat(r["rekening"])]
    totaal = c.execute("""SELECT count(DISTINCT entry_id) AS n FROM exact_regels
                          WHERE relatie_code = %s AND dagboek = ANY(%s) AND datum >= now() - interval '2 years'""",
                       (relatie_code, dagboeken)).fetchone()["n"]
    boekingen = {}  # rekening -> boekingen waarin hij voorkomt (elke boeking één keer, ook met meer regels)
    codes = {}
    for r in rijen:
        boekingen.setdefault(r["rekening"], set()).add(r["entry_id"])
        codes.setdefault(r["rekening"], {}).setdefault(r["btw_code"], set()).add(r["entry_id"])
    per_rekening = Counter({rek: len(ids) for rek, ids in boekingen.items()})
    codes = {rek: Counter({code: len(ids) for code, ids in per.items()}) for rek, per in codes.items()}
    uit = [(rek, codes[rek].most_common(1)[0][0], n) for rek, n in per_rekening.most_common()]
    return uit, totaal


def nummer_kaal(nummer):
    """'44 300 48 680 35' en '443004868035' zijn hetzelfde factuurnummer: alleen letters en cijfers tellen. Pure functie."""
    return re.sub(r"[^0-9a-z]", "", (nummer or "").casefold())


def dubbel(c, gg, g, relatie, soort):
    """Staat deze factuur al in Exact? ('zeker', boekstuk), ('mogelijk', boekstuk) of (None, None)."""
    if not relatie or not relatie.get("code"):
        return None, None
    dagboeken = [k for k in gg.dagboeken if gg.soort_dagboek(k) == soort]
    nr = (g.get("factuurnummer") or "").strip()
    if nummer_kaal(nr):
        r = c.execute("""SELECT boekstuk, datum FROM exact_regels WHERE relatie_code = %s AND dagboek = ANY(%s)
                         AND (regexp_replace(lower(uw_ref), '[^0-9a-z]', '', 'g') = %s OR (%s <> '' AND omschrijving ILIKE %s)) LIMIT 1""",
                      (relatie["code"], dagboeken, nummer_kaal(nr), nr if len(nr) >= 5 else "", f"%{nr}%")).fetchone()
        if r:
            return "zeker", r["boekstuk"]
    if g.get("totaal") and g.get("factuurdatum"):
        d = dt.date.fromisoformat(g["factuurdatum"])
        r = c.execute("""SELECT boekstuk FROM exact_regels WHERE relatie_code = %s AND dagboek = ANY(%s)
                         AND abs(abs(bedrag) - %s) < 0.01 AND datum BETWEEN %s AND %s
                         AND rekening IN (SELECT sleutel FROM exact_stam WHERE soort = 'rekening'
                                          AND (gegevens->>'Type')::int IN (20, 22)) LIMIT 1""",
                      (relatie["code"], dagboeken, g["totaal"], d - dt.timedelta(days=7), d + dt.timedelta(days=7))).fetchone()
        if r:
            return "mogelijk", r["boekstuk"]
    return None, None


def ander_stuk(c, stuk_id, relatie, g):
    """Is hetzelfde factuurnummer van dezelfde relatie al als ander stuk in Buurmanitor geboekt of aangeleverd?"""
    nr = (g.get("factuurnummer") or "").strip()
    if not nr or not relatie or not relatie.get("id"):
        return None
    return c.execute("""SELECT id, status, exact_boekstuk FROM adm_stukken WHERE id <> %s AND status NOT IN ('genegeerd', 'dubbel')
                        AND voorstel->'relatie'->>'id' = %s
                        AND regexp_replace(lower(gelezen->>'factuurnummer'), '[^0-9a-z]', '', 'g') = %s ORDER BY id LIMIT 1""",
                     (stuk_id, relatie["id"], nummer_kaal(nr))).fetchone()


# ---------------------------------------------------------------- verschil tussen factuur en betaling

VERSCHIL_WAARSCHUWING = "niet gelijk aan de betaling"


def betaald(c, stuk_id, soort):
    """Wat er betaald (inkoop) of ontvangen (verkoop) is volgens de bankregel bij dit stuk, of None."""
    r = c.execute("""SELECT r.bedrag FROM adm_stukken s JOIN exact_regels r ON r.id::text = substr(s.ref, 6)
                     WHERE s.id = %s AND s.ref LIKE 'bank:%%'""", (stuk_id,)).fetchone()
    if not r or not r["bedrag"] or (r["bedrag"] < 0) != (soort == "inkoop"):
        return None
    return abs(Decimal(str(r["bedrag"]))).quantize(Decimal("0.01"))


def verschil_opties(gg, soort, bedrag, rekening):
    """Wat het verschil kan zijn: {keuze: (naam op de boeking, rekening, label)}. Pure functie op de stamgegevens.
    bedrag: betaling min factuur. 'los' boekt het verschil niet mee."""
    uit = {}
    if bedrag > 0 and soort == "inkoop":
        uit["fooi"] = ("Fooi", rekening, "Fooi: zelfde rekening als de bon, zonder btw")
    woorden = ("rekenverschil", "betalingsverschil") if soort == "inkoop" else ("betalingsverschil", "rekenverschil")
    rek = next((r for r in (gg.rekening_met(w, balans=False) for w in woorden) if r), "")
    if rek:
        uit["afronding"] = ("Betalingsverschil", rek, f"Afronding of klein verschil: {rek} {gg.rekening_naam(rek)}")
    if bedrag > 0 and soort == "inkoop":
        rek = gg.rekening_met("r/c", "rekening courant", "rekening-courant", balans=True)
        if rek:
            uit["prive"] = ("Privé", rek, f"Privé: {rek} {gg.rekening_naam(rek)}")
    uit["los"] = ("", "", "Niet meeboeken: alleen de factuur")
    return uit


def verschil_keuze(gg, opties, keuze):
    """(naam, rekening) bij een keuze, ook voor 'rekening:<code>'; None als de keuze niet (meer) kan. Pure functie."""
    if (keuze or "").startswith("rekening:"):
        rek = keuze.removeprefix("rekening:")
        return ("Verschil met de betaling", rek) if rek in gg.rekeningen else None
    return opties[keuze][:2] if keuze in opties else None


# ---------------------------------------------------------------- het voorstel

def prive_betaald(c, stuk_id):
    """Betaalde Martijn dit stuk privé (creditcard)? Dan gaat het in zijn declaratie, niet als losse factuur van de leverancier."""
    r = c.execute("SELECT prive_betaald FROM adm_stukken WHERE id = %s", (stuk_id,)).fetchone()
    return bool(r and r["prive_betaald"])


def leer_id(naam):
    """Een vast id om rekening en btw te onthouden voor een leverancier die niet als relatie in Exact staat. Pure functie."""
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, "buurmanitor-leverancier-" + naam_sleutel(naam)))


def ander_bonnetje(c, stuk_id, g):
    """Dezelfde aankoop al eens gedeclareerd: zelfde leverancier, datum en bedrag (en nummer, als dat er is)."""
    return c.execute("""SELECT id FROM adm_stukken WHERE id <> %s AND prive_betaald AND status NOT IN ('genegeerd', 'dubbel')
                        AND lower(gelezen->'tegenpartij'->>'naam') = lower(%s) AND gelezen->>'factuurdatum' = %s
                        AND (gelezen->>'totaal')::numeric = %s AND coalesce(gelezen->>'factuurnummer', '') = %s ORDER BY id LIMIT 1""",
                     (stuk_id, g["tegenpartij"]["naam"], g["factuurdatum"], g["totaal"], g["factuurnummer"])).fetchone()


def in_euro(g, eur):
    """De bedragen van een bon in vreemde valuta omgerekend naar wat er in euro is afgeschreven. Pure functie."""
    som = sum((r["grondslag"] + r["btw"] for r in g["btw_regels"]), NUL)
    if not som:
        return dict(g, valuta="EUR", totaal=eur, btw_regels=[{"tarief": 0, "grondslag": eur, "btw": NUL}])
    regels = [dict(r, grondslag=(r["grondslag"] * eur / som).quantize(Decimal("0.01")), btw=(r["btw"] * eur / som).quantize(Decimal("0.01")))
              for r in g["btw_regels"]]
    regels[-1]["grondslag"] += eur - sum((r["grondslag"] + r["btw"] for r in regels), NUL)
    return dict(g, valuta="EUR", totaal=eur, btw_regels=regels, posten=[])


def _optie(label, waarde, uitleg=""):
    o = {"label": label, "waarde": waarde}
    if uitleg:
        o["uitleg"] = uitleg
    return o


def maken(c, stuk_id, g, antwoorden=None, controles=(), gg=None):
    """(voorstel, vragen) bij gelezen gegevens g, de controles daarop en de antwoorden tot nu toe."""
    gg = gg or Gegevens(c)
    a = dict(antwoorden or {})
    hand = dict(a.get("handmatig") or {})
    if hand.get("regels"):
        from .uitlezen import (
            bedrag as _bedrag,  # pylint: disable=import-outside-toplevel
        )
        g = dict(g, btw_regels=[{"tarief": int(r.get("tarief") or 0), "grondslag": _bedrag(r.get("grondslag")) or NUL,
                                 "btw": _bedrag(r.get("btw")) or NUL, "omschrijving": r.get("omschrijving") or "",
                                 "rekening": r.get("rekening") if r.get("rekening") in gg.rekeningen else ""} for r in hand["regels"]])
        g["totaal"] = sum((r["grondslag"] + r["btw"] for r in g["btw_regels"]), NUL)
        controles = [w for w in controles if "tellen niet op" not in w and "klopt niet" not in w and "Geen totaal" not in w]
    vragen, notities = [], []
    declaratie = prive_betaald(c, stuk_id)
    afgeschreven = None  # wat er in euro van de creditcard ging, als Martijn dat invulde
    if declaratie:
        from .uitlezen import bedrag as _lees_bedrag  # pylint: disable=import-outside-toplevel
        afgeschreven = _lees_bedrag(a.get("eur")) if a.get("eur") else None
        controles = [w for w in controles if "op naam van" not in w and "niet in euro" not in w]
        if g["soort"] == "verkoop":
            g = dict(g, soort="inkoop")
        if g["valuta"] not in ("", "EUR"):
            if hand.get("regels"):
                g = dict(g, valuta="EUR")
            elif afgeschreven:
                g, afgeschreven = in_euro(g, afgeschreven), None
            else:
                vragen.append({"id": "eur", "vraag": f"Deze bon is in {g['valuta']}. Hoeveel euro is er van je creditcard afgeschreven? Vul dat in bij Afgeschreven.",
                               "opties": [], "kiezen": True})

    if a.get("soort") in ("inkoop", "verkoop"):
        soort = a["soort"]
    elif g["soort"] == "geen_factuur":
        vragen.append({"id": "soort", "vraag": "Dit lijkt geen factuur of bon. Wat is het?",
                       "opties": [_optie("Inkoopfactuur", "inkoop"), _optie("Verkoopfactuur", "verkoop"), _optie("Niet boeken", "negeren")]})
        soort = "inkoop"
    else:
        soort = g["soort"]
    tp = g["tegenpartij"]
    voorstel = {"soort": soort, "dagboek": gg.dagboek(soort), "antwoorden": a, "redenen": [], "creditnota": g["creditnota"],
                "factuurnummer": g["factuurnummer"], "datum": g["factuurdatum"], "vervaldatum": g["vervaldatum"],
                "omschrijving": (g["omschrijving"] or tp.get("naam") or "")[:60], "betaalkenmerk": g["betaalkenmerk"],
                "valuta": g["valuta"], "totaal": g["totaal"], "automatisch": False}

    # relatie
    relatie, kandidaten = relatie_zoeken(gg, tp)
    keuze = hand.get("relatie") or a.get("relatie")
    if keuze == "nieuw":
        relatie = {"id": None, "code": "", "naam": tp.get("naam") or "", "nieuw": True}
    elif keuze and keuze in gg.relaties:
        relatie = _rel(keuze, gg.relaties[keuze])
    elif not relatie and declaratie:  # de schuld is aan Martijn: de leverancier hoeft geen relatie te zijn
        relatie = {"id": None, "code": "", "naam": tp.get("naam") or "", "nieuw": False}
    elif not relatie:
        wie = "klant" if soort == "verkoop" else "leverancier"
        opties = [_optie(f"Is {k['naam']} ({k['code']})", k["id"]) for k in kandidaten]
        opties += [_optie(f"Nieuwe {wie} aanmaken: {tp.get('naam') or '(naam onbekend)'}", "nieuw"), _optie("Niet boeken", "negeren")]
        vragen.append({"id": "relatie", "vraag": f"{tp.get('naam') or 'Deze ' + wie} staat nog niet als {wie} in Exact"
                       + (f" (btw-nummer {tp['btw_nummer']})" if tp.get("btw_nummer") else "") + ". Wie is het?", "opties": opties})
    if relatie:
        relatie.setdefault("nieuw", False)
        relatie["gegevens"] = {k: tp.get(k) or "" for k in ("naam", "btw_nummer", "kvk", "iban", "land", "email", "adres", "postcode", "plaats")}
    voorstel["relatie"] = relatie
    if declaratie:
        voorstel["leer_id"] = relatie.get("id") or leer_id(relatie.get("naam"))
        ander = ander_bonnetje(c, stuk_id, g) if g["totaal"] is not None and a.get("dubbel") != "toch" else None
        if ander:
            vragen.append({"id": "dubbel", "vraag": f"Deze aankoop lijkt al gedeclareerd (stuk {ander['id']}): zelfde leverancier, datum en bedrag. Is het dezelfde?",
                           "opties": [_optie("Ja, niet nog eens declareren", "negeren"), _optie("Nee, wel declareren", "toch")]})

    # dubbel
    if relatie and relatie.get("id") and a.get("dubbel") != "toch":
        hoe, boekstuk = dubbel(c, gg, g, relatie, soort)
        ander = ander_stuk(c, stuk_id, relatie, g)
        if hoe == "zeker":
            voorstel["dubbel"] = {"boekstuk": boekstuk}
        elif ander:
            voorstel["dubbel"] = {"stuk": ander["id"], "boekstuk": ander["exact_boekstuk"]}
        elif hoe == "mogelijk":
            vragen.append({"id": "dubbel", "vraag": f"In Exact staat al een boeking van {relatie['naam']} met hetzelfde bedrag rond deze datum "
                           f"(boekstuk {boekstuk}). Is dit dezelfde factuur?",
                           "opties": [_optie("Ja, niet boeken", "negeren"), _optie("Nee, wel boeken", "toch")]})

    # het bedrag van de betaling: een verschil wordt hieronder een eigen vraag, geen algemene waarschuwing
    bet = betaald(c, stuk_id, soort) if g["valuta"] in ("", "EUR", None) and not g["creditnota"] and g["btw_regels"] else None
    if declaratie:
        bet = afgeschreven if g["btw_regels"] and not g["creditnota"] else None
    if bet is not None:
        controles = [w for w in controles if VERSCHIL_WAARSCHUWING not in w]

    # controles (bedragen, op naam, valuta)
    controles = [w for w in controles if "geen factuur" not in w]
    if controles and g["soort"] != "geen_factuur":
        vragen.append({"id": "controle", "vraag": "Dit klopt niet helemaal: " + " ".join(controles) + " Wat doe ik?",
                       "opties": [_optie("Toch boeken zoals gelezen", "toch"), _optie("Niet boeken", "negeren")]})

    regel_rel = gg.regels.get(str((relatie or {}).get("id"))) if relatie and relatie.get("id") else None
    if declaratie:
        regel_rel = gg.regels.get(voorstel["leer_id"])
    pat, pat_n = patroon(c, gg, (relatie or {}).get("code"), soort) if relatie and relatie.get("code") else ([], 0)
    voorstel["automatisch"] = bool(regel_rel and regel_rel["automatisch"]) and not declaratie

    # btw-behandeling: buitenland en bijzondere kosten
    behandeling = None  # None, of ('code', code) voor alle regels, of ('bruto', code) (geen aftrek: btw in de kosten)
    buitenland = soort == "inkoop" and tp.get("land") not in ("", "NL")
    if buitenland and not (regel_rel and (regel_rel["codes"] or {}).get("alles")):
        b = a.get("buitenland")
        if b == "negeren":
            pass
        elif b:
            behandeling = ("code", b) if b != "0" else ("bruto", gg.code_voor(0, soort))
        else:
            opties = []
            for rub, label in (("4b", "Uit een EU-land: btw verlegd (rubriek 4b)"), ("4a", "Van buiten de EU: btw verlegd (rubriek 4a)")):
                code = gg.verlegd_code(rub)
                if code:
                    opties.append(_optie(f"{label}, code {code}", code))
            opties += [_optie("Buitenlandse btw betaald: niet aftrekbaar, alles als kosten", "0"), _optie("Niet boeken", "negeren")]
            vragen.append({"id": "buitenland", "vraag": f"{tp.get('naam') or 'De leverancier'} zit in {tp.get('land')}. Hoe boek ik de btw?",
                           "opties": opties})
    elif regel_rel and (regel_rel["codes"] or {}).get("alles"):
        behandeling = ("code", regel_rel["codes"]["alles"])

    bijz = g.get("bijzonder") if g.get("bijzonder") != "buitenland_btw" else None
    rekening_vast = ""
    if bijz == "representatie" and regel_rel and {k for k in (regel_rel["codes"] or {}) if str(k).isdigit()} == {"0"} and not behandeling:
        behandeling = ("bruto", gg.code_voor(0, soort))  # bij deze relatie koos Martijn eerder: btw niet aftrekbaar
    if bijz and not regel_rel:
        keuze_b = a.get("bijzonder")
        if keuze_b == "representatie":
            behandeling = ("bruto", gg.code_voor(0, soort))
            rekening_vast = gg.rekening_met("representatie", balans=False)
        elif keuze_b == "prive":
            behandeling = ("bruto", gg.code_voor(0, soort))
            rekening_vast = gg.rekening_met("r/c", "rekening courant", "rekening-courant", balans=True)
        elif not keuze_b:
            uitleg = {"representatie": "een etentje, borrel of relatiegeschenk", "prive": "privé", "investering": "een investering",
                      "boete": "een boete"}[bijz]
            vragen.append({"id": "bijzonder", "vraag": f"Dit lijkt {uitleg} ({g['omschrijving'] or tp.get('naam')}). Hoe boek ik het?",
                           "opties": [_optie("Zakelijk, gewoon als kosten", "zakelijk"),
                                      _optie("Representatie: btw niet aftrekbaar", "representatie")]
                           + ([_optie("Privé: niet declareren", "negeren")] if declaratie else
                              [_optie("Privé: via de rekening-courant", "prive"), _optie("Niet boeken", "negeren")])})

    # boven 100 euro is de btw alleen aftrekbaar met een factuur op naam van de bv; een kassabon tot en met 100 euro is genoeg
    if declaratie and not behandeling and any(r["btw"] for r in g["btw_regels"]) and tp.get("land") in ("", "NL"):
        som = sum((r["grondslag"] + r["btw"] for r in g["btw_regels"]), NUL)
        if som > 100 and not any(w in (g.get("op_naam_van") or "").casefold() for w in ("neighbour", "zerohero")):
            if a.get("op_naam") == "bruto":
                behandeling = ("bruto", gg.code_voor(0, soort))
                voorstel["redenen"].append("De factuur staat niet op naam van Neighbour Holding: de btw zit in de kosten.")
            elif a.get("op_naam") != "aftrek":
                wie = f"op naam van {g['op_naam_van']}" if g.get("op_naam_van") else "zonder naam van de koper"
                vragen.append({"id": "op_naam", "vraag": f"Deze factuur is hoger dan € 100 en staat {wie}. De btw is alleen aftrekbaar als hij op naam van "
                               "Neighbour Holding staat. Wat doe ik?",
                               "opties": [_optie("Btw niet aftrekken, alles als kosten", "bruto"),
                                          _optie("Hij staat wel op naam van de bv: btw aftrekken", "aftrek"), _optie("Niet declareren", "negeren")]})

    # rekening
    rekening, waarom = hand.get("rekening") or rekening_vast, "door jou gekozen" if hand.get("rekening") else ""
    if rekening and not waarom:
        waarom = "rekening-courant (privé)" if a.get("bijzonder") == "prive" else "representatie"
    if not rekening and a.get("rekening"):
        rekening, waarom = a["rekening"], "door jou gekozen"
    if not rekening and regel_rel and regel_rel["rekening"]:
        rekening, waarom = regel_rel["rekening"], "zoals je eerder voor deze relatie koos"
    if not rekening and pat and pat_n:
        vast = round(100 * pat[0][2] / pat_n)
        if vast >= VAST:
            rekening, waarom = pat[0][0], f"zo is {relatie['naam']} {pat[0][2]} van de {pat_n} keer geboekt"
    if not rekening:
        opties, gezien = [], set()
        for rek, _code, n in pat[:2]:
            if rek not in gezien and gg.is_resultaat(rek):
                gezien.add(rek)
                opties.append(_optie(f"{rek} {gg.rekening_naam(rek)} (eerder {n}x)", rek, f"Zo is deze relatie {n} keer eerder geboekt."))
        for x in g.get("rekeningen") or []:
            if x["code"] not in gezien and gg.is_resultaat(x["code"]):
                gezien.add(x["code"])
                opties.append(_optie(f"{x['code']} {gg.rekening_naam(x['code'])}", x["code"],
                                     f"Rekening in Exact. Waarom Claude hem voorstelt: {x['reden']}" if x.get("reden") else "Rekening in Exact."))
        vragen.append({"id": "rekening", "vraag": f"Op welke rekening boek ik {g['omschrijving'] or 'dit'} van {tp.get('naam') or 'deze relatie'}?",
                       "opties": opties[:4], "kiezen": True})
    if rekening:
        voorstel["redenen"].append(f"Rekening {rekening} {gg.rekening_naam(rekening)}: {waarom}.")
    voorstel["rekening"] = rekening
    voorstel["rekening_naam"] = gg.rekening_naam(rekening)

    # posten op verschillende rekeningen (leaseprijs en brandstof): zelf verdelen als Martijn dat voor deze relatie al deed,
    # anders aanbieden op het scherm
    posten = g.get("posten") or []
    if posten and not hand.get("regels") and not behandeling:
        geleerd = (regel_rel or {}).get("posten") or {}
        verdeeld = [dict(p, rekening=next((r for r in (geleerd.get(post_sleutel(p["omschrijving"])), p["rekening"]) if r and r in gg.rekeningen), rekening))
                    for p in posten]
        if len({p["rekening"] for p in verdeeld}) > 1:
            if all(geleerd.get(post_sleutel(p["omschrijving"])) for p in posten):
                g = dict(g, btw_regels=verdeeld)
                voorstel["redenen"].append("Posten verdeeld over de rekeningen zoals je eerder voor deze relatie deed.")
            else:
                voorstel["posten"] = [dict(p, rekening_naam=gg.rekening_naam(p["rekening"])) for p in verdeeld]

    # regels per btw-tarief
    voorkeur = {}
    if regel_rel:
        voorkeur = {int(k): v for k, v in (regel_rel["codes"] or {}).items() if str(k).isdigit()}
    elif pat:
        for rek, code, _n in pat:
            p = _perc(gg.code_info(code))
            voorkeur.setdefault(p, code)
    hand_codes = hand.get("codes") or {}
    regels = []
    teken = Decimal(-1) if g["creditnota"] else Decimal(1)
    for i, r in enumerate(g["btw_regels"]):
        grond, btw_, tarief = r["grondslag"], r["btw"], r["tarief"]
        if str(i) in hand_codes:
            code = hand_codes[str(i)]
        elif behandeling and behandeling[0] == "bruto":
            code = behandeling[1]
            grond, btw_, tarief = grond + btw_, NUL, 0
        elif behandeling:
            code = behandeling[1]
        else:
            code = gg.code_voor(tarief, soort, voorkeur.get(tarief, ""))
        soort_code = gg.code_type(code) if code else ""
        if soort_code == "I":
            bedrag_exact, btw_exact = grond + btw_, btw_
        elif soort_code == "V":
            bedrag_exact, btw_exact = grond + btw_, None  # verlegd: Exact rekent de btw zelf
        elif soort_code == "N":
            bedrag_exact, btw_exact = grond + btw_, None
        else:
            bedrag_exact, btw_exact = grond, btw_
        regels.append({"tarief": tarief, "grondslag": grond, "btw": btw_, "code": code,
                       "code_naam": gg.code_info(code).get("Description") or "", "code_type": soort_code,
                       "rubriek": gg.rubriek(code, soort) if code else "", "rekening": r.get("rekening") or rekening, "eigen_rekening": r.get("rekening") or "", "omschrijving": r.get("omschrijving") or "",
                       "bedrag_exact": bedrag_exact * teken, "btw_exact": btw_exact * teken if btw_exact is not None else None})
        if not code:
            notities.append(f"Geen btw-code gevonden voor {tarief}%.")
    if not regels:
        vragen.append({"id": "bedragen", "vraag": "Ik vond geen bedragen op dit stuk. Vul ze in op het scherm.", "opties": [], "kiezen": True})
    # verschil met de betaling (fooi, afronding): op verzoek als eigen regel, zodat de boeking gelijk is aan de betaling
    verschil = bet - sum((r["grondslag"] + r["btw"] for r in regels), NUL) if bet is not None else NUL
    if verschil:
        opties = verschil_opties(gg, soort, verschil, rekening)
        if declaratie:
            opties.pop("prive", None)
        keuze = a.get("verschil") or ""
        gekozen = verschil_keuze(gg, opties, keuze)
        voorstel["verschil"] = {"bedrag": verschil, "betaald": bet, "keuze": keuze if gekozen else "", "naam": gekozen[0] if gekozen else "",
                                "opties": [{"waarde": k, "label": o[2]} for k, o in opties.items()]}
        if gekozen and gekozen[1]:
            code = gg.code_voor(0, soort)
            regels.append({"tarief": 0, "grondslag": verschil, "btw": NUL, "code": code, "code_naam": gg.code_info(code).get("Description") or "",
                           "code_type": "N", "rubriek": gg.rubriek(code, soort) if code else "", "rekening": gekozen[1],
                           "bedrag_exact": verschil, "btw_exact": None, "verschil": True, "omschrijving": gekozen[0]})
        elif not gekozen and "controle" not in a:
            meer = "meer" if verschil > 0 else "minder"
            wat = "betaald" if soort == "inkoop" else "ontvangen"
            vragen.append({"id": "verschil", "vraag": f"Er is € {abs(verschil):.2f} {meer} {wat} (€ {bet:.2f}) dan op de factuur staat. "
                           "Wat is dat verschil?",
                           "opties": [_optie(o[2], k) for k, o in opties.items()] + [_optie("Niet boeken", "negeren")]})
    voorstel["regels"] = regels
    voorstel["btw_totaal"] = sum((r["btw"] for r in regels), NUL)
    if regel_rel and regel_rel["codes"]:
        voorstel["redenen"].append("Btw-codes zoals je eerder voor deze relatie koos.")
    elif pat:
        voorstel["redenen"].append("Btw-codes zoals deze relatie eerder geboekt is.")
    if notities:
        vragen.append({"id": "rekening" if not rekening else "btwcode", "vraag": " ".join(notities) + " Kies de code op het scherm.",
                       "opties": [], "kiezen": True})

    # wat al beantwoord is (ook via het scherm), telt niet meer als vraag
    vragen = [v for v in vragen if v["id"] not in a or v["id"] == "eur"]  # eur: staat er alleen als het bedrag ontbreekt
    if any(a.get(k) == "negeren" for k in ("soort", "relatie", "dubbel", "controle", "buitenland", "bijzonder", "verschil", "op_naam")):
        voorstel["negeren"] = True
    return voorstel, vragen
