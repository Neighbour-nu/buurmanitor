"""De stroom van aangeleverde stukken: uitlezen, voorstel, vragen via Telegram en het scherm, en boeken na akkoord.

- Elke twee minuten leest de planner nieuwe stukken uit tot er geen meer zijn, en kijkt hij elk half uur in de
  digitale postbus van Exact naar inkoopfacturen die nog niet geboekt zijn.
- Heeft Buurmanitor een vraag, dan komt die in Telegram (met knoppen) en op het scherm. Staat het voorstel klaar,
  dan krijg je in Telegram het voorstel met 'Boeken' en 'Niet boeken'. Eén bericht per stuk, dat wordt bijgewerkt.
- Een foto of pdf die je naar de bot van Buurmanitor stuurt, wordt een stuk. Wat je erbij typt, leest Claude mee.
- Voor een relatie waarvoor je 'automatisch boeken' aanzet, boekt Buurmanitor zonder klik als er geen vraag en geen
  waarschuwing is. Je ziet het dan achteraf in Telegram en in het logboek.
"""
import datetime as dt
import re
import threading
import traceback

from ..kern import claude, config, db, planner, telegram
from . import api, betalingen, boeken, ophalen, stukken, uitlezen
from . import voorstel as vs

PER_RONDE = 8  # daarna opnieuw kijken, zodat ook wat intussen binnenkwam meteen meegaat
MAX_PER_KEER = 200
KAARTEN = "adm_prive_kaarten"
PRIVE = re.compile(r"declar|priv[eé]|creditcard", re.I)  # bijschrift in Telegram: dit is privé betaald
POSTBUS_ELKE = dt.timedelta(minutes=30)
POSTBUS_DAGEN = 365
POSTBUS_PER_RONDE = 10


# ---------------------------------------------------------------- uitlezen en voorstel

def uitlezen_en_voorstellen(c, sid, gg=None):
    stuk = stukken.haal(c, sid, met_data=True)
    gg = gg or vs.Gegevens(c)
    schema = "Kosten:\n" + gg.rekeningschema("inkoop") + "\n\nOmzet:\n" + gg.rekeningschema("verkoop")
    try:
        g, controles = uitlezen.lezen(c, stuk, schema)
    except (uitlezen.LeesFout, claude.ClaudeFout) as e:
        stukken.bewaar(c, sid, status="fout", fout=str(e)[:500])
        stukken.log(c, sid, f"uitlezen lukte niet: {e}")
        melden(c, sid)
        return "fout"
    controles += bij_betaling(c, stuk, g)
    stukken.bewaar(c, sid, gelezen=g, waarschuwingen=controles, fout="")
    stukken.log(c, sid, f"uitgelezen ({g.get('bron')}): {g['tegenpartij'].get('naam') or g.get('omschrijving')} {g.get('factuurnummer')} {g.get('totaal')}")
    if g["kaart"] and g["kaart"] in prive_kaarten(c) and herken_prive(c, sid, g):
        gg = None  # het voorstel is al opnieuw opgebouwd, als declaratie
    return herzien(c, sid, gg=gg)


def prive_kaarten(c):
    """De laatste vier cijfers van Martijns eigen kaarten: wat daarmee betaald is, gaat vanzelf naar Declaraties."""
    r = c.execute("SELECT waarde FROM instellingen WHERE sleutel = %s", (KAARTEN,)).fetchone()
    return r["waarde"].split() if r else []


def herken_prive(c, sid, g):
    """Een inkoopfactuur die met een eigen kaart betaald is, naar Declaraties. False als dat niet kan (verkoop, of al geboekt)."""
    if g["soort"] == "verkoop" or not zet_prive(c, sid, True, "buurmanitor"):
        return False
    stukken.log(c, sid, f"betaald met je eigen kaart {g['kaart']}")
    return True


