"""Het overzicht van Administratie: banksaldo, omzet, uitstaande en te betalen facturen, en de eerstvolgende btw-aangifte.

Alles komt uit wat Buurmanitor al uit Exact ophaalde (geen extra verzoeken). Het banksaldo is het saldo van de grootboekrekening van de
bank: de som van alle boekingen erop. Omzet is wat op omzetrekeningen geboekt is, zonder btw, op boekperiode.
"""
import calendar
import datetime as dt
from decimal import Decimal

from ..kern import config
from . import aangifte, betalingen, btw, debiteuren

NUL = Decimal(0)
BANK, OMZET = 12, 110  # soort dagboek en soort grootboekrekening in Exact
SLAPEND = 400  # dagen: een bankrekening zonder beweging is waarschijnlijk opgeheven
MAANDEN = ("jan", "feb", "mrt", "apr", "mei", "jun", "jul", "aug", "sep", "okt", "nov", "dec")


def bedrag(x, centen=True):
    """'€ 1.234,56' (met een vaste spatie), of zonder centen. Pure functie."""
    t = f"{abs(Decimal(x or 0)):,.{2 if centen else 0}f}".replace(",", "_").replace(".", ",").replace("_", ".")
    return ("-" if Decimal(x or 0) < 0 and t.strip("0,.") else "") + "€\u00a0" + t


def _soort(c, soort, type_):
    return {k: i for k, i in btw.stam(c, soort).items() if btw._int(i.get("Type")) == type_}  # pylint: disable=protected-access


def bank(c, vandaag):
    """[{naam, saldo, verschil (sinds eind vorige maand), nieuwste}] van de bankrekeningen die nog in gebruik zijn."""
    uit = []
    for i in _soort(c, "dagboek", BANK).values():
        rekening = str(i.get("GLAccountCode") or "").strip()
        if not rekening or any(r["rekening"] == rekening for r in uit):
            continue
        r = c.execute("""SELECT sum(bedrag) AS saldo, sum(bedrag) FILTER (WHERE datum >= %s) AS verschil, max(datum) AS nieuwste
                         FROM exact_regels WHERE regel > 0 AND rekening = %s AND datum <= %s""", (vandaag.replace(day=1), rekening, vandaag)).fetchone()
        if r["nieuwste"] and (vandaag - r["nieuwste"]).days <= SLAPEND:
            uit.append({"naam": i.get("Description") or rekening, "rekening": rekening, "saldo": r["saldo"] or NUL, "verschil": r["verschil"] or NUL, "nieuwste": r["nieuwste"]})
    return uit


def _zelfde_dag(d):
    return d.replace(year=d.year - 1, day=min(d.day, calendar.monthrange(d.year - 1, d.month)[1]))


def omzet(c, vandaag):
    """De omzet per maand van dit jaar en vorig jaar, met totalen tot en met dezelfde dag, en de grootste klanten van dit jaar."""
    rekeningen, j = list(_soort(c, "rekening", OMZET)), vandaag.year
    per = {(r["jaar"], r["periode"]): r["som"] for r in c.execute(
        """SELECT jaar, periode, -sum(bedrag) AS som FROM exact_regels WHERE regel > 0 AND rekening = ANY(%s) AND jaar IN (%s, %s) GROUP BY jaar, periode""", (rekeningen, j, j - 1))}
    toen = c.execute("SELECT -sum(bedrag) AS som FROM exact_regels WHERE regel > 0 AND rekening = ANY(%s) AND jaar = %s AND datum <= %s",
                     (rekeningen, j - 1, _zelfde_dag(vandaag))).fetchone()["som"] or NUL
    klanten = c.execute("""SELECT relatie_naam AS naam, -sum(bedrag) AS som FROM exact_regels WHERE regel > 0 AND rekening = ANY(%s) AND jaar = %s AND relatie_naam <> ''
                           GROUP BY relatie_naam HAVING -sum(bedrag) > 0 ORDER BY som DESC LIMIT 5""", (rekeningen, j)).fetchall()
    maanden = [{"maand": m, "naam": MAANDEN[m - 1], "nu": per.get((j, m), NUL), "toen": per.get((j - 1, m), NUL), "komt": m > vandaag.month} for m in range(1, 13)]
    top = max([NUL] + [x for m in maanden for x in (m["nu"], m["toen"])])
    for m in maanden:
        for k in ("nu", "toen"):
            m[f"{k}_hoog"] = round(float(max(m[k], NUL) / top * 100), 1) if top else 0
    totaal = sum((m["nu"] for m in maanden), NUL)
    return {"jaar": j, "maanden": maanden, "totaal": totaal, "toen": toen, "vorig_jaar": sum((m["toen"] for m in maanden), NUL), "top": top, "klanten": klanten,
            "groei": round((totaal - toen) / toen * 100) if toen > 0 else None, "deze_maand": maanden[vandaag.month - 1]["nu"]}


