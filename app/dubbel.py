"""Dubbele voorstellen tegenhouden. Voordat een voorstel van Iris, Noor of Clara (een taak, een wijziging, een kans of
project, een afspraak) als knop verschijnt, kijken we of er al zo'n voorstel openstaat, of eerder is uitgevoerd, of dat
het al op het bord, in het CRM of in de agenda staat. Dan geen tweede knop, maar een verwijzing naar wat er al is.

Gelijk is: dezelfde titel na opschonen (hoofdletters, leestekens, accenten en datums tellen niet mee), of minstens
85 procent overeenkomst in de titel of in de inhoud.

Ook de lijst met openstaande voorstellen voor Iris (open_tekst), zodat zij zelf kan zien wat er al klaarstaat.
"""
import datetime as dt
import difflib
import json
import re
import unicodedata

from .kern import config

GRENS = 0.85
DAGEN = 60  # zo lang telt een uitgevoerd voorstel nog als 'al gedaan'
AFGEROND_DAGEN = 14  # een afgeronde taak telt zo lang als 'al gedaan'
DATUM = re.compile(r"\b\d{1,4}[-/.]\d{1,2}(?:[-/.]\d{2,4})?\b")


def norm(tekst):
    """Tekst om te vergelijken: kleine letters, zonder accenten, datums, leestekens en emoji. Pure functie."""
    t = unicodedata.normalize("NFKD", str(tekst or "").lower())
    t = "".join(ch for ch in t if not unicodedata.combining(ch))
    t = DATUM.sub(" ", t)
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return " ".join(t.split())


def lijkt(titel_a, titel_b, inhoud_a="", inhoud_b=""):
    """Zijn twee voorstellen (vrijwel) hetzelfde? Pure functie."""
    a, b = norm(titel_a), norm(titel_b)
    if a and a == b:
        return True
    if a and b and min(len(a), len(b)) >= 8 and difflib.SequenceMatcher(None, a, b).ratio() >= GRENS:
        return True
    ia, ib = norm(inhoud_a), norm(inhoud_b)
    return len(ia) >= 40 and len(ib) >= 40 and difflib.SequenceMatcher(None, ia[:1500], ib[:1500]).ratio() >= GRENS


def _g(w):
    if isinstance(w, str):
        try:
            return json.loads(w)
        except ValueError:
            return {}
    return w or {}


def _wanneer(d):
    return f"{d.astimezone(config.TZ):%d-%m}" if isinstance(d, dt.datetime) else f"{d:%d-%m}" if d else ""


# ---------------------------------------------------------------- per soort: is er al iets?

def taak(c, v):
    """Een taakvoorstel ({"soort": "nieuw"|"wijzig", "taak_id", "gegevens"}) tegen wat er al is. Geeft een zin of None."""
    g = v["gegevens"]
    if v["soort"] == "wijzig":
        return _wijziging(c, v["taak_id"], g)
    titel, inhoud = g.get("titel", ""), g.get("beschrijving", "")
    for r in c.execute("""SELECT id, gegevens, status, aangemaakt FROM taak_voorstellen WHERE soort = 'nieuw'
                          AND (status = 'open' OR (status = 'uitgevoerd' AND aangemaakt > now() - make_interval(days => %s)))
                          ORDER BY id DESC LIMIT 400""", (DAGEN,)).fetchall():
        x = _g(r["gegevens"])
        if lijkt(titel, x.get("titel", ""), inhoud, x.get("beschrijving", "")):
            return (f"'{titel}' staat al open als voorstel #{r['id']} (van {_wanneer(r['aangemaakt'])})" if r["status"] == "open"
                    else f"'{titel}' is al gedaan: voorstel #{r['id']} is op {_wanneer(r['aangemaakt'])} uitgevoerd")
    for r in c.execute("""SELECT id, titel, beschrijving, status, afgerond FROM takenbord WHERE gearchiveerd IS NULL
                          AND (status <> 'afgerond' OR afgerond > now() - make_interval(days => %s)) ORDER BY id DESC LIMIT 1000""",
                       (AFGEROND_DAGEN,)).fetchall():
        if lijkt(titel, r["titel"], inhoud, r["beschrijving"]):
            return (f"'{titel}' staat al op het bord: taak #{r['id']} ('{r['titel']}')" if r["status"] != "afgerond"
                    else f"'{titel}' is al gedaan: taak #{r['id']} is op {_wanneer(r['afgerond'])} afgerond")
    return None


def _gelijk(a, b):
    return norm(a) == norm(b) if isinstance(a, str) or isinstance(b, str) else a == b


