"""Matcher — filters and scores listings against your CV.

Two engines:
  * claude     — POST /v1/messages with your profile + the listing, asking for a
                 strict JSON verdict {score, reason}. Used when ANTHROPIC_API_KEY
                 is present (matching.engine = auto|claude).
  * heuristic  — deterministic keyword/penalty scoring, identical in spirit to the
                 dashboard scorer. Used when there is no key, and always used as a
                 sanity floor so a bad Claude response can never push a scam
                 listing into the queue.

The filter runs BEFORE scoring: expired, un-meetable deadlines, never-apply
categories and scam signals never reach the model.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

from app.config import Config

log = logging.getLogger("jobbot.matcher")

ANTHROPIC_VERSION = "2023-06-01"

ROLE_KEYWORDS: list[tuple[int, tuple[str, ...]]] = [
        (34, ("graduate trainee", "management trainee", "trainee", "internship", "intern", "attachment")),
    (30, ("credit", "credit analyst", "loan appraisal", "portfolio", "underwriting", "recoveries")),
    (28, ("treasury", "investment analyst", "money market", "forex", "custodian")),
    (27, ("finance officer", "assistant accountant", "financial", "finance", "bursar", "accounts", "accounting")),
    (25, ("banking", "bank officer", "teller", "branch", "relationship officer", "bank")),
    (20, ("audit", "internal audit", "compliance", "risk", "aml", "kyc")),
    (18, ("microfinance", "mfi", "sacco", "village bank", "savings")),
    (20, ("monitoring and evaluation", "m&e", "research assistant", "data collection", "enumerator", "survey")),
    (18, ("data entry", "data analysis", "data analyst", "data clerk")),
    (12, ("spss", "kobocollect", "kobotoolbox", "quickbooks", "power bi", "excel")),
]


@dataclass
class ScoreResult:
    score: int
    reason: str
    engine: str
    hits: list[str] = field(default_factory=list)


@dataclass
class FilterResult:
    keep: bool
    status: str = "new"
    reason: str | None = None




def _scam_flags(listing: dict[str, Any]) -> list[str]:
    """Return normalized scam flags from either decoded lists or DB JSON text."""
    value = listing.get("scam_flags")
    if not value:
        return []
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (TypeError, ValueError):
            # Legacy plain-text flag, not a serialized list.
            return [value] if value.strip() and value.strip() != "[]" else []
        value = decoded
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    return [str(value)] if value else []


class Matcher:
    def __init__(self, cfg: Config, profile: dict[str, Any]):
        self.cfg = cfg
        self.profile = profile

    # ---------------------------------------------------------------- filter
    def filter(self, listing: dict[str, Any]) -> FilterResult:
        flags = _scam_flags(listing)
        if flags:
            return FilterResult(False, "flagged", f"Needs manual scam review: {'; '.join(flags)}")

        deadline = listing.get("deadline")
        if deadline:
            try:
                dl = datetime.fromisoformat(str(deadline))
                if dl.tzinfo is None:
                    dl = dl.replace(tzinfo=timezone.utc)
            except ValueError:
                dl = None
            if dl is not None:
                if dl < datetime.now(timezone.utc):
                    return FilterResult(False, "expired", "Deadline has passed")
                min_days = int(self.cfg.get("matching.min_deadline_days", 2))
                if dl < datetime.now(timezone.utc) + timedelta(days=min_days):
                    return FilterResult(False, "skipped", f"Fewer than {min_days} days to the deadline")

               # Apply role exclusions to the job title, not incidental mentions
        # buried in the full job description.
        title = str(listing.get("title", "")).lower()

        for term in self.cfg.get("safety.never_apply_terms", []) or []:
            term = str(term).lower().strip()
            if term and re.search(
                rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])",
                title
            ):
                return FilterResult(False, "skipped", f"Never-apply role: {term}")

        for term in self.profile.get("never_apply", []) or []:
            term = str(term).lower().strip()
            if term and re.search(
                rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])",
                title
            ):
                return FilterResult(False, "skipped", f"Never-apply role: {term}")

        hay = f"{title} {listing.get('description', '')}".lower()
        years = re.search(
            r"(\d{1,2})\s*(?:\+|\s*plus|\s*to\s*\d+)?\s*years?[^.]{0,40}experience",
            hay,
        )
        if years and int(years.group(1)) >= 3 and not re.search(
            r"(added advantage|preferred but not|graduates will be considered|entry level|no experience)",
            hay,
        ):
            return FilterResult(
                False,
                "skipped",
                f"Requires {years.group(1)}+ years of experience",
            )

        return FilterResult(True, "ok", "Passed filters")
    # ----------------------------------------------------------------- score
    def score(self, listing: dict[str, Any]) -> ScoreResult:
        base = self.heuristic_score(listing)
        engine = str(self.cfg.get("matching.engine", "auto"))
        use_claude = engine in ("auto", "claude", "arena", "gemini") and bool(self.cfg.llm_key)
        if not use_claude:
            return base
        try:
            verdict = self.claude_score(listing)
        except Exception as exc:
            log.warning("Claude scoring failed (%s) — using heuristic score", exc)
            return base
        # Safety floor: never let the model outrank an obvious exclusion.
        if base.score < 25 and verdict.score > 55:
            log.warning("Claude score %d vs heuristic %d for %r — keeping the lower score", verdict.score, base.score, listing.get("title"))
            verdict.score = min(verdict.score, base.score + 15)
            verdict.reason += " (capped by the local exclusion check)"
        verdict.engine = self.cfg.llm_provider
        return verdict

    def heuristic_score(self, listing: dict[str, Any]) -> ScoreResult:
        hay = (
            f"{listing.get('title','')} {listing.get('employer','')} "
            f"{listing.get('location','')} {listing.get('description','')}"
        ).lower()
        score = 25
        hits: list[str] = []
        for weight, terms in ROLE_KEYWORDS:
            # Word boundaries: a plain substring match made "Pentecost
            # Intern-ational Christian Centre" score as an internship.
            hit = next((t for t in terms if re.search(rf"(^|[^a-z0-9]){re.escape(t)}([^a-z0-9]|$)", hay)), None)
            if hit:
                score += weight
                hits.append(hit)
                break
        if re.search(r"(internship|trainee|graduate programme|attachment)", hay):
            score += 10
        if re.search(r"(added advantage|preferred but not|graduates will be considered|entry level|no experience)", hay):
            score += 8
        if re.search(r"(degree|bachelor)[^.]{0,90}(banking|finance|accounting|commerce|economics)", hay):
            score += 8
            hits.append("degree field matches")
        if "lilongwe" in hay or "blantyre" in hay:
            score += 4
        if re.search(r"(remote|anywhere in malawi|home based|home-based)", hay):
            score += 3
        for skill in self.profile.get("skills", []) or []:
            token = str(skill).lower().split("(")[0].strip().split()[0]
            if len(token) > 3 and re.search(rf"(^|[^a-z0-9]){re.escape(token)}([^a-z0-9]|$)", hay):
                score += 6
                hits.append(f"skill:{token}")
                break
        years = re.search(r"(\d{1,2})\s*years?[^.]{0,40}experience", hay)
        if years:
            score -= 40 if int(years.group(1)) >= 3 else 12
            hits.append(f"experience:{years.group(1)}y")
        else:
            score += 6
            hits.append("no experience requirement")
        if _scam_flags(listing):
            score -= 60
        score = max(0, min(100, round(score)))
        threshold = int(self.cfg.get("matching.score_threshold", 62))
        if score >= threshold:
            reason = f"Relevant to your targets via {', '.join(hits[:2]) or 'finance keywords'}."
        elif score >= 40:
            reason = f"Partial fit ({', '.join(hits[:2]) or 'weak keyword overlap'}) but below the {threshold} threshold."
        else:
            reason = f"Weak fit ({', '.join(hits[:1]) or 'no target keywords matched'})."
        return ScoreResult(score=score, reason=reason, engine="heuristic-v1", hits=hits)

    def claude_score(self, listing: dict[str, Any]) -> ScoreResult:
        prompt = (
            "You are scoring a Malawian job advert for one specific candidate.\n\n"
            f"CANDIDATE PROFILE (JSON, the only facts you may use):\n{json.dumps(self.profile, indent=2)[:6000]}\n\n"
            f"JOB ADVERT:\nTitle: {listing.get('title')}\nEmployer: {listing.get('employer')}\n"
            f"Location: {listing.get('location')}\nDeadline: {listing.get('deadline')}\n"
            f"How to apply: {listing.get('apply_method')} {listing.get('apply_target') or ''}\n"
            f"Description: {str(listing.get('description'))[:6000]}\n\n"
            "Return ONLY a JSON object: {\"score\": <int 0-100>, \"reason\": \"<one line, max 140 chars>\"}.\n"
            "Rules: internships and graduate trainee programmes count when related or close to banking, "
            "finance, accounting, treasury, investment, credit, MFI/SACCO, data entry/analysis or M&E. "
            "Penalise roles dominated by sales targets, driving, security, teaching or unrelated technical work. "
            "Penalise hard experience requirements the candidate cannot honestly meet. "
            "Never invent qualifications the profile does not contain."
        )
        from app.llm import generate
        text = generate(self.cfg, prompt, max_tokens=300)
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            raise ValueError(f"Claude returned no JSON: {text[:160]}")
        data = json.loads(match.group(0))
        return ScoreResult(
            score=max(0, min(100, int(data.get("score", 0)))),
            reason=str(data.get("reason", ""))[:300],
            engine=self.cfg.llm_provider,
        )


if __name__ == "__main__":  # stage (c) self-test: python -m app.matcher
    from app.config import load_config
    from app.database import Database

    cfg = load_config()
    db = Database(cfg.db_path)
    profile_path = cfg.profile_json
    profile: dict[str, Any] = json.loads(profile_path.read_text()) if profile_path.exists() else {
        "skills": ["SPSS", "QuickBooks", "Power BI", "KoboToolbox", "Excel"],
        "never_apply": ["sales", "drivers", "security", "teaching"],
        "target_roles": ["banking", "credit analyst", "treasury", "finance", "accounting", "investment", "MFI/SACCO"],
    }
    matcher = Matcher(cfg, profile)
    rows = db.listings_by_status(("new", "matched", "queued", "skipped", "flagged"), limit=10)
    if not rows:
        print("No listings yet — run stage (a) first: python -m app.main scrape")
    for row in rows:
        verdict = matcher.filter(row)
        result = matcher.score(row)
        print(f"[{verdict.status:8}] {result.score:3} ({result.engine}) {row['title']} — {verdict.reason or result.reason}")
    db.close()
