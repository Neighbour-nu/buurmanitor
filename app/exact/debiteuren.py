"""Openstaande verkoopfacturen (debiteuren): wie moet nog betalen, en hoe lang al te laat.

Bron: de openstaande posten uit Exact (ReceivablesList, elke nacht en met Nu bijwerken opgehaald), alleen posten uit
een verkoopdagboek. Per factuur kijkt Buurmanitor of er al een ontvangst in de bank staat die er waarschijnlijk bij
hoort (zelfde bedrag, of door Martijn gekoppeld): dan is hij waarschijnlijk betaald en hoeft hij alleen afgeletterd.
Voor een herinnering maakt Buurmanitor een e-mail klaar (mailto: je eigen mailprogramma opent hem); er wordt niets
vanzelf verstuurd.
"""
import datetime as dt
from decimal import Decimal
from urllib.parse import quote

from ..kern import config
from . import api, betalingen, btw, ophalen

CENT = Decimal("0.01")
GROEPEN = (("niet vervallen", None, 0), ("1 tot 30 dagen te laat", 1, 30), ("31 tot 60 dagen te laat", 31, 60), ("meer dan 60 dagen te laat", 61, None))


def _datum(w):
    d = api.datum(w)
    return d.date() if isinstance(d, dt.datetime) else d


def groep(dagen):
    for naam, van, tot in GROEPEN:
        if (van is None and dagen <= 0) or (van is not None and dagen >= van and (tot is None or dagen <= tot)):
            return naam
    return GROEPEN[0][0]


def herinnering(f):
    """Onderwerp en tekst van een vriendelijke herinnering (B1, zonder gedachtestreepjes). Pure functie."""
    nr = f["nummer"]
    verval = f" De vervaldatum was {f['verval']:%d-%m-%Y}." if f.get("verval") else ""
    tekst = (f"Beste {f['klant']},\n\n"
             f"Volgens onze administratie staat factuur {nr} van {f['datum']:%d-%m-%Y} nog open. Het bedrag is {euro(f['open'])}.{verval}\n\n"
             "Wilt u het bedrag overmaken? Hebt u al betaald, dan kunt u deze mail als niet verzonden beschouwen. "
             "Hebt u een vraag over de factuur, laat het me dan weten.\n\n"
             "Met vriendelijke groet,\n\nMartijn Buurman\nNeighbour Holding B.V.")
    return f"Herinnering factuur {nr}", tekst


def euro(w):
    return ("€ " + f"{Decimal(str(w)):,.2f}").replace(",", "X").replace(".", ",").replace("X", ".")


def mailto(f):
    onderwerp, tekst = herinnering(f)
    return f"mailto:{quote(f.get('email') or '')}?subject={quote(onderwerp)}&body={quote(tekst)}"


def overzicht(c, vandaag=None):
    """{'facturen': [...], 'groepen': {naam: bedrag}, 'per_klant': [...], 'totaal'}."""
    vandaag = vandaag or dt.datetime.now(config.TZ).date()
    relaties = btw.stam(c, "relatie")
    posten = betalingen._open_posten(c, "open_verkoop")  # pylint: disable=protected-access
    ontvangsten = [dict(r) for r in ophalen.bank_open(c) if (r["bedrag"] or 0) > 0]
    gekoppeld = {}
    for r in c.execute("SELECT regel, factuur FROM adm_bank WHERE status = 'factuur' AND factuur IS NOT NULL"):
        gekoppeld[str(r["factuur"].get("HID"))] = str(r["regel"])
    facturen = []
    for p in posten:
        bedrag = Decimal(str(p.get("Amount") or 0))
        if abs(bedrag) < CENT:
            continue
        verval = _datum(p.get("DueDate"))
        datum = _datum(p.get("InvoiceDate"))
        dagen = (vandaag - verval).days if verval else 0
        rel = relaties.get(str(p.get("AccountId") or "").lower()) or relaties.get(str(p.get("AccountId") or "")) or {}
        f = {"hid": p.get("HID"), "klant": p.get("AccountName") or "", "klant_id": p.get("AccountId"), "email": rel.get("Email") or "",
             "nummer": betalingen.factuurnummer(p), "boekstuk": p.get("EntryNumber"), "omschrijving": p.get("Description") or "",
             "datum": datum or vandaag, "verval": verval, "open": abs(bedrag), "credit": bedrag < 0, "dagen": dagen, "groep": groep(dagen)}
        if str(p.get("HID")) in gekoppeld:
            f["betaling"] = "door jou gekoppeld aan een ontvangst"
        else:
            zelfde = [o for o in ontvangsten if abs(Decimal(str(o["bedrag"])) - f["open"]) <= CENT]
            if zelfde:
                o = zelfde[0]
                f["betaling"] = f"waarschijnlijk betaald op {o['datum']:%d-%m-%Y} ({(o.get('relatie_naam') or o.get('omschrijving') or '')[:40]})"
        f["mailto"] = mailto(f)
        facturen.append(f)
    facturen.sort(key=lambda f: (-f["dagen"], f["klant"].casefold()))
    groepen = {naam: sum((f["open"] for f in facturen if f["groep"] == naam and not f["credit"]), Decimal(0)) for naam, _v, _t in GROEPEN}
    per_klant = {}
    for f in facturen:
        k = per_klant.setdefault(f["klant"], {"klant": f["klant"], "open": Decimal(0), "aantal": 0, "oudste": 0})
        k["open"] += -f["open"] if f["credit"] else f["open"]
        k["aantal"] += 1
        k["oudste"] = max(k["oudste"], f["dagen"])
    return {"facturen": facturen, "groepen": groepen, "per_klant": sorted(per_klant.values(), key=lambda k: -k["open"]),
            "totaal": sum((-f["open"] if f["credit"] else f["open"] for f in facturen), Decimal(0)), "vandaag": vandaag}
