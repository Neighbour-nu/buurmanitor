"""De kaartverkoop in een Stripe-uitbetaling als verkoopboeking in Exact, na akkoord.

Zo boekte Petra het ook: een boeking in het verkoopboek op de relatie Stripe, met de verkoop inclusief 21% btw als omzet
en de ingehouden kosten als aparte minregel. Het totaal is dan gelijk aan de storting op de bank, zodat afletteren zonder
restant kan. De kosten gaan zonder btw op de rekening voor transactiekosten.

- Boeken die bij het kaartje zijn verkocht: 9% btw, op de omzetrekening voor boeken. Alleen voor bestellingen vanaf BOEKEN_VANAF; op de
  facturen van daarvoor staat 21% over alles, en dan is die btw ook verschuldigd. Is niet zeker wat de boeken kostten, dan boeken we niet.
- Eén boeking per uitbetaling, met per bestelling een regel (ordernummer en koper).
- Boekdatum: de dag van de laatste betaling in de uitbetaling. Dan is de btw verschuldigd, niet pas bij de storting.
- Als document gaat er een specificatie mee die Buurmanitor zelf maakt uit de gegevens van Stripe en Ticket Tailor. Dat is
  uitdrukkelijk geen factuur: de factuur aan de koper maakt en verstuurt Ticket Tailor.
- Alleen toevoegen (POST), en alleen voor maanden waarvan de btw-aangifte nog niet is ingediend. Een uitbetaling die al in het
  verkoopboek staat (door Petra geboekt) wordt herkend aan relatie, bedrag en datum.
"""
import base64
import datetime as dt
import json
from decimal import Decimal

from ..kern import config
from . import api, betalingen, boeken, ophalen, stripe, stukken
from . import voorstel as vs

NUL = Decimal("0.00")
CENT = Decimal("0.01")
BTW, BTW_BOEK = 21, 9
# Vanaf dit moment noemt Ticket Tailor geen 21% btw meer op de facturen (kaartje 21%, boeken 9%)
BOEKEN_VANAF = dt.datetime(2027, 1, 1, 16, 6, tzinfo=config.TZ)
MARGE_DAGEN = 12
VERKOOP = ("betaling", "terugbetaling")
KOSTEN = ("kosten Stripe", "kosten")


def relatie(gg):
    """De relatie Stripe in Exact, of None. Pure functie op de stamgegevens."""
    return next(({"id": k, "naam": i.get("Name") or "", "code": str(i.get("Code") or "").strip()} for k, i in gg.relaties.items()
                 if vs.naam_sleutel(i.get("Name")).split()[:1] == ["stripe"]), None)


def _dag(r):
    return dt.datetime.fromisoformat(r["moment"]).astimezone(config.TZ).date()


def boekrekening(c, gg):
    """De omzetrekening waarop de webwinkel boeken boekt: een rekening met 'boek' in de naam, anders de meest gebruikte met 9% btw
    (niet de verzendkosten). Leeg als die er niet is."""
    per = {}
    for r in c.execute("""SELECT dagboek, rekening, btw_code, count(*) AS n FROM exact_regels WHERE regel > 0 AND btw_code <> '' AND datum >= now() - interval '2 years'
                          GROUP BY dagboek, rekening, btw_code"""):
        naam = gg.rekening_naam(r["rekening"]).casefold()
        if gg.soort_dagboek(r["dagboek"]) == "verkoop" and gg.is_resultaat(r["rekening"]) and not any(w in naam for w in ("verzend", "porto")) \
                and vs._perc(gg.code_info(r["btw_code"])) == BTW_BOEK:  # pylint: disable=protected-access
            per[r["rekening"]] = per.get(r["rekening"], 0) + r["n"]
    return min(per, key=lambda k: ("boek" not in gg.rekening_naam(k).casefold(), -per[k], k), default="")


