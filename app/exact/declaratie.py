"""Declaraties: zakelijke aankopen die Martijn met zijn eigen creditcard betaalde.

- Elke bon of factuur is een gewoon stuk (uitlezen, vragen, rekening en btw per bon), met het kenmerk prive_betaald.
- Eén declaratie wordt één inkoopboeking op Martijns eigen relatie, met een regel per bon en alle bonnen als bijlage. Het
  totaal is dan gelijk aan het bedrag dat hij naar zichzelf overmaakt, zodat afletteren zonder restant kan.
- Een bon hoort bij de maand op de bon. Is de btw-aangifte van die maand al ingediend, dan gaat hij mee in de eerste maand die
  nog open is. Komen er na het boeken nog bonnen bij, dan krijgt die maand een tweede declaratie (DECL-2026-12-2).
- Alleen toevoegen (POST), nooit twee keer: het nummer staat als 'uw ref.' in Exact en wordt vlak voor het boeken opgezocht. Ging
  er iets mis, dan blijft de declaratie met precies deze bonnen staan tot Martijn hem opnieuw verstuurt of loslaat.
- Buurmanitor betaalt niets: het geld maakt Martijn zelf over.
"""
import base64
import calendar
import datetime as dt
import json
import re
import traceback
from decimal import Decimal

from ..clara import kluis
from ..kern import config
from . import api, betalen, betalingen, boeken, btw, ophalen, stripe_boeken, stukken, uitlezen
from . import voorstel as vs

NUL = Decimal("0.00")
INSTELLING = "adm_declarant"
REKENING = "adm_declarant_rekening"  # naam en iban voor de uitbetaling, versleuteld
MAX_SAMEN = 9  # zoveel nummers passen in de omschrijving van een overboeking
STANDAARD_NAAM = "M.J.H. Buurman (declaraties)"
HANGT = dt.timedelta(minutes=15)


class DeclaratieFout(Exception):
    """Fout met een uitleg voor op het scherm."""


def relatie(c, gg):
    """De relatie in Exact waarop de declaraties van Martijn geboekt worden, of None als die nog niet gekozen is."""
    r = c.execute("SELECT waarde FROM instellingen WHERE sleutel = %s", (INSTELLING,)).fetchone()
    i = gg.relaties.get(r["waarde"]) if r else None
    return {"id": r["waarde"], "code": str(i.get("Code") or "").strip(), "naam": i.get("Name") or ""} if i else None


def kies_relatie(c, keuze, naam=""):
    gg = vs.Gegevens(c)
    if keuze == "nieuw":
        naam = naam.strip()[:50] or STANDAARD_NAAM
        keuze = next((k for k, i in gg.relaties.items() if (i.get("Name") or "").casefold() == naam.casefold()), None) or \
            boeken.relatie_aanmaken(c, {"naam": naam}, "inkoop", None)["id"]
    elif keuze not in gg.relaties:
        raise DeclaratieFout("Kies een relatie.")
    c.execute("INSERT INTO instellingen (sleutel, waarde) VALUES (%s, %s) ON CONFLICT (sleutel) DO UPDATE SET waarde = EXCLUDED.waarde",
              (INSTELLING, keuze))


def _dag(stuk):
    d = (stuk["gelezen"] or {}).get("factuurdatum")
    return dt.date.fromisoformat(d) if d else stuk["ontvangen"].astimezone(config.TZ).date()


def maand_van(dag, eerste):
    """(jaar, maand) van de declaratie: de maand van de bon, maar niet voor de eerste maand waarvan de btw nog open is. Pure functie."""
    return max((dag.year, dag.month), tuple(eerste))


def btw_terug(v):
    return sum((Decimal(str(r["btw"])) * (-1 if v.get("creditnota") else 1) for r in v["regels"] if r.get("code_type") in ("I", "E")), NUL)


