"""Chooses which documents go with each application, and builds a dossier when the advert asks for one.

Rules
  1. The CV is always attached (the sender refuses to send without it).
  2. Every other document is attached ONLY when the advert asks for it. A bare
     advert gets the CV alone; no blanket transcripts, certificates or ID.
  3. Broad wording ("certificates", "supporting documents") gets a small,
     vacancy-relevant set rather than every file on disk.
  4. MSCE and national ID are attached only when explicitly named.
  5. If the advert mentions a "dossier", the chosen PDFs are merged into ONE
     PDF (cover page + contents list) and that single file is attached instead.
"""
from __future__ import annotations

import io
import logging
import re
from pathlib import Path

from app.config import Config

log = logging.getLogger("jobbot.attachments")

# kind -> phrases that, inside a "please send/attach..." sentence, mean this document is required.
# "certificates" (generic) means every certificate, handled separately below.
SPECIFIC = {
    "final_year_letter": ["confirmation letter", "letter of confirmation", "proof of enrolment", "proof of enrollment",
                          "final year confirmation", "letter from the university", "letter from mubas",
                          "proof of study", "proof of registration", "completion letter"],
    "msce": ["msce", "malawi school certificate", "secondary school certificate", "school certificate", "o-level",
             "o level", "jce"],
    "transcript": ["transcript", "transcripts", "academic record", "academic records", "results slip", "statement of results"],
    "spss": ["spss"],
    "quickbooks": ["quickbooks", "accounting software certificate"],
    "powerbi": ["power bi"],
    "award": ["award certificate", "lions", "leadership award"],
    "id": ["national id", "national identity", "identity card", "id card", "copy of id", "copy of your id",
           "identity document", "passport"],
}
# broad wording: means "relevant certificates", only inside a submission instruction
GENERIC_CERTS = ["certificates", "certified copies", "academic documents", "academic qualifications",
                 "testimonials", "supporting documents", "relevant documents",
                 "copies of your documents", "academic certificates"]
# a lone singular "certificate" counts only when the sentence does not already name a specific one (e.g. "MSCE certificate")
GENERIC_SINGULAR = ["certificate", "certified copy"]
SUBMIT = re.compile(r"attach|enclos|submit|send|forward|copies|copy of|certified|include|accompan|together with|"
                    r"supporting|must be|should be|required|applicants? (?:should|must)|application must|applications must", re.I)
# Stricter verb list for choosing attachments: "required qualifications and
# experience" describes the job, not documents to attach.
SUBMIT_DOC = re.compile(r"attach|enclos|submit|send|forward|copies|copy of|include|accompan|together with", re.I)
APPLY_SECTION = re.compile(
    r"how\s+to\s+app(?:ly|lication)|application\s+(?:instructions|procedure|process)|submission\s+instructions",
    re.IGNORECASE,
)

LABELS = {
    "cv": "curriculum vitae",
    "final_year_letter": "MUBAS confirmation letter",
    "msce": "MSCE certificate",
    "transcript": "academic transcript",
    "spss": "SPSS training certificate",
    "quickbooks": "QuickBooks training certificate",
    "powerbi": "Power BI certificate of completion",
    "award": "Lions District 412B award certificate",
    "id": "national ID",
    "other": "supporting document",
}


def kind_of(path: Path) -> str:
    n = path.name.lower()
    if "cv" in path.parts or re.search(r"(^|_)cv(_|\.)", n):
        return "cv"
    if "national_id" in n or "id_scan" in n or "id_copy" in n:
        return "id"
    for k, pat in (("final_year_letter", "final_year|confirmation"), ("msce", "msce"), ("transcript", "transcript"),
                   ("spss", "spss"), ("quickbooks", "quickbooks"), ("powerbi", "powerbi|power_bi"),
                   ("award", "award|lions")):
        if re.search(pat, n):
            return k
    return "other"


def _pat(phrases: list[str]) -> re.Pattern:
    return re.compile(r"(?<![a-z0-9])(?:%s)(?![a-z0-9])" % "|".join(re.escape(p) for p in phrases), re.I)


def _sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?;:])\s+|\n+", text or "") if s.strip()]


