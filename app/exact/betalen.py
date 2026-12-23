"""Een inkoopfactuur betalen met de app van de bank: een EPC-QR-code (SEPA-overboeking) met IBAN, naam, bedrag en omschrijving.

- Buurmanitor betaalt zelf niets en heeft geen toegang tot de bank. Martijn scant de code en keurt de betaling goed in zijn bankapp.
- Het gevaarlijkste is een valse factuur met een ander rekeningnummer. Daarom: controlegetal van de IBAN, en vergelijken met de
  rekening die bij de relatie in Exact staat. Een nummer dat uit deze factuur zelf in Exact is gezet, telt niet als bevestiging.
- Ook: is er al betaald (bank, of zelf gemeld), en int deze leverancier normaal automatisch?
"""
import datetime as dt
import re
from decimal import Decimal

from ..kern import config
from . import api, betalingen, ophalen, stukken, uitlezen

# Landen die meedoen met SEPA (IBAN-landcodes)
SEPA = set("AD AL AT BE BG CH CY CZ DE DK EE ES FI FR GB GI GR HR HU IE IS IT LI LT LU LV MC MD ME MK MT NL NO PL PT RO RS SE SI SK SM VA".split())
INCASSO = re.compile(r"\b(RCUR|FRST|incasso|machtiging|mandaat|SEPA DD)\b|\bMD\d{2}-", re.I)
MAX_BEDRAG = Decimal("999999999.99")


def iban_goed(iban):
    """Klopt het controlegetal (mod 97), en bij Nederland ook de lengte? Pure functie."""
    iban = re.sub(r"\s", "", iban or "").upper()
    if not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{11,30}", iban) or iban.startswith("NL") and not re.fullmatch(r"NL\d{2}[A-Z]{4}\d{10}", iban):
        return False
    return int("".join(str(int(t, 36)) for t in iban[4:] + iban[:4])) % 97 == 1


def iban_leesbaar(iban):
    return " ".join(iban[i:i + 4] for i in range(0, len(iban), 4))


def _schoon(tekst, lengte):
    return re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f]", " ", str(tekst or ""))).strip()[:lengte].strip()


def epc(naam, iban, bedrag, omschrijving):
    """De inhoud van de QR-code volgens EPC069-12, versie 002. Een RF-kenmerk gaat in het vaste veld, al het andere in de
    vrije omschrijving. Pure functie."""
    oms = _schoon(omschrijving, 140)
    kaal = oms.replace(" ", "").upper()
    rf = kaal if re.fullmatch(r"RF\d{2}[A-Z0-9]{1,21}", kaal) else ""
    return "\n".join(["BCD", "002", "1", "SCT", "", _schoon(naam, 70), iban, f"EUR{bedrag:.2f}", "", rf, "" if rf else oms])


def qr_svg(inhoud):
    import segno  # pylint: disable=import-outside-toplevel
    return segno.make(inhoud, error="m", micro=False, encoding="utf-8").svg_inline(omitsize=True, border=4, dark="#000", light="#fff")


def kan(stuk):
    """Is dit een factuur die nog overgemaakt kan worden? Pure functie: alleen naar het stuk zelf gekeken."""
    g = stuk["gelezen"] or {}
    soort = (stuk["voorstel"] or {}).get("soort") or g.get("soort")
    return bool(g and soort == "inkoop" and not g.get("creditnota") and not g.get("al_betaald") and not stuk["prive_betaald"]
                and not (stuk["ref"] or "").startswith("bank:") and stuk["status"] not in ("nieuw", "genegeerd", "dubbel"))


def te_betalen(c, stuk):
    """Moet de knop om te betalen bij dit stuk staan? Niet als er geen rekeningnummer is of de bank al laat zien dat hij betaald is."""
    if not kan(stuk):
        return False
    g = uitlezen.normaliseer(stuk["gelezen"])
    return bool(g["tegenpartij"]["iban"]) and not in_bank(c, g, g["tegenpartij"]["naam"])


def in_bank(c, g, naam):
    """De bankregel waarmee deze factuur al betaald lijkt: zelfde bedrag, niet van voor de factuur, en zelfde nummer of naam."""
    totaal, datum = g["totaal"], g["factuurdatum"]
    if not totaal:
        return None
    vanaf = dt.date.fromisoformat(datum) - dt.timedelta(days=3) if datum else dt.date.min
    nummer = re.sub(r"\W", "", g["factuurnummer"] or "").casefold()
    woorden = betalingen._woorden(naam)  # pylint: disable=protected-access
    for r in ophalen.bank_regels(c):
        if r["bedrag"] != -totaal or r["datum"] < vanaf:
            continue
        tekst = f"{r.get('relatie_naam') or ''} {r['omschrijving'] or ''}"
        if len(nummer) >= 4 and nummer in re.sub(r"\W", "", tekst).casefold() or woorden & betalingen._woorden(tekst):  # pylint: disable=protected-access
            return r
    return None


def int_automatisch(c, naam):
    """Is er eerder door deze leverancier automatisch geïncasseerd? Dan de laatste bankregel daarvan."""
    woorden = betalingen._woorden(naam)  # pylint: disable=protected-access
    for r in ophalen.bank_regels(c):
        tekst = f"{r.get('relatie_naam') or ''} {r['omschrijving'] or ''}"
        if r["bedrag"] and r["bedrag"] < 0 and INCASSO.search(r["omschrijving"] or "") and woorden & betalingen._woorden(tekst):  # pylint: disable=protected-access
            return r
    return None