def zet_kaarten(c, kaarten):
    """De eigen kaarten vastleggen, en wat nog openstaat en ermee betaald is meteen meenemen. Geeft het aantal stukken."""
    kaarten = sorted(set(kaarten))
    c.execute("INSERT INTO instellingen (sleutel, waarde) VALUES (%s, %s) ON CONFLICT (sleutel) DO UPDATE SET waarde = EXCLUDED.waarde",
              (KAARTEN, " ".join(kaarten)))
    stukken.log(c, None, "eigen kaarten voor declaraties: " + (", ".join(kaarten) or "geen"), "scherm")
    n = 0
    for s in c.execute("""SELECT id, gelezen FROM adm_stukken WHERE NOT prive_betaald AND gelezen IS NOT NULL
                          AND status IN ('vraag', 'klaar', 'fout') ORDER BY id""").fetchall():
        g = uitlezen.normaliseer(s["gelezen"])
        if g["kaart"] in kaarten and herken_prive(c, s["id"], g):
            melden(c, s["id"])
            n += 1
    return n


def bij_betaling(c, stuk, g):
    """Hoort het stuk bij een betaling (geüpload bij Betalingen zonder factuur)? Dan is hij al betaald, en controleren
    we bedrag en richting tegen de betaling. Geeft extra waarschuwingen."""
    if not (stuk["ref"] or "").startswith("bank:"):
        return []
    r = betalingen.betaling(c, stuk["ref"].removeprefix("bank:"))
    if not r:
        return []
    g["al_betaald"] = True
    return betalingen.controles(r, g)


def koppel_betaling(c, sid, regel_id, door="scherm"):
    """Een stuk dat er al was (zelfde bestand) alsnog aan een betaling koppelen en opnieuw controleren."""
    stuk = stukken.haal(c, sid)
    if stuk["status"] in ("boeken", "geboekt", "controle"):
        return stuk["status"]
    r = betalingen.betaling(c, regel_id)
    stukken.bewaar(c, sid, ref=f"bank:{regel_id}", notitie=betalingen.notitie(r) if r else stuk["notitie"])
    stukken.log(c, sid, "gekoppeld aan een betaling", door)
    if not stuk["gelezen"]:
        return stuk["status"]
    g = uitlezen.normaliseer(stuk["gelezen"])
    stuk = stukken.haal(c, sid)
    stukken.bewaar(c, sid, gelezen=g, waarschuwingen=uitlezen.controleren(g) + bij_betaling(c, stuk, g))
    return herzien(c, sid)


def herzien(c, sid, antwoorden=None, gg=None, telegram_melden=True):
    """Het voorstel opnieuw opbouwen (na uitlezen, een antwoord of een wijziging op het scherm) en de status zetten."""
    stuk = stukken.haal(c, sid)
    if stuk["status"] in ("boeken", "geboekt", "controle") or not stuk["gelezen"]:
        return stuk["status"]
    g = uitlezen.normaliseer(stuk["gelezen"])
    a = antwoorden if antwoorden is not None else ((stuk["voorstel"] or {}).get("antwoorden") or {})
    v, vragen = vs.maken(c, sid, g, a, stuk["waarschuwingen"] or [], gg)
    fout = ""
    if v.get("negeren"):
        status = "genegeerd"
    elif v.get("dubbel"):
        status = "dubbel"
        d = v["dubbel"]
        fout = ("Staat al in Exact" + (f" als boekstuk {d['boekstuk']}" if d.get("boekstuk") else "")
                + (f" (ook aangeleverd als stuk {d['stuk']})" if d.get("stuk") else "") + ".")
    elif vragen:
        status = "vraag"
    else:
        status = "klaar"
    stukken.bewaar(c, sid, voorstel=v, vragen=vragen, status=status, fout=fout)
    if status == "klaar" and v.get("automatisch") and not stuk["waarschuwingen"] and stukken.claim(c, sid, "klaar", "boeken"):
        stukken.log(c, sid, "automatisch boeken (ingesteld voor deze relatie)")
        try:
            boeken.boeken(c, sid, "automatisch")
        except api.ExactFout:
            traceback.print_exc()
        openstaand_bijwerken(c, sid)
        status = stukken.haal(c, sid)["status"]
    if telegram_melden:
        melden(c, sid)
    return status