def _submission_text(text: str) -> str:
    """Prefer the 'How to apply' tail, where document requests actually live."""
    m = APPLY_SECTION.search(text or "")
    return (text or "")[m.start():] if m else (text or "")


def requested_kinds(text: str) -> tuple[set[str], bool]:
    """Returns (specific kinds the advert asks for, whether it asks for 'certificates' generally)."""
    specific: set[str] = set()
    generic = False
    gpat, spat = _pat(GENERIC_CERTS), _pat(GENERIC_SINGULAR)
    for s in _sentences(_submission_text(text)):
        if not SUBMIT_DOC.search(s):
            continue
        hit = False
        for k, phrases in SPECIFIC.items():
            if _pat(phrases).search(s):
                specific.add(k)
                hit = True
        if gpat.search(s) or (spat.search(s) and not hit):
            generic = True
    return specific, generic


def wants_dossier(text: str) -> bool:
    return bool(re.search(r"(?<![a-z])dossiers?(?![a-z])", text or "", re.I))


COVER_LETTER_RE = re.compile(
    r"(?<![a-z])(?:cover(?:ing)?\s+letter|application\s+letter|letter\s+of\s+application|"
    r"motivation\s+letter|personal\s+statement|letter\s+of\s+interest)(?![a-z])",
    re.IGNORECASE,
)


def wants_cover_letter(text: str) -> bool:
    return bool(COVER_LETTER_RE.search(text or ""))


def catalogue(cfg: Config) -> dict[str, list[Path]]:
    """All documents on disk, by kind. Paths are relative to the project root (what the sender expects)."""
    root = cfg.resolve("documents")
    out: dict[str, list[Path]] = {}
    files = []
    for sub in ("cv", "certificates", "id"):
        d = root / sub
        if d.exists():
            files += sorted(p for p in d.iterdir() if p.is_file() and p.suffix.lower() in {".pdf", ".jpg", ".jpeg", ".png"})
    cv = cfg.cv_pdf
    if cv.exists() and cv not in files:
        files.insert(0, cv)
    for p in files:
        out.setdefault(kind_of(p), []).append(p)
    return out


def rel(cfg: Config, p: Path) -> str:
    try:
        return str(p.relative_to(cfg.resolve("."))).replace("\\", "/")
    except ValueError:
        return str(p)


def choose(cfg: Config, listing: dict) -> dict:
    """Choose ONLY the documents the advert asks for, plus the mandatory CV.

    No blanket baseline: when an advert simply says "apply with CV", the CV is
    the only attachment. Specific requests (transcript, confirmation letter,
    MSCE, a named certificate, ID) are honoured. Generic "certificates" or
    "supporting documents" gets a small, role-relevant set. National ID and MSCE
    are never attached unless explicitly named.
    """
    text = " ".join(str(listing.get(k) or "") for k in ("title", "description", "instructions"))
    low = text.lower()
    cat = catalogue(cfg)
    specific, generic = requested_kinds(text)
    notes: list[str] = []

    chosen: list[Path] = list(cat.get("cv", []))
    if not chosen:
        notes.append("No CV file found on disk.")

    # Explicit document requests take precedence and are attached verbatim.
    if specific:
        for kind in sorted(specific, key=lambda x: list(LABELS).index(x) if x in LABELS else 99):
            if kind in cat:
                chosen.extend(p for p in cat[kind] if p not in chosen)
            else:
                notes.append(f"The advert asks for a {LABELS.get(kind, kind)} but none is on disk.")

    # Broad wording ("certificates", "academic documents") gets a small,
    # vacancy-relevant selection instead of every file on disk.
    if generic and not specific and re.search(
        r"academic documents|academic qualifications|academic certificates|testimonials", low
    ):
        for kind in ("transcript", "final_year_letter"):
            chosen.extend(p for p in cat.get(kind, []) if p not in chosen)
    elif generic:
        if re.search(r"procurement|account|bookkeep|finance|invoice|payable|cash|budget|supplier", low):
            priority = [
                ("quickbooks", r"account|bookkeep|finance|procurement|invoice|payable|cash|budget|supplier"),
                ("powerbi", r"power bi|dashboard|report|data|analysis|management information"),
                ("spss", r"data analys|research|survey|statistics|monitor|evaluation|quantitative"),
            ]
        else:
            priority = [
                ("spss", r"data analys|research|survey|statistics|monitor|evaluation|quantitative|kobo"),
                ("powerbi", r"power bi|dashboard|report|data|analysis|management information"),
                ("quickbooks", r"account|bookkeep|finance|invoice|payable|cash|budget"),
            ]
        selected_training = 0
        for kind, pattern in priority:
            if re.search(pattern, low) and kind in cat:
                for path in cat[kind]:
                    if path not in chosen:
                        chosen.append(path)
                        selected_training += 1
                if selected_training >= 2:
                    break
    # Remove duplicate paths and keep the CV first.
    chosen = list(dict.fromkeys(chosen))
    kinds_chosen = [kind_of(p) for p in chosen]
    return {
        "files": chosen,
        "kinds": kinds_chosen,
        "mode": "required" if specific or generic else "cv_only",
        "dossier": wants_dossier(text),
        "cover_letter": wants_cover_letter(text),
        "notes": notes,
    }