def _boekdeel(r):
    """(bedrag aan boeken, fout) in een betaling. Voor bestellingen van voor BOEKEN_VANAF altijd 0. Pure functie."""
    o = r.get("order")
    if not o or not o.get("besteld") or o["besteld"] < BOEKEN_VANAF:
        return NUL, ""
    b = o.get("boeken")
    if b is None:
        return NUL, f"Bestelling {o['order_id']} is nog niet helemaal opgehaald uit Ticket Tailor. Dat gebeurt elke drie uur; probeer het later opnieuw."
    if not b["cent"] and b["klopt"]:
        return NUL, ""
    if not b["klopt"] or not 0 <= b["cent"] <= o["totaal_cent"] or Decimal(r["bruto"]) * 100 != o["totaal_cent"]:
        return NUL, f"Bij bestelling {o['order_id']} tellen de regels niet op tot het bedrag (korting of toeslag?). Ik weet dan niet zeker wat de boeken kostten en boek niet."
    return Decimal(b["cent"]) / 100, ""


def voorstel(gg, u, boekrek=""):
    """(voorstel, fout) voor een uitbetaling uit stripe.overzicht(). Het voorstel heeft de vorm van boeken.boeking(). Pure functie."""
    rel = relatie(gg)
    if not rel:
        return None, "De relatie Stripe staat niet in Exact."
    if u["valuta"] != "EUR" or u["status"] != "paid" or not u["regels"] or u["bedrag"] <= 0:
        return None, "Deze uitbetaling kan ik niet zelf boeken (geen gewone uitbetaling in euro's met een uitsplitsing)."
    vreemd = sorted({r["soort"] for r in u["regels"]} - set(VERKOOP) - set(KOSTEN))
    if vreemd:
        return None, f"In deze uitbetaling zit ook iets anders ({', '.join(vreemd)}): die boek ik niet zelf."
    omzet = gg.rekening_met("training/workshop", "workshop", balans=False)
    kosten_rek = gg.rekening_met("transactiekosten", balans=False)
    code, geen = gg.code_voor(BTW, "verkoop", "4"), gg.code_voor(0, "verkoop")
    if not (omzet and kosten_rek and code and geen):
        return None, "Ik vind de omzetrekening voor trainingen, de rekening voor transactiekosten of de btw-codes niet in Exact."
    regels, kosten = [], NUL
    for r in u["regels"]:
        bruto = Decimal(r["bruto"])
        kosten += Decimal(r["kosten"])
        if r["soort"] in KOSTEN:
            kosten -= bruto
            continue
        boeken_, fout = _boekdeel(r)
        if fout:
            return None, fout
        nummer = ((r.get("order") or {}).get("order_id") or "").removeprefix("or_")
        naam = r["naam"] or "koper onbekend"
        oms = " ".join(x for x in ("Terugbetaling" if r["soort"] == "terugbetaling" else "Congres", nummer, naam) if x)
        delen = [(BTW, bruto - boeken_, code, omzet, oms)]
        if boeken_:
            code9 = gg.code_voor(BTW_BOEK, "verkoop", "3")
            if not (code9 and boekrek):
                return None, "Ik vind de omzetrekening voor boeken of de btw-code voor 9% niet in Exact."
            delen.append((BTW_BOEK, boeken_, code9, boekrek, oms.replace("Congres", "Boeken", 1)))
        # een terugbetaling kent geen bestelling: sinds BOEKEN_VANAF kan er ook een boek in zitten
        onzeker = not r.get("order") and (r["soort"] == "betaling" or dt.datetime.fromisoformat(r["moment"]) >= BOEKEN_VANAF)
        for tarief, bedrag, code_, rek, tekst in delen:
            if not bedrag:
                continue
            btw = (bedrag * tarief / (100 + tarief)).quantize(CENT)
            regels.append({"tarief": tarief, "grondslag": bedrag - btw, "btw": btw, "code": code_, "code_type": gg.code_type(code_), "rekening": rek,
                           "rekening_naam": gg.rekening_naam(rek), "bedrag_exact": bedrag if gg.code_type(code_) == "I" else bedrag - btw, "btw_exact": btw,
                           "omschrijving": tekst[:60], "zonder_order": onzeker})
    if kosten:
        regels.append({"tarief": 0, "grondslag": -kosten, "btw": NUL, "code": geen, "code_type": "N", "rekening": kosten_rek,
                       "rekening_naam": gg.rekening_naam(kosten_rek), "bedrag_exact": -kosten, "btw_exact": None,
                       "omschrijving": "Kosten Stripe", "zonder_order": False})
    totaal = sum((r["grondslag"] + r["btw"] for r in regels), NUL)
    if abs(totaal - u["bedrag"]) > CENT:
        return None, f"De regels van Stripe tellen op tot {totaal}, maar de uitbetaling is {u['bedrag']}."
    datum = max(_dag(r) for r in u["regels"])
    return {"soort": "verkoop", "dagboek": gg.dagboek("verkoop"), "datum": datum.isoformat(), "creditnota": False, "factuurnummer": u["id"][:30],
            "omschrijving": f"Kaartverkoop congres, Stripe {u['aankomst']:%d-%m-%Y}", "valuta": "EUR", "relatie": rel, "regels": regels,
            "btw_totaal": sum((r["btw"] for r in regels), NUL), "totaal": totaal}, ""


