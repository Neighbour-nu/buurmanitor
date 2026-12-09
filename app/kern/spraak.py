"""Spraak naar tekst: inspreken in plaats van typen, in alle drie de werkruimtes en in Telegram.

- uitschrijven(audio, mime) maakt er tekst van via OpenAI (gpt-4o-mini-transcribe) of, zonder OpenAI-sleutel, via
  Google Gemini (het nieuwste Flash-model dat de sleutel mag gebruiken, zie kern/gemini.py; de opname gaat als FLAC). De sleutels zijn dezelfde als voor de AI-beelden (ZEROHERO_OPENAI_API_KEY of ZEROHERO_GEMINI_API_KEY);
  een eigen OPENAI_API_KEY of GEMINI_API_KEY gaat voor. Zonder sleutel is spraak uit en verschijnt er geen knop.
- maak_router(controleer_herkomst) geeft de routes /spraak (opname erheen, tekst terug) en /spraak.js (de microfoonknop).
  Elke werkruimte neemt die router op met zijn eigen herkomstcontrole.
- De knop verschijnt bij elk tekstvak (textarea) en bij invoervelden met data-spraak. Met data-spraak="nee" niet.
  Eén klik: opnemen; nog een klik: stoppen, uitschrijven en de tekst invoegen waar de cursor stond.
- De opname wordt niet bewaard: alleen de tekst blijft over, in het veld.
"""
import base64
import io
import json
import os
import urllib.error
import urllib.request
import uuid

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import Response

from . import gemini

OPENAI_KEY = (os.environ.get("OPENAI_API_KEY") or os.environ.get("ZEROHERO_OPENAI_API_KEY") or "").strip()
GEMINI_KEY = (os.environ.get("GEMINI_API_KEY") or os.environ.get("ZEROHERO_GEMINI_API_KEY") or "").strip()
OPENAI_MODEL = os.environ.get("SPRAAK_MODEL_OPENAI", "gpt-4o-mini-transcribe")
GEMINI_MODEL = os.environ.get("SPRAAK_MODEL_GEMINI", "")  # leeg: het nieuwste dat Google aanbiedt
MAX_BYTES = 20 * 1024 * 1024  # ruim tien minuten spraak
EXTENSIE = {"audio/webm": "webm", "audio/ogg": "ogg", "audio/mp4": "mp4", "audio/m4a": "m4a", "audio/x-m4a": "m4a",
            "audio/mpeg": "mp3", "audio/wav": "wav", "audio/x-wav": "wav", "audio/aac": "aac", "video/webm": "webm"}
WOORDEN = ("Buurmanitor, ZEROHERO, Doellijn, keepersnieuws, Whaller, PRO Helmond, Notubiz, Clara, Bram, Iris, Noor, Vera, "
           "Jesse, woordvoerder, raadsvoorstel, commissievergadering")


class SpraakFout(Exception):
    pass


def beschikbaar():
    return "openai" if OPENAI_KEY else "google" if GEMINI_KEY else ""


def soort(mime):
    """Het basistype zonder codecs: 'audio/webm;codecs=opus' wordt 'audio/webm'. Pure functie."""
    return (mime or "").split(";")[0].strip().lower() or "audio/webm"


