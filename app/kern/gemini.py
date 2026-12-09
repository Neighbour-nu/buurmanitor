"""Het juiste Gemini-model kiezen, ook als Google oude modellen afsluit.

Google zet oudere modellen na een tijd uit, of laat alleen nog bestaande gebruikers toe ("no longer available to new
users"). Een vast modelnaam in de code gaat dan stuk. Daarom vraagt Buurmanitor bij Google op welke modellen deze
sleutel kan gebruiken, en kiest daaruit het nieuwste passende model:
- soort 'tekst': een Flash-model voor tekst en geluid (zoals uitschrijven van spraak);
- soort 'beeld': een Flash-beeldmodel (zoals 'Nano Banana') voor AI-beelden.
Een eigen keuze via een omgevingsvariabele gaat voor. Weigert Google een model, dan probeert aanroep() het volgende.
De lijst wordt een halve dag onthouden.
"""
import json
import re
import time
import urllib.error
import urllib.request

BASIS = "https://generativelanguage.googleapis.com/v1beta"
BEWAAR = 12 * 3600
_lijst = {}      # sleutel -> (tijd, [modelnamen])
_kapot = set()   # modellen die Google in deze sessie weigerde
UITGESLOTEN = ("tts", "live", "audio", "embedding", "aqa", "thinking", "computer", "robotics", "omni", "nano", "learnlm", "gemma")


class GeminiFout(Exception):
    def __init__(self, bericht, code=0):
        super().__init__(bericht)
        self.code = code


def versie(naam):
    """'gemini-3.8-flash' -> (3, 8). Pure functie."""
    m = re.match(r"gemini-(\d+)(?:\.(\d+))?", naam)
    return (int(m.group(1)), int(m.group(2) or 0)) if m else (0, 0)


def rangorde(namen, soort):
    """De bruikbare modellen voor deze soort, beste eerst. Pure functie.
    Nieuwste versie eerst; bij gelijke versie stabiel voor preview, en voor tekst de gewone Flash voor Flash-Lite."""
    uit = []
    for n in namen:
        n = n.removeprefix("models/")
        if not n.startswith("gemini-") or "flash" not in n or any(w in n for w in UITGESLOTEN):
            continue
        beeld = "image" in n
        if (soort == "beeld") != beeld:
            continue
        if re.search(r"-\d{3}$|-\d{2}-\d{2,4}$|exp", n):  # vaste tussenversies en experimenten
            continue
        uit.append(n)
    return sorted(uit, key=lambda n: (versie(n), "preview" not in n, "lite" not in n), reverse=True)


def modellen(sleutel):
    """Alle modelnamen die deze sleutel met generateContent kan gebruiken."""
    nu = time.time()
    if sleutel in _lijst and nu - _lijst[sleutel][0] < BEWAAR:
        return _lijst[sleutel][1]
    namen, token = [], ""
    for _ in range(5):
        url = f"{BASIS}/models?pageSize=1000" + (f"&pageToken={token}" if token else "")
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"x-goog-api-key": sleutel}), timeout=20) as r:
                j = json.loads(r.read() or b"{}")
        except (urllib.error.URLError, TimeoutError, ValueError):
            break
        namen += [m["name"] for m in j.get("models", []) if "generateContent" in (m.get("supportedGenerationMethods") or [])]
        token = j.get("nextPageToken") or ""
        if not token:
            break
    if namen:
        _lijst[sleutel] = (nu, namen)
    return namen


def kandidaten(sleutel, soort, voorkeur=""):
    """De modellen om te proberen, in volgorde: eigen keuze, dan het nieuwste wat Google aanbiedt."""
    lijst = ([voorkeur] if voorkeur else []) + rangorde(modellen(sleutel), soort)
    gezien, uit = set(), []
    for n in lijst:
        if n and n not in gezien and n not in _kapot:
            gezien.add(n)
            uit.append(n)
    if not uit:
        uit = [{"tekst": "gemini-3.8-flash", "beeld": "gemini-3.1-flash-image-preview"}[soort]]  # als de lijst niet lukt
    return uit[:4]


def _post(url, body, sleutel, timeout):
    verzoek = urllib.request.Request(url, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "x-goog-api-key": sleutel})
    try:
        with urllib.request.urlopen(verzoek, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            detail = (json.loads(e.read() or b"{}").get("error") or {}).get("message", "")
        except Exception:  # noqa: BLE001
            detail = ""
        raise GeminiFout(f"Google Gemini gaf fout {e.code}. {detail[:200]}".strip(), e.code) from None
    except (urllib.error.URLError, TimeoutError) as e:
        raise GeminiFout(f"Google Gemini niet bereikbaar: {e}") from None


def model_weg(fout):
    """Zegt de fout dat dit model niet (meer) te gebruiken is? Dan proberen we het volgende. Pure functie."""
    t = str(fout).lower()
    if getattr(fout, "code", 0) in (404, 410) or "no longer available" in t:
        return True
    return "model" in t and any(w in t for w in ("not found", "deprecated", "is not available", "not supported for generatecontent"))


def aanroep(sleutel, soort, body, voorkeur="", timeout=180):
    """generateContent met het beste beschikbare model. Geeft (antwoord, gebruikt model)."""
    laatste = None
    for model in kandidaten(sleutel, soort, voorkeur):
        try:
            return _post(f"{BASIS}/models/{model}:generateContent", body, sleutel, timeout), model
        except GeminiFout as e:
            if not model_weg(e):
                raise
            _kapot.add(model)
            laatste = e
    raise laatste or GeminiFout("Geen bruikbaar Gemini-model gevonden.")