def antwoord(c, sid, vraag_id, waarde, door="martijn"):
    """Een antwoord op een vraag (waarde uit de opties, of een eigen keuze op het scherm). Geeft de nieuwe status."""
    stuk = stukken.haal(c, sid)
    if not stuk or stuk["status"] in ("boeken", "geboekt", "controle"):
        return None
    a = dict((stuk["voorstel"] or {}).get("antwoorden") or {})
    a[vraag_id] = waarde
    stukken.log(c, sid, f"antwoord op '{vraag_id}': {waarde}", door)
    return herzien(c, sid, a, telegram_melden=False)


def handmatig(c, sid, wijzigingen, door="martijn"):
    """Wijzigingen op het scherm (relatie, rekening, btw-codes, bedragen): gaan voor alles wat Buurmanitor koos."""
    stuk = stukken.haal(c, sid)
    a = dict((stuk["voorstel"] or {}).get("antwoorden") or {})
    hand = dict(a.get("handmatig") or {})
    hand.update({k: w for k, w in wijzigingen.items() if w not in (None, "")})
    for k in [k for k, w in wijzigingen.items() if w == ""]:
        hand.pop(k, None)
    a["handmatig"] = hand
    for k in ("relatie", "rekening"):  # een keuze op het scherm beantwoordt ook de vraag
        if hand.get(k):
            a[k] = hand[k]
    if hand.get("regels"):
        a.setdefault("controle", "toch")
        a.setdefault("bedragen", "ingevuld")
    stukken.log(c, sid, "voorstel aangepast op het scherm", door, wijzigingen=wijzigingen)
    if stuk["status"] in ("genegeerd", "dubbel", "fout"):
        stukken.bewaar(c, sid, status="klaar")
    return herzien(c, sid, a)


def verschil(c, sid, keuze, door="martijn"):
    """Wat het verschil tussen factuur en betaling is (fooi, afronding, privé, een eigen rekening, los, of '' om opnieuw
    te kiezen). Geeft False als deze keuze niet kan."""
    stuk = stukken.haal(c, sid)
    if stuk["status"] in ("boeken", "geboekt", "controle") or not stuk["gelezen"]:
        return False
    a = dict((stuk["voorstel"] or {}).get("antwoorden") or {})
    a.pop("verschil", None)
    gg = vs.Gegevens(c)
    v, _ = vs.maken(c, sid, uitlezen.normaliseer(stuk["gelezen"]), a, stuk["waarschuwingen"] or [], gg)
    info = v.get("verschil")
    if keuze:
        opties = vs.verschil_opties(gg, v["soort"], info["bedrag"], v.get("rekening")) if info else {}
        if not info or vs.verschil_keuze(gg, opties, keuze) is None:
            return False
        a["verschil"] = keuze
    stukken.log(c, sid, f"verschil met de betaling: {keuze or 'opnieuw kiezen'}", door)
    herzien(c, sid, a, gg)
    return True


def splitsen(c, sid, door="martijn"):
    """De posten op de factuur als aparte regels in het voorstel zetten, elk op zijn eigen rekening."""
    stuk = stukken.haal(c, sid)
    if stuk["status"] in ("boeken", "geboekt", "controle") or not stuk["gelezen"]:
        return False
    a = (stuk["voorstel"] or {}).get("antwoorden") or {}
    v, _ = vs.maken(c, sid, uitlezen.normaliseer(stuk["gelezen"]), a, stuk["waarschuwingen"] or [])
    if not v.get("posten"):
        return False
    handmatig(c, sid, {"regels": [{"tarief": p["tarief"], "grondslag": str(p["grondslag"]), "btw": str(p["btw"]), "omschrijving": p["omschrijving"],
                                   "rekening": p["rekening"]} for p in v["posten"]]}, door)
    return True


