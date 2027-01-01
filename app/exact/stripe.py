"""Stripe rechtstreeks: wat zit er in een uitbetaling (alleen lezen).

De kaarten voor het Keeperscongres worden verkocht via Ticket Tailor; het geld loopt via het eigen Stripe-account. Stripe
stort daarna een bedrag op de bank waarin meerdere kopers en de kosten verrekend zijn. Hier halen we per uitbetaling op uit
welke betalingen hij bestaat, zoeken we de bankregel in Exact erbij en, als het kan, de bestelling in Ticket Tailor (die
haalt de werkruimte ZEROHERO al op).

Toegang met een beperkte sleutel (rk_live_...) met alleen leesrechten op Balance, Balance transaction
sources, Payouts en Charges. De sleutel staat in
.env (STRIPE_SLEUTEL) en komt daar via deploy/administratie.sh. Bewaard wordt de naam van de koper, geen e-mailadres of
kaartgegevens.
"""
import base64
import datetime as dt
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal

from ..kern import config

log = logging.getLogger(__name__)
API = "https://api.stripe.com/v1"
SOORTEN = {"charge": "betaling", "payment": "betaling", "refund": "terugbetaling", "payment_refund": "terugbetaling",
           "stripe_fee": "kosten Stripe", "application_fee": "kosten", "adjustment": "correctie"}


# De namen van de rechten zoals ze in het Stripe-dashboard staan, bij de technische naam in de foutmelding van Stripe.
RECHTEN = {"balance_read": "Balance", "payout_read": "Payouts", "charge_read": "Charges (heet ook Charges and Refunds)",
           "balance_transaction_source_read": "Balance transaction sources"}


class StripeFout(Exception):
    pass


class GeenRecht(StripeFout):
    pass


def recht_melding(tekst, pad):
    """Welk recht mist de sleutel? Stripe noemt het in de foutmelding; de sleutel zelf nemen we nooit over. Pure functie."""
    namen = []
    for r in re.findall(r"rak_(\w+)", tekst or ""):
        kaal = r.removesuffix("_read").removesuffix("_write").replace("_", " ").capitalize()
        namen.append(RECHTEN.get(r.replace("_write", "_read"), kaal))
    if namen:
        return f"de sleutel mist leesrecht (Read) op {' en '.join(dict.fromkeys(namen))}. Zet dat recht in Stripe aan bij deze sleutel."
    return f"de sleutel mag dit niet lezen (gevraagd: {pad}). Controleer of Balance, Balance transaction sources, Payouts en Charges op Read staan."


def _open(verzoek, timeout):
    with urllib.request.urlopen(verzoek, timeout=timeout) as r:
        return r.read()


def _lees(pad, params=None):
    """Eén GET. params is een lijst van (naam, waarde), want expand[] kan vaker voorkomen."""
    url = f"{API}{pad}" + ("?" + urllib.parse.urlencode(params) if params else "")
    sleutel = base64.b64encode(f"{config.STRIPE_SLEUTEL}:".encode()).decode()
    verzoek = urllib.request.Request(url, headers={"Authorization": "Basic " + sleutel, "Accept": "application/json",
                                                   "User-Agent": "Buurmanitor/1.0"})
    try:
        return json.loads(_open(verzoek, 60) or b"{}")
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise StripeFout("Stripe accepteert de sleutel niet. Maak een nieuwe beperkte sleutel en zet hem met "
                             "bash ~/buurmanitor/app/deploy/administratie.sh.") from e
        if e.code == 403:
            try:
                uitleg = (json.loads(e.read()[:4000] or b"{}").get("error") or {}).get("message") or ""
            except (ValueError, AttributeError):
                uitleg = ""
            raise GeenRecht(recht_melding(uitleg, pad)) from e
        raise StripeFout(f"Stripe gaf fout {e.code}.") from e
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise StripeFout(f"Stripe is nu niet bereikbaar ({e}).") from e


