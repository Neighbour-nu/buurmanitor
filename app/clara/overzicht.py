"""Alleen-lezen overzicht van alle agenda's voor Iris (en de standup).

Clara beheert de agenda's: zij haalt ze op, bewaart ze en meldt het als een agenda niet wordt bijgewerkt. Iris leest hier
alleen mee: wat er de komende zeven dagen in alle gekoppelde agenda's staat (ook de Raadsagenda als die niet in de week
staat), per afspraak met de agenda, de kleur en of hij van Martijn of van Brigit is (gele afspraken zijn van Brigit), en
wanneer elke agenda voor het laatst is opgehaald. Niets in dit bestand schrijft naar een agenda.
"""
import colorsys
import datetime as dt
import re

from ..kern import config
from . import analyse, spiegel, sync

DAGEN = 7
KLEURNAMEN = {"#7986CB": "lavendel", "#33B679": "salie", "#8E24AA": "druif", "#E67C73": "flamingo", "#F6BF26": "banaan",
              "#F4511E": "mandarijn", "#039BE5": "pauw", "#616161": "grafiet", "#3F51B5": "bosbes", "#0B8043": "basilicum",
              "#D50000": "tomaat", "#E4C441": "citroen", "#F09300": "pompoen", "#EF6C00": "pompoen", "#795548": "cacao",
              "#4285F4": "kobalt", "#009688": "eucalyptus", "#7CB342": "pistache", "#C0CA33": "avocado", "#B39DDB": "wisteria",
              "#A79B8E": "berk", "#AD1457": "framboos", "#D81B60": "kersenbloesem", "#9E69AF": "amethist"}
WEEKDAG = ["ma", "di", "wo", "do", "vr", "za", "zo"]


def is_geel(hexkleur):
    """Is dit een gele kleur (zoals banaan of citroen)? Gele afspraken zijn van Brigit. Pure functie."""
    h = (hexkleur or "").strip().lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}", h):
        return False
    r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
    tint, verzadiging, helder = colorsys.rgb_to_hsv(r, g, b)
    return 40 <= tint * 360 <= 65 and verzadiging >= 0.4 and helder >= 0.6


def kleurnaam(hexkleur):
    h = (hexkleur or "").upper()
    return KLEURNAMEN.get(h, h.lower() if h else "geen kleur")


def _tijd(t):
    return t.astimezone(config.TZ) if t else None


def status(c, nu=None):
    """Per agenda: wanneer hij voor het laatst met succes is opgehaald, en of de laatste poging mislukte."""
    nu = nu or dt.datetime.now(config.TZ)
    uit = []
    for k in sync.koppelingen(c):
        if not k["actief"] and k["soort"] != "raad":
            continue
        gelukt = k.get("gelukt") or (k["laatst"] if not k["fout"] else None)
        uit.append({"naam": k["naam"], "soort": k["soort"], "actief": k["actief"], "gelukt": _tijd(gelukt), "poging": _tijd(k["laatst"]),
                    "fout": k["fout"] or "", "oud": not gelukt or nu - gelukt > dt.timedelta(hours=6)})
    return uit


def afspraken(c, van, tot):
    """Alle afspraken in de periode uit alle gekoppelde agenda's, zoals Clara ze heeft (met verbergregels en zonder haar
    eigen 'Bezet'-blokken). De Raadsagenda komt mee, ook als die niet in de week staat."""
    lijst = sync.afspraken(c, van, tot)
    raad = [k for k in sync.koppelingen(c) if k["soort"] == "raad" and not k["actief"]]
    if raad:
        regels = sync.verbergregels(c)
        for r in c.execute("""SELECT i.*, k.naam AS koppeling, k.soort FROM agenda_items i JOIN agenda_koppelingen k ON k.id = i.koppeling_id
                              WHERE k.id = ANY(%s) AND i.start < %s AND i.eind > %s ORDER BY i.start""",
                           ([k["id"] for k in raad], tot, van)).fetchall():
            a = dict(r, agenda_naam="", kleur_toon=r.get("kleur") or "")
            if not spiegel.is_spiegel(a) and not analyse.verborgen(a, regels):
                lijst.append(a)
    uit = []
    for a in sorted(lijst, key=lambda a: (a["start"], not a["heledag"])):
        if a.get("antwoord") == "afgewezen":
            continue
        kleur = a.get("kleur_toon") or ""
        uit.append({"titel": a["titel"] or "(zonder titel)", "start": _tijd(a["start"]), "eind": _tijd(a["eind"]), "heledag": a["heledag"],
                    "agenda": a["koppeling"] + (f" · {a['agenda_naam']}" if a.get("agenda_naam") else ""), "kleur": kleur,
                    "kleurnaam": kleurnaam(kleur), "van": "Brigit" if is_geel(kleur) else "Martijn",
                    "locatie": a.get("locatie") or "", "id": a.get("id")})
    return uit


def regel(a):
    """Eén afspraak als tekstregel voor Iris. Pure functie."""
    if a["heledag"]:
        laatste = (a["eind"] - dt.timedelta(days=1)).date() if a["eind"] else a["start"].date()
        tijd = "hele dag" + (f" t/m {WEEKDAG[laatste.weekday()]} {laatste:%d-%m}" if laatste > a["start"].date() else "")
    else:
        tijd = f"{a['start']:%H.%M}-{a['eind']:%H.%M}" if a["eind"] else f"{a['start']:%H.%M}"
    plek = f", {a['locatie']}" if a["locatie"] else ""
    return f"- {tijd} {a['titel']}{plek} [agenda: {a['agenda']}; kleur: {a['kleurnaam']}; van {a['van']}]"