def zet_prive(c, sid, aan, door="martijn"):
    """Dit stuk is privé betaald (creditcard) en gaat in de declaratie, of juist niet. False als dat niet (meer) kan:
    al geboekt, of het hoort bij een betaling van de zakelijke rekening."""
    stuk = stukken.haal(c, sid)
    if stuk["status"] in ("boeken", "geboekt", "controle") or (aan and (stuk["ref"] or "").startswith("bank:")):
        return False
    if stuk["prive_betaald"] == aan:
        return True
    c.execute("UPDATE adm_stukken SET prive_betaald = %s WHERE id = %s", (aan, sid))
    stukken.log(c, sid, "privé betaald: naar de declaratie" if aan else "niet privé betaald: weer een gewone factuur", door)
    if stuk["gelezen"]:
        herzien(c, sid, telegram_melden=False)
    return True


def negeren(c, sid, door="martijn"):
    if not stukken.claim(c, sid, ("nieuw", "vraag", "klaar", "dubbel", "fout"), "genegeerd"):
        return False
    stukken.log(c, sid, "niet boeken", door)
    return True


def terugzetten(c, sid, door="martijn"):
    """Een genegeerd of dubbel stuk toch weer in behandeling (bij dubbel: 'toch boeken')."""
    stuk = stukken.haal(c, sid)
    if stuk["status"] not in ("genegeerd", "dubbel", "fout"):
        return stuk["status"]
    a = dict((stuk["voorstel"] or {}).get("antwoorden") or {})
    for k in [k for k, w in a.items() if w == "negeren"]:
        a.pop(k)
    if stuk["status"] == "dubbel":
        a["dubbel"] = "toch"
    stukken.bewaar(c, sid, status="klaar", fout="")
    stukken.log(c, sid, "weer in behandeling", door)
    if not stuk["gelezen"]:
        stukken.bewaar(c, sid, status="nieuw")
        return "nieuw"
    return herzien(c, sid, a)


def boek(c, sid, door="martijn"):
    """Akkoord: boeken. Geeft de uitslag als tekst."""
    if stukken.haal(c, sid)["prive_betaald"]:
        return "Niet los geboekt: dit stuk is privé betaald en gaat mee in je declaratie."
    if not stukken.claim(c, sid, "klaar", "boeken"):
        stuk = stukken.haal(c, sid)
        return f"Niet geboekt: dit stuk staat op '{stukken.STATUS.get(stuk['status'], stuk['status'])}'."
    stukken.log(c, sid, "akkoord gegeven", door)
    try:
        uit = boeken.boeken(c, sid, door)
    except api.ExactFout as e:
        uit = f"Exact gaf een fout: {e}"
    openstaand_bijwerken(c, sid)
    melden(c, sid)
    return uit


def openstaand_bijwerken(c, sid):
    """Na het boeken de openstaande facturen opnieuw ophalen. Dan staat een betaling waarvan je de factuur bij Stukken hebt
    geüpload meteen bij 'alleen nog afletteren' en niet meer bij 'Factuur ontbreekt'. Mislukt dat, dan blijft de boeking gewoon staan."""
    stuk = stukken.haal(c, sid)
    if stuk["status"] not in ("geboekt", "controle", "dubbel"):
        return
    c.commit()
    try:
        ophalen.stamgegevens(c, ("open_verkoop" if (stuk["voorstel"] or {}).get("soort") == "verkoop" else "open_inkoop",))
    except api.ExactFout:
        traceback.print_exc()


# ---------------------------------------------------------------- Telegram

def _euro(w):
    try:
        return f"€ {float(w):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    except (TypeError, ValueError):
        return "€ ?"