def bedrag(v):
    """Wat Martijn voor dit stuk terugkrijgt (negatief bij een terugbetaling). Pure functie."""
    return sum((Decimal(str(r["grondslag"])) + Decimal(str(r["btw"])) for r in v["regels"]), NUL) * (-1 if v.get("creditnota") else 1)


def open_(c, gg=None):
    """Wat er nog gedeclareerd kan worden, per maand: [{jaar, maand, naam, klaar, wacht, totaal, btw, loopt}]."""
    gg = gg or vs.Gegevens(c)
    eerste, vandaag = betalingen.periode(c)["volgende"], dt.datetime.now(config.TZ).date()
    per = {}
    for s in c.execute("""SELECT id, naam, status, ontvangen, gelezen, voorstel, vragen, waarschuwingen, fout FROM adm_stukken
                          WHERE prive_betaald AND declaratie_id IS NULL AND status IN ('nieuw', 'vraag', 'klaar', 'fout', 'dubbel')
                          ORDER BY id""").fetchall():
        s = dict(s, dag=_dag(s))
        jm = maand_van(s["dag"], eerste)
        m = per.setdefault(jm, {"jaar": jm[0], "maand": jm[1], "naam": f"{btw.MAANDNAMEN[jm[1] - 1]} {jm[0]}", "klaar": [], "wacht": [],
                                "totaal": NUL, "btw": NUL, "loopt": jm >= (vandaag.year, vandaag.month)})
        if s["status"] == "klaar":
            v, vragen = vs.maken(c, s["id"], uitlezen.normaliseer(s["gelezen"]), (s["voorstel"] or {}).get("antwoorden") or {}, s["waarschuwingen"] or [], gg)
            if not vragen and not v.get("dubbel") and v["regels"]:
                s["v"], s["bedrag"], s["btw"] = v, bedrag(v), btw_terug(v)
                m["klaar"].append(s)
                m["totaal"] += s["bedrag"]
                m["btw"] += s["btw"]
                continue
            s["vragen"], s["status"] = vragen, "vraag" if vragen else s["status"]
        m["wacht"].append(s)
    for m in per.values():
        for k in ("klaar", "wacht"):
            m[k].sort(key=lambda s: (s["dag"], s["id"]))
    return [per[k] for k in sorted(per)]


HERHAALBAAR = ("rekening", "op_naam", "buitenland", "bijzonder", "relatie")


def _buur(s):
    """Waarmee bonnen met dezelfde vraag van dezelfde leverancier bij elkaar horen, of None. Pure functie."""
    vraag = (s["vragen"] or [None])[0]
    naam = vs.naam_sleutel(((s["gelezen"] or {}).get("tegenpartij") or {}).get("naam") or "")
    return (vraag["id"], naam) if s["status"] == "vraag" and vraag and vraag["id"] in HERHAALBAAR and naam else None


def met_buren(stuks):
    """Bij elke bon hoeveel andere bonnen dezelfde vraag van dezelfde leverancier hebben (s['buren']). Pure functie."""
    sleutels = [_buur(s) for s in stuks]
    return [s | {"buren": sleutels.count(k) - 1 if k else 0} for s, k in zip(stuks, sleutels)]


def antwoord(c, sid, vraag_id, waarde, ook=False):
    """Het antwoord op de eerste vraag bij een bon. Met 'ook' ook voor de bonnen met dezelfde vraag van dezelfde leverancier. Geeft het aantal."""
    from . import verwerken  # pylint: disable=import-outside-toplevel
    wacht = [s for m in open_(c) for s in m["wacht"] if s["status"] == "vraag"]
    stuk = next((s for s in wacht if s["id"] == sid), None)
    vraag = stuk and (stuk["vragen"] or [None])[0]
    if not vraag or vraag["id"] != vraag_id:
        raise DeclaratieFout("Deze vraag is al beantwoord.")
    if vraag_id == "eur":
        b = uitlezen.bedrag(waarde)
        if b is None or b <= 0:
            raise DeclaratieFout("Vul een bedrag in euro in.")
        waarde = str(b)
    elif waarde not in {str(o["waarde"]) for o in vraag.get("opties") or []} and not (vraag_id == "rekening" and waarde in vs.Gegevens(c).rekeningen):
        raise DeclaratieFout("Kies eerst een antwoord.")
    samen = [stuk] + [s for s in wacht if ook and s["id"] != sid and _buur(s) and _buur(s) == _buur(stuk)
                      and (vraag_id == "rekening" or waarde in {str(o["waarde"]) for o in s["vragen"][0].get("opties") or []})]
    for s in samen:
        verwerken.antwoord(c, s["id"], vraag_id, waarde, "scherm")
        verwerken.melden(c, s["id"])
    return len(samen)


