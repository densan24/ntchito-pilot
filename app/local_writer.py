"""Advert-aware cover letters with no API, no quota and no cooldown.

Every candidate fact comes from data/profile.json. The writer reads the advert
for the concrete tasks and tools it asks for, then answers with the matching
verified training, coursework or committee role. No external model is called,
so a rate-limited AI service can never delay or block a draft.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime
from typing import Any

from app.ai_signs import analyze as analyze_ai_signs
from app.scrapers.base import clean_job_title

# (key, advert pattern, short label used in prose)
REQUIREMENTS: list[tuple[str, str, str]] = [
    ("data_analysis", r"\b(?:data\s+analys\w*|statistic\w*|survey\w*|research|monitoring\s+and\s+evaluation|m\s*&\s*e|data\s+entry)\b", "data entry and analysis"),
    ("excel", r"\b(?:excel|spreadsheet\w*|record\s+keeping|records\s+management)\b", "spreadsheet and record keeping"),
    ("quickbooks", r"\b(?:quickbooks|bookkeep\w*|invoic\w*|ledger|reconcil\w*|accounts?\s+payable|financial\s+records?)\b", "financial records and bookkeeping"),
    ("powerbi", r"\b(?:power\s*bi|dashboard\w*|management\s+information|mis\b|data\s+visuali\w*|reporting|report\s+writing)\b", "reporting and dashboards"),
    ("kobo", r"\b(?:kobotoolbox|field\s+data|data\s+collection)\b", "field data collection"),
    ("banking", r"\b(?:bank\w*|credit|loans?|treasury|investment\w*|microfinance|mfi|sacco|financial\s+institution)\b", "banking and finance"),
    ("fundraising", r"\b(?:fundrais\w*|sponsor\w*|donor\w*|grants?|resource\s+mobilis\w*)\b", "fundraising and coordination"),
    ("leadership", r"\b(?:committee|events?|conference\w*|coordinat\w*|chair\w*|logistics|planning)\b", "committee and event coordination"),
    ("community", r"\b(?:community|stakeholder\w*|outreach|partnership\w*|liais\w*)\b", "working with committees and community groups"),
]


def _training(profile: dict[str, Any], token: str) -> dict[str, Any] | None:
    for item in profile.get("trainings") or []:
        if token in str(item.get("name", "")).lower():
            return item
    return None


def _experience(profile: dict[str, Any], token: str) -> dict[str, Any] | None:
    for item in profile.get("experience") or []:
        if token in f"{item.get('title', '')} {item.get('organisation', '')} {item.get('detail', '')}".lower():
            return item
    return None


FOCUS_PHRASES: dict[str, str] = {
    "data_analysis": "data entry and analysis",
    "excel": "Microsoft Excel and record keeping",
    "quickbooks": "bookkeeping and financial records",
    "powerbi": "reporting and dashboards",
    "kobo": "field data collection",
    "banking": "banking and finance",
    "fundraising": "fundraising and resource mobilisation",
    "leadership": "committee planning and coordination",
    "community": "committee and stakeholder coordination",
}


def _focus_label(key: str, hit: str) -> str:
    """Name the concrete requirement cleanly, keeping real tool names when quoted."""
    low = hit.lower()
    for tool, name in (
        ("quickbooks", "QuickBooks"),
        ("power bi", "Power BI"),
        ("spss", "SPSS"),
        ("kobotoolbox", "KoboToolbox"),
        ("excel", "Microsoft Excel"),
    ):
        if tool in low:
            return name
    return FOCUS_PHRASES.get(key, low.strip())


def advert_focus(text: str) -> list[tuple[str, str]]:
    """Pick up to two concrete requirements named in the advert."""
    found: list[tuple[str, str]] = []
    low = (text or "").lower()
    for key, pattern, _label in REQUIREMENTS:
        m = re.search(pattern, low)
        if m and key not in {k for k, _ in found}:
            found.append((key, _focus_label(key, m.group(0))))
    return found[:2]


def fact_for(key: str, profile: dict[str, Any]) -> str:
    """Return one plain sentence backed entirely by profile.json."""
    if key == "data_analysis":
        t = _training(profile, "spss")
        if t:
            return (
                f"I completed {t['name']} with {t['provider']} "
                f"({t['wording']})."
            )
    if key == "excel":
        t = _training(profile, "excel")
        if t:
            return f"I completed {t['name']} with {t['provider']} ({t['wording']})."
    if key == "quickbooks":
        t = _training(profile, "quickbooks")
        if t:
            return (
                f"I attended the {t['name']} with {t['provider']} on {t['date']} "
                f"({t['wording']}), alongside my Banking and Finance studies."
            )
    if key == "powerbi":
        t = _training(profile, "power bi")
        if t:
            return f"I completed {t['name']} through {t['provider']} ({t['wording']})."
    if key == "kobo":
        t = _training(profile, "kobotoolbox")
        if t:
            return f"I did {t['wording']} in {t['name']} ({t['date']})."
    if key == "banking":
        e = _experience(profile, "bankers career days")
        if e:
            return (
                "Through the MUBAS banking and finance student society, I helped "
                "organise a bankers career day with the Bankers Association of Malawi."
            )
        return "My degree is in Banking and Finance from MUBAS."
    if key == "fundraising":
        e = _experience(profile, "fundraising coordinator")
        if e:
            return f"I served as {e['title']} with the {e['organisation']} ({e['period']})."
    if key == "leadership":
        e = _experience(profile, "chairperson")
        if e:
            award = re.sub(r"^Won the\s+", "", e.get("detail", "").strip().rstrip("."))
            return (
                f"I was {e['title']} for the {e['organisation']} and won the {award}"
            )
    if key == "community":
        c = _experience(profile, "executive committee member")
        if c:
            return f"I sit on the executive committee of {c['organisation']} ({c['period']})."
    return ""


def fallback_facts(profile: dict[str, Any], hay: str) -> list[str]:
    """When no requirement matched, pick two relevant verified facts."""
    keys = ["quickbooks", "data_analysis", "powerbi", "excel", "kobo", "leadership"]
    if re.search(r"analys|research|survey|data|monitor|evaluat", hay):
        keys = ["data_analysis", "excel", "powerbi", "kobo", "quickbooks", "leadership"]
    elif re.search(r"fundrais|event|committee|coordinat", hay):
        keys = ["leadership", "fundraising", "community", "powerbi", "quickbooks"]
    out: list[str] = []
    for key in keys:
        sentence = fact_for(key, profile)
        if sentence and sentence not in out:
            out.append(sentence)
        if len(out) == 2:
            break
    if not out:
        out.append(f"My academic background is in {profile.get('degree', 'Banking and Finance')} at MUBAS.")
    return out


def compose_cover_letter(
    profile: dict[str, Any],
    listing: dict[str, Any],
    subject: str,
    attachment_sentence: str,
    references_sentence: str,
    study_status: str,
    role_name: str,
    today: str | None = None,
) -> str:
    """Build a specific, human-sounding one-page letter. No network calls."""
    p = profile
    title = clean_job_title(str(listing.get("title") or "advertised position"))
    employer = str(listing.get("employer") or "the organisation").strip().rstrip(".")
    employer_phrase = (
        "the " + employer
        if employer.lower().startswith(("ministry of", "department of", "government of", "office of"))
        else employer
    )
    location = str(listing.get("location") or "Malawi").strip()
    city = str(p.get("city") or "Malawi").strip()
    city = re.sub(r"\s*\(also based in\s+([^)]+)\)", r" and \1", city, flags=re.I)
    city = re.sub(r"\s+", " ", city)
    name = str(p.get("full_name") or "")
    phone = str(p.get("phone") or "")
    email = str(p.get("email") or p.get("application_email") or "")
    today = today or datetime.now().strftime("%d %B %Y")

    hay = " ".join(
        str(listing.get(k) or "") for k in ("title", "description", "instructions")
    )
    focus = advert_focus(hay)
    facts = [fact_for(key, p) for key, _ in focus]
    facts = [f.rstrip(" .") + "." for f in facts if f]
    if not facts:
        facts = fallback_facts(p, hay.lower())
    if len(facts) < 2:
        for sentence in fallback_facts(p, hay.lower()):
            sentence = sentence.rstrip(" .") + "."
            if sentence not in facts:
                facts.append(sentence)
            if len(facts) == 2:
                break

    # Deterministic variation by vacancy so two letters do not read identically.
    seed = int(hashlib.md5(f"{title}|{employer}".encode("utf-8")).hexdigest()[:8], 16)
    openers = (
        f"I am applying for the {role_name} position at {employer_phrase}. {study_status}",
        f"I would like to apply for the {role_name} role at {employer_phrase}. {study_status}",
        f"Please consider my application for the {role_name} position at {employer_phrase}. {study_status}",
    )
    connectors = (
        "Your advert mentions {focus}. {facts}",
        "The advert asks for {focus}. {facts}",
        "I noted the emphasis on {focus} in your advert. {facts}",
    )
    opening = openers[seed % len(openers)]
    if focus:
        label = _join_phrases([phrase for _, phrase in focus])
        body = connectors[(seed // 3) % len(connectors)].format(focus=label, facts=" ".join(facts[:2]))
    else:
        body = " ".join(facts[:2])

    lines = [
        name,
        city,
        "Malawi",
        f"{phone} | {email}",
        "",
        today,
        "",
        "The Human Resource Manager",
        employer,
        location,
        "",
        "Dear Sir/Madam,",
        "",
        subject,
        "",
        opening,
        "",
        body,
        "",
        f"I am based in {city} and can start {str(p.get('available_from', 'immediately')).lower()}. "
        f"{attachment_sentence} {references_sentence}",
        "",
        "Yours faithfully,",
        "",
        name,
        phone,
        email,
    ]
    text = "\n".join(lines)

    # Keep within the letter budget and the human-writing style bar.
    if len(text.split()) > 205:
        lines[17] = facts[0]
        text = "\n".join(lines)
    check = analyze_ai_signs(text)
    if not check.ok:
        # Plain fallback: role, study, one verified fact, attachments.
        lines[15] = openers[0]
        lines[17] = facts[0]
        text = "\n".join(lines)
    return text


def _join_phrases(items: list[str]) -> str:
    items = [x for x in items if x]
    if len(items) <= 1:
        return items[0] if items else "the duties in the advert"
    sep = ", " if any(" and " in x for x in items) else " and "
    return sep.join(items)
