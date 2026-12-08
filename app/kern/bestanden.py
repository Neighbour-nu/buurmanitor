"""Tekst uit bestanden halen: Word, PDF, Excel, PowerPoint, csv, e-mail en platte tekst. Gedeeld door de kennisbank
(Politiek) en Noor (taken uit een bestand). Oude formaten (.doc, .xls, .ppt) en gescande PDF's zonder tekstlaag
leveren geen tekst op; de aanroeper meldt dat.
"""
import email
import email.policy
import io
import os

LEESBAAR = (".md", ".markdown", ".txt", ".docx", ".pdf", ".xlsx", ".pptx", ".csv", ".eml")
NIET_LEESBAAR_MELDEN = (".doc", ".xls", ".ppt", ".odt", ".pages", ".rtf")


def _decodeer(inhoud):
    for codering in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return inhoud.decode(codering)
        except UnicodeDecodeError:
            continue
    return ""


def tekst_uit(naam, inhoud):
    """De tekst uit een bestand, of "" als het formaat niet leesbaar is."""
    ext = os.path.splitext((naam or "").lower())[1]
    if ext in (".md", ".markdown", ".txt", ".csv"):
        return _decodeer(inhoud)
    if ext == ".docx":
        import docx  # pylint: disable=import-outside-toplevel  (python-docx)
        d = docx.Document(io.BytesIO(inhoud))
        delen = [p.text for p in d.paragraphs]
        for t in d.tables:
            for rij in t.rows:
                delen.append(" | ".join(c.text.strip() for c in rij.cells))
        return "\n".join(delen)
    if ext == ".pdf":
        from pypdf import PdfReader  # pylint: disable=import-outside-toplevel
        lezer = PdfReader(io.BytesIO(inhoud))
        return "\n\n".join(f"[pagina {i}]\n" + (p.extract_text() or "") for i, p in enumerate(lezer.pages, 1))
    if ext == ".xlsx":
        from openpyxl import load_workbook  # pylint: disable=import-outside-toplevel
        wb = load_workbook(io.BytesIO(inhoud), read_only=True, data_only=True)
        delen = []
        for blad in wb.worksheets:
            delen.append(f"[blad {blad.title}]")
            for i, rij in enumerate(blad.iter_rows(values_only=True)):
                if i >= 5000:
                    delen.append("[afgekapt na 5000 rijen]")
                    break
                cellen = [str(c).strip() for c in rij if c is not None and str(c).strip()]
                if cellen:
                    delen.append(" | ".join(cellen))
        return "\n".join(delen)
    if ext == ".pptx":
        from pptx import Presentation  # pylint: disable=import-outside-toplevel
        delen = []
        for i, dia in enumerate(Presentation(io.BytesIO(inhoud)).slides, 1):
            delen.append(f"[dia {i}]")
            for vorm in dia.shapes:
                if vorm.has_text_frame and vorm.text_frame.text.strip():
                    delen.append(vorm.text_frame.text)
        return "\n".join(delen)
    if ext == ".eml":
        m = email.message_from_bytes(inhoud, policy=email.policy.default)
        kop = "\n".join(f"{k}: {m[k]}" for k in ("From", "To", "Date", "Subject") if m[k])
        deel = m.get_body(preferencelist=("plain", "html"))
        return kop + "\n\n" + (deel.get_content() if deel else "")
    return ""


def heeft_tekst(tekst):
    """Staat er meer in dan alleen paginakoppen (een gescande PDF zonder tekstlaag)? Pure functie."""
    import re  # pylint: disable=import-outside-toplevel
    return len(re.sub(r"\[(pagina|blad|dia) [^\]]*\]|\s", "", tekst or "")) >= 20