def _totaal(g):
    """Het totaal in de munt van de factuur: 16 dollar is geen 16 euro."""
    munt = g.get("valuta") or "EUR"
    return _euro(g["totaal"]) if munt == "EUR" else f"{munt} {g['totaal']}"


def samenvatting(stuk):
    """De tekst voor Telegram (HTML). Pure functie op het stuk."""
    e = telegram.e
    g = stuk["gelezen"] or {}
    v = stuk["voorstel"] or {}
    rel = (v.get("relatie") or {}).get("naam") or (g.get("tegenpartij") or {}).get("naam") or stuk["naam"]
    soort = {"inkoop": "inkoop", "verkoop": "verkoop"}.get(v.get("soort") or g.get("soort"), "stuk")
    regels = [f"🧾 <b>{e(rel)}</b> · {soort}" + (f" · {_totaal(g)}" if g.get("totaal") not in (None, "") else ""),
              e(" · ".join(x for x in (f"factuur {g.get('factuurnummer')}" if g.get("factuurnummer") else "", g.get("factuurdatum") or "",
                                       g.get("omschrijving") or "") if x))]
    if v.get("rekening"):
        regels.append(f"Rekening {e(v['rekening'])} {e(v.get('rekening_naam'))}")
        for r in v.get("regels") or []:
            if r.get("verschil"):
                regels.append(f"· {e(r.get('omschrijving'))}: {_euro(r.get('grondslag'))} op {e(r.get('rekening'))}, zonder btw")
                continue
            regels.append((f"· {e(r.get('omschrijving'))} op {e(r.get('rekening'))}, btw " if r.get("eigen_rekening") else "· btw ") + f"{e(r.get('code'))} {e(r.get('code_naam'))}: {_euro(r.get('grondslag'))} + {_euro(r.get('btw'))}"
                          + (f" ({e(r['rubriek'])})" if r.get("rubriek") else ""))
    if (v.get("relatie") or {}).get("nieuw"):
        regels.append("Nieuwe relatie: wordt aangemaakt in Exact.")
    regels.append(_slot(stuk))
    return "\n".join(r for r in regels if r)


def _slot(stuk):
    """De regel(s) onder een samenvatting: de vraag, of wat er met het stuk gebeurd is."""
    e = telegram.e
    regels = []
    status = stuk["status"]
    if status == "vraag" and stuk["vragen"]:
        regels.append(f"\n❓ {e(stuk['vragen'][0]['vraag'])}")
        if len(stuk["vragen"]) > 1:
            regels.append(f"<i>(nog {len(stuk['vragen']) - 1} vraag erna)</i>")
    elif status == "klaar" and stuk["prive_betaald"]:
        regels.append("\n💳 Privé betaald: staat klaar voor je declaratie.")
    elif status == "klaar":
        regels.append("\nKlopt dit? Dan boek ik het in Exact.")
    elif status in ("geboekt", "controle"):
        regels.append(f"\n✅ Geboekt in Exact, boekstuk {stuk['exact_boekstuk'] or '?'}." + (f"\n⚠️ Nakijken: {e(stuk['fout'])}" if status == "controle" else ""))
    elif status == "dubbel":
        regels.append(f"\n↩️ Niet geboekt: {e(stuk['fout'] or 'staat al in Exact')}")
    elif status == "genegeerd":
        regels.append("\n🗑 Niet geboekt.")
    elif status == "fout":
        regels.append(f"\n⚠️ {e(stuk['fout'])}")
    return "\n".join(r for r in regels if r)