def boekdatum(jaar, maand, vandaag):
    """De laatste dag van de maand, of vandaag als de maand nog loopt. Pure functie."""
    eind = dt.date(jaar, maand, calendar.monthrange(jaar, maand)[1])
    return max(min(eind, vandaag), dt.date(jaar, maand, 1))


def voorstel(gg, m, nummer, rel, vandaag):
    """De hele declaratie als boekingsvoorstel, in de vorm van boeken.boeking(). Pure functie op de stamgegevens."""
    regels = []
    for s in m["klaar"]:
        v, teken = s["v"], -1 if s["v"].get("creditnota") else 1
        wie = " ".join(x for x in ((v.get("relatie") or {}).get("naam"), v.get("factuurnummer")) if x)
        for r in v["regels"]:
            oms = f"{wie}: {r.get('omschrijving') or v.get('omschrijving') or ''}" if wie else r.get("omschrijving") or v.get("omschrijving") or ""
            regels.append(dict(r, grondslag=r["grondslag"] * teken, btw=r["btw"] * teken, omschrijving=oms.strip(": ")[:60], stuk=s["id"]))
    datum = boekdatum(m["jaar"], m["maand"], vandaag).isoformat()
    return {"soort": "inkoop", "dagboek": gg.dagboek("inkoop"), "datum": datum, "vervaldatum": datum, "creditnota": False, "factuurnummer": nummer,
            "omschrijving": f"Declaratie {m['naam']}", "valuta": "EUR", "relatie": rel, "regels": regels, "totaal": m["totaal"],
            "btw_totaal": sum((r["btw"] for r in regels), NUL)}


def specificatie(nummer, m, vandaag):
    """Het overzicht van de declaratie als pdf. Pure functie."""
    def g(w):
        return f"{w:.2f}".replace(".", ",")
    kop = [(50, 790, 16, True, f"Declaratie {nummer}"), (50, 770, 10, False, "Zakelijke aankopen voor Neighbour Holding B.V., privé betaald door M.J.H. Buurman"),
           (50, 755, 10, False, f"Opgesteld op {vandaag:%d-%m-%Y} door Buurmanitor. De bonnen en facturen zitten als bijlage bij dit document."),
           (50, 725, 9, True, "Datum"), (115, 725, 9, True, "Leverancier"), (270, 725, 9, True, "Omschrijving"), (455, 725, 9, True, "Btw terug"),
           (520, 725, 9, True, "Bedrag")]
    paginas, nu, y = [], kop, 708
    for s in m["klaar"]:
        if y < 90:
            paginas.append(nu)
            nu, y = [], 790
        v = s["v"]
        nu += [(50, y, 9, False, f"{s['dag']:%d-%m-%Y}"), (115, y, 9, False, ((v.get("relatie") or {}).get("naam") or "")[:28]),
               (270, y, 9, False, (v.get("omschrijving") or "")[:36]), (455, y, 9, False, g(s["btw"])), (520, y, 9, False, g(s["bedrag"]))]
        y -= 16
    nu.append((50, y - 8, 11, True, f"Totaal uit te betalen: € {g(m['totaal'])}, waarvan btw terug € {g(m['btw'])}"))
    return stripe_boeken.pdf([*paginas, nu])


