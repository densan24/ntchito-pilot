"""Detect common signs of AI-generated prose in emails and cover letters.

Based on Wikipedia's "Signs of AI writing" field guide (WP:AISIGNS):
    https://en.wikipedia.org/wiki/Wikipedia:Signs_of_AI_writing

This is a writing-quality aid, NOT an AI detector. Wikipedia explicitly warns
that individual tells are descriptive observations, not proof of authorship,
and that detectors (and human judgment) have non-trivial error rates. Use the
findings to make the writing more specific, factual and personal — not merely
to disguise machine-generated text.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

# High-density "AI vocabulary" (WP:AIVOCAB). Match whole words / inflections.
AI_VOCAB = (
    "additionally", "align", "aligned", "aligning", "boast", "boasts", "boasting",
    "bolster", "bolstered", "bolstering", "crucial", "deep dive", "delve", "delves",
    "emphasiz", "enduring", "enhance", "enhances", "enhancing", "foster", "fostering",
    "garner", "garnered", "highlight", "highlights", "highlighting", "interplay",
    "intricate", "intricacies", "landscape", "meticulous", "meticulously",
    "pivotal", "robust", "showcase", "showcases", "showcasing", "tapestry",
    "testament", "underscore", "underscores", "underscoring", "valuable", "vibrant",
)

# Avoidance of plain copulatives in favour of grander verbs (WP:AINOCOPULA).
COPULA_AVOIDANCE = re.compile(
    r"\b(?:serves? as|stands? as|marks? a|functions? as|operates? as|represents? a|refers? to|boasts?|features?|maintains?|offers?)\b",
    re.IGNORECASE,
)

# Undue emphasis on significance, legacy and broader trends (WP:AILEGACY).
SIGNIFICANCE_PUFFERY = re.compile(
    r"\b(?:is a testament to|stands as a testament|pivotal (?:moment|role|opportunity)|"
    r"crucial (?:role|moment|opportunity)|key (?:turning point|role|moment)|"
    r"enduring commitment|underscores? the (?:importance|significance|value|valuable)|"
    r"highlights? the (?:importance|significance)|"
    r"reflects? broader|part of (?:a|the) wider|setting the stage for|"
    r"indelible mark|evolving landscape|shap(?:ed|ing) (?:the|discussions|debate)|"
    r"mark(?:ed|s)? a shift|deeply rooted|focal point)\b",
    re.IGNORECASE,
)

# Negative parallelism (WP:AIPARALLEL) — "not just X, but Y", "Y rather than X".
NEGATIVE_PARALLELISM = (
    re.compile(r"\bnot only\b.{0,120}\bbut (?:also\b|[,.])", re.IGNORECASE | re.DOTALL),
    re.compile(r"\b(?:isn't|is not|doesn't|does not|wasn't|was not)\s+just\b", re.IGNORECASE),
    re.compile(r"\bnot\s+[A-Za-z0-9\- ]{2,40},?\s+but\s+(?:also\s+)?[A-Za-z0-9\- ]{2,40}\b", re.IGNORECASE),
    re.compile(r"\b(?:rather than|instead of)\s+(?:simply\s+)?[A-Za-z0-9\- ]{2,40}\b", re.IGNORECASE),
    re.compile(r"\bno\s+[A-Za-z0-9\- ]{2,30},\s*no\s+[A-Za-z0-9\- ]{2,30},\s*just\b", re.IGNORECASE),
)

# Mechanical "rule of three" lists (WP:RO3): "X, Y, and Z" of similar length.
_RULE3_WORD = r"[A-Za-z][A-Za-z\-']{1,24}"
RULE_OF_THREE = re.compile(
    rf"\b({_RULE3_WORD}),\s*({_RULE3_WORD}),?\s+and\s+({_RULE3_WORD})\b",
    re.IGNORECASE,
)

# Hedging disclaimers about sources / placeholders / drafting notes.
HEDGING = re.compile(
    r"\b(?:based on available information|while specific details are (?:limited|scarce)|"
    r"not widely (?:available|documented|disclosed)|should be treated as|"
    r"does not (?:by itself )?establish that|in the provided (?:sources|information)|"
    r"as of my last (?:knowledge|training) update|up to my last training update|"
    r"\[(?:add|check|verify|confirm|date|url|insert)[^\]]*\]|"
    r"before (?:publishing|publication|submitting)|source audit|drafting note)\b",
    re.IGNORECASE,
)

# Chatbot correspondence that leaks into the letter itself.
CHATBOT_PHRASES = re.compile(
    r"\b(?:as an AI language model|as a large language model|i hope this helps|"
    r"i hope you find|of course!|certainly!|you're absolutely right|would you like|"
    r"is there anything else|let me know if|more detailed breakdown|here is a|"
    r"in summary|in conclusion|overall,)\b",
    re.IGNORECASE,
)

# Canned significance / promotional register (older but still common).
PROMOTIONAL = re.compile(
    r"\b(?:vibrant|breathtaking|nestled|groundbreaking|renowned|diverse array|"
    r"rich (?:history|heritage|tapestry)|commitment to (?:excellence|sustainability|"
    r"innovation)|seamlessly|multifaceted|in the heart of)\b",
    re.IGNORECASE,
)

MARKDOWN_TELLS = (
    re.compile(r"^\s{0,3}#{1,6}\s+\S", re.MULTILINE),
    re.compile(r"\*\*[^*\n]+\*\*"),
    re.compile(r"(?m)^\s*[-*+]\s+\S"),
)
CURLY_QUOTES = re.compile(r"[“”‘’]")
EMOTICON_LEAD = re.compile(r"(?m)^\s*(?:[A-Za-z0-9_]+[!?]?\s+)?[\U0001F300-\U0001FAFF]")
SPACED_EM_DASH = re.compile(r"\s—\s|\s–\s|—")
VAGUE_CONNECTION = re.compile(
    r"\b(?:in connection with|connected with|associated with|in association with|"
    r"align(?:s|ed|ing)? with|resonate(?:s|d)? with|contribut(?:e|es|ing) to|"
    r"play(?:s|ed)? a (?:key|vital|crucial|significant) role in)\b",
    re.IGNORECASE,
)
VAGUE_ATTRIBUTION = re.compile(
    r"\b(?:industry reports|observers have cited|experts argue|some critics argue|"
    r"several sources|numerous studies)\b",
    re.IGNORECASE,
)


@dataclass
class SignReport:
    findings: list[str] = field(default_factory=list)
    score: int = 0
    details: dict[str, int] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.score < 12


def analyze(text: str) -> SignReport:
    """Return weighted AI-writing tell findings for a piece of prose."""
    report = SignReport()
    if not text or not text.strip():
        return report

    def note(label: str, weight: int, count: int, advice: str) -> None:
        if not count:
            return
        report.details[label] = count
        report.score += weight * min(count, 3)
        report.findings.append(f"{label} x{count}: {advice}")

    # Vocabulary density — one or two words can be coincidental; clusters are the tell.
    hits: dict[str, int] = {}
    for word in AI_VOCAB:
        found = len(re.findall(rf"\b{re.escape(word)}\w*", text, re.IGNORECASE))
        if found:
            hits[word] = found
    vocab_total = sum(hits.values())
    if vocab_total >= 2:
        note(
            "AI vocabulary cluster",
            4,
            vocab_total,
            f"replace generic abstract words ({', '.join(sorted(hits)[:6])}) with plain, concrete wording",
        )

    copula = len(COPULA_AVOIDANCE.findall(text))
    if copula:
        note("grander verbs instead of 'is/has'", 3, copula, "use 'is', 'has', 'I did' instead of 'serves as', 'boasts', 'features'")
    puffery = len(SIGNIFICANCE_PUFFERY.findall(text))
    if puffery:
        note("puffed-up significance", 4, puffery, "cut claims about legacy/broader impact; state the concrete fact")
    neg = sum(len(rx.findall(text)) for rx in NEGATIVE_PARALLELISM)
    if neg:
        note("negative parallelism", 4, neg, "write the point directly instead of 'not just X, but Y' / 'rather than X'")
    rule3 = sum(
        1 for a, b, c in RULE_OF_THREE.findall(text)
        if max(len(a), len(b), len(c)) <= 18
    )
    if rule3:
        note("neat rule-of-three lists", 2, rule3, "use two items or an uneven, specific list rather than a tidy triad")
    hedging = len(HEDGING.findall(text))
    if hedging:
        note("hedging / placeholder text", 5, hedging, "remove source disclaimers and any [bracketed] drafting placeholders")
    chatbot = len(CHATBOT_PHRASES.findall(text))
    if chatbot:
        note("chatbot conversation leaked in", 6, chatbot, "delete assistant pleasantries, summaries and offers to help")
    promo = len(PROMOTIONAL.findall(text))
    if promo:
        note("promotional register", 3, promo, "drop buzzwords and marketing adjectives")
    md = sum(len(rx.findall(text)) for rx in MARKDOWN_TELLS)
    if md:
        note("markdown formatting in plain email", 4, md, "use plain text for a business email; no headings, **bold** or bullets with '*'")
    curly = len(CURLY_QUOTES.findall(text))
    if curly:
        note("curly quotes/apostrophes", 1, curly, "use straight quotes and apostrophes")
    emojis = len(EMOTICON_LEAD.findall(text))
    if emojis:
        note("emoji in text", 3, emojis, "remove emojis from formal correspondence")
    em = len(SPACED_EM_DASH.findall(text))
    if em:
        note("em dashes", 1, em, "prefer commas, full stops or parentheses; vary punctuation")
    vague = len(VAGUE_CONNECTION.findall(text))
    if vague:
        note("vague expressions of connection", 2, vague, "state the actual link instead of 'contributes to' or 'aligns with'")
    attribution = len(VAGUE_ATTRIBUTION.findall(text))
    if attribution:
        note("vague attribution", 3, attribution, "name the specific source or drop the claim")

    return report


def to_dict(text: str) -> dict[str, Any]:
    r = analyze(text)
    return {"ok": r.ok, "score": r.score, "details": r.details, "findings": r.findings}


if __name__ == "__main__":  # python -m app.ai_signs
    import sys
    from pathlib import Path

    if len(sys.argv) > 1:
        sample = Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace")
    else:
        sample = sys.stdin.read()
    result = analyze(sample)
    print(f"AI-writing tells score: {result.score} ({'LOW' if result.ok else 'HIGH'})")
    for line in result.findings:
        print(" -", line)
    if not result.findings:
        print(" - none detected (remember: this is a style aid, not proof of human authorship)")