def al_geboekt(c, gg, uitbetalingen):
    """{uitbetaling: boekstuk} voor uitbetalingen die al in het verkoopboek staan op de relatie Stripe: zelfde bedrag (netto of
    bruto) en een datum in de buurt, de dichtstbijzijnde eerst; elke boeking telt één keer."""
    dagboeken = [k for k in gg.dagboeken if gg.soort_dagboek(k) == "verkoop"]
    per = {}
    for r in c.execute("""SELECT r.entry_id, r.boekstuk, r.datum, r.rekening, r.bedrag, r.btw_bedrag, r.uw_ref FROM exact_regels r
                          WHERE r.dagboek = ANY(%s) AND r.entry_id IN (SELECT entry_id FROM exact_regels WHERE dagboek = ANY(%s)
                            AND relatie_naam ILIKE 'stripe%%')""", (dagboeken, dagboeken)):
        e = per.setdefault(str(r["entry_id"]), {"boekstuk": r["boekstuk"], "datum": r["datum"], "totaal": NUL, "ref": ""})
        e["ref"] = e["ref"] or r["uw_ref"] or ""
        if gg.is_resultaat(r["rekening"]):
            netto = -Decimal(str(r["bedrag"] or 0))
            btw = abs(Decimal(str(r["btw_bedrag"] or 0)))
            e["totaal"] += netto + (btw if netto >= 0 else -btw)
    uit, gebruikt = {}, set()
    for u in uitbetalingen:
        for eid, e in per.items():
            if e["ref"] and e["ref"] == u["id"][:30]:
                uit[u["id"]] = e["boekstuk"]
                gebruikt.add(eid)
    paren = sorted((abs((e["datum"] - u["aankomst"]).days), u["id"], eid) for u in uitbetalingen for eid, e in per.items()
                   if min(abs(e["totaal"] - u["bedrag"]), abs(e["totaal"] - u["bruto"])) <= Decimal("0.03")
                   and abs((e["datum"] - u["aankomst"]).days) <= MARGE_DAGEN)
    for _dagen, uid, eid in paren:
        if uid not in uit and eid not in gebruikt:
            uit[uid] = per[eid]["boekstuk"]
            gebruikt.add(eid)
    return uit


def verrijk(c, uitbetalingen):
    """Bij elke uitbetaling: staat de verkoop al in Exact, en zo niet, wat zou de boeking zijn?"""
    if not uitbetalingen:
        return uitbetalingen
    gg = vs.Gegevens(c)
    gevonden = al_geboekt(c, gg, uitbetalingen)
    start, boekrek = betalingen.periode(c)["start"], boekrekening(c, gg)
    for u in uitbetalingen:
        info = u.get("boek_info") or {}
        u["verkoop"] = gevonden.get(u["id"]) or (info.get("boekstuk") if u.get("boek_status") in ("geboekt", "controle") else None)
        u["boeking"], u["boek_fout"] = None, ""
        if u["verkoop"]:
            continue
        v, u["boek_fout"] = voorstel(gg, u, boekrek)
        if v and dt.date.fromisoformat(v["datum"]) < start:
            v, u["boek_fout"] = None, "De btw-aangifte van deze maand is al ingediend; deze boek ik niet zelf."
        u["boeking"] = v
    return uitbetalingen