def _alles(pad, params, maximum=50):
    uit, na = [], None
    for _ in range(maximum):
        j = _lees(pad, [*params, ("limit", "100"), *([("starting_after", na)] if na else [])])
        data = j.get("data") or []
        uit += data
        if not j.get("has_more") or not data:
            break
        na = data[-1]["id"]
    return uit


def _euro(cent):
    return (Decimal(int(cent or 0)) / 100).quantize(Decimal("0.01"))


def _moment(ts):
    return dt.datetime.fromtimestamp(int(ts), dt.timezone.utc)


def regel(t):
    """Een saldomutatie van Stripe als korte regel. Pure functie."""
    bron = t.get("source") if isinstance(t.get("source"), dict) else {}
    betaling = bron.get("charge") if isinstance(bron.get("charge"), dict) else bron
    meta = betaling.get("metadata") or {}
    return {"id": t.get("id"), "soort": SOORTEN.get(t.get("type"), t.get("type") or ""), "moment": _moment(t.get("created") or 0).isoformat(),
            "bruto": str(_euro(t.get("amount"))), "kosten": str(_euro(t.get("fee"))), "netto": str(_euro(t.get("net"))),
            "naam": (betaling.get("billing_details") or {}).get("name") or "",
            "omschrijving": (betaling.get("description") or t.get("description") or "")[:200],
            "verwijzing": " ".join(str(v) for k, v in meta.items() if "order" in k.lower() or "ticket" in k.lower())[:200]}


def _mutaties(payout):
    """De saldomutaties van een uitbetaling met de betaling erbij. Mag de sleutel de bron niet in één keer meelezen, dan
    halen we de betalingen los op."""
    try:
        return _alles("/balance_transactions", [("payout", payout), ("expand[]", "data.source")])
    except GeenRecht:
        uit = _alles("/balance_transactions", [("payout", payout)])  # mist Balance zelf, dan komt hier de echte melding
        for t in uit:
            if isinstance(t.get("source"), str) and t["source"].startswith(("ch_", "py_")):
                t["source"] = _lees(f"/charges/{t['source']}")
        return uit


def ophalen(c):
    """Uitbetalingen vanaf 1 januari vorig jaar; daarna alleen vanaf twee weken voor de laatste. Geeft een korte uitslag."""
    r = c.execute("SELECT max(aankomst) AS m FROM stripe_uitbetaling").fetchone()
    vanaf = r["m"] - dt.timedelta(days=14) if r and r["m"] else dt.date(dt.datetime.now(config.TZ).year - 1, 1, 1)
    sinds = int(dt.datetime(vanaf.year, vanaf.month, vanaf.day, tzinfo=dt.timezone.utc).timestamp())
    klaar = {x["id"] for x in c.execute("SELECT id FROM stripe_uitbetaling WHERE compleet")}
    nieuw = 0
    for p in _alles("/payouts", [("arrival_date[gte]", sinds)]):
        if p["id"] in klaar and p.get("status") == "paid":
            continue
        # alleen automatische uitbetalingen kan Stripe uitsplitsen; de uitbetaling zelf staat ook in de lijst
        regels = [regel(t) for t in _mutaties(p["id"])
                  if t.get("type") not in ("payout", "payout_failure", "payout_cancel")] if p.get("automatic", True) else []
        r = c.execute("""INSERT INTO stripe_uitbetaling (id, aankomst, bedrag, valuta, status, regels, compleet) VALUES (%s, %s, %s, %s, %s, %s, %s)
                         ON CONFLICT (id) DO UPDATE SET aankomst = EXCLUDED.aankomst, bedrag = EXCLUDED.bedrag, status = EXCLUDED.status,
                           regels = EXCLUDED.regels, compleet = EXCLUDED.compleet, bijgewerkt = now() RETURNING (xmax = 0) AS nieuw""",
                      (p["id"], _moment(p["arrival_date"]).date(), _euro(p.get("amount")), (p.get("currency") or "eur").upper(),
                       p.get("status") or "", json.dumps(regels), p.get("status") == "paid")).fetchone()
        nieuw += 1 if r["nieuw"] else 0
    return f"{nieuw} uitbetalingen nieuw"


