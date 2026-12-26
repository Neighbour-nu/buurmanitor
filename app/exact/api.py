"""De Exact Online REST-API: inloggen (OAuth 2.0), tokens en ophalen met paginering.

Regels van Exact waar deze module zich aan houdt:
- Het toegangstoken is 10 minuten geldig. Vernieuwen mag pas als het (bijna) verlopen is; te vroeg vernieuwen telt als
  fout. Het vernieuwtoken werkt maar één keer: het nieuwe moet meteen bewaard worden.
- Eén proces tegelijk vernieuwt (PostgreSQL advisory lock); het toegangstoken staat versleuteld in de database, zodat
  de schermen en de planner hetzelfde token gebruiken.
- Maximaal 60 aanroepen per minuut per administratie: wij houden 50 aan. Bij 429 wachten we tot de limiet vrij is.
- Tussen 04.00 en 04.30 uur is er onderhoud; de planner haalt daarna op.
- Schrijven (fase 3) gaat met schrijf(): een POST die iets toevoegt. Een POST wordt nooit blind herhaald: valt de
  verbinding weg, dan geeft schrijf() een Onzeker-fout en kijkt de aanroeper eerst of de boeking er al staat.
- Wijzigen kan alleen met aanvullen(): een PUT op een relatie die lege velden invult, na akkoord van Martijn. Er is
  geen DELETE: Buurmanitor verwijdert nooit iets in Exact, en overschrijft nooit een gevuld veld.
"""
import collections
import datetime as dt
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from ..clara import kluis
from ..kern import config

START = "https://start.exactonline.nl"
AUTH = START + "/api/oauth2/auth"
TOKEN = START + "/api/oauth2/token"
API = START + "/api/v1"
AGENT = "Buurmanitor/1.0 (+https://buurmanitor.neighbour.nu)"
PER_MINUUT = 50
MARGE = dt.timedelta(seconds=30)


class ExactFout(Exception):
    pass


class OpnieuwKoppelen(ExactFout):
    """De toegang is ingetrokken of verlopen: Martijn moet opnieuw koppelen."""


class NietGekoppeld(ExactFout):
    pass


class Onzeker(ExactFout):
    """Een POST is verstuurd maar er kwam geen antwoord: misschien staat hij er, misschien niet. Eerst kijken."""


def ingesteld():
    return bool(config.EXACT_CLIENT_ID and config.EXACT_CLIENT_SECRET)


def terugadres():
    return f"https://{config.PORTAL_HOST}/exact/terug"


def auth_url(staat):
    return AUTH + "?" + urllib.parse.urlencode({"client_id": config.EXACT_CLIENT_ID, "redirect_uri": terugadres(),
                                                "response_type": "code", "state": staat, "force_login": "0"})


# ---------------------------------------------------------------- http

_AANROEPEN = collections.deque()
_TEMPO = threading.Lock()


def _wacht_op_beurt():
    """Niet meer dan PER_MINUUT aanroepen per minuut vanuit dit proces."""
    with _TEMPO:
        nu = time.monotonic()
        while _AANROEPEN and nu - _AANROEPEN[0] > 60:
            _AANROEPEN.popleft()
        if len(_AANROEPEN) >= PER_MINUUT:
            time.sleep(max(0.0, 60 - (nu - _AANROEPEN[0])) + 0.5)
            nu = time.monotonic()
            while _AANROEPEN and nu - _AANROEPEN[0] > 60:
                _AANROEPEN.popleft()
        _AANROEPEN.append(time.monotonic())


def _open(verzoek, timeout):
    """Aparte functie, zodat de tests hem kunnen vervangen."""
    with urllib.request.urlopen(verzoek, timeout=timeout) as r:
        return r.status, dict(r.headers), r.read()


