"""Dubbele relaties samenvoegen: twee contactpersonen of twee organisaties worden er één.

Alles wat aan het weggevoegde record hangt (kansen, projecten, koppelingen tussen contacten en organisaties, voorstellen
van het verrijken en wat er later nog bijkomt) gaat naar het record dat je houdt. De tabellen die ernaar verwijzen,
zoekt de code zelf op in de database. Lege velden worden aangevuld, notities samengevoegd en profiellinks aangevuld (bij
verschil wint het record dat je houdt). Het mailadres of domein van het weggevoegde record blijft bewaard als extra
adres of domein, zodat nieuwe mail daarvan bij de goede relatie komt.

Ook: mogelijke dubbelen vinden (zelfde naam, of bij organisaties ook zelfde naam zonder spaties of zelfde domeinkern).
"""
import re
import unicodedata

from psycopg import sql

KOPPEL = "crm_contact_organisaties"


def sleutel(naam):
    """Naam om dubbelen te vinden: kleine letters, zonder accenten, spaties, leestekens en rechtsvormen. Pure functie."""
    t = unicodedata.normalize("NFKD", str(naam or "").lower())
    t = "".join(ch for ch in t if not unicodedata.combining(ch))
    t = re.sub(r"\b(b\.?v\.?|n\.?v\.?|v\.?o\.?f\.?|stichting|vereniging|gemeente|ltd|inc|gmbh)\b", " ", t)
    return re.sub(r"[^a-z0-9]+", "", t)


def verwijzingen(c, tabel):
    """Alle (tabel, kolom) die met een foreign key naar deze tabel verwijzen, behalve de koppeltabel."""
    return [(r["tabel"], r["kolom"]) for r in c.execute("""
        SELECT con.conrelid::regclass::text AS tabel, a.attname AS kolom FROM pg_constraint con
        JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = ANY (con.conkey)
        WHERE con.contype = 'f' AND con.confrelid = %s::regclass ORDER BY 1, 2""", (tabel,)).fetchall() if r["tabel"] != KOPPEL]


def _verplaats(c, tabel, houden, weg):
    n = 0
    for t, kolom in verwijzingen(c, tabel):
        n += c.execute(sql.SQL("UPDATE {} SET {} = %s WHERE {} = %s").format(sql.Identifier(t), sql.Identifier(kolom), sql.Identifier(kolom)),
                       (houden, weg)).rowcount
    return n


def _notitie(a, b):
    a, b = (a or "").strip(), (b or "").strip()
    return a if not b or b in a else b if not a else f"{a}\n\n{b}"


def _lijst(*delen, zonder=()):
    uit = []
    for x in delen:
        for y in (x if isinstance(x, (list, tuple)) else [x]):
            y = (y or "").strip().lower()
            if y and y not in uit and y not in zonder:
                uit.append(y)
    return uit


def contacten(c, houden, weg):
    """Contact 'weg' samenvoegen in contact 'houden'. Geeft een korte zin over wat er gebeurde."""
    if houden == weg:
        raise ValueError("Kies twee verschillende contactpersonen.")
    h = c.execute("SELECT * FROM crm_contacten WHERE id = %s", (houden,)).fetchone()
    w = c.execute("SELECT * FROM crm_contacten WHERE id = %s", (weg,)).fetchone()
    if not h or not w:
        raise ValueError("Een van beide contactpersonen bestaat niet (meer).")
    with c.transaction():
        c.execute(f"""INSERT INTO {KOPPEL} (contact_id, organisatie_id, functie, aangemaakt)
                      SELECT %s, organisatie_id, functie, aangemaakt FROM {KOPPEL} WHERE contact_id = %s
                      ON CONFLICT (contact_id, organisatie_id) DO UPDATE
                      SET functie = CASE WHEN {KOPPEL}.functie = '' THEN EXCLUDED.functie ELSE {KOPPEL}.functie END""", (houden, weg))
        n = _verplaats(c, "crm_contacten", houden, weg)
        c.execute("DELETE FROM crm_contacten WHERE id = %s", (weg,))
        eigen = (h["email"] or "").lower()
        naam = h["naam"] if h["naam"] and h["naam"] != eigen.split("@")[0] else (w["naam"] or h["naam"])
        c.execute("""UPDATE crm_contacten SET naam = %s, email = %s, functie = %s, telefoon = %s, notitie = %s, activiteit = %s,
                        organisatie_id = %s, mails = %s, laatste_mail = %s, profielen = %s::jsonb || profielen,
                        andere_emails = %s, verborgen = %s WHERE id = %s""",
                  (naam, h["email"] or w["email"], h["functie"] or w["functie"], h["telefoon"] or w["telefoon"],
                   _notitie(h["notitie"], w["notitie"]), h["activiteit"] or w["activiteit"],
                   h["organisatie_id"] or w["organisatie_id"], (h["mails"] or 0) + (w["mails"] or 0),
                   max([x for x in (h["laatste_mail"], w["laatste_mail"]) if x], default=None),
                   _json(w["profielen"]), _lijst(h["andere_emails"], w["email"], w["andere_emails"], zonder=(eigen or (w["email"] or "").lower(),)),
                   h["verborgen"] and w["verborgen"], houden))
    return f"'{w['naam'] or w['email']}' is samengevoegd met '{naam or h['email']}'" + (f"; {n} verwijzingen overgezet" if n else "") + "."