def knoppen(stuk):
    """De knoppen bij het bericht: opties van de eerste vraag, of Boeken en Niet boeken. Pure functie (op de status van de bot)."""
    link = stukken.link(stuk["id"])
    tik = not telegram.BOTS.get(telegram.STANDAARD.token, telegram.STANDAARD).status.get("conflict")
    if stuk["status"] == "vraag" and stuk["vragen"]:
        vraag = stuk["vragen"][0]
        rijen = []
        if tik:
            rijen = [[(o["label"][:60], f"adm:{stuk['id']}:{vraag['id']}:{i}")] for i, o in enumerate(vraag.get("opties") or [])]
        return rijen + [[("📄 Bekijken en zelf kiezen", link)]]
    if stuk["status"] == "klaar" and stuk["prive_betaald"]:
        rij = [("💳 Naar mijn declaratie", f"https://{config.PORTAL_HOST}/administratie/declaraties")]
        return [rij, [("🗑 Niet declareren", f"adm:{stuk['id']}:neg")]] if tik else [rij]
    if stuk["status"] == "klaar":
        if tik:
            return [[("✅ Boeken", f"adm:{stuk['id']}:boek"), ("🗑 Niet boeken", f"adm:{stuk['id']}:neg")], [("✏️ Aanpassen", link)]]
        return [[("Bekijken en boeken", link)]]
    if stuk["status"] in ("fout", "controle", "dubbel"):
        return [[("📄 Bekijken", link)]]
    return []


def melden(c, sid):
    """Het Telegram-bericht bij dit stuk sturen of bijwerken. Alleen bij een vraag, een voorstel of een uitkomst."""
    bot = telegram.STANDAARD
    if not bot.actief():
        return
    stuk = stukken.haal(c, sid)
    if stuk["bundel"] and not stuk["telegram_bericht"]:  # een stapel krijgt één bericht samen
        return
    if stuk["status"] == "nieuw" or (not stuk["telegram_bericht"] and stuk["status"] not in ("vraag", "klaar", "fout", "controle")):
        return
    try:
        if stuk["telegram_bericht"]:
            bot.bewerk(stuk["telegram_bericht"], samenvatting(stuk), knoppen(stuk))
        else:
            m = bot.stuur(samenvatting(stuk), knoppen(stuk))
            stukken.bewaar(c, sid, telegram_bericht=m["message_id"])
    except telegram.TelegramFout as e:
        if "not modified" not in str(e):
            stukken.log(c, sid, f"Telegram lukte niet: {e}")


def bundels_melden(c):
    """Is een stapel bonnen helemaal gelezen? Dan één bericht met de uitslag."""
    for b in c.execute("""SELECT b.id, count(*) AS n, count(*) FILTER (WHERE s.status = 'klaar') AS klaar FROM adm_bundel b JOIN adm_stukken s ON s.bundel = b.id
                          WHERE b.klaar AND b.gemeld IS NULL GROUP BY b.id HAVING count(*) FILTER (WHERE s.status = 'nieuw') = 0""").fetchall():
        c.execute("UPDATE adm_bundel SET gemeld = now() WHERE id = %s", (b["id"],))
        rest = b["n"] - b["klaar"]
        bot = telegram.STANDAARD
        if not bot.actief():
            continue
        try:
            bot.stuur(f"💳 <b>{b['n']} bonnen gelezen</b>\n{b['klaar']} {'staat' if b['klaar'] == 1 else 'staan'} klaar voor je declaratie."
                      + (f"\n❓ Bij {rest} heb ik je nog nodig." if rest else ""), [[("💳 Naar mijn declaratie", f"https://{config.PORTAL_HOST}/administratie/declaraties")]])
        except telegram.TelegramFout as e:
            stukken.log(c, None, f"Telegram lukte niet: {e}")