# ---------------------------------------------------------------- boeken

def _nummer(c, jaar, maand):
    basis = f"DECL-{jaar}-{maand:02d}"
    bezet = {r["nummer"] for r in c.execute("SELECT nummer FROM adm_declaratie WHERE jaar = %s AND maand = %s", (jaar, maand))}
    n = 1
    while (nummer := basis if n == 1 else f"{basis}-{n}") in bezet:
        n += 1
    return nummer


def boek(c, jaar, maand, verwacht=None, door="scherm"):
    """Akkoord: alle bonnen van deze maand die klaarstaan als één declaratie boeken. verwacht: het totaal dat Martijn op het scherm
    zag; is dat intussen anders, dan boeken we niet. Geeft de uitslag als tekst."""
    c.execute("SELECT pg_advisory_xact_lock(hashtext('adm_declaratie'))")  # twee klikken: de tweede vindt niets meer
    gg, vandaag = vs.Gegevens(c), dt.datetime.now(config.TZ).date()
    rel = relatie(c, gg)
    if not rel:
        raise DeclaratieFout("Kies eerst op welke relatie in Exact je declaraties geboekt worden.")
    m = next((x for x in open_(c, gg) if (x["jaar"], x["maand"]) == (jaar, maand)), None)
    if not m or not m["klaar"]:
        raise DeclaratieFout("Er staan geen bonnen klaar voor deze maand.")
    if verwacht is not None and verwacht != m["totaal"]:
        raise DeclaratieFout("Het totaal is intussen veranderd. Kijk de bonnen nog eens na en geef opnieuw akkoord.")
    if m["totaal"] <= 0:
        raise DeclaratieFout("Het totaal van deze declaratie is niet hoger dan nul. Wacht tot er meer bonnen zijn.")
    nummer = _nummer(c, jaar, maand)
    v = voorstel(gg, m, nummer, rel, vandaag)
    try:
        boeken.boeking(gg, v, rel["id"], None)  # klopt alles, voordat er iets naar Exact gaat
    except boeken.BoekFout as e:
        raise DeclaratieFout(str(e)) from e
    did = c.execute("INSERT INTO adm_declaratie (nummer, jaar, maand, totaal, voorstel) VALUES (%s, %s, %s, %s, %s) RETURNING id",
                    (nummer, jaar, maand, m["totaal"], json.dumps(v, default=str))).fetchone()["id"]
    ids = [s["id"] for s in m["klaar"]]
    c.execute("UPDATE adm_stukken SET status = 'boeken', declaratie_id = %s, bijgewerkt = now() WHERE id = ANY(%s)", (did, ids))
    stukken.log(c, None, f"akkoord op declaratie {nummer}: {len(ids)} bonnen, {m['totaal']}", door)
    c.commit()
    return _verstuur(c, did, specificatie(nummer, m, vandaag), door)