def _http(url, data=None, headers=None, timeout=60, pogingen=3, json_data=None, methode=None):
    kop = {"User-Agent": AGENT, "Accept": "application/json", **(headers or {})}
    schrijven = json_data is not None
    if schrijven:
        data = json.dumps(json_data).encode()
        kop["Content-Type"] = "application/json"
    elif isinstance(data, dict):
        data = urllib.parse.urlencode(data).encode()
        kop["Content-Type"] = "application/x-www-form-urlencoded"
    for poging in range(pogingen):
        _wacht_op_beurt()
        try:
            _, _koppen, ruw = _open(urllib.request.Request(url, data=data, headers=kop, method=methode or ("POST" if data else "GET")), timeout)
            break
        except urllib.error.HTTPError as e:
            tekst = e.read()[:2000].decode("utf-8", "replace")
            if e.code == 429 and poging < pogingen - 1:
                reset = (e.headers or {}).get("X-RateLimit-Minutely-Reset") or (e.headers or {}).get("X-RateLimit-Reset")
                try:
                    wacht = max(1.0, min(65.0, int(reset) / 1000 - time.time()))
                except (TypeError, ValueError):
                    wacht = 30.0
                time.sleep(wacht)
                continue
            if e.code in (502, 503, 504) and not schrijven and poging < pogingen - 1:
                time.sleep(5 * (poging + 1))
                continue
            if e.code in (502, 503, 504) and schrijven:
                raise Onzeker(f"Exact gaf fout {e.code} tijdens het boeken; misschien staat de boeking er toch.") from e
            _fout(e.code, tekst)
        except (urllib.error.URLError, TimeoutError) as e:
            if schrijven:  # nooit blind opnieuw versturen: misschien is hij wel aangekomen
                raise Onzeker(f"Geen antwoord van Exact tijdens het boeken ({getattr(e, 'reason', e)}).") from e
            if poging < pogingen - 1:
                time.sleep(5 * (poging + 1))
                continue
            raise ExactFout(f"Exact is nu niet bereikbaar ({getattr(e, 'reason', e)}).") from e
    if not ruw:
        return {}
    try:
        return json.loads(ruw)
    except ValueError as e:
        raise ExactFout("Exact gaf een antwoord dat geen JSON is (onderhoud?).") from e


def _fout(code, tekst):
    try:
        j = json.loads(tekst)
    except ValueError:
        j = {}
    j = j if isinstance(j, dict) else {}
    oauth = str(j.get("error") or "") if not isinstance(j.get("error"), dict) else ""
    uitleg = (j.get("error", {}).get("message", {}).get("value") if isinstance(j.get("error"), dict)
              and isinstance(j["error"].get("message"), dict) else "") or j.get("error_description") or oauth or tekst[:200]
    if oauth == "invalid_client":
        raise ExactFout("Exact accepteert de client-ID of het client secret van Buurmanitor niet. Zet ze opnieuw met "
                        "bash ~/buurmanitor/app/deploy/administratie.sh en koppel daarna opnieuw.")
    if oauth == "invalid_grant" or code == 401:
        raise OpnieuwKoppelen("De toegang tot Exact is verlopen of ingetrokken. Klik op 'Koppelen met Exact'.")
    if code == 403:
        raise ExactFout(f"Exact weigert dit (403): {str(uitleg)[:200]}. Heeft de gekoppelde gebruiker de rechten?")
    if code == 429:
        raise ExactFout("De limiet van Exact (aanroepen per minuut of per dag) is bereikt. Later opnieuw.")
    raise ExactFout(f"Exact gaf fout {code}: {str(uitleg)[:200]}")


# ---------------------------------------------------------------- tokens

def code_inwisselen(code):
    j = _http(TOKEN, {"grant_type": "authorization_code", "code": code, "redirect_uri": terugadres(),
                      "client_id": config.EXACT_CLIENT_ID, "client_secret": config.EXACT_CLIENT_SECRET})
    return _tokens(j)


def _vernieuwen(refresh):
    j = _http(TOKEN, {"grant_type": "refresh_token", "refresh_token": refresh,
                      "client_id": config.EXACT_CLIENT_ID, "client_secret": config.EXACT_CLIENT_SECRET})
    return _tokens(j)