def op_knop(data, _bericht):
    """Een tik op een knop in Telegram: 'adm:<stuk>:boek', 'adm:<stuk>:neg' of 'adm:<stuk>:<vraag>:<optie>'."""
    delen = data.split(":")
    sid = int(delen[1])
    with db.achtergrond.connection() as c:
        stuk = stukken.haal(c, sid)
        if not stuk:
            return {"toast": "Dit stuk bestaat niet meer.", "knoppen": []}
        if delen[2] == "boek":
            toast = boek(c, sid, "telegram")
        elif delen[2] == "neg":
            toast = "Niet geboekt." if negeren(c, sid, "telegram") else "Dat kan niet meer."
        else:
            vraag = next((v for v in stuk["vragen"] or [] if v["id"] == delen[2]), None)
            if not vraag or int(delen[3]) >= len(vraag.get("opties") or []):
                toast = "Deze vraag is al beantwoord."
            else:
                optie = vraag["opties"][int(delen[3])]
                antwoord(c, sid, vraag["id"], optie["waarde"], "telegram")
                toast = f"Genoteerd: {optie['label'][:80]}"
        stuk = stukken.haal(c, sid)
        return {"toast": toast, "tekst": samenvatting(stuk), "knoppen": knoppen(stuk)}


def op_bestand(bot, bericht):
    """Een foto of bestand naar de bot van Buurmanitor: wordt een stuk in de administratie."""
    if bot.token != telegram.STANDAARD.token:
        return None
    if bericht.get("photo"):
        foto = bericht["photo"][-1]
        file_id, naam, mime, uniek = foto["file_id"], f"telegram-{dt.datetime.now(config.TZ):%Y%m%d-%H%M%S}.jpg", "image/jpeg", foto.get("file_unique_id")
    elif bericht.get("document"):
        d = bericht["document"]
        file_id, naam, mime, uniek = d["file_id"], d.get("file_name") or "bestand", d.get("mime_type") or "", d.get("file_unique_id")
    else:
        return None
    if not stukken.bruikbaar(naam, mime):
        return "Dit soort bestand kan ik niet uitlezen. Stuur een pdf, een e-factuur (xml) of een foto."
    try:
        data = bot.bestand(file_id)
    except (telegram.TelegramFout, OSError) as e:
        return f"Ik kon het bestand niet ophalen: {e}"
    with db.achtergrond.connection() as c:
        try:
            sid, nieuw = stukken.toevoegen(c, "telegram", naam, mime, data, ref=f"telegram:{uniek or file_id}"[:300],
                                           notitie=bericht.get("caption") or "")
        except stukken.StukFout as e:
            return str(e)
        prive = bool(PRIVE.search(bericht.get("caption") or "")) and zet_prive(c, sid, True, "telegram")
    if not nieuw:
        return f"Dit bestand had ik al (stuk {sid}). Zie {stukken.link(sid)}"
    op_achtergrond()
    if prive:
        return "💳 Ontvangen voor je declaratie. Ik lees hem uit en laat het weten als ik iets moet vragen."
    return "📥 Ontvangen. Ik lees hem uit en kom terug met een voorstel of een vraag."


telegram.HANDLERS["adm"] = op_knop
telegram.BESTANDEN.append(op_bestand)
telegram.registreer(telegram.STANDAARD)


# ---------------------------------------------------------------- digitale postbus van Exact