# ---------------------------------------------------------------- naast Exact en Ticket Tailor leggen

def koppel_bank(uitbetalingen, bankregels):
    """Bij elke uitbetaling de bankregel in Exact: zelfde bedrag en hooguit vijf dagen ernaast, de dichtstbijzijnde eerst; elke
    bankregel telt één keer. Geeft {uitbetaling: bankregel}. Pure functie."""
    paren = sorted((abs((b["datum"] - u["aankomst"]).days), u["id"], str(b["id"])) for u in uitbetalingen for b in bankregels
                   if abs(Decimal(str(b["bedrag"]))) == abs(u["bedrag"]) and abs((b["datum"] - u["aankomst"]).days) <= 5)
    op_id, uit, gebruikt = {str(b["id"]): b for b in bankregels}, {}, set()
    for _dagen, u, b in paren:
        if u not in uit and b not in gebruikt:
            uit[u] = op_id[b]
            gebruikt.add(b)
    return uit


def koppel_order(r, orders):
    """De bestelling in Ticket Tailor bij een Stripe-betaling: op ordernummer, anders op bedrag en tijdstip (binnen een kwartier,
    en maar één kandidaat). Pure functie."""
    tekst = f"{r['omschrijving']} {r['verwijzing']}"
    for o in orders:
        if o["order_id"] and o["order_id"] in tekst:
            return o
    cent, moment = int(Decimal(r["bruto"]) * 100), dt.datetime.fromisoformat(r["moment"])
    zelfde = [o for o in orders if o["totaal_cent"] == cent and o["besteld"] and abs((o["besteld"] - moment).total_seconds()) <= 900]
    return zelfde[0] if len(zelfde) == 1 else None


def tickettailor():
    """De bestellingen die de werkruimte ZEROHERO al ophaalt (leeg als die niet gekoppeld is)."""
    if not config.ZEROHERO_ACTIEF:
        return []
    try:
        from ..zerohero import main as zh  # pylint: disable=import-outside-toplevel
        with zh.pool.connection() as zc:
            return [dict(r) for r in zc.execute("SELECT order_id, besteld, totaal_cent, aantal, tickettypes, evenement, status, boeken FROM tt_orders")]
    except Exception:
        log.exception("Ticket Tailor-bestellingen niet gelezen")
        return []


def overzicht(c, orders=None):
    """Alle uitbetalingen, nieuwste eerst, met de bankregel in Exact en per betaling de bestelling."""
    uit = [dict(r) for r in c.execute("SELECT * FROM stripe_uitbetaling WHERE status <> 'canceled' ORDER BY aankomst DESC, id")]
    if not uit:
        return []
    bank = [dict(r) for r in c.execute("""SELECT r.id, r.datum, r.boekstuk, r.rekening, r.rekening_naam, r.bedrag FROM exact_regels r
                JOIN exact_stam s ON s.soort = 'dagboek' AND s.sleutel = r.dagboek AND (s.gegevens->>'Type') IN ('12', '16')
                WHERE r.regel > 0 AND (r.omschrijving ILIKE '%%stripe%%' OR r.relatie_naam ILIKE '%%stripe%%') AND r.datum >= %s""",
                                               (min(u["aankomst"] for u in uit) - dt.timedelta(days=7),))]
    paren = koppel_bank(uit, bank)
    orders = tickettailor() if orders is None else orders
    for u in uit:
        u["bank"] = paren.get(u["id"])
        u["bruto"] = sum((Decimal(r["bruto"]) for r in u["regels"]), Decimal(0))
        u["kosten"] = sum((Decimal(r["kosten"]) for r in u["regels"]), Decimal(0))
        for r in u["regels"]:
            r["order"] = koppel_order(r, orders) if r["soort"] == "betaling" else None
    return uit
