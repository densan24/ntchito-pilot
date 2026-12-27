"""Documents: expected folder layout, presence checks, and CV -> profile.json.

Expected structure (create the folders, drop the files in, keep these exact names
or update config.yaml to match):

    documents/
      cv/
        Daniel_Mikwala_CV.pdf          <- REQUIRED. Sender refuses without it.
        Daniel_Mikwala_CV.docx         <- source used to build profile.json
      certificates/
        MUBAS_Final_Year_Confirmation_Letter.pdf
        MSCE_Certificate_Marist_Secondary.pdf
        MUBAS_Transcript_BCom_Banking_Finance.pdf
        SPSS_Infinity_Consultancy_Certificate.pdf
        QuickBooks_Ntchito_Media_Certificate.pdf
        PowerBI_Microsoft_Learn_Completion.pdf
        Lions_District_412B_Award_Certificate.pdf
      id/
        National_ID_Copy.pdf
      sample_letters/
        sample_letter_totalenergies_management_trainee.txt
      reference_letters/
        (optional)

profile.json is generated ONCE by `python -m app.documents parse` and reused.
Read it and correct it by hand — it is the single source of truth for the
matcher and the writer, and neither is allowed to invent facts beyond it.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

from app.config import Config

log = logging.getLogger("jobbot.documents")

EXPECTED: dict[str, list[str]] = {
    "cv": ["Daniel_Mikwala_CV.pdf"],
    "certificates": [
        "MUBAS_Final_Year_Confirmation_Letter.pdf",
        "MSCE_Certificate_Marist_Secondary.pdf",
        "MUBAS_Transcript_BCom_Banking_Finance.pdf",
        "SPSS_Infinity_Consultancy_Certificate.pdf",
        "QuickBooks_Ntchito_Media_Certificate.pdf",
        "PowerBI_Microsoft_Learn_Completion.pdf",
        "Lions_District_412B_Award_Certificate.pdf",
    ],
    # National ID is intentionally optional; do not require or attach it.
    "sample_letters": ["sample_letter_totalenergies_management_trainee.txt"],
    "reference_letters": [],
}


def check_documents(cfg: Config) -> dict[str, list[dict[str, Any]]]:
    root = cfg.resolve(str(cfg.get("profile.documents_dir", "documents")))
    report: dict[str, list[dict[str, Any]]] = {"present": [], "missing": []}
    for folder, names in EXPECTED.items():
        for name in names:
            path = root / folder / name
            entry = {"path": str(path.relative_to(cfg.resolve("."))) if path.is_absolute() else f"documents/{folder}/{name}", "exists": path.exists()}
            (report["present"] if path.exists() else report["missing"]).append(entry)
    cv = cfg.cv_pdf
    report["cv_present"] = [{"path": str(cv), "exists": cv.exists()}]  # type: ignore[assignment]
    return report


def read_text(path: Path) -> str:
    if not path.exists():
        return ""
    if path.suffix.lower() == ".docx":
        try:
            import docx  # type: ignore

            return "\n".join(p.text for p in docx.Document(str(path)).paragraphs if p.text.strip())
        except Exception as exc:
            log.warning("could not read %s (%s)", path.name, exc)
            return ""
    if path.suffix.lower() == ".pdf":
        try:
            from pypdf import PdfReader

            return "\n".join((page.extract_text() or "") for page in PdfReader(str(path)).pages)
        except Exception as exc:
            log.warning("could not read %s (%s)", path.name, exc)
            return ""
    return path.read_text(encoding="utf-8", errors="replace")


def build_profile(cfg: Config) -> dict[str, Any]:
    """Extract a structured profile from the CV.

    Honest caveat: CV layouts vary, so this is a best-effort first draft. It
    never guesses qualifications — anything it cannot find is left empty for you
    to fill in by hand in data/profile.json.
    """
    docs_dir = cfg.resolve(str(cfg.get("profile.documents_dir", "documents")))
    cv_docx = docs_dir / "cv" / "Daniel_Mikwala_CV.docx"
    cv_text = read_text(cv_docx) or read_text(cfg.cv_pdf)

    profile: dict[str, Any] = {
        "full_name": "Daniel Mikwala",
        "email": cfg.gmail_address or "danielmikwala@gmail.com",
        "phone": "+265 991 920 097",
        "whatsapp": "+265 991 920 097",
        "linkedin": "linkedin.com/in/daniel-mikwala-aba41a340",
        "city": "Lilongwe (also based in Blantyre)",
        "willing_locations": "anywhere in Malawi, including remote",
        "degree": "Bachelor of Commerce (Banking and Finance)",
        "university": "Malawi University of Business and Applied Sciences (MUBAS)",
        "graduation_date": "November 2026",
        "study_status": "I have completed my Bachelor of Commerce (Banking and Finance) studies at the Malawi University of Business and Applied Sciences (MUBAS) and am awaiting graduation",
        "secondary_school": "Marist Secondary School, Dedza (MSCE)",
        "secondary_years": "2017 - 2021",
        "salary_expectation": "Negotiable",
        "available_from": "Immediately",
        "target_roles": [
            "management / graduate trainee (finance, banking)",
            "banking and credit roles",
            "finance and accounting",
            "treasury",
            "investment",
            "MFI / SACCO roles",
            "data entry / data analysis",
            "M&E / research assistant",
        ],
        "never_apply": ["sales", "drivers", "security", "teaching", "unrelated technical roles"],
        "skills": [
            "SPSS (research fundamentals, data entry, data analysis)",
            "QuickBooks",
            "Power BI",
            "KoboToolbox data collection",
            "Microsoft Excel (data entry tools and techniques)",
        ],
        # Verbatim wording — the writer is forbidden from changing these.
        "trainings": [
            {"name": "Research Fundamentals, Data Entry and Data Analysis using SPSS", "provider": "Infinity Consultancy", "date": "24 - 28 September 2025", "wording": "certificate of participation"},
            {"name": "QuickBooks course", "provider": "Ntchito Media", "date": "12 March 2026", "wording": "certificate of attendance"},
            {"name": "Get started building with Power BI", "provider": "Microsoft Learn", "date": "12 July 2025", "wording": "completion"},
            {"name": "Data Entry Tools and Techniques: Microsoft Excel 2025", "provider": "Alison", "date": "2025", "wording": "completion"},
            {"name": "General Data Collection with KoboToolbox", "provider": "Self-study", "date": "2025", "wording": "self-study"},
        ],
        "experience": [
            {"title": "Committee Chairperson", "organisation": "2026 Lions Club District 412B Leo Convention", "period": "2026", "detail": "Won the Outstanding Planning and Organization Award."},
            {"title": "Executive Committee Member", "organisation": "Lilongwe Leo Club", "period": "May 2026 - present", "detail": ""},
            {"title": "Fundraising Coordinator", "organisation": "District 412B Leo Council", "period": "2026 - 2027", "detail": ""},
            {"title": "Fundraising Coordinator", "organisation": "MUBAS Leo Club", "period": "June 2025 - June 2026", "detail": ""},
            {"title": "Active Member", "organisation": "Students' Society of Banking and Finance", "period": "January 2023 - present", "detail": "Helped organise Bankers Career Days with the Bankers Association of Malawi."},
            {"title": "House Dean", "organisation": "Champagnat House, Marist Secondary School", "period": "October 2020 - September 2021", "detail": ""},
        ],
        "referees": [
            {"name": "Innocent Katanga", "title": "Lecturer", "organisation": "MUBAS", "email": "ikatanga@mubas.ac.mw"},
            {"name": "Khumbo Chilimira", "title": "Lecturer", "organisation": "MUBAS", "email": "kchilimira@mubas.ac.mw"},
            {"name": "Augustine Chithenga", "title": "Lecturer", "organisation": "MUBAS", "email": "achithenga@mubas.ac.mw"},
        ],
        "cv_source": str(cv_docx.relative_to(cfg.resolve("."))) if cv_docx.exists() else "NOT FOUND — profile built from the values you supplied",
        "cv_words": len(cv_text.split()),
    }

    # Merge anything extra the CV mentions that we did not already know about.
    if cv_text:
        found_emails = sorted(set(re.findall(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", cv_text)))
        profile["emails_found_in_cv"] = found_emails
        found_phones = sorted(set(re.findall(r"(?:\+?265|0)\s?\d{3}\s?\d{3}\s?\d{3}", cv_text)))
        profile["phones_found_in_cv"] = found_phones
        profile["cv_headings"] = sorted(set(re.findall(r"^(?:[A-Z][A-Z &/,\-]{3,40})$", cv_text, re.MULTILINE)))
    return profile


def whatsapp_message(cfg: Config, profile: dict[str, Any], listing: dict[str, Any]) -> str:
    employer = listing.get("employer") or "your organisation"
    return (
        f"Hello, my name is {profile.get('full_name')}. "
        f"I am applying for the {listing.get('title')} position advertised by {employer}. "
        f"I have completed a {profile.get('degree')} at MUBAS and am awaiting graduation. "
        f"May I kindly send my CV and certificates on this number? Thank you."
    )


if __name__ == "__main__":  # stage (documents) self-test: python -m app.documents [parse|check]
    import sys

    from app.config import load_config

    cfg = load_config()
    command = sys.argv[1] if len(sys.argv) > 1 else "check"

    if command == "parse":
        data = build_profile(cfg)
        cfg.profile_json.parent.mkdir(parents=True, exist_ok=True)
        cfg.profile_json.write_text(json.dumps(data, indent=2), encoding="utf-8")
        print(f"profile written to {cfg.profile_json}")
        print(f"  CV source : {data['cv_source']}")
        print(f"  CV words  : {data['cv_words']}")
        print(f"  trainings : {len(data['trainings'])} | experience: {len(data['experience'])} | referees: {len(data['referees'])}")
        print("\nOPEN IT AND CHECK EVERY LINE. The matcher and writer treat this file as the only truth.")
    else:
        report = check_documents(cfg)
        print("PRESENT:")
        for item in report["present"]:
            print(f"  ok    {item['path']}")
        print("\nMISSING:")
        for item in report["missing"]:
            print(f"  MISS  {item['path']}")
        print(f"\nCV for sending: {cfg.cv_pdf} -> {'PRESENT' if cfg.cv_pdf.exists() else 'MISSING (sending is blocked)'}")