def uitstaand(c, vandaag):
    """Openstaande verkoopfacturen. 'te_laat' zijn de facturen over tijd waar nog geen betaling van gezien is."""
    o = debiteuren.overzicht(c, vandaag)
    open_ = [f for f in o["facturen"] if not f["credit"]]
    te_laat = [f for f in open_ if f["dagen"] > 0 and not f.get("betaling")]
    return {"totaal": o["totaal"], "aantal": len(open_), "te_laat": te_laat, "som_te_laat": sum((f["open"] for f in te_laat), NUL),
            "betaald": sum(1 for f in open_ if f.get("betaling"))}


def te_betalen(c, vandaag):
    """Openstaande inkoopfacturen. Exact geeft een schuld met een min; een creditfactuur heeft dan het andere teken."""
    posten = betalingen._open_posten(c, "open_inkoop")  # pylint: disable=protected-access
    som = sum((Decimal(str(p.get("Amount") or 0)) for p in posten), NUL)
    teken = -1 if som < 0 else 1
    rijen = [(Decimal(str(p.get("Amount") or 0)) * teken, debiteuren._datum(p.get("DueDate"))) for p in posten]  # pylint: disable=protected-access
    laat = [b for b, verval in rijen if b > 0 and verval and verval < vandaag]
    return {"totaal": som * teken, "aantal": sum(b > 0 for b, _ in rijen), "te_laat": len(laat), "som_te_laat": sum(laat, NUL)}


def btw_volgende(c, vandaag):
    """De eerste aangifte die nog niet is ingediend: bedrag tot nu toe en uiterste datum."""
    j, m = betalingen.periode(c)["volgende"]
    jj, mm = (j + 1, 1) if m == 12 else (j, m + 1)
    uiterlijk = dt.date(jj, mm, calendar.monthrange(jj, mm)[1])
    return {"jaar": j, "maand": m, "naam": aangifte.naam(j, m), "saldo": aangifte.totalen(aangifte.afronden(aangifte.berekend(c, j, m)))["saldo"],
            "loopt": (j, m) >= (vandaag.year, vandaag.month), "uiterlijk": uiterlijk, "dagen": (uiterlijk - vandaag).days}


def rare_datums(c, vandaag):
    """Boekingen met een datum ver in de toekomst: bijna zeker een typefout in Exact.

    Alleen van dit boekjaar en het vorige. Oudere jaren zijn afgesloten: daar verandert een andere datum niets meer aan de cijfers of de btw."""
    return c.execute("""SELECT DISTINCT boekstuk, dagboek, datum FROM exact_regels
                        WHERE regel > 0 AND datum > %s AND (jaar IS NULL OR jaar >= %s) ORDER BY datum DESC LIMIT 10""",
                     (vandaag + dt.timedelta(days=366), vandaag.year - 1)).fetchall()


def scherm(c, vandaag=None):
    vandaag = vandaag or dt.datetime.now(config.TZ).date()
    return {"vandaag": vandaag, "bank": bank(c, vandaag), "omzet": omzet(c, vandaag), "uitstaand": uitstaand(c, vandaag), "te_betalen": te_betalen(c, vandaag),
            "btw": btw_volgende(c, vandaag)}