# ---------------------------------------------------------------- de specificatie als pdf

def _pdf_tekst(t):
    return str(t).encode("cp1252", "replace").replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")


def pdf(paginas):
    """Een eenvoudige pdf met tekst. paginas: lijst van [(x, y, grootte, vet, tekst)]. Pure functie."""
    n = len(paginas)
    objecten = [b"<< /Type /Catalog /Pages 2 0 R >>",
                b"<< /Type /Pages /Kids [" + b" ".join(b"%d 0 R" % (5 + 2 * i) for i in range(n)) + b"] /Count %d >>" % n,
                b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
                b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>"]
    for i, pagina in enumerate(paginas):
        stroom = b"\n".join(b"BT /F%d %d Tf %d %d Td (%s) Tj ET" % (2 if vet else 1, g, x, y, _pdf_tekst(t)) for x, y, g, vet, t in pagina)
        objecten.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> "
                        b"/Contents %d 0 R >>" % (6 + 2 * i))
        objecten.append(b"<< /Length %d >>\nstream\n" % len(stroom) + stroom + b"\nendstream")
    uit, plekken = b"%PDF-1.4\n", []
    for i, o in enumerate(objecten, 1):
        plekken.append(len(uit))
        uit += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(uit)
    uit += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objecten) + 1) + b"".join(b"%010d 00000 n \n" % p for p in plekken)
    return uit + b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objecten) + 1, xref)


def _bedrag(w):
    return f"{Decimal(str(w)):.2f}".replace(".", ",")


def specificatie(u, v):
    """De specificatie bij de boeking als pdf. Pure functie."""
    kop = [(50, 790, 16, True, "Specificatie Stripe-uitbetaling"),
           (50, 770, 9, False, "Gemaakt door Buurmanitor uit de gegevens van Stripe en Ticket Tailor. Dit is geen factuur: de factuur"),
           (50, 758, 9, False, "aan de koper is verstuurd door Ticket Tailor, onder het genoemde ordernummer."),
           (50, 732, 10, False, f"Uitbetaling {u['id']}, ontvangen op {u['aankomst']:%d-%m-%Y}: € {_bedrag(u['bedrag'])}"),
           (50, 706, 9, True, "Datum"), (115, 706, 9, True, "Order"), (180, 706, 9, True, "Koper en evenement"), (430, 706, 9, True, "Betaald"),
           (485, 706, 9, True, "Kosten"), (535, 706, 9, True, "Netto")]
    paginas, nu, y = [], kop, 690
    for r in u["regels"]:
        if y < 110:
            paginas.append(nu)
            nu, y = [], 790
        o = r.get("order") or {}
        nu += [(50, y, 9, False, f"{_dag(r):%d-%m-%Y}"), (115, y, 9, False, (o.get("order_id") or "").removeprefix("or_") or "-"),
               (180, y, 9, False, (r["naam"] or r["soort"])[:45]), (430, y, 9, False, _bedrag(r["bruto"])), (485, y, 9, False, _bedrag(r["kosten"])),
               (535, y, 9, False, _bedrag(r["netto"])), (180, y - 11, 8, False, (o.get("evenement") or r["omschrijving"] or "")[:60])]
        y -= 28
    y -= 6
    omzet = sum((x["grondslag"] + x["btw"] for x in v["regels"] if x["tarief"]), NUL)
    btw_tekst = " en ".join(f"{t}%: € {_bedrag(sum((x['btw'] for x in v['regels'] if x['tarief'] == t), NUL))}" for t in (BTW, BTW_BOEK)
                            if t == BTW or any(x["tarief"] == t for x in v["regels"]))
    for tekst in (f"Verkoop inclusief btw: € {_bedrag(omzet)}, waarvan btw {btw_tekst}",
                  f"Ingehouden kosten van Stripe: € {_bedrag(omzet - v['totaal'])}", f"Uitbetaald: € {_bedrag(v['totaal'])}"):
        nu.append((50, y, 10, True, tekst))
        y -= 15
    return pdf([*paginas, nu])


# ---------------------------------------------------------------- boeken