def _vraag(verzoek, timeout=120):
    try:
        with urllib.request.urlopen(verzoek, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            detail = (json.loads(e.read() or b"{}").get("error") or {}).get("message", "")
        except Exception:  # noqa: BLE001
            detail = ""
        raise SpraakFout(f"Uitschrijven gaf fout {e.code}. {detail[:200]}".strip()) from None
    except (urllib.error.URLError, TimeoutError) as e:
        raise SpraakFout(f"Uitschrijven niet bereikbaar: {e}") from None


def multipart(velden, bestand_veld, bestandsnaam, inhoud, mime):
    """Een multipart/form-data-lichaam (zonder extra pakketten). Geeft (body, content-type). Pure functie."""
    grens = uuid.uuid4().hex
    delen = []
    for k, v in velden.items():
        delen.append(f'--{grens}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    delen.append(f'--{grens}\r\nContent-Disposition: form-data; name="{bestand_veld}"; filename="{bestandsnaam}"\r\n'
                 f"Content-Type: {mime}\r\n\r\n".encode() + inhoud + b"\r\n")
    delen.append(f"--{grens}--\r\n".encode())
    return b"".join(delen), f"multipart/form-data; boundary={grens}"


def naar_flac(audio):
    """Opname (webm, mp4, ogg) omzetten naar FLAC, mono 16 kHz: dat leest Gemini zeker. Lukt het niet, dan None."""
    try:
        import av  # pylint: disable=import-outside-toplevel  (PyAV, met eigen ffmpeg)
        uit = io.BytesIO()
        with av.open(io.BytesIO(audio)) as bron, av.open(uit, "w", format="flac") as doel:
            stroom = doel.add_stream("flac", rate=16000, layout="mono")
            herbemonster = av.AudioResampler(format="s16", layout="mono", rate=16000)
            for frame in bron.decode(audio=0):
                for f in herbemonster.resample(frame):
                    for pakket in stroom.encode(f):
                        doel.mux(pakket)
            for f in herbemonster.resample(None):
                for pakket in stroom.encode(f):
                    doel.mux(pakket)
            for pakket in stroom.encode(None):
                doel.mux(pakket)
        return uit.getvalue() or None
    except Exception:  # noqa: BLE001  (geen PyAV of een vreemde opname: dan sturen we hem zoals hij is)
        return None


def uitschrijven(audio, mime="audio/webm"):
    """De gesproken tekst, in het Nederlands. SpraakFout als het niet lukt."""
    if not audio:
        raise SpraakFout("Er is niets opgenomen.")
    if len(audio) > MAX_BYTES:
        raise SpraakFout("De opname is te lang; spreek het in een paar stukken in.")
    mime = soort(mime)
    if OPENAI_KEY:
        body, ct = multipart({"model": OPENAI_MODEL, "language": "nl", "response_format": "json",
                              "prompt": f"Nederlands. Namen die vaak voorkomen: {WOORDEN}."},
                             "file", f"spraak.{EXTENSIE.get(mime, 'webm')}", audio, mime)
        j = _vraag(urllib.request.Request("https://api.openai.com/v1/audio/transcriptions", data=body,
                                          headers={"Content-Type": ct, "Authorization": f"Bearer {OPENAI_KEY}"}))
        return (j.get("text") or "").strip()
    if GEMINI_KEY:
        flac = naar_flac(audio) if mime not in ("audio/ogg", "audio/mpeg", "audio/wav", "audio/x-wav", "audio/aac", "audio/flac") else None
        vraag = {"contents": [{"parts": [
            {"text": "Schrijf letterlijk uit wat er in deze opname gezegd wordt, in het Nederlands, met leestekens. "
                     f"Geef alleen de tekst, zonder uitleg. Namen die vaak voorkomen: {WOORDEN}."},
            {"inline_data": {"mime_type": "audio/flac" if flac else mime, "data": base64.b64encode(flac or audio).decode()}}]}]}
        try:
            j, _model = gemini.aanroep(GEMINI_KEY, "tekst", vraag, voorkeur=GEMINI_MODEL, timeout=120)
        except gemini.GeminiFout as e:
            raise SpraakFout(f"Uitschrijven lukte niet: {e}") from None
        delen = ((j.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
        return " ".join(p.get("text", "") for p in delen).strip()
    raise SpraakFout("Spraak staat uit: er is geen sleutel voor OpenAI of Google Gemini.")


JS = r"""(function () {
  var AAN = __AAN__;
  if (!AAN || !window.MediaRecorder || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) return;
  var script = document.currentScript;
  var URL_ = (script && script.src ? script.src.replace(/\.js(\?.*)?$/, "") : "/spraak");
  var css = document.createElement("style");
  css.textContent = ".spraak-vak{position:relative;display:block}.spraak-vak>textarea{padding-right:44px}" +
    ".spraak-knop{position:absolute;right:6px;bottom:6px;width:32px;height:32px;border-radius:50%;border:1px solid #c9ced6;" +
    "background:#fff;color:#334;cursor:pointer;display:flex;align-items:center;justify-content:center;padding:0;line-height:1;z-index:2}" +
    ".spraak-knop:hover{border-color:#888}.spraak-knop.neemt-op{background:#d93025;border-color:#d93025;color:#fff;animation:spraakpuls 1.2s infinite}" +
    ".spraak-knop.bezig{opacity:.6;cursor:wait}.spraak-melding{position:absolute;right:44px;bottom:10px;font-size:12px;background:#fff;" +
    "padding:1px 6px;border-radius:4px;color:#555;z-index:2;max-width:70%}.spraak-inline{display:inline-flex;align-items:center;gap:6px;width:100%}" +
    ".spraak-inline>input{flex:1}.spraak-inline>.spraak-knop{position:static;flex:0 0 32px}.spraak-inline>.spraak-melding{position:static;background:none}" +
    "@keyframes spraakpuls{50%{box-shadow:0 0 0 6px rgba(217,48,37,.25)}}";
  document.head.appendChild(css);
  var MIC = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" ' +
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="2" width="6" height="12" rx="3"/>' +
    '<path d="M5 10v1a7 7 0 0 0 14 0v-1"/><path d="M12 18v4"/></svg>';
  var STOP = '<svg width="14" height="14" viewBox="0 0 24 24" aria-hidden="true"><rect x="5" y="5" width="14" height="14" rx="2" fill="currentColor"/></svg>';
  function invoegen(veld, tekst) {
    var a = veld.selectionStart, b = veld.selectionEnd, w = veld.value;
    if (a == null) { a = b = w.length; }
    var voor = w.slice(0, a), na = w.slice(b);
    var tussen = voor && !/\s$/.test(voor) ? " " : "";
    var nieuw = voor + tussen + tekst + (na && !/^\s/.test(na) ? " " : "") + na;
    if (veld.maxLength > 0 && nieuw.length > veld.maxLength) nieuw = nieuw.slice(0, veld.maxLength);
    veld.value = nieuw;
    var pos = Math.min((voor + tussen + tekst).length, nieuw.length);
    try { veld.setSelectionRange(pos, pos); } catch (e) {}
    veld.dispatchEvent(new Event("input", {bubbles: true}));
    veld.focus();
  }
  function knop(veld) {
    if (veld.dataset.spraakKlaar || veld.dataset.spraak === "nee" || veld.readOnly || veld.disabled) return;
    veld.dataset.spraakKlaar = "1";
    var vak = document.createElement("span");
    vak.className = veld.tagName === "TEXTAREA" ? "spraak-vak" : "spraak-inline";
    veld.parentNode.insertBefore(vak, veld);
    vak.appendChild(veld);
    var k = document.createElement("button");
    k.type = "button"; k.className = "spraak-knop"; k.innerHTML = MIC;
    k.title = "Inspreken: klik, praat, en klik nog een keer om te stoppen"; k.setAttribute("aria-label", "Inspreken");
    var m = document.createElement("span"); m.className = "spraak-melding"; m.hidden = true;
    vak.appendChild(m); vak.appendChild(k);
    var opname = null, stukken = [], stroom = null, klok = null, begin = 0;
    function zeg(t, blijf) { m.textContent = t; m.hidden = !t; if (t && !blijf) setTimeout(function () { if (m.textContent === t) m.hidden = true; }, 6000); }
    function klaar() { if (stroom) stroom.getTracks().forEach(function (t) { t.stop(); }); stroom = null; clearInterval(klok); }
    k.addEventListener("click", function () {
      if (k.classList.contains("bezig")) return;
      if (opname && opname.state === "recording") { opname.stop(); return; }
      navigator.mediaDevices.getUserMedia({audio: true}).then(function (s) {
        stroom = s; stukken = [];
        var type = ["audio/webm;codecs=opus", "audio/mp4", "audio/webm", "audio/ogg"].filter(function (t) {
          return MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(t); })[0];
        opname = type ? new MediaRecorder(s, {mimeType: type}) : new MediaRecorder(s);
        opname.ondataavailable = function (e) { if (e.data && e.data.size) stukken.push(e.data); };
        opname.onstop = function () {
          klaar(); k.classList.remove("neemt-op"); k.innerHTML = MIC; k.classList.add("bezig"); zeg("Uitschrijven...", true);
          var blob = new Blob(stukken, {type: opname.mimeType || "audio/webm"});
          var fd = new FormData(); fd.append("bestand", blob, "spraak");
          fetch(URL_, {method: "POST", body: fd, credentials: "same-origin"}).then(function (r) {
            return r.json().then(function (j) { if (!r.ok) throw new Error(j.detail || "Uitschrijven lukte niet"); return j; });
          }).then(function (j) {
            if (j.tekst) { invoegen(veld, j.tekst); zeg(""); } else { zeg("Ik verstond niets."); }
          }).catch(function (e) { zeg(e.message || "Uitschrijven lukte niet"); }).finally(function () { k.classList.remove("bezig"); });
        };
        opname.start(); begin = Date.now();
        k.classList.add("neemt-op"); k.innerHTML = STOP; k.title = "Stoppen en uitschrijven";
        zeg("Opnemen... 0:00", true);
        klok = setInterval(function () { var s2 = Math.round((Date.now() - begin) / 1000);
          zeg("Opnemen... " + Math.floor(s2 / 60) + ":" + ("0" + s2 % 60).slice(-2), true);
          if (s2 >= 600) opname.stop(); }, 500);
      }).catch(function () { zeg("Geen toegang tot de microfoon. Sta die toe in je browser."); });
    });
  }
  function alles(wortel) {
    (wortel || document).querySelectorAll("textarea, input[data-spraak]:not([data-spraak=nee])").forEach(knop);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", function () { alles(); }); else alles();
  document.addEventListener("htmx:afterSwap", function (e) { alles(e.target); });
})();
"""


def js(aan=None):
    return JS.replace("__AAN__", "true" if (beschikbaar() if aan is None else aan) else "false")


def maak_router(controleer_herkomst):
    router = APIRouter()

    def herkomst(request: Request):  # met type, zodat FastAPI weet dat het om het verzoek gaat
        controleer_herkomst(request)

    @router.get("/spraak.js")
    def spraak_js():
        return Response(js(), media_type="text/javascript", headers={"Cache-Control": "private, max-age=300"})

    @router.post("/spraak", dependencies=[Depends(herkomst)])
    async def spraak(bestand: UploadFile = File(...)):  # noqa: B008
        audio = await bestand.read(MAX_BYTES + 1)
        try:
            return {"tekst": uitschrijven(audio, bestand.content_type or "audio/webm")}
        except SpraakFout as e:
            raise HTTPException(400, str(e)) from None

    return router