def organisaties(c, houden, weg):
    """Organisatie 'weg' samenvoegen in organisatie 'houden'. Geeft een korte zin over wat er gebeurde."""
    if houden == weg:
        raise ValueError("Kies twee verschillende organisaties.")
    h = c.execute("SELECT * FROM crm_organisaties WHERE id = %s", (houden,)).fetchone()
    w = c.execute("SELECT * FROM crm_organisaties WHERE id = %s", (weg,)).fetchone()
    if not h or not w:
        raise ValueError("Een van beide organisaties bestaat niet (meer).")
    with c.transaction():
        c.execute(f"""INSERT INTO {KOPPEL} (contact_id, organisatie_id, functie, aangemaakt)
                      SELECT contact_id, %s, functie, aangemaakt FROM {KOPPEL} WHERE organisatie_id = %s
                      ON CONFLICT (contact_id, organisatie_id) DO UPDATE
                      SET functie = CASE WHEN {KOPPEL}.functie = '' THEN EXCLUDED.functie ELSE {KOPPEL}.functie END""", (houden, weg))
        n = _verplaats(c, "crm_organisaties", houden, weg)
        c.execute("DELETE FROM crm_organisaties WHERE id = %s", (weg,))
        domein = (h["domein"] or w["domein"] or "").lower()
        c.execute("""UPDATE crm_organisaties SET domein = %s, website = %s, notitie = %s, omschrijving = %s, plaats = %s, sector = %s,
                        profielen = %s::jsonb || profielen, andere_domeinen = %s WHERE id = %s""",
                  (domein, h["website"] or w["website"], _notitie(h["notitie"], w["notitie"]), h["omschrijving"] or w["omschrijving"],
                   h["plaats"] or w["plaats"], h["sector"] or w["sector"], _json(w["profielen"]),
                   _lijst(h["andere_domeinen"], w["domein"], w["andere_domeinen"], zonder=(domein,)), houden))
    return f"'{w['naam']}' is samengevoegd met '{h['naam']}'" + (f"; {n} verwijzingen overgezet" if n else "") + "."


def _json(x):
    import json  # pylint: disable=import-outside-toplevel
    return json.dumps(x or {})


def voorbeeld(c, soort, rid):
    """Wat er aan een relatie hangt, voor het scherm 'Samenvoegen' (zodat je ziet wat je houdt en wat meegaat)."""
    if soort == "contact":
        r = c.execute("""SELECT p.*, o.naam AS organisatie FROM crm_contacten p LEFT JOIN crm_organisaties o ON o.id = p.organisatie_id
                         WHERE p.id = %s""", (rid,)).fetchone()
        if not r:
            return None
        r = dict(r)
        r["organisaties"] = [x["naam"] for x in c.execute(f"""SELECT o.naam FROM {KOPPEL} k JOIN crm_organisaties o ON o.id = k.organisatie_id
                                                              WHERE k.contact_id = %s ORDER BY o.naam""", (rid,)).fetchall()]
        r["kansen"] = c.execute("SELECT count(*) AS n FROM crm_kansen WHERE contact_id = %s", (rid,)).fetchone()["n"]
        r["projecten"] = c.execute("SELECT count(*) AS n FROM crm_projecten WHERE contact_id = %s", (rid,)).fetchone()["n"]
        return r
    r = c.execute("SELECT * FROM crm_organisaties WHERE id = %s", (rid,)).fetchone()
    if not r:
        return None
    r = dict(r)
    r["contacten"] = [x["naam"] or x["email"] for x in c.execute(f"""SELECT p.naam, p.email FROM {KOPPEL} k JOIN crm_contacten p ON p.id = k.contact_id
                                                                    WHERE k.organisatie_id = %s ORDER BY p.naam""", (rid,)).fetchall()]
    r["kansen"] = c.execute("SELECT count(*) AS n FROM crm_kansen WHERE organisatie_id = %s", (rid,)).fetchone()["n"]
    r["projecten"] = c.execute("SELECT count(*) AS n FROM crm_projecten WHERE organisatie_id = %s", (rid,)).fetchone()["n"]
    return r


def mogelijke_dubbelen(c, max_groepen=30):
    """Groepjes die waarschijnlijk dezelfde relatie zijn. Geeft {'contacten': [[rij, ...]], 'organisaties': [[rij, ...]]}."""
    groepen = {"contacten": {}, "organisaties": {}}
    for p in c.execute("SELECT id, naam, email FROM crm_contacten WHERE NOT verborgen AND naam <> ''").fetchall():
        s = sleutel(p["naam"])
        if len(s) >= 5 and p["naam"].strip().lower() != (p["email"] or "").split("@")[0].lower():  # geen naam die uit het mailadres komt
            groepen["contacten"].setdefault(s, []).append(p)
    for o in c.execute("SELECT id, naam, domein FROM crm_organisaties").fetchall():
        sleutels = {sleutel(o["naam"])}
        if o["domein"]:
            sleutels.add(sleutel(o["domein"].split(".")[0]))
        for s in sleutels:
            if len(s) >= 3:
                groepen["organisaties"].setdefault(s, []).append(o)
    uit = {}
    for soort, g in groepen.items():
        gezien, lijst = set(), []
        for rijen in g.values():
            ids = frozenset(r["id"] for r in rijen)
            if len(ids) > 1 and ids not in gezien:
                gezien.add(ids)
                lijst.append(sorted({r["id"]: r for r in rijen}.values(), key=lambda r: r["id"]))
        uit[soort] = lijst[:max_groepen]
    return uit