def _verstuur(c, did, overzicht=None, door="scherm"):
    d = c.execute("SELECT * FROM adm_declaratie WHERE id = %s", (did,)).fetchone()
    v = d["voorstel"]
    for r in v["regels"]:
        r["grondslag"], r["btw"] = Decimal(str(r["grondslag"])), Decimal(str(r["btw"]))
    rel, nummer = v["relatie"], d["nummer"]
    try:
        divisie = api.divisie(c)
        al = boeken.al_in_exact(c, "inkoop", rel["id"], nummer)
        if al:
            return _klaar(c, d, v, None, al if al > 0 else None, door)
        document = d["document"]
        if not document:
            document = api.schrijf(c, f"/{divisie}/documents/Documents", {"Subject": f"Declaratie {nummer}", "Type": boeken.documenttype(c, "inkoop"),
                                                                          "Account": rel["id"], "DocumentDate": f"{v['datum']}T00:00:00"})["ID"]
            c.execute("UPDATE adm_declaratie SET document = %s WHERE id = %s", (document, did))
            c.commit()
        gedaan = list(d["bijlagen"] or [])
        bestanden = [("overzicht", f"{nummer}.pdf", overzicht)] if overzicht else []
        bestanden += [(str(s["id"]), f"{i:02d}-{s['naam']}"[:100], s["data"]) for i, s in enumerate(c.execute(
            "SELECT id, naam, data FROM adm_stukken WHERE declaratie_id = %s ORDER BY id", (did,)).fetchall(), 1)]
        for sleutel, naam, data in bestanden:
            if sleutel in gedaan:
                continue
            api.schrijf(c, f"/{divisie}/documents/DocumentAttachments", {"Document": str(document), "FileName": naam,
                                                                         "Attachment": base64.b64encode(bytes(data)).decode()})
            gedaan.append(sleutel)
            c.execute("UPDATE adm_declaratie SET bijlagen = %s WHERE id = %s", (json.dumps(gedaan), did))
            c.commit()
        pad, body = boeken.boeking(vs.Gegevens(c), v, rel["id"], str(document))
        try:
            rec = api.schrijf(c, f"/{divisie}/{pad}", body)
        except api.Onzeker as e:
            al = boeken.al_in_exact(c, "inkoop", rel["id"], nummer)
            if not al:
                raise api.ExactFout(f"{e} De boeking staat nog niet in Exact; wacht even en probeer het opnieuw.") from e
            return _klaar(c, d, v, None, al if al > 0 else None, door)
    except (api.ExactFout, boeken.BoekFout) as e:
        c.execute("UPDATE adm_declaratie SET status = 'fout', fout = %s, moment = now() WHERE id = %s", (str(e)[:500], did))
        stukken.log(c, None, f"declaratie {nummer} boeken lukte niet: {e}", door)
        return f"Niet geboekt: {e}"
    stukken.log(c, None, f"declaratie {nummer} geboekt in Exact, boekstuk {rec.get('EntryNumber')}", door, verzonden=body)
    return _klaar(c, d, v, rec.get("EntryID"), rec.get("EntryNumber"), door)


def _klaar(c, d, v, entry, boekstuk, door):
    c.execute("UPDATE adm_declaratie SET status = 'geboekt', entry = %s, boekstuk = %s, fout = '', moment = now() WHERE id = %s", (entry, boekstuk, d["id"]))
    c.execute("""UPDATE adm_stukken SET status = 'geboekt', exact_entry = %s, exact_boekstuk = %s, geboekt = now(), fout = '', bijgewerkt = now()
                 WHERE declaratie_id = %s""", (entry, boekstuk, d["id"]))
    for s in c.execute("SELECT id, voorstel FROM adm_stukken WHERE declaratie_id = %s", (d["id"],)).fetchall():
        if s["voorstel"]:
            boeken.leren(c, s["voorstel"])
        stukken.log(c, s["id"], f"geboekt in Exact met declaratie {d['nummer']}", door)
    c.commit()
    verschillen = []
    try:
        if entry:
            _, verschillen = boeken.terugkijken(c, "purchaseentry/PurchaseEntries", entry, v)
            if verschillen:
                c.execute("UPDATE adm_declaratie SET status = 'controle', fout = %s WHERE id = %s", ("; ".join(verschillen), d["id"]))
        ophalen.stamgegevens(c, ("open_inkoop",))  # dan wordt de uitbetaling straks meteen herkend
    except api.ExactFout:
        traceback.print_exc()
    return f"Geboekt in Exact, boekstuk {boekstuk or '?'}." + (" Nakijken: " + "; ".join(verschillen) if verschillen else "")


