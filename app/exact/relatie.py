"""Een bestaande relatie in Exact aanvullen met wat er op de factuur staat: btw-nummer, KvK, adres, e-mail en IBAN.

Alleen lege velden worden ingevuld; wat al in Exact staat, blijft staan (ook als de factuur iets anders zegt: dat
wordt alleen gemeld). Het gebeurt pas als Martijn op Aanvullen klikt, en vlak daarvoor leest Buurmanitor de relatie
opnieuw uit Exact, zodat er nooit iets wordt overschreven dat intussen is ingevuld.
"""
import json
import re

from . import api, stukken
from . import voorstel as vs

VELDEN = (("VATNumber", "btw_nummer", "Btw-nummer"), ("ChamberOfCommerce", "kvk", "KvK-nummer"), ("AddressLine1", "adres", "Adres"),
          ("Postcode", "postcode", "Postcode"), ("City", "plaats", "Plaats"), ("Country", "land", "Land"), ("Email", "email", "E-mail"))
LEESVELDEN = "ID,Code,Name," + ",".join(v[0] for v in VELDEN)


def _gelijk(veld, a, b):
    a, b = str(a or "").strip(), str(b or "").strip()
    if veld in ("VATNumber", "ChamberOfCommerce", "Postcode"):
        return re.sub(r"[\s.]", "", a).upper() == re.sub(r"[\s.]", "", b).upper()
    return a.casefold() == b.casefold()


def verschillen(exact, tp):
    """Per veld: wat Exact heeft en wat de factuur zegt. [{veld, label, exact, factuur, actie}] met actie 'aanvullen'
    (leeg in Exact), 'anders' (Exact heeft iets anders: blijft staan) of 'gelijk'. Pure functie."""
    uit = []
    for veld, sleutel, label in VELDEN:
        nieuw = str(tp.get(sleutel) or "").strip()
        if not nieuw:
            continue
        huidig = str(exact.get(veld) or "").strip()
        if veld == "VATNumber":
            nieuw = vs.btw_sleutel(nieuw)
        actie = "aanvullen" if not huidig else ("gelijk" if _gelijk(veld, huidig, nieuw) else "anders")
        uit.append({"veld": veld, "label": label, "exact": huidig, "factuur": nieuw[:60], "actie": actie})
    return uit


def voorstel(c, stuk):
    """Wat er aan te vullen valt bij de relatie van dit stuk (uit de laatst opgehaalde gegevens), of None."""
    rel = ((stuk["voorstel"] or {}).get("relatie") or {})
    tp = ((stuk["gelezen"] or {}).get("tegenpartij") or {})
    if not rel.get("id") or rel.get("nieuw") or not tp:
        return None
    exact = vs.btw.stam(c, "relatie").get(rel["id"]) or {}
    lijst = verschillen(exact, tp)
    if tp.get("iban"):
        lijst.append({"veld": "IBAN", "label": "IBAN", "exact": "", "factuur": tp["iban"], "actie": "aanvullen"})
    return {"relatie": rel, "velden": lijst, "iets": any(x["actie"] == "aanvullen" for x in lijst)}


def aanvullen(c, sid, door="scherm"):
    """De lege velden van de relatie in Exact invullen met de gegevens van de factuur. Geeft een korte uitslag."""
    stuk = stukken.haal(c, sid)
    rel = ((stuk["voorstel"] or {}).get("relatie") or {})
    tp = ((stuk["gelezen"] or {}).get("tegenpartij") or {})
    if not rel.get("id") or rel.get("nieuw"):
        return "Er is (nog) geen bestaande relatie gekozen."
    d = api.divisie(c)
    rijen = api.alles(c, f"/{d}/crm/Accounts", {"$select": LEESVELDEN, "$filter": f"ID eq {api.guid(rel['id'])}"}, maximum=1)
    if not rijen:
        return "Deze relatie staat niet meer in Exact."
    exact = {k: (w.strip() if isinstance(w, str) else w) for k, w in rijen[0].items() if k != "__metadata"}
    te_doen = {x["veld"]: x["factuur"] for x in verschillen(exact, tp) if x["actie"] == "aanvullen"}
    gedaan = []
    if te_doen:
        api.aanvullen(c, f"/{d}/crm/Accounts({api.guid(rel['id'])})", te_doen)
        gedaan += [label for veld, _s, label in VELDEN if veld in te_doen]
        exact.update(te_doen)
        bewaard = vs.btw.stam(c, "relatie").get(rel["id"]) or {}
        c.execute("UPDATE exact_stam SET gegevens = %s, bijgewerkt = now() WHERE soort = 'relatie' AND sleutel = %s",
                  (json.dumps({**bewaard, **te_doen}), rel["id"]))
    iban = re.sub(r"\s", "", tp.get("iban") or "").upper()
    if iban:
        bekend = api.alles(c, f"/{d}/crm/BankAccounts", {"$select": "ID,BankAccount", "$filter": f"Account eq {api.guid(rel['id'])}"})
        if not any(re.sub(r"\s", "", b.get("BankAccount") or "").upper() == iban for b in bekend):
            api.schrijf(c, f"/{d}/crm/BankAccounts", {"Account": rel["id"], "BankAccount": iban[:34], "BankAccountHolderName": (rel.get("naam") or "")[:50]})
            gedaan.append("IBAN")
    if not gedaan:
        return f"{rel.get('naam')} was al compleet in Exact: niets aangevuld."
    stukken.log(c, sid, f"relatie {rel.get('naam')} aangevuld in Exact: {', '.join(gedaan)}", door, velden=te_doen, iban=bool(iban))
    return f"{rel.get('naam')} aangevuld in Exact: {', '.join(gedaan)}."
