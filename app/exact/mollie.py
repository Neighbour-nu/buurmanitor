"""Mollie rechtstreeks: de details per betaling die Exact niet heeft (alleen lezen).

Toegang met een geavanceerd toegangstoken (access_...) met alleen leesrechten: payments.read, profiles.read,
settlements.read, balances.read en invoices.read, en zonder beperking tot één profiel (uitbetalingen, facturen en het
saldo horen bij de organisatie, niet bij een profiel). Het token staat in .env (MOLLIE_TOKEN) en komt daar via deploy/administratie.sh.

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
        if e.code == 401:
            raise MollieFout("Mollie accepteert het token niet. Maak een nieuw token met alleen leesrechten en zet het met "
                             "bash ~/buurmanitor/app/deploy/administratie.sh.") from e
        if e.code == 403:
            raise MollieFout("het token mag dit niet lezen (leesrecht ontbreekt, of het token is beperkt tot één profiel)") from e
        try:
            uitleg = json.loads(e.read()[:2000] or b"{}").get("detail") or ""
        except ValueError:
            uitleg = ""
        raise MollieFout(f"Mollie gaf fout {e.code}{': ' + str(uitleg)[:200] if uitleg else ''}") from e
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


def _betaling(c, p):
    return _bewaar(c, "betaling", p, _tijd(p.get("createdAt")), _bedrag(p.get("amount")), p.get("description"), p.get("settlementId"))


def _uitbetaling(c, s):
    return _bewaar(c, "uitbetaling", s, _tijd(s.get("settledAt") or s.get("createdAt")), _bedrag(s.get("amount")),
                   s.get("reference"), s.get("invoiceId"))


def _factuur(c, f):
    return _bewaar(c, "factuur", f, _tijd(f.get("issuedAt")), _bedrag(f.get("grossAmount")), f.get("reference"))


def _mutatie(c, m):
    context = m.get("context") or {}
    koppel = (context.get("payment") or {}).get("paymentId") or (context.get("settlement") or {}).get("settlementId") or ""
    return _bewaar(c, "mutatie", m, _tijd(m.get("createdAt")), _bedrag(m.get("resultAmount")), m.get("type"), koppel)


def _betalingen(tot):
    """Betalingen horen bij een profiel. Een token voor de hele organisatie moet per profiel vragen (profileId);
    daarvoor is profiles.read nodig. Lukt dat niet (token voor één profiel), dan zonder profileId."""
    try:
        profielen = [p["id"] for p in _pagina_s("/profiles", "profiles") if p.get("id")]
    except MollieFout:
        profielen = []
    for profiel in profielen or [None]:
        yield from _pagina_s("/payments", "payments", {"profileId": profiel} if profiel else None, tot=tot)


def _uitbetalingen(tot):
    return _pagina_s("/settlements", "settlements", tot=tot)


DELEN = [("betalingen", "betaling", _betalingen, _betaling),
         ("uitbetalingen", "uitbetaling", _uitbetalingen, _uitbetaling),
         ("facturen", "factuur", lambda tot: _pagina_s("/invoices", "invoices", tot=tot), _factuur),
         ("saldomutaties", "mutatie", lambda tot: _pagina_s("/balances/primary/transactions", "balance_transactions", tot=tot), _mutatie)]


def historie(c, vanaf):
    """Eenmalig oudere betalingen en uitbetalingen ophalen (standaard gaan we niet verder terug dan 1 januari vorig jaar),
    voor oude open verkoopfacturen. De stand in exact_sync is de datum als negatief getal: hoe verder terug, hoe hoger.
    Geeft het aantal nieuwe betalingen."""
    dag, aantal = int(f"{vanaf:%Y%m%d}"), 0
    tot = dt.datetime(vanaf.year, vanaf.month, vanaf.day, tzinfo=dt.timezone.utc)
    for bron, soort in (("mollie_historie", "betaling"), ("mollie_historie_uitbetaling", "uitbetaling")):
        r = c.execute("SELECT stand FROM exact_sync WHERE bron = %s", (bron,)).fetchone()
        if r and -r["stand"] <= dag:
            continue
        items, bewaar = (_betalingen, _betaling) if soort == "betaling" else (_uitbetalingen, _uitbetaling)
        n = sum(bewaar(c, item) for item in items(tot))
        aantal += n if soort == "betaling" else 0
        c.execute("""INSERT INTO exact_sync (bron, stand, bijgewerkt) VALUES (%s, %s, now())
                     ON CONFLICT (bron) DO UPDATE SET stand = EXCLUDED.stand, bijgewerkt = now()""", (bron, -dag))
    return aantal


def geld(p, uitbetaling=None):
    """Is het geld van deze betaling ook echt op de bank gekomen? {'tekst', 'let_op'}. p: de betaling zoals Mollie hem
    geeft; uitbetaling: de rij uit mollie_items met soort 'uitbetaling', als die bekend is. Pure functie."""
    delen, let_op = [], False
    if p.get("mode") == "test":
        return {"tekst": "testbetaling: er is geen echt geld betaald", "let_op": True}
    for veld, woord in (("amountRefunded", "terugbetaald aan de klant"), ("amountChargedBack", "teruggeboekt door de klant (storno)")):
        b = _bedrag(p.get(veld))
        if b:
            delen.append(f"€ {b} {woord}".replace(".", ","))
            let_op = True
    if p.get("method") == "paypal":  # Mollie regelt alleen de betaling; het geld gaat rechtstreeks naar de PayPal-rekening
        delen.append("betaald met PayPal: het geld staat op je PayPal-rekening en komt niet via Mollie op de bank")
        return {"tekst": ", ".join(delen), "let_op": let_op}
    if uitbetaling and uitbetaling["moment"]:
        delen.append(f"uitbetaald op {uitbetaling['moment'].astimezone(config.TZ):%d-%m-%Y} ({uitbetaling['omschrijving'] or p.get('settlementId')})")
    elif p.get("settlementId"):
        delen.append(f"hoort bij uitbetaling {p['settlementId']}")
    else:
        delen.append("nog niet uitbetaald door Mollie")
        moment = _tijd(p.get("paidAt") or p.get("createdAt"))
        let_op = let_op or bool(moment and moment < dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=45))
    if p.get("method"):
        delen.append(f"methode {p['method']}")
    return {"tekst": ", ".join(delen), "let_op": let_op}


def ophalen(c):
    """Elk deel apart: mist het token één leesrecht, dan komt de rest toch binnen (en staat de fout erbij)."""
    delen, fouten = [], 0
    for naam, soort, items, bewaar in DELEN:
        try:
            n = sum(bewaar(c, item) for item in items(_vanaf(c, soort)))
            delen.append(f"{n} {naam} nieuw")
        except MollieFout as e:
            fouten += 1
            delen.append(f"{naam}: {e}")
    if fouten == len(DELEN):
        raise MollieFout(delen[0].split(": ", 1)[1])
    return ", ".join(delen)
