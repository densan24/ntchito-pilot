"""Short email + separate, vacancy-specific cover letter writer.

The email body is deliberately brief (maximum 125 words / 3 paragraphs).
The actual application letter is generated as a separate one-page PDF and
included in the attachment list. Only facts in data/profile.json may be used.
"""
from __future__ import annotations

import html
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from app import attachments
from app.ai_signs import analyze as analyze_ai_signs
from app.config import Config
from app.scrapers.base import clean_job_title

log = logging.getLogger("jobbot.writer")

ANTHROPIC_VERSION = "2023-06-01"
REF_RE = re.compile(r"\b(?:REF|REFERENCE|VACANCY REF|JOB REF)\.?\s*:?\s*([A-Z0-9/\-]{3,25})")
MAX_EMAIL_WORDS = 125
MAX_EMAIL_PARAGRAPHS = 3
MAX_COVER_LETTER_WORDS = 210


@dataclass
class Letter:
    subject: str
    body: str  # short email body; persisted as applications.body_text
    attachments: list[str] = field(default_factory=list)
    compliance_notes: list[str] = field(default_factory=list)
    engine: str = "template"
    cover_letter_body: str = ""
    cover_letter_pdf: str = ""


class Writer:
    def __init__(self, cfg: Config, profile: dict[str, Any], style_samples: list[str] | None = None):
        self.cfg = cfg
        self.profile = profile
        self.style_samples = style_samples or []
        self._attached_kinds: list[str] = ["cv"]
        self._dossier = False
        self._wants_cover_letter = False

    def lead_referee(self) -> dict[str, Any] | None:
        want = str(self.cfg.get("letter.lead_referee", "")).lower().strip()
        if not want:
            return None
        for referee in self.profile.get("referees") or []:
            if want in str(referee.get("name", "")).lower():
                return referee
        return None

    def study_status(self) -> str:
        custom = str(self.profile.get("study_status") or "").strip().rstrip(".")
        if custom:
            return custom + "."
        degree = self.profile.get("degree") or "Bachelor of Commerce (Banking and Finance)"
        university = self.profile.get("university") or "MUBAS"
        grad = self.profile.get("graduation_date") or "2026"
        return f"I am a final-year {degree} student at {university}, completing my studies in {grad}."

    def references_sentence(self) -> str:
        # Keep referee details on the CV; do not expose one referee selectively in every application.
        return "Further references are listed in my curriculum vitae."

    def safe_profile(self) -> dict[str, Any]:
        # The model may only use candidate facts already in the evidence bank.
        return dict(self.profile)

    @staticmethod
    def _join(items: list[str]) -> str:
        items = [x.strip().rstrip(".") for x in items if x and x.strip()]
        if not items:
            return ""
        if len(items) == 1:
            return items[0]
        return ", ".join(items[:-1]) + " and " + items[-1]

    def subject_for(self, listing: dict[str, Any]) -> str:
        instructions = f"{listing.get('instructions') or ''} {listing.get('description') or ''}"
        quoted = re.search(r'subject line[^"\']{0,40}["\']([^"\']{4,90})["\']', instructions, re.IGNORECASE)
        if quoted:
            return clean_job_title(quoted.group(1).strip())
        title = clean_job_title(str(listing.get("title", "")))
        base = f"APPLICATION FOR THE POSITION OF {title.upper()}"
        ref = REF_RE.search(instructions)
        return f"{base} - REF: {ref.group(1).upper()}" if ref else base

    def attachments_for(self, listing: dict[str, Any]) -> tuple[list[str], list[str]]:
        selection = attachments.choose(self.cfg, listing)
        files, kinds, notes = selection["files"], selection["kinds"], list(selection["notes"])
        self._attached_kinds = kinds
        self._dossier = False
        self._wants_cover_letter = bool(selection.get("cover_letter", False))
        if selection["dossier"] and files:
            dossier, note = attachments.build_dossier(self.cfg, self.profile, listing, files, kinds)
            if note:
                notes.append(note)
            if dossier:
                files, self._dossier = [dossier], True
                notes.append(f"Dossier built from {len(kinds)} document(s): {dossier.name}")
        return [attachments.rel(self.cfg, p) for p in files], notes

    def attachment_sentence(self) -> str:
        """Describe only the documents actually attached to this application."""
        if self._dossier:
            sentence = attachments.attach_sentence(self._attached_kinds, True)
            if self._wants_cover_letter:
                sentence = sentence.rstrip(".") + " and a separate cover letter."
            return sentence
        names = [
            attachments.LABELS.get(k, attachments.LABELS["other"])
            for k in dict.fromkeys(self._attached_kinds)
        ]
        if self._wants_cover_letter:
            names.append("cover letter")
        return "Please find attached my " + attachments._join(names) + "."

    @staticmethod
    def role_name(listing: dict[str, Any]) -> str:
        """Job title for prose, without a trailing employer repeated in the sentence."""
        title = clean_job_title(str(listing.get("title") or "advertised position"))
        employer = str(listing.get("employer") or "").strip().lower()
        if employer and employer != "unknown employer":
            parts = re.split(r"\s*[|–—-]\s*", title)
            while len(parts) > 1 and employer in parts[-1].lower():
                parts.pop()
            title = " | ".join(parts).strip() or title
        return title

    def evidence_for(self, listing: dict[str, Any], limit: int = 3) -> list[str]:
        hay = f"{listing.get('title', '')} {listing.get('description', '')}".lower()
        out: list[str] = []

        def add(value: str) -> None:
            if value and value not in out:
                out.append(value)

        # Select only evidence relevant to the vacancy. Prioritise the most
        # job-specific proof first so the email does not pick a weaker second point.
        trainings = list(self.profile.get("trainings", []) or [])
        priority = (
            ["quickbooks", "power bi", "microsoft excel", "spss", "kobotoolbox"]
            if re.search(r"account|bookkeep|finance|procurement|invoice|payable|cash|budget|supplier", hay)
            else ["spss", "kobotoolbox", "power bi", "microsoft excel", "quickbooks"]
        )
        trainings.sort(key=lambda item: next(
            (i for i, token in enumerate(priority) if token in str(item.get("name", "")).lower()),
            len(priority),
        ))
        for training in trainings:
            name = str(training.get("name", ""))
            low = name.lower()
            wording = str(training.get("wording", "")).strip()
            if "quickbooks" in low and re.search(r"account|bookkeep|finance|procurement|invoice|payable|cash|record", hay):
                add(f"the QuickBooks course with {training.get('provider')} (certificate of attendance)")
            elif "microsoft excel" in low and re.search(r"excel|spreadsheet|data entry|record|report|finance|procurement|account", hay):
                add(f"Microsoft Excel data-entry training through {training.get('provider')} (completion)")
            elif "spss" in low and re.search(r"data analys|research|survey|statistics|monitor|evaluation|report", hay):
                add(f"SPSS research and data-analysis training with {training.get('provider')} (certificate of participation)")
            elif "power bi" in low and re.search(r"power bi|dashboard|report|data|analysis|management information", hay):
                add(f"Power BI training through {training.get('provider')} (completion)")
            elif "kob o" in low or "kobotoolbox" in low:
                if re.search(r"kobo|data collection|field data|survey|monitor", hay):
                    add("self-study in General Data Collection with KoboToolbox")

        if re.search(r"bank|finance|account|treasury|credit|procurement|purchas|invoice|supplier", hay):
            add("coursework in Banking and Finance at MUBAS")

        for item in self.profile.get("experience", []) or []:
            title = str(item.get("title", ""))
            org = str(item.get("organisation", ""))
            period = str(item.get("period", ""))
            if re.search(r"fundrais|sponsor|event|committee|stakeholder|team|leader|coordinat|administr", hay) and re.search(
                r"chairperson|committee|coordinator|coordinating", title, re.I
            ):
                add(f"{title} with {org} ({period})")
                break
            if re.search(r"bank|customer|client|career day", hay) and "Students' Society of Banking and Finance" in org:
                add("involvement in organising Bankers Career Days with the Bankers Association of Malawi")
                break

        if not out:
            degree = self.profile.get("degree") or "Banking and Finance"
            add(f"my academic background in {degree}")
        return out[:limit]

    def _email_evidence(self, listing: dict[str, Any]) -> list[str]:
        chosen = self.evidence_for(listing, limit=2)
        compact: list[str] = []
        for item in chosen:
            low = item.lower()
            if "quickbooks" in low:
                label = "QuickBooks training"
            elif "excel" in low:
                label = "Microsoft Excel training"
            elif "spss" in low:
                label = "SPSS training"
            elif "power bi" in low:
                label = "Power BI training"
            elif "kobotoolbox" in low:
                label = "KoboToolbox data-collection self-study"
            elif "coursework" in low or "academic background" in low:
                label = "my Banking and Finance background"
            elif "chairperson" in low or "committee" in low or "coordinator" in low:
                label = "committee leadership and coordination"
            elif "bankers career" in low:
                label = "Banking and Finance student-society involvement"
            else:
                label = item
            if label not in compact:
                compact.append(label)
        return compact

    def email_body(self, listing: dict[str, Any]) -> str:
        title = self.role_name(listing)
        employer = str(listing.get("employer") or "").strip().rstrip(".")
        if employer and employer.lower() != "unknown employer":
            prefix = "at the " if employer.lower().startswith(("ministry of", "department of", "government of", "office of")) else "at "
            employer_part = f" {prefix}{employer}"
        else:
            employer_part = ""
        degree_status = str(self.profile.get("study_status") or "").strip().rstrip(".")
        if not degree_status:
            degree_status = f"I am a {self.profile.get('degree', 'Banking and Finance')} graduate"
        else:
            degree_status = degree_status[0].upper() + degree_status[1:]
        first = (
            f"Dear Hiring Manager,\n"
            f"I am applying for the {title} position{employer_part}. {degree_status}."
        )
        evidence = self._email_evidence(listing)
        evidence_text = self._join(evidence) if evidence else "my Banking and Finance background"
        second = (
            f"My relevant preparation includes {evidence_text}. "
            f"{self.attachment_sentence()}"
        )
        name = str(self.profile.get("full_name") or "").strip()
        phone = str(self.profile.get("phone") or "").strip()
        email = str(self.profile.get("email") or self.profile.get("application_email") or "").strip()
        contact = " | ".join(x for x in (phone, email) if x)
        third = f"Kind regards,\n{name}" + (f"\n{contact}" if contact else "")
        return "\n\n".join((first, second, third)).strip()

    def template_cover_letter(self, listing: dict[str, Any]) -> str:
        """Advert-aware local letter. Grounded in profile.json, no API or cooldown."""
        from app import local_writer
        return local_writer.compose_cover_letter(
            profile=self.profile,
            listing=listing,
            subject=self.subject_for(listing),
            attachment_sentence=self.attachment_sentence(),
            references_sentence=self.references_sentence(),
            study_status=self.study_status(),
            role_name=self.role_name(listing),
        )

    def claude_letter(self, listing: dict[str, Any], subject: str) -> str:
        style = "\n\n---\n\n".join(self.style_samples)[:2500] or "(no sample letters on file)"
        evidence = self.evidence_for(listing, limit=3)
        attachments_note = self.attachment_sentence()
        title = self.role_name(listing)
        prompt = (
            "Write a concise, natural, one-page Malawian job application cover letter. "
            "This is a PDF attachment, NOT the email body. Write it as Daniel Mikwala, "
            "a BCom (Banking and Finance) graduand at MUBAS awaiting graduation.\n\n"
            f"STYLE EXAMPLE (for voice and layout only, not facts):\n{style}\n\n"
            f"VERIFIED CANDIDATE PROFILE (only source of candidate facts):\n{json.dumps(self.safe_profile(), ensure_ascii=False)[:6500]}\n\n"
            f"VACANCY: {title} at {listing.get('employer')}, {listing.get('location')}.\n"
            f"SUBJECT: {subject}\n"
            f"RELEVANT EVIDENCE TO PRIORITISE: {json.dumps(evidence, ensure_ascii=False)}\n"
            f"ADVERT: {str(listing.get('description') or '')[:4500]}\n"
            f"APPLICATION INSTRUCTIONS: {str(listing.get('instructions') or '')[:1500]}\n"
            f"DOCUMENTS ACTUALLY ATTACHED: {attachments_note}\n\n"
            "Rules:\n"
            "- 150-190 words in the letter body; absolute maximum 210 words overall.\n"
            "- Use 2 or 3 short, specific paragraphs. No generic 'I am writing to express my interest'.\n"
            "- Pick out 1-2 concrete requirements from the advert and answer them with the candidate's "
            "actual coursework, training or leadership roles from the profile. Quote or name the real task "
            "or tool rather than writing vague claims about 'fit' or 'mission'.\n"
            "- Mention the role, employer, the candidate's actual study status, and no more than 2-3 matching evidence points.\n"
            "- Training must be described accurately using the exact wording in the profile (attendance, participation, completion, or self-study).\n"
            "- Never invent procurement experience, employment, PPDA knowledge, supplier evaluation, tendering or qualifications.\n"
            "- Do not name a referee; say references are listed in the CV.\n"
            f"- Mention attachments only as follows: {attachments_note}\n"
            "- Include the date, addressee, subject, salutation and a concise sign-off with the candidate's name and contacts.\n"
            "- Write like a real Malawian graduate applying for this job, not like a chatbot or a brochure.\n"
            "- Use plain verbs and simple 'is'/'has'/'I completed' sentences. Vary sentence length and punctuation.\n"
            "- Avoid AI-writing tells: 'Additionally', 'delve', 'showcase', 'crucial', 'pivotal', "
            "'underscore', 'fostering', 'robust', 'meticulous', 'valuable', 'landscape', 'tapestry'; "
            "'serves as', 'boasts', 'features'; 'not only ... but also', 'rather than', neat triples, "
            "'aligns with your mission', 'contributes to', 'is a testament to', 'I hope this helps', "
            "em dashes, boldface, headings, bullets, emojis, curly quotes, '[placeholders]' and summaries.\n"
            "- Output the letter only, plain text, no markdown or commentary."
        )
        from app.llm import generate
        generated = generate(self.cfg, prompt, max_tokens=900).strip()
        words = len(generated.split())
        if words < 100 or words > MAX_COVER_LETTER_WORDS:
            raise ValueError(f"Cover letter length is {words} words; expected 100-{MAX_COVER_LETTER_WORDS}")
        style_check = analyze_ai_signs(generated)
        if not style_check.ok:
            raise ValueError(
                f"AI-writing style check failed (score {style_check.score}): "
                + "; ".join(style_check.findings[:3])
            )
        return generated

    def _write_cover_letter_pdf(self, listing: dict[str, Any], body: str) -> Path:
        """Render the letter in Times New Roman 12 pt with 1.5 line spacing.

        Matches the CV's typeface (Times New Roman, bold headings, plain body)
        at the requested 12 pt / 1.5 spacing (18 pt leading).
        """
        try:
            from reportlab.lib import colors
            from reportlab.lib.enums import TA_LEFT
            from reportlab.lib.pagesizes import A4
            from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
            from reportlab.lib.units import mm
            from reportlab.pdfbase import pdfmetrics
            from reportlab.pdfbase.ttfonts import TTFont
            from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
            from xml.sax.saxutils import escape
        except ImportError as exc:
            raise RuntimeError("reportlab is required to create the cover-letter PDF; install requirements.txt") from exc

        # Prefer real Times New Roman (Windows) for visual parity with the CV; fall back to
        # common Linux serif fonts so the same code works on an always-on VM.
        regular, bold = "Times-Roman", "Times-Bold"
        candidates = [
            ("TimesNewRoman", [
                Path("C:/Windows/Fonts/times.ttf"),
                Path("/usr/share/fonts/truetype/msttcorefonts/Times_New_Roman.ttf"),
                Path("/usr/share/fonts/truetype/msttcorefonts/times.ttf"),
                Path("/usr/share/fonts/truetype/liberation2/LiberationSerif-Regular.ttf"),
                Path("/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf"),
                Path("/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf"),
            ]),
            ("TimesNewRoman-Bold", [
                Path("C:/Windows/Fonts/timesbd.ttf"),
                Path("/usr/share/fonts/truetype/msttcorefonts/Times_New_Roman_Bold.ttf"),
                Path("/usr/share/fonts/truetype/msttcorefonts/timesbd.ttf"),
                Path("/usr/share/fonts/truetype/liberation2/LiberationSerif-Bold.ttf"),
                Path("/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf"),
                Path("/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf"),
            ]),
        ]
        for face, paths in candidates:
            for font_path in paths:
                if not font_path.exists():
                    continue
                try:
                    pdfmetrics.registerFont(TTFont(face, str(font_path)))
                    if "Bold" in face:
                        bold = face
                    else:
                        regular = face
                    break
                except Exception as exc:
                    log.warning("could not register %s (%s); trying next font", font_path.name, exc)

        folder = self.cfg.resolve("data/cover_letters")
        folder.mkdir(parents=True, exist_ok=True)

        def safe(value: str) -> str:
            return re.sub(r"[^A-Za-z0-9]+", "_", value).strip("_")[:36] or "Job"

        filename = f"{safe(str(self.profile.get('full_name', 'Applicant')))}_Cover_Letter_{safe(str(listing.get('title', 'Application')))}_{safe(str(listing.get('employer', 'Employer')))}.pdf"
        path = folder / filename

        styles = getSampleStyleSheet()
        body_style = ParagraphStyle(
            "LetterBody", parent=styles["BodyText"], fontName=regular,
            fontSize=12, leading=18, spaceAfter=9, alignment=TA_LEFT,
            textColor=colors.black,
        )
        name_style = ParagraphStyle(
            "LetterName", parent=body_style, fontName=bold,
            fontSize=12, leading=18, spaceAfter=2,
        )
        subject_style = ParagraphStyle(
            "LetterSubject", parent=body_style, fontName=bold,
            fontSize=12, leading=18, spaceBefore=4, spaceAfter=9,
        )
        story = []
        lines = body.splitlines()
        for index, line in enumerate(lines):
            stripped = line.strip()
            if not stripped:
                story.append(Spacer(1, 3 * mm))
                continue
            style = name_style if index == 0 else (subject_style if stripped.upper().startswith(("APPLICATION FOR THE POSITION", "REF:")) else body_style)
            story.append(Paragraph(escape(stripped), style))
        doc = SimpleDocTemplate(
            str(path), pagesize=A4, rightMargin=20 * mm, leftMargin=20 * mm,
            topMargin=16 * mm, bottomMargin=16 * mm,
            title=f"Cover Letter - {clean_job_title(str(listing.get('title', '')))}",
            author=str(self.profile.get("full_name") or "Applicant"),
        )
        doc.build(story)
        return path

    def audit(self, letter: Letter) -> list[str]:
        problems: list[str] = []
        email_words = len(letter.body.split())
        email_paragraphs = [p for p in re.split(r"\n\s*\n", letter.body.strip()) if p.strip()]
        cover_words = len(letter.cover_letter_body.split())
        if email_words > MAX_EMAIL_WORDS:
            problems.append(f"email is {email_words} words; maximum is {MAX_EMAIL_WORDS}")
        if len(email_paragraphs) > MAX_EMAIL_PARAGRAPHS:
            problems.append(f"email has {len(email_paragraphs)} paragraphs; maximum is {MAX_EMAIL_PARAGRAPHS}")
        if cover_words > MAX_COVER_LETTER_WORDS:
            problems.append(f"cover letter is {cover_words} words; maximum is {MAX_COVER_LETTER_WORDS}")
        if self._wants_cover_letter and not letter.cover_letter_body.strip():
            problems.append("advert asks for a cover letter but the text is missing")
        haystack = json.dumps(self.profile, ensure_ascii=False).lower()
        all_text = (letter.body + "\n" + letter.cover_letter_body).lower()
        forbidden = [
            ("certified in", "training wording must remain accurate"),
            ("advanced certificate", "training wording must remain accurate"),
            ("years of professional experience", "no paid professional experience is on record"),
            ("i hold a master", "no master's degree is on record"),
            ("acca", "no ACCA membership is on record"),
            ("cpa", "no CPA qualification is on record"),
            ("cfa", "no CFA qualification is on record"),
            ("driving licence", "no driving licence is on record"),
        ]
        for phrase, why in forbidden:
            # Short acronyms must match whole words so an employer like "CFAO"
            # does not get mistaken for a CFA qualification claim.
            hit = (
                re.search(rf"(?<![a-z]){re.escape(phrase)}(?![a-z])", all_text)
                if len(phrase) <= 5 else phrase in all_text
            )
            if hit:
                problems.append(f"contains '{phrase}' — {why}")
        for token in re.findall(r"[A-Z][A-Za-z&'.\- ]{4,40}(?:Award|Convention|Club|Bank|Society|School|University)", letter.cover_letter_body):
            if token.lower() not in haystack:
                problems.append(f"mentions '{token.strip()}' which is not in profile.json")
        if not letter.attachments or not any("cv" in item.lower() for item in letter.attachments):
            problems.append("no CV in the attachment list")
        if self._wants_cover_letter and not any(
            "cover_letter" in item.lower() and item.lower().endswith(".pdf") for item in letter.attachments
        ):
            problems.append("no cover-letter PDF in the attachment list")
        if letter.cover_letter_pdf and not self.cfg.resolve(letter.cover_letter_pdf).exists():
            problems.append("cover-letter PDF file does not exist")
        for label, text in (("email body", letter.body), ("cover letter", letter.cover_letter_body)):
            style = analyze_ai_signs(text)
            if not style.ok:
                problems.append(
                    f"{label} shows AI-writing tells (score {style.score}): "
                    + "; ".join(style.findings[:3])
                )
        return list(dict.fromkeys(problems))

    def compose(self, listing: dict[str, Any]) -> Letter:
        subject = self.subject_for(listing)
        files, notes = self.attachments_for(listing)
        engine_setting = str(self.cfg.get("matching.engine", "auto")).lower()
        use_model = engine_setting in ("auto", "claude", "arena", "gemini") and bool(self.cfg.llm_key)
        cover_body = ""
        cover_rel = ""
        engine = "local"
        if self._wants_cover_letter:
            if use_model:
                try:
                    cover_body = self.claude_letter(listing, subject)
                    engine = self.cfg.llm_provider
                except Exception as exc:
                    log.warning("AI cover-letter generation failed (%s); using the local advert-aware writer", exc)
                    notes.append(f"AI cover-letter fallback: {type(exc).__name__}")
            if not cover_body:
                cover_body = self.template_cover_letter(listing)
                engine = "local"
            cover_rel = attachments.rel(self.cfg, self._write_cover_letter_pdf(listing, cover_body))
        else:
            notes.append("Cover letter not attached (advert does not ask for one)")

        all_attachments = list(files)
        if cover_rel:
            all_attachments.append(cover_rel)

        letter = Letter(
            subject=subject,
            body=self.email_body(listing),
            attachments=all_attachments,
            compliance_notes=notes,
            engine=engine,
            cover_letter_body=cover_body,
            cover_letter_pdf=cover_rel,
        )
        problems = self.audit(letter)
        if problems and engine not in ("local", "template") and self._wants_cover_letter:
            log.warning("AI cover letter failed audit (%s); using local advert-aware writer", problems)
            letter.cover_letter_body = self.template_cover_letter(listing)
            letter.engine = "local (audit fallback)"
            letter.cover_letter_pdf = attachments.rel(self.cfg, self._write_cover_letter_pdf(listing, letter.cover_letter_body))
            letter.attachments = list(files) + [letter.cover_letter_pdf]
            letter.compliance_notes.extend(problems)
            problems = self.audit(letter)
        if problems:
            letter.compliance_notes.extend(problems)
            raise ValueError("Application draft failed quality checks: " + "; ".join(problems))
        return letter

    # Backward-compatible method name for older scripts; now returns the cover letter.
    def template_letter(self, listing: dict[str, Any]) -> str:
        return self.template_cover_letter(listing)


