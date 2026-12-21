"""Voorstellen voor toewijzingsregels in Exact: vaste bankposten zonder factuur (salarissen, belasting, eigen rekening,
bankkosten) die Exact bij het inlezen van de bank zelf op de juiste rekening kan zetten.

Buurmanitor kijkt hoe de bankregels van de laatste anderhalf jaar zijn verwerkt (door Petra): welke tegenrekening bij
welke omschrijving of tegenpartij. Komt dezelfde omschrijving minstens drie keer voor en is hij (bijna) altijd op
dezelfde rekening geboekt, dan wordt dat een voorstel. Martijn keurt goed; Claude maakt de regel daarna in Exact aan
(Financieel > Bank en kas > Afschriften > Toewijzingsregels), want de API daarvoor is nog beta. Facturen (betalingen
op debiteuren of crediteuren) horen hier niet bij: die lettert Exact af tegen de factuur.
"""
import json
import re
from collections import Counter, defaultdict

from . import btw, ophalen
from . import voorstel as vs

MINIMAAL = 3
VAST = 80
GEEN_KOSTEN = {10, 12, 14, 16, 20, 22}  # kas, bank, creditcard, PSP, debiteuren, crediteuren
MAANDEN = {"januari", "februari", "maart", "april", "mei", "juni", "juli", "augustus", "september", "oktober", "november", "december",
           "jan", "feb", "mrt", "apr", "jun", "jul", "aug", "sep", "okt", "nov", "dec"}
WEG = {"via", "van", "voor", "naar", "the", "betaling", "ref", "kenmerk", "omschrijving", "incasso", "nl", "bv", "b.v."}


def woorden(relatie_naam, omschrijving):
    """De vaste woorden voor de regel: de tegenpartij, anders de eerste drie betekenisvolle woorden van de omschrijving
    (zonder getallen, datums en maanden). Pure functie."""
    if (relatie_naam or "").strip():
        return relatie_naam.strip()[:60]
    uit = []
    for w in re.split(r"[\s·,;:/]+", omschrijving or ""):
        schoon = w.strip(".-()").casefold()
        if len(schoon) < 3 or any(ch.isdigit() for ch in schoon) or schoon in MAANDEN or schoon in WEG or schoon.startswith(">"):
            continue
        uit.append(w.strip(".-()"))
        if len(uit) == 3:
            break
    return " ".join(uit)[:60]


def bijwerken(c):
    """De voorstellen opnieuw berekenen. Wat Martijn al goedkeurde, afwees of liet maken, blijft staan."""
    gg = vs.Gegevens(c)
    bank = {k: i for k, i in gg.dagboeken.items() if btw._int(i.get("Type")) in (12, 16)}  # pylint: disable=protected-access
    tussen = {str(i.get("GLAccountCode") or "").strip() for i in bank.values()}
    geen = {k for k, i in gg.rekeningen.items() if btw._int(i.get("Type")) in GEEN_KOSTEN} | tussen  # pylint: disable=protected-access
    geen |= {str(i.get(veld) or "").strip() for i in gg.codes.values() for veld in ("GLToClaimCode", "GLToPayCode")} - {""}
    rijen = c.execute("""SELECT r.entry_id, r.rekening, r.btw_code, r.omschrijving, r.relatie_naam, r.bedrag, r.datum FROM exact_regels r
                         WHERE r.dagboek = ANY(%s) AND r.regel > 0 AND r.datum >= now() - interval '18 months'""", (list(bank),)).fetchall()
    groepen = defaultdict(list)
    for r in rijen:
        if r["rekening"] in geen or r["rekening"] not in gg.rekeningen:
            continue
        sleutel = woorden(r["relatie_naam"], r["omschrijving"])
        if sleutel:
            groepen[sleutel.casefold()].append(r)
    open_ = Counter(woorden(r["relatie_naam"], r["omschrijving"]).casefold() for r in ophalen.bank_open(c))
    gezien = []
    for sleutel, groep in groepen.items():
        boekingen = {r["entry_id"] for r in groep}
        if len(boekingen) < MINIMAAL:
            continue
        per = Counter((r["rekening"], r["btw_code"]) for r in groep)
        (rekening, code), n = per.most_common(1)[0]
        vast = round(100 * n / len(groep))
        if vast < VAST:
            continue
        voorbeelden = [{"datum": f"{r['datum']:%d-%m-%Y}", "omschrijving": (r["omschrijving"] or "")[:80], "bedrag": str(r["bedrag"])}
                       for r in sorted(groep, key=lambda r: r["datum"], reverse=True)[:3]]
        c.execute("""INSERT INTO adm_toewijzing (sleutel, woorden, rekening, btw_code, aantal, vast, open, voorbeelden)
                     VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                     ON CONFLICT (sleutel) DO UPDATE SET aantal = EXCLUDED.aantal, vast = EXCLUDED.vast, open = EXCLUDED.open,
                       voorbeelden = EXCLUDED.voorbeelden,
                       rekening = CASE WHEN adm_toewijzing.status = 'voorstel' THEN EXCLUDED.rekening ELSE adm_toewijzing.rekening END,
                       btw_code = CASE WHEN adm_toewijzing.status = 'voorstel' THEN EXCLUDED.btw_code ELSE adm_toewijzing.btw_code END,
                       bijgewerkt = now()""",
                  (sleutel, woorden(groep[0]["relatie_naam"], groep[0]["omschrijving"]), rekening, code, len(boekingen), vast,
                   open_.get(sleutel, 0), json.dumps(voorbeelden, ensure_ascii=False)))
        gezien.append(sleutel)
    c.execute("DELETE FROM adm_toewijzing WHERE status = 'voorstel' AND NOT (sleutel = ANY(%s))", (gezien,))
    return len(gezien)


def lijst(c):
    gg = vs.Gegevens(c)
    rijen = [dict(r) for r in c.execute("SELECT * FROM adm_toewijzing ORDER BY (status = 'voorstel') DESC, open DESC, aantal DESC")]
    for r in rijen:
        r["rekening_naam"] = gg.rekening_naam(r["rekening"])
        r["code_naam"] = gg.code_info(r["btw_code"]).get("Description") or ""
    return rijen