def _safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_")[:50] or "x"


def build_dossier(cfg: Config, profile: dict, listing: dict, files: list[Path], kinds: list[str]) -> tuple[Path | None, str]:
    """Merge PDFs (and JPG/PNG scans) into one PDF: cover page, contents, then the documents."""
    try:
        from pypdf import PdfReader, PdfWriter
    except ImportError:
        return None, "pypdf is not installed, so the dossier could not be built; documents attached separately."
    parts: list[tuple[str, list]] = []
    for p, k in zip(files, kinds):
        label = LABELS.get(k, p.stem.replace("_", " "))
        try:
            if p.suffix.lower() == ".pdf":
                parts.append((label, list(PdfReader(str(p)).pages)))
            else:
                from PIL import Image
                buf = io.BytesIO()
                Image.open(p).convert("RGB").save(buf, "PDF", resolution=150.0)
                buf.seek(0)
                parts.append((label, list(PdfReader(buf).pages)))
        except Exception as exc:
            return None, f"Could not merge {p.name} ({exc}); documents attached separately."
    out = PdfWriter()
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfgen import canvas
        cover = io.BytesIO()
        c = canvas.Canvas(cover, pagesize=A4)
        w, h = A4
        c.setFont("Helvetica-Bold", 26)
        c.drawCentredString(w / 2, h - 170, "APPLICATION DOSSIER")
        c.setFont("Helvetica-Bold", 18)
        c.drawCentredString(w / 2, h - 215, str(profile.get("full_name", "")))
        c.setFont("Helvetica", 13)
        y = h - 250
        for line in (f"Position: {listing.get('title', '')}"[:90],
                     f"Employer: {listing.get('employer')}"[:90] if listing.get("employer") else "",
                     f"{profile.get('phone', '')} | {profile.get('email', '')}"):
            if line:
                c.drawCentredString(w / 2, y, line)
                y -= 22
        c.setFont("Helvetica-Bold", 14)
        c.drawString(90, y - 30, "Contents")
        c.setFont("Helvetica", 12)
        y -= 58
        page = 2
        for label, pages in parts:
            c.drawString(90, y, label[:60])
            c.drawRightString(w - 90, y, f"page {page}")
            page += len(pages)
            y -= 20
        c.showPage()
        c.save()
        cover.seek(0)
        for pg in PdfReader(cover).pages:
            out.add_page(pg)
    except ImportError:
        log.warning("reportlab not installed: dossier built without a cover page")
    for _, pages in parts:
        for pg in pages:
            out.add_page(pg)
    folder = cfg.resolve("data/dossiers")
    folder.mkdir(parents=True, exist_ok=True)
    # the file name must contain "CV": the sender refuses anything without a CV in the attachment list
    path = folder / f"{_safe(str(profile.get('full_name', 'Applicant')))}_CV_Dossier_{_safe(str(listing.get('title', '')))}.pdf"
    with open(path, "wb") as fh:
        out.write(fh)
    return path, ""


def attach_sentence(kinds: list[str], dossier: bool) -> str:
    names = [LABELS.get(k, LABELS["other"]) for k in dict.fromkeys(kinds)]
    if dossier:
        return "Please find attached my application dossier, containing my " + _join(names) + "."
    return "Please find attached my " + _join(names) + "."


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]