def load_style_samples(cfg: Config) -> list[str]:
    folder = cfg.resolve("documents/sample_letters")
    samples: list[str] = []
    if folder.exists():
        for path in sorted(folder.glob("*")):
            if path.suffix.lower() in {".txt", ".md", ".docx"} and path.is_file():
                if path.suffix.lower() == ".docx":
                    try:
                        import docx  # type: ignore
                        samples.append("\n".join(p.text for p in docx.Document(str(path)).paragraphs if p.text.strip()))
                    except Exception as exc:
                        log.warning("could not read %s: %s", path.name, exc)
                else:
                    samples.append(path.read_text(encoding="utf-8", errors="replace"))
    return samples


if __name__ == "__main__":
    from app.config import load_config
    from app.database import Database
    import json

    cfg = load_config()
    profile = json.loads(cfg.profile_json.read_text(encoding="utf-8"))
    writer = Writer(cfg, profile, load_style_samples(cfg))
    rows = Database(cfg.db_path).listings_by_status(("matched", "queued", "new"), limit=3)
    if not rows:
        rows = [{
            "title": "Procurement Technical Assistant",
            "employer": "Ministry of Health and Sanitation",
            "location": "Lilongwe",
            "description": "Procurement support, supplier records, purchase orders, invoices, accounting, Excel and reporting.",
            "instructions": "Apply by email with CV and certificates.",
            "apply_target": "recruitment@health.gov.mw",
            "apply_method": "email",
        }]
    for row in rows:
        draft = writer.compose(row)
        print(f"\n{row.get('title')} | {row.get('employer')} | {draft.engine}")
        print(f"EMAIL: {len(draft.body.split())} words / {len([p for p in draft.body.split(chr(10)+chr(10)) if p.strip()])} paragraphs")
        print(f"COVER LETTER: {len(draft.cover_letter_body.split())} words")
        print("ATTACHMENTS:")
        for item in draft.attachments:
            print(" -", item)
        print("\nEMAIL BODY\n" + draft.body)
        print("\nCOVER LETTER\n" + draft.cover_letter_body)