def _wijziging(c, tid, g):
    from .taken import noor  # pylint: disable=import-outside-toplevel
    t = c.execute("SELECT * FROM takenbord WHERE id = %s", (tid,)).fetchone()
    nu = noor._json(g)  # pylint: disable=protected-access
    if t:
        huidig = noor._json({k: t[k] for k in g if k in t})  # pylint: disable=protected-access
        if g and all(k in huidig and _gelijk(huidig[k], w) for k, w in nu.items()):
            return f"taak #{tid} ('{t['titel']}') staat al zo"
    for r in c.execute("SELECT id, gegevens, aangemaakt FROM taak_voorstellen WHERE soort = 'wijzig' AND taak_id = %s AND status = 'open'",
                       (tid,)).fetchall():
        x = _g(r["gegevens"])
        if x.keys() == nu.keys() and all(_gelijk(x[k], w) for k, w in nu.items()):
            return f"dezelfde wijziging van taak #{tid} staat al open als voorstel #{r['id']} (van {_wanneer(r['aangemaakt'])})"
    return None


def crm(c, g):
    """Een kans of project ({"wat", "titel", "omschrijving", ...}) tegen het CRM en de voorstellen. Geeft een zin of None."""
    titel, inhoud = g.get("titel", ""), g.get("omschrijving", "")
    for r in c.execute("""SELECT id, gegevens, status, aangemaakt FROM crm_voorstellen WHERE status = 'open'
                          OR (status = 'gemaakt' AND aangemaakt > now() - make_interval(days => %s)) ORDER BY id DESC LIMIT 400""",
                       (DAGEN,)).fetchall():
        x = _g(r["gegevens"])
        if lijkt(titel, x.get("titel", ""), inhoud, x.get("omschrijving", "")):
            return (f"'{titel}' staat al open als voorstel #{r['id']} (van {_wanneer(r['aangemaakt'])})" if r["status"] == "open"
                    else f"'{titel}' is al aangemaakt uit voorstel #{r['id']}")
    for r in c.execute("SELECT id, titel, omschrijving FROM crm_kansen WHERE gesloten IS NULL ORDER BY id DESC LIMIT 500").fetchall():
        if lijkt(titel, r["titel"], inhoud, r["omschrijving"]):
            return f"'{titel}' staat al in het CRM als kans #{r['id']} ('{r['titel']}')"
    for r in c.execute("""SELECT id, titel, omschrijving FROM crm_projecten WHERE status NOT IN ('afgerond', 'gestopt')
                          ORDER BY id DESC LIMIT 500""").fetchall():
        if lijkt(titel, r["titel"], inhoud, r["omschrijving"]):
            return f"'{titel}' staat al in het CRM als project #{r['id']} ('{r['titel']}')"
    return None


def afspraak(c, v):
    """Een afspraakvoorstel van Clara ({"titel", "start", ...}) tegen de voorstellen en de agenda van die dag."""
    titel, start = v.get("titel", ""), v.get("start")
    if not start:
        return None
    dag = start.astimezone(config.TZ).date()
    for r in c.execute("""SELECT id, titel, status, start FROM agenda_voorstellen WHERE soort = 'nieuw'
                          AND (start AT TIME ZONE %s)::date = %s AND status IN ('open', 'ingepland')""", (str(config.TZ), dag)).fetchall():
        if lijkt(titel, r["titel"]):
            return (f"'{titel}' op {_wanneer(dag)} staat al open als voorstel #{r['id']}" if r["status"] == "open"
                    else f"'{titel}' op {_wanneer(dag)} is al ingepland (voorstel #{r['id']})")
    for r in c.execute("SELECT titel FROM agenda_items WHERE (start AT TIME ZONE %s)::date = %s", (str(config.TZ), dag)).fetchall():
        if lijkt(titel, r["titel"]):
            return f"'{titel}' staat op {_wanneer(dag)} al in je agenda"
    return None


# ---------------------------------------------------------------- zeven

def zeef(lijst, controle, titel_van, inhoud_van=lambda v: ""):
    """Houd alleen de voorstellen die nog niet bestaan (ook niet twee keer in hetzelfde antwoord).
    Geeft (houden, [zinnen over wat er al was])."""
    houden, al = [], []
    for v in lijst:
        zin = None
        for h in houden:
            if lijkt(titel_van(v), titel_van(h), inhoud_van(v), inhoud_van(h)) and titel_van(v):
                zin = f"'{titel_van(v)}' stond twee keer in mijn antwoord"
                break
        zin = zin or controle(v)
        (al if zin else houden).append(zin or v)
    return houden, al


def melding(al):
    """De regel onder het antwoord die naar het bestaande verwijst."""
    if not al:
        return ""
    return "Niet opnieuw voorgesteld, want dit bestaat al:\n" + "\n".join(f"- {z}" for z in al)


def erbij(tekst, al):
    m = melding(al)
    return (tekst + "\n\n" + m).strip() if m else tekst


# ---------------------------------------------------------------- de lijst voor Iris