def postbus(c, nu=None):
    """Inkoopfacturen uit de digitale postbus die nog niet geboekt zijn, als stuk ophalen. Geeft een korte uitslag."""
    nu = nu or dt.datetime.now(dt.timezone.utc)
    d = api.divisie(c)
    soort = boeken.documenttype(c, "inkoop")
    vanaf = (nu - dt.timedelta(days=POSTBUS_DAGEN)).strftime("%Y-%m-%dT00:00:00")
    docs = api.alles(c, f"/{d}/documents/Documents", {"$select": "ID,Subject,DocumentDate,FinancialTransactionEntryID,AccountName",
                                                      "$filter": f"Type eq {int(soort)} and Created gt datetime'{vanaf}'"})
    open_ = {str(x["ID"]).lower(): x for x in docs if not x.get("FinancialTransactionEntryID")}
    geboekt = {str(x["ID"]).lower() for x in docs if x.get("FinancialTransactionEntryID")}
    # stukken uit de postbus die intussen door iemand anders geboekt zijn
    weg = 0
    for s in c.execute("""SELECT id, exact_document FROM adm_stukken WHERE bron = 'postbus' AND status IN ('nieuw', 'vraag', 'klaar', 'fout')
                          AND exact_document IS NOT NULL""").fetchall():
        if str(s["exact_document"]).lower() in geboekt:
            stukken.bewaar(c, s["id"], status="dubbel", fout="Intussen in Exact geboekt (vanuit de postbus).")
            stukken.log(c, s["id"], "intussen in Exact geboekt")
            melden(c, s["id"])
            weg += 1
    bekend = {r["ref"] for r in c.execute("SELECT ref FROM adm_stukken WHERE bron = 'postbus'")}
    nieuw = 0
    for did, doc in open_.items():
        if f"postbus:{did}" in bekend or nieuw >= POSTBUS_PER_RONDE:
            continue
        bijlagen = api.alles(c, f"/{d}/documents/DocumentAttachments", {"$select": "ID,FileName,Url", "$filter": f"Document eq {api.guid(did)}"})
        bijlage = next((b for b in bijlagen if stukken.bruikbaar(b.get("FileName") or "")), None)
        if not bijlage or not bijlage.get("Url"):
            continue
        url = bijlage["Url"] + ("&" if "?" in bijlage["Url"] else "?") + "Download=1"
        data = api.download(c, url)
        try:
            _, is_nieuw = stukken.toevoegen(c, "postbus", bijlage["FileName"], "", data, ref=f"postbus:{did}",
                                            notitie=doc.get("Subject") or "", exact_document=did)
        except stukken.StukFout:
            continue
        nieuw += is_nieuw
    return f"postbus: {len(open_)} ongeboekt, {nieuw} nieuw opgehaald" + (f", {weg} intussen geboekt" if weg else "")


# ---------------------------------------------------------------- planner

def _postbus_aan_de_beurt(c, nu):
    r = c.execute("SELECT waarde FROM instellingen WHERE sleutel = 'adm_postbus_laatst'").fetchone()
    try:
        laatst = dt.datetime.fromisoformat(r["waarde"]) if r else None
    except ValueError:
        laatst = None
    return laatst is None or nu - laatst >= POSTBUS_ELKE


@planner.taak("administratie_stukken", elke=dt.timedelta(minutes=2))
def ronde(c):
    nu = dt.datetime.now(dt.timezone.utc)
    uit = []
    if api.koppeling(c) and _postbus_aan_de_beurt(c, nu):
        c.execute("""INSERT INTO instellingen (sleutel, waarde) VALUES ('adm_postbus_laatst', %s)
                     ON CONFLICT (sleutel) DO UPDATE SET waarde = EXCLUDED.waarde""", (nu.isoformat(),))
        try:
            uit.append(postbus(c, nu))
        except api.ExactFout as e:
            uit.append(f"postbus: {e}")
    nieuw = [r["id"] for r in c.execute("SELECT id FROM adm_stukken WHERE status = 'nieuw' ORDER BY id LIMIT %s", (PER_RONDE,))]
    statussen = []
    while nieuw and len(statussen) < MAX_PER_KEER:
        gg = vs.Gegevens(c)
        statussen += [uitlezen_en_voorstellen(c, sid, gg) for sid in nieuw]
        nieuw = [r["id"] for r in c.execute("SELECT id FROM adm_stukken WHERE status = 'nieuw' ORDER BY id LIMIT %s", (PER_RONDE,))]
    bundels_melden(c)
    if statussen:
        uit.append(f"{len(statussen)} uitgelezen: " + ", ".join(f"{statussen.count(s)} {stukken.STATUS.get(s, s)}" for s in sorted(set(statussen))))
    return "; ".join(uit) or "niets te doen"


def op_achtergrond():
    threading.Thread(target=lambda: planner.draai(db.achtergrond, "administratie_stukken", forceer=True), daemon=True,
                     name="administratie-stukken").start()