def boek(c, uid, door="scherm"):
    """Na akkoord: de verkoop in een uitbetaling boeken in Exact. Geeft een korte uitslag."""
    def bewaar(status, **info):
        c.execute("UPDATE stripe_uitbetaling SET boek_status = %s, boek_info = boek_info || %s::jsonb, boek_moment = now() WHERE id = %s",
                  (status, json.dumps(info, default=str), uid))
    # twee klikken: maar één keer boeken; een poging die is blijven hangen mag na een kwartier opnieuw
    if not c.execute("""UPDATE stripe_uitbetaling SET boek_status = 'bezig', boek_moment = now() WHERE id = %s
                        AND (boek_status IN ('', 'fout') OR (boek_status = 'bezig' AND boek_moment < now() - interval '15 minutes'))
                        RETURNING id""", (uid,)).fetchone():
        return "Niet geboekt: deze uitbetaling is al geboekt of wordt nu geboekt."
    c.commit()
    try:
        u = next((x for x in verrijk(c, stripe.overzicht(c)) if x["id"] == uid), None)
        if not u or u["verkoop"] or not u["boeking"]:
            bewaar("")
            return "Niet geboekt: " + (f"staat al in Exact (boekstuk {u['verkoop']})." if u and u["verkoop"] else (u or {}).get("boek_fout") or "onbekende uitbetaling.")
        v, rel = u["boeking"], u["boeking"]["relatie"]
        al = boeken.al_in_exact(c, "verkoop", rel["id"], v["factuurnummer"])
        if al:
            bewaar("geboekt", boekstuk=al if al > 0 else None)
            return f"Niet nog eens geboekt: deze uitbetaling staat al in Exact (boekstuk {al})."
        gg = vs.Gegevens(c)
        boeken.boeking(gg, v, rel["id"], None)  # eerst controleren, dan pas het document maken
        document = (u.get("boek_info") or {}).get("document")
        if not document:
            d = api.divisie(c)
            onderwerp = f"Specificatie Stripe-uitbetaling {u['aankomst']:%d-%m-%Y}"
            document = api.schrijf(c, f"/{d}/documents/Documents", {"Subject": onderwerp, "Type": boeken.documenttype(c, "verkoop"), "Account": rel["id"],
                                                                    "DocumentDate": f"{v['datum']}T00:00:00"})["ID"]
            api.schrijf(c, f"/{d}/documents/DocumentAttachments", {"Document": document, "FileName": f"stripe-{u['aankomst']:%Y-%m-%d}.pdf",
                                                                   "Attachment": base64.b64encode(specificatie(u, v)).decode()})
            bewaar("bezig", document=document)
            c.commit()
        pad, body = boeken.boeking(gg, v, rel["id"], document)
        rec = api.schrijf(c, f"/{api.divisie(c)}/{pad}", body)
    except (api.ExactFout, boeken.BoekFout) as e:
        bewaar("fout", fout=str(e)[:300])
        stukken.log(c, None, f"Stripe-uitbetaling {uid} boeken lukte niet: {e}", door)
        return f"Niet geboekt: {e} Kijk in Exact of de boeking er staat voordat je het opnieuw probeert."
    bewaar("geboekt", boekstuk=rec.get("EntryNumber"), entry=rec.get("EntryID"), fout="")
    stukken.log(c, None, f"Stripe-uitbetaling {uid} geboekt in Exact, boekstuk {rec.get('EntryNumber')}", door, verzonden=body)
    c.commit()
    try:
        boekstuk, verschillen = boeken.terugkijken(c, pad, rec.get("EntryID"), v)
        if verschillen:
            bewaar("controle", fout="; ".join(verschillen))
        ophalen.stamgegevens(c, ("open_verkoop",))  # dan staat de storting meteen bij 'alleen nog afletteren'
    except api.ExactFout as e:
        boekstuk, verschillen = None, [f"teruglezen lukte niet: {e}"]
    return f"Geboekt in Exact, boekstuk {boekstuk or rec.get('EntryNumber')}." + (" Nakijken: " + "; ".join(verschillen) if verschillen else
                                                                                   " Alleen nog afletteren tegen de storting.")