def open_tekst(c, max_aantal=40):
    """Alle voorstellen die nog op een klik van Martijn wachten (uit alle gesprekken), en wat onlangs is uitgevoerd."""
    regels = []
    for r in c.execute("""SELECT v.id, v.soort, v.taak_id, v.gegevens, v.aangemaakt, g.persona, t.titel AS taak FROM taak_voorstellen v
                          LEFT JOIN gesprekken g ON g.id = v.gesprek_id LEFT JOIN takenbord t ON t.id = v.taak_id
                          WHERE v.status = 'open' ORDER BY v.id DESC LIMIT %s""", (max_aantal,)).fetchall():
        x = _g(r["gegevens"])
        wat = (f"nieuwe taak '{x.get('titel', '')}'" if r["soort"] == "nieuw"
               else f"wijzig taak #{r['taak_id']} ('{r['taak'] or '?'}'): " + ", ".join(f"{k} {w}" for k, w in x.items())[:160])
        regels.append(f"- taakvoorstel #{r['id']} ({r['persona'] or '?'}, {_wanneer(r['aangemaakt'])}): {wat}")
    for r in c.execute("SELECT id, gegevens, aangemaakt FROM crm_voorstellen WHERE status = 'open' ORDER BY id DESC LIMIT %s",
                       (max_aantal,)).fetchall():
        x = _g(r["gegevens"])
        regels.append(f"- CRM-voorstel #{r['id']} (iris, {_wanneer(r['aangemaakt'])}): {x.get('wat', 'kans')} '{x.get('titel', '')}'")
    for r in c.execute("""SELECT id, titel, start, aangemaakt FROM agenda_voorstellen WHERE status = 'open' AND soort = 'nieuw'
                          AND start > now() ORDER BY id DESC LIMIT %s""", (max_aantal,)).fetchall():
        regels.append(f"- afspraakvoorstel #{r['id']} (clara, {_wanneer(r['aangemaakt'])}): '{r['titel']}' op "
                      f"{r['start'].astimezone(config.TZ):%d-%m %H.%M}")
    uit = ["# Openstaande voorstellen (wachten op Martijns klik; stel deze niet opnieuw voor, verwijs naar het nummer)"]
    uit += regels[:max_aantal] or ["- geen"]
    gedaan = c.execute("""SELECT id, soort, taak_id, gegevens, aangemaakt FROM taak_voorstellen WHERE status = 'uitgevoerd'
                          AND aangemaakt > now() - interval '14 days' ORDER BY id DESC LIMIT 15""").fetchall()
    if gedaan:
        uit.append("Onlangs uitgevoerd (niet opnieuw voorstellen):")
        uit += [f"- voorstel #{r['id']}: " + (f"taak '{_g(r['gegevens']).get('titel', '')}'" if r["soort"] == "nieuw"
                                                else f"wijziging taak #{r['taak_id']}") + f" ({_wanneer(r['aangemaakt'])})" for r in gedaan]
    return "\n".join(uit)


# ---------------------------------------------------------------- dubbele taken op het bord

def dubbele_taken(taken):
    """Groepen open taken met (vrijwel) dezelfde titel en inhoud, voor de lijst onder het bord (alleen lezen). Taken uit
    dezelfde herhalende reeks tellen niet als dubbel. Pure functie; geeft een lijst van lijsten, grootste groep eerst."""
    open_ = [t for t in taken if t["status"] != "afgerond" and not t.get("gearchiveerd")]
    ouder = list(range(len(open_)))

    def wortel(i):
        while ouder[i] != i:
            ouder[i] = ouder[ouder[i]]
            i = ouder[i]
        return i
    normen = [(norm(t["titel"]), norm(t.get("beschrijving") or "")) for t in open_]
    for i, a in enumerate(open_):
        for j in range(i + 1, len(open_)):
            b = open_[j]
            if a.get("reeks_id") and a.get("reeks_id") == b.get("reeks_id"):
                continue
            (ta, ia), (tb, ib) = normen[i], normen[j]
            if ta == tb and ta:
                gelijk = not ia or not ib or ia == ib or difflib.SequenceMatcher(None, ia[:1500], ib[:1500]).ratio() >= GRENS
            else:
                m = difflib.SequenceMatcher(None, ta, tb)
                gelijk = min(len(ta), len(tb)) >= 8 and m.real_quick_ratio() >= GRENS and m.quick_ratio() >= GRENS and m.ratio() >= GRENS
            if gelijk:
                ouder[wortel(j)] = wortel(i)
    groepen = {}
    for i, t in enumerate(open_):
        groepen.setdefault(wortel(i), []).append(t)
    uit = [sorted(g, key=lambda t: t["id"]) for g in groepen.values() if len(g) > 1]
    return sorted(uit, key=lambda g: (-len(g), g[0]["id"]))