def _tokens(j):
    if not j.get("access_token") or not j.get("refresh_token"):
        raise ExactFout("Exact gaf geen tokens terug.")
    tot = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=int(j.get("expires_in") or 600))
    return {"toegang": j["access_token"], "refresh": j["refresh_token"], "tot": tot}


def bewaar(c, tokens, divisie=None, naam=None, gebruiker=None):
    c.execute("""INSERT INTO exact_koppeling (id, geheim, toegang, toegang_tot, divisie, divisie_naam, gebruiker, gekoppeld, fout)
                 VALUES (1, %s, %s, %s, %s, coalesce(%s, ''), coalesce(%s, ''), now(), NULL)
                 ON CONFLICT (id) DO UPDATE SET geheim = EXCLUDED.geheim, toegang = EXCLUDED.toegang,
                   toegang_tot = EXCLUDED.toegang_tot, divisie = coalesce(EXCLUDED.divisie, exact_koppeling.divisie),
                   divisie_naam = coalesce(nullif(EXCLUDED.divisie_naam, ''), exact_koppeling.divisie_naam),
                   gebruiker = coalesce(nullif(EXCLUDED.gebruiker, ''), exact_koppeling.gebruiker),
                   gekoppeld = CASE WHEN %s THEN now() ELSE exact_koppeling.gekoppeld END, fout = NULL""",
              (kluis.sluit(tokens["refresh"]), kluis.sluit(tokens["toegang"]), tokens["tot"], divisie, naam, gebruiker,
               divisie is not None))


def koppeling(c):
    return c.execute("SELECT * FROM exact_koppeling WHERE id = 1").fetchone()


def toegang(c):
    """Een geldig toegangstoken. Vernieuwt alleen als het (bijna) verlopen is, en dan in één proces tegelijk."""
    k = koppeling(c)
    if not k or not k["geheim"]:
        raise NietGekoppeld("Buurmanitor is nog niet gekoppeld met Exact.")
    nu = dt.datetime.now(dt.timezone.utc)
    if k["toegang"] and k["toegang_tot"] and k["toegang_tot"] - MARGE > nu:
        return kluis.open_(k["toegang"])
    c.execute("SELECT pg_advisory_lock(hashtext('buurmanitor:exact:token'))")
    try:
        k = koppeling(c)  # misschien heeft een ander proces net vernieuwd
        if k["toegang"] and k["toegang_tot"] and k["toegang_tot"] - MARGE > dt.datetime.now(dt.timezone.utc):
            return kluis.open_(k["toegang"])
        try:
            t = _vernieuwen(kluis.open_(k["geheim"]))
        except OpnieuwKoppelen as e:
            c.execute("UPDATE exact_koppeling SET fout = %s WHERE id = 1", (str(e),))
            raise
        bewaar(c, t)
        return t["toegang"]
    finally:
        c.execute("SELECT pg_advisory_unlock(hashtext('buurmanitor:exact:token'))")


# ---------------------------------------------------------------- lezen

def _url(pad, params=None):
    url = pad if pad.startswith("http") else API + pad
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params, safe="$,'", quote_via=urllib.parse.quote)
    return url


def lees(c, pad, params=None):
    """Eén GET. Geeft de inhoud van 'd' terug (een record of {'results': [...], '__next': ...})."""
    j = _http(_url(pad, params), headers={"Authorization": "Bearer " + toegang(c)})
    return j.get("d", j) if isinstance(j, dict) else j


def schrijf(c, pad, gegevens):
    """Eén POST (iets toevoegen). Geeft het nieuwe record terug. Bij 429 wacht hij en probeert opnieuw (dat verzoek is
    door Exact geweigerd, dus niet aangekomen); bij een netwerkfout of 5xx een Onzeker-fout."""
    j = _http(_url(pad), headers={"Authorization": "Bearer " + toegang(c)}, json_data=gegevens, timeout=90)
    return j.get("d", j) if isinstance(j, dict) else j