def _vast(c, did):
    """Een declaratie die is blijven steken (fout, of al een kwartier bezig), voor deze klik geclaimd."""
    d = c.execute("""UPDATE adm_declaratie SET status = 'bezig', moment = now() WHERE id = %s
                     AND (status = 'fout' OR (status = 'bezig' AND moment < now() - %s)) RETURNING *""", (did, HANGT)).fetchone()
    if not d:
        raise DeclaratieFout("Deze declaratie is al geboekt of wordt nu geboekt.")
    c.commit()
    return d


def opnieuw(c, did, door="scherm"):
    _vast(c, did)
    return _verstuur(c, did, door=door)


def loslaten(c, did, door="scherm"):
    """Een declaratie die niet geboekt kon worden, weer uit elkaar halen. Niet als hij toch in Exact blijkt te staan."""
    d = _vast(c, did)
    try:
        al = boeken.al_in_exact(c, "inkoop", d["voorstel"]["relatie"]["id"], d["nummer"])
    except api.ExactFout as e:
        c.execute("UPDATE adm_declaratie SET status = 'fout' WHERE id = %s", (did,))
        c.commit()
        raise DeclaratieFout(f"Ik kan nu niet in Exact kijken of hij er toch staat: {e}") from e
    if al:
        return "Hij stond toch al in Exact. " + _klaar(c, d, d["voorstel"], None, al if al > 0 else None, door)
    c.execute("UPDATE adm_stukken SET status = 'klaar', declaratie_id = NULL, bijgewerkt = now() WHERE declaratie_id = %s", (did,))
    c.execute("DELETE FROM adm_declaratie WHERE id = %s", (did,))
    stukken.log(c, None, f"declaratie {d['nummer']} losgelaten", door)
    return "Losgelaten: de bonnen staan weer klaar."


def uitbetaling(r, declaraties):
    """Welke declaraties met deze bankregel zijn uitbetaald: hun nummers staan in de omschrijving en samen zijn ze precies het bedrag.
    Eén bedrag voor meer declaraties mag dus ook. Pure functie."""
    if not r["bedrag"] or r["bedrag"] >= 0:
        return []
    tekst = re.sub(r"\W", "", r["omschrijving"] or "").casefold()
    kaal = {d["id"]: re.sub(r"\W", "", d["nummer"]).casefold() for d in declaraties}
    # zonder leestekens, want die laat de bank soms weg; DECL-2026-12-2 (decl2026122) is door de cijfergrens niet ook DECL-2026-12
    genoemd = [d for d in declaraties if re.search(re.escape(kaal[d["id"]]) + r"(?!\d)", tekst)]
    return genoemd if genoemd and sum(d["totaal"] for d in genoemd) == -r["bedrag"] else []


def rekening(c):
    """{naam, iban} waarnaar Martijn zijn declaraties overmaakt, of None."""
    r = c.execute("SELECT waarde FROM instellingen WHERE sleutel = %s", (REKENING,)).fetchone()
    return json.loads(kluis.open_(r["waarde"])) if r else None


def bewaar_rekening(c, naam, iban):
    iban = re.sub(r"\s", "", iban or "").upper()
    if not betalen.iban_goed(iban) or iban[:2] not in betalen.SEPA:
        raise DeclaratieFout("Dit rekeningnummer klopt niet. Kijk het nog eens na.")
    if not naam.strip():
        raise DeclaratieFout("Vul ook de naam in.")
    c.execute("INSERT INTO instellingen (sleutel, waarde) VALUES (%s, %s) ON CONFLICT (sleutel) DO UPDATE SET waarde = EXCLUDED.waarde",
              (REKENING, kluis.sluit(json.dumps({"naam": naam.strip()[:70], "iban": iban}))))
    stukken.log(c, None, "rekeningnummer voor de uitbetaling van declaraties vastgelegd", "scherm")


def over_te_maken(rijen):
    """Geboekt, niet in de bank gezien en niet gemeld als overgemaakt; de oudste eerst. Pure functie."""
    return [d for d in reversed(rijen) if d["status"] in ("geboekt", "controle") and not d["betaald"] and not d["overgemaakt"]][:MAX_SAMEN]