def rekening_bekend(c, stuk, iban):
    """'bekend' (staat bij de relatie in Exact), 'anders' (daar staat een ander nummer), 'nieuw' of 'onbekend' (kon niet kijken)."""
    rel = ((stuk["voorstel"] or {}).get("relatie") or {}).get("id")
    if not rel:
        return "nieuw", []
    try:
        lijst = [re.sub(r"\s", "", b.get("BankAccount") or "").upper() for b in api.alles(
            c, f"/{api.divisie(c)}/crm/BankAccounts", {"$select": "ID,BankAccount", "$filter": f"Account eq {api.guid(rel)}"})]
    except api.ExactFout:
        return "onbekend", []
    lijst = [x for x in lijst if x]
    zelf_gezet = c.execute("""SELECT 1 FROM adm_log WHERE stuk_id = %s AND (wat LIKE 'relatie aangemaakt in Exact%%'
                              OR (wat LIKE 'relatie %% aangevuld in Exact%%' AND gegevens->>'iban' = 'true')) LIMIT 1""", (stuk["id"],)).fetchone()
    if iban in lijst:
        return ("nieuw", []) if zelf_gezet else ("bekend", [])
    return ("anders", [iban_leesbaar(x) for x in lijst]) if lijst else ("nieuw", [])


def scherm(c, sid):
    """Alles voor het betaalscherm: de gegevens, de code (als het veilig genoeg is) en wat Martijn eerst moet nakijken."""
    stuk = stukken.haal(c, sid)
    g = uitlezen.normaliseer(stuk["gelezen"])
    tp = g["tegenpartij"]
    naam, iban, bedrag = _schoon(tp["naam"], 70), tp["iban"], g["totaal"]
    kenmerk = _schoon(g["betaalkenmerk"], 140)
    omschrijving = kenmerk or (_schoon(f"Factuur {g['factuurnummer']}", 140) if g["factuurnummer"] else _schoon(g["omschrijving"], 140))
    stop, let_op = [], []
    if g["valuta"] not in ("", "EUR"):
        stop.append(f"Deze factuur is in {g['valuta']}. Betaal hem zelf in je bankapp.")
    if not iban:
        stop.append("Op deze factuur heb ik geen rekeningnummer gevonden. Misschien betaal je hem met iDEAL, creditcard of automatische incasso.")
    elif not iban_goed(iban):
        stop.append(f"Het rekeningnummer {iban_leesbaar(iban)} klopt niet (het controlegetal is fout). Kijk op de factuur zelf.")
    elif iban[:2] not in SEPA:
        stop.append("Deze rekening ligt buiten het SEPA-gebied. Betaal hem zelf via je bank.")
    if not naam:
        stop.append("De naam van de ontvanger staat niet op de factuur.")
    if not bedrag or not Decimal("0.01") <= bedrag <= MAX_BEDRAG:
        stop.append("Ik heb geen bedrag gevonden om te betalen.")
    if not kan(stuk):
        stop.append("Dit stuk hoef je niet over te maken: het is al betaald, een creditnota, een verkoopfactuur of het wordt niet geboekt.")
    betaald = in_bank(c, g, naam)
    if betaald:
        let_op.append(f"Deze factuur lijkt al betaald: op {betaald['datum']:%d-%m-%Y} ging precies dit bedrag van je rekening ({_schoon(betaald['omschrijving'], 80)}).")
    if stuk["overgemaakt"]:
        let_op.append(f"Je gaf op {stuk['overgemaakt'].astimezone(config.TZ):%d-%m-%Y} aan dat je deze factuur hebt overgemaakt.")
    incasso = None if g.get("incasso") else int_automatisch(c, naam)
    if g.get("incasso"):
        let_op.append("Op de factuur staat dat dit bedrag automatisch wordt afgeschreven. Dan hoef je niets over te maken.")
    elif incasso:
        let_op.append(f"{naam} schreef eerder automatisch af (op {incasso['datum']:%d-%m-%Y}). Waarschijnlijk hoef je niets over te maken.")
    bekend, andere = ("", []) if stop else rekening_bekend(c, stuk, iban)
    if bekend == "anders":
        let_op.append(f"Dit is een ander rekeningnummer dan in Exact staat ({', '.join(andere)}). Bel de leverancier voordat je betaalt, op een nummer "
                      "dat je al kende. Een gewijzigd rekeningnummer is een bekende manier om facturen te vervalsen.")
    dag = dt.date.fromisoformat(g["vervaldatum"]) if g["vervaldatum"] else None
    return {"stuk": stuk, "naam": naam, "iban": iban, "iban_leesbaar": iban_leesbaar(iban), "bedrag": bedrag, "omschrijving": omschrijving,
            "kenmerk": bool(kenmerk), "stop": stop, "let_op": let_op, "bekend": bekend, "vervalt": dag,
            "te_laat": bool(dag and dag < dt.datetime.now(config.TZ).date()),
            "qr": "" if stop else qr_svg(epc(naam, iban, bedrag, omschrijving))}


def meld(c, sid, gedaan, door="scherm"):
    c.execute("UPDATE adm_stukken SET overgemaakt = CASE WHEN %s THEN now() END WHERE id = %s", (gedaan, sid))
    stukken.log(c, sid, "overgemaakt gemeld" if gedaan else "toch niet overgemaakt", door)