def aanvullen(c, pad, gegevens):
    """Eén PUT op een bestaand record (alleen gebruikt om lege velden van een relatie in te vullen, na akkoord)."""
    _http(_url(pad), headers={"Authorization": "Bearer " + toegang(c)}, json_data=gegevens, timeout=60, methode="PUT")


def download(c, url):
    """Een bestand van Exact (bijvoorbeeld een bijlage uit de digitale postbus) als bytes."""
    if not url.startswith(START + "/"):
        raise ExactFout("Dat is geen adres van Exact.")
    _wacht_op_beurt()
    try:
        _, _koppen, ruw = _open(urllib.request.Request(url, headers={"User-Agent": AGENT, "Authorization": "Bearer " + toegang(c)}), 120)
    except urllib.error.HTTPError as e:
        _fout(e.code, e.read()[:2000].decode("utf-8", "replace"))
    except (urllib.error.URLError, TimeoutError) as e:
        raise ExactFout(f"Exact is nu niet bereikbaar ({getattr(e, 'reason', e)}).") from e
    return ruw


def boeking_url(divisie_, entry_id):
    """Het scherm van een inkoop- of verkoopboeking in Exact (opent na inloggen de boeking zelf)."""
    return f"{START}/docs/FinInvoiceEntry.aspx?EntryID=%7B{str(entry_id).lower()}%7D&_Division_={int(divisie_)}"


def boeking_links(c, boekstukken, entries=None):
    """{boekstuknummer: url} voor boekstukken die Buurmanitor uit Exact kent (en entries: {nummer: entry_id})."""
    k = koppeling(c)
    if not k or not k["divisie"]:
        return {}
    nummers = sorted({int(n) for n in boekstukken if n and int(n) > 0})
    uit = {n: boeking_url(k["divisie"], e) for n, e in (entries or {}).items() if n and e}
    if nummers:
        for r in c.execute("SELECT DISTINCT ON (boekstuk) boekstuk, entry_id FROM exact_regels WHERE boekstuk = ANY(%s) AND entry_id IS NOT NULL",
                           (nummers,)):
            uit.setdefault(r["boekstuk"], boeking_url(k["divisie"], r["entry_id"]))
    return uit


def guid(waarde):
    """Een GUID voor een OData-filter, gecontroleerd (er komt nooit iets anders in de URL)."""
    w = str(waarde or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", w):
        raise ExactFout(f"Ongeldige verwijzing naar Exact: {w[:40]}")
    return f"guid'{w}'"


def tekst_filter(waarde):
    """Tekst in een OData-filter: enkele aanhalingstekens verdubbeld."""
    return "'" + str(waarde or "").replace("'", "''") + "'"


def alles(c, pad, params=None, maximum=200):
    """Alle records, door de pagina's heen (OData: d.results en d.__next, of een kale lijst)."""
    uit, url, pagina = [], _url(pad, params), 0
    while url and pagina < maximum:
        d = lees(c, url)
        if isinstance(d, dict) and "results" in d:
            uit.extend(d["results"])
            url = d.get("__next")
        elif isinstance(d, list):  # met $top geeft Exact een kale lijst, zonder 'results'
            uit.extend(d)
            url = None
        else:
            uit.append(d)
            url = None
        pagina += 1
    return uit


def divisie(c):
    k = koppeling(c)
    if not k or not k["divisie"]:
        raise NietGekoppeld("Er is nog geen administratie gekozen.")
    return k["divisie"]


def datum(waarde):
    """Exact geeft datums als '/Date(1735689600000)/'."""
    if not waarde:
        return None
    m = re.match(r"/Date\((-?\d+)", str(waarde))
    if m:
        return dt.datetime.fromtimestamp(int(m.group(1)) / 1000, dt.timezone.utc)
    try:
        return dt.datetime.fromisoformat(str(waarde).replace("Z", "+00:00"))
    except ValueError:
        return None