def betaalscherm(c, ids=()):
    """Voor het betaalscherm (zelfde sjabloon als bij facturen): de gekozen declaraties, anders alles wat nog open staat, in één bedrag."""
    rijen = eerdere(c)
    gekozen = [d for d in reversed(rijen) if d["id"] in ids and d["status"] in ("geboekt", "controle")][:MAX_SAMEN] if ids else over_te_maken(rijen)
    if not gekozen:
        return None
    rek, stop, let_op = rekening(c), [], []
    if not rek:
        stop.append("Vul eerst bij Declaraties je rekeningnummer in.")
    for d in gekozen:
        if d["betaald"]:
            let_op.append(f"{d['nummer']} is al betaald op {d['betaald']['datum']:%d-%m-%Y}.")
        elif d["overgemaakt"]:
            let_op.append(f"Je gaf op {d['overgemaakt'].astimezone(config.TZ):%d-%m-%Y} aan dat je {d['nummer']} hebt overgemaakt.")
    totaal, oms = sum(d["totaal"] for d in gekozen), " ".join(d["nummer"] for d in gekozen)
    naam, iban = (rek["naam"], rek["iban"]) if rek else ("", "")
    return {"ids": [d["id"] for d in gekozen], "gemeld": all(d["overgemaakt"] for d in gekozen), "naam": naam, "iban": iban,
            "iban_leesbaar": betalen.iban_leesbaar(iban), "bedrag": totaal, "omschrijving": oms, "kenmerk": False, "stop": stop, "let_op": let_op,
            "bekend": "", "vervalt": None, "te_laat": False, "qr": "" if stop else betalen.qr_svg(betalen.epc(naam, iban, totaal, oms))}


def meld_overgemaakt(c, ids, gedaan):
    for d in c.execute("""UPDATE adm_declaratie SET overgemaakt = CASE WHEN %s THEN now() END WHERE id = ANY(%s) AND status IN ('geboekt', 'controle')
                          RETURNING nummer""", (gedaan, list(ids))).fetchall():
        stukken.log(c, None, f"declaratie {d['nummer']}: {'overgemaakt gemeld' if gedaan else 'toch niet overgemaakt'}", "scherm")


def eerdere(c):
    """De gemaakte declaraties, nieuwste eerst, met de uitbetaling als die in de bank staat."""
    rijen = [dict(r) for r in c.execute("""SELECT d.*, (SELECT count(*) FROM adm_stukken s WHERE s.declaratie_id = d.id) AS bonnen,
                                             d.moment < now() - %s AS oud FROM adm_declaratie d ORDER BY d.jaar DESC, d.maand DESC, d.id DESC""", (HANGT,))]
    if not rijen:
        return rijen
    for d in rijen:
        d["betaald"] = None
    for r in ophalen.bank_regels(c):
        for d in uitbetaling(r, [d for d in rijen if not d["betaald"]]):
            d["betaald"] = r
    crediteuren = {k for k, i in btw.stam(c, "rekening").items() if str(i.get("Type")) == "22"}
    namen = {k: i.get("Description") or "" for k, i in btw.stam(c, "rekening").items()}
    posten = {str(r["nr"]) for r in c.execute("SELECT gegevens->>'EntryNumber' AS nr FROM exact_stam WHERE soort = 'open_inkoop'")}
    for d in rijen:
        d["samen"] = sum(1 for x in rijen if d["betaald"] and x["betaald"] and x["betaald"]["id"] == d["betaald"]["id"])
        d["nog_afletteren"] = bool(d["betaald"] and str(d["boekstuk"]) in posten)
        d["verkeerd_op"] = ", ".join(f"{k} {namen.get(k, '')}".strip() for k in (d["betaald"]["tegen"] if d["nog_afletteren"] else []) if k not in crediteuren)
        d["vast"] = d["status"] == "fout" or (d["status"] == "bezig" and d["oud"])
    return rijen
