"""Mollie rechtstreeks: de details per betaling die Exact niet heeft (alleen lezen).

Toegang met een geavanceerd toegangstoken (access_...) met alleen leesrechten: payments.read, settlements.read,
balances.read en invoices.read. Het token staat in .env (MOLLIE_TOKEN) en komt daar via deploy/administratie.sh.

Wat we ophalen (vanaf 1 januari van vorig jaar; daarna alleen wat nieuw is):
- betalingen: omschrijving, bedrag, kosten-bedrag (settlementAmount), status, methode, uitbetaling (settlementId);
- uitbetalingen (settlements): wanneer, hoeveel, welke periode; dit zijn de regels die in SNS binnenkomen;
- facturen van Mollie zelf (de kosten, met btw);
- saldomutaties: per betaling de kosten die Mollie inhield.
"""
import datetime as dt
import json
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal

from ..kern import config

API = "https://api.mollie.com/v2"


class MollieFout(Exception):
    pass


def _open(verzoek, timeout):
    with urllib.request.urlopen(verzoek, timeout=timeout) as r:
        return r.read()


def _lees(url):
    verzoek = urllib.request.Request(url, headers={"Authorization": "Bearer " + config.MOLLIE_TOKEN, "Accept": "application/json",
                                                   "User-Agent": "Buurmanitor/1.0"})
    try:
        return json.loads(_open(verzoek, 60) or b"{}")
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise MollieFout("Mollie accepteert het token niet (of het mist een leesrecht). Maak een nieuw token met "
                             "alleen leesrechten en zet het met bash ~/buurmanitor/app/deploy/administratie.sh.") from e
        raise MollieFout(f"Mollie gaf fout {e.code}.") from e
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise MollieFout(f"Mollie is nu niet bereikbaar ({e}).") from e


def _pagina_s(pad, sleutel, params=None, tot=None, maximum=100):
    """Door de pagina's heen (nieuwste eerst). Stopt bij een item van voor 'tot'."""
    url = API + pad + "?" + urllib.parse.urlencode({"limit": 250, **(params or {})})
    for _ in range(maximum):
        j = _lees(url)
        for item in (j.get("_embedded") or {}).get(sleutel, []):
            moment = _tijd(item.get("createdAt") or item.get("issuedAt"))
            if tot and moment and moment < tot:
                return
            yield item
        volgende = ((j.get("_links") or {}).get("next") or {}).get("href")
        if not volgende:
            return
        url = volgende


def _tijd(w):
    if not w:
        return None
    try:
        t = dt.datetime.fromisoformat(str(w).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def _bedrag(b):
    return Decimal(str(b["value"])) if isinstance(b, dict) and b.get("value") not in (None, "") else None


def _bewaar(c, soort, item, moment, bedrag, omschrijving, koppel=""):
    nieuw = c.execute("""INSERT INTO mollie_items (soort, id, moment, bedrag, omschrijving, koppel, gegevens, bijgewerkt)
                         VALUES (%s, %s, %s, %s, %s, %s, %s, now())
                         ON CONFLICT (soort, id) DO UPDATE SET moment = EXCLUDED.moment, bedrag = EXCLUDED.bedrag,
                           omschrijving = EXCLUDED.omschrijving, koppel = EXCLUDED.koppel, gegevens = EXCLUDED.gegevens,
                           bijgewerkt = now()
                         RETURNING (xmax = 0) AS nieuw""",
                      (soort, item["id"], moment, bedrag, (omschrijving or "")[:500], koppel or "", json.dumps(item))).fetchone()
    return 1 if nieuw and nieuw["nieuw"] else 0


def _vanaf(c, soort):
    """Opnieuw ophalen vanaf een week voor het laatst bekende item (statussen veranderen nog), of vanaf 1 januari vorig jaar."""
    r = c.execute("SELECT max(moment) AS m FROM mollie_items WHERE soort = %s", (soort,)).fetchone()
    if r and r["m"]:
        return r["m"] - dt.timedelta(days=7)
    return dt.datetime(dt.datetime.now(config.TZ).year - 1, 1, 1, tzinfo=dt.timezone.utc)


def ophalen(c):
    tellers = {}
    vanaf = _vanaf(c, "betaling")
    n = 0
    for p in _pagina_s("/payments", "payments", tot=vanaf):
        n += _bewaar(c, "betaling", p, _tijd(p.get("createdAt")), _bedrag(p.get("amount")), p.get("description"), p.get("settlementId"))
    tellers["betalingen"] = n
    vanaf = _vanaf(c, "uitbetaling")
    n = 0
    for s in _pagina_s("/settlements", "settlements", tot=vanaf):
        n += _bewaar(c, "uitbetaling", s, _tijd(s.get("settledAt") or s.get("createdAt")), _bedrag(s.get("amount")),
                     s.get("reference"), s.get("invoiceId"))
    tellers["uitbetalingen"] = n
    vanaf = _vanaf(c, "factuur")
    n = 0
    for f in _pagina_s("/invoices", "invoices", tot=vanaf):
        n += _bewaar(c, "factuur", f, _tijd(f.get("issuedAt")), _bedrag(f.get("grossAmount")), f.get("reference"))
    tellers["facturen"] = n
    vanaf = _vanaf(c, "mutatie")
    n = 0
    for m in _pagina_s("/balances/primary/transactions", "balance_transactions", tot=vanaf):
        context = m.get("context") or {}
        koppel = (context.get("payment") or {}).get("paymentId") or (context.get("settlement") or {}).get("settlementId") or ""
        n += _bewaar(c, "mutatie", m, _tijd(m.get("createdAt")), _bedrag(m.get("resultAmount")), m.get("type"), koppel)
    tellers["saldomutaties"] = n
    return ", ".join(f"{a} {s} nieuw" for s, a in tellers.items())