def tekst(c, nu=None, dagen=DAGEN):
    """Het overzicht voor Iris: de stand van elke agenda en de afspraken van de komende dagen, per dag."""
    nu = nu or dt.datetime.now(config.TZ)
    if not sync.koppelingen(c):
        return "Agenda: nog geen agenda's gekoppeld bij Clara."
    delen = ["# Agenda's (van Clara; jij kunt ze alleen lezen, niet aanmaken, wijzigen of verwijderen)",
             "Gele afspraken zijn van Brigit, de rest van Martijn. Stand van de agenda's (wanneer voor het laatst opgehaald):"]
    for s in status(c, nu):
        r = f"- {s['naam']}: " + (f"opgehaald {WEEKDAG[s['gelukt'].weekday()]} {s['gelukt']:%d-%m %H.%M}" if s["gelukt"] else "nog nooit opgehaald")
        if s["fout"]:
            r += f"; de laatste poging ({s['poging']:%d-%m %H.%M}) mislukte: {s['fout'][:160]}. Deze gegevens kunnen verouderd zijn"
        elif s["oud"]:
            r += " (meer dan zes uur geleden: mogelijk niet actueel)"
        if s["soort"] == "raad" and not s["actief"]:
            r += " (staat niet in Martijns week, wel hier)"
        delen.append(r)
    begin = dt.datetime.combine(nu.date(), dt.time(0), tzinfo=config.TZ)
    lijst = afspraken(c, begin, begin + dt.timedelta(days=dagen))
    delen.append(f"\nAfspraken van vandaag tot en met {WEEKDAG[(begin + dt.timedelta(days=dagen - 1)).weekday()]} "
                 f"{begin + dt.timedelta(days=dagen - 1):%d-%m}:")
    for d in range(dagen):
        dag = (begin + dt.timedelta(days=d)).date()
        # elke afspraak op de dag dat hij begint; wat gisteren al begon en nog loopt, staat bij vandaag
        die = [a for a in lijst if a["start"].date() == dag or (d == 0 and a["start"] < begin)]
        kop = "vandaag" if d == 0 else ("morgen" if d == 1 else "")
        delen.append(f"{WEEKDAG[dag.weekday()]} {dag:%d-%m}{' (' + kop + ')' if kop else ''}:")
        delen += [regel(a) for a in die] or ["- geen afspraken"]
    return "\n".join(delen)


def zoeken(c, zoektekst="", van=None, tot=None, nu=None, max_aantal=40):
    """Afspraken zoeken op (een deel van de) titel en/of een periode. Alleen lezen. Geeft tekst voor Iris."""
    nu = nu or dt.datetime.now(config.TZ)
    try:
        van_d = dt.date.fromisoformat(van) if van else None
        tot_d = dt.date.fromisoformat(tot) if tot else None
    except ValueError:
        return "Geef datums als JJJJ-MM-DD."
    if van_d and not tot_d:
        tot_d = van_d if not zoektekst else van_d + dt.timedelta(days=60)
    if tot_d and not van_d:
        van_d = tot_d if not zoektekst else tot_d - dt.timedelta(days=60)
    if not van_d:  # alleen op titel: alles wat Clara bewaart
        vroegst, laatst = sync.venster(nu)
        van_d, tot_d = vroegst.astimezone(config.TZ).date(), laatst.astimezone(config.TZ).date()
    begin = dt.datetime.combine(van_d, dt.time(0), tzinfo=config.TZ)
    eind = dt.datetime.combine(tot_d, dt.time(0), tzinfo=config.TZ) + dt.timedelta(days=1)
    woorden = [w for w in re.split(r"\s+", (zoektekst or "").lower()) if w]
    gevonden = [a for a in afspraken(c, begin, eind) if all(w in (a["titel"] + " " + a["locatie"]).lower() for w in woorden)]
    if not gevonden:
        return f"Geen afspraken gevonden{' met ' + repr(zoektekst) if zoektekst else ''} tussen {van_d:%d-%m-%Y} en {tot_d:%d-%m-%Y}."
    uit = [f"{len(gevonden)} afspraken gevonden" + (f" (de eerste {max_aantal})" if len(gevonden) > max_aantal else "") + ":"]
    for a in gevonden[:max_aantal]:
        uit.append(f"{WEEKDAG[a['start'].weekday()]} {a['start']:%d-%m-%Y} " + regel(a)[2:])
    return "\n".join(uit)


HULPMIDDEL = {
    "name": "agenda_zoeken",
    "description": ("Zoek afspraken in alle gekoppelde agenda's van Martijn (en de gele van Brigit), alleen lezen. Zoek op (een deel "
                    "van) de titel, op een datum of periode, of beide. Gebruik dit bij een vraag over een afspraak die niet in het "
                    "overzicht van de komende zeven dagen staat, of om iets precies na te kijken."),
    "input_schema": {"type": "object", "properties": {
        "tekst": {"type": "string", "description": "Woorden uit de titel of de plek, bijvoorbeeld 'tandarts' of 'commissie'."},
        "van": {"type": "string", "description": "Eerste dag, JJJJ-MM-DD."},
        "tot": {"type": "string", "description": "Laatste dag, JJJJ-MM-DD (dezelfde als van voor één dag)."}}},
}


def uitvoeren(c):
    """De afhandeling van het hulpmiddel, voor claude.gesprek."""
    def doe(naam, invoer):
        if naam != "agenda_zoeken":
            return f"Onbekend hulpmiddel: {naam}"
        return zoeken(c, str(invoer.get("tekst") or ""), invoer.get("van") or None, invoer.get("tot") or None)
    return doe

