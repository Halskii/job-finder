"""Checks the work-authorization answers on an application against applicant.yaml, before the application is sent.

A wrong answer here ends an application at once, and the questions are easy to get backwards: "Will you require sponsorship?" and "Are you
authorized to work without sponsorship?" need opposite answers for the same person. So the agent is given the facts in plain words (`facts_text`),
it reports every such question with the answer the page shows, and this code, not the model, compares the two (`wrong_answers`).
A question whose meaning is not clear is never called wrong; it is left to the agent's own check and kept in the record."""
from __future__ import annotations

import re

_SPONSOR = r"(?:sponsor\w*|visas?\b|h-?1-?b)"
_WITHOUT = re.compile(rf"\bwithout\b[^.?;]{{0,80}}{_SPONSOR}|\bnot\s+(?:need|requir)\w*[^.?;]{{0,80}}{_SPONSOR}|n't\s+(?:need|require)[^.?;]{{0,80}}{_SPONSOR}", re.I)
_NEEDS = re.compile(rf"\b(?:need|requir|request|seek)\w*\b[^.?;]{{0,120}}{_SPONSOR}|{_SPONSOR}[^.?;]{{0,60}}\b(?:needed|required|necessary)\b", re.I)
_ALLOWED = re.compile(r"\b(?:authori[sz]ed|eligible|legally\s+(?:able|allowed|permitted|entitled)|legal\s+right|right)\b[^.?;]{0,40}\bwork\b", re.I)
_CITIZEN = re.compile(r"\b(?:are you|i am)\s+(?:currently\s+)?an?\s+(?:u\.?\s?s\.?|united states|american)\s+(?:citizen|person)\b", re.I)
_US = re.compile(r"\bu\.?\s?s\.?(?:a\.?)?\b|united states|america", re.I)
_ELSEWHERE = re.compile(r"\b(?:canada|united kingdom|u\.?k\.?|europe\w*|e\.?u\.?|india|mexico|ireland|germany|australia|singapore)\b", re.I)
_NO_NEED = re.compile(rf"\b(?:no|not|without|never|don't|won't)\b[^.;]{{0,60}}{_SPONSOR}", re.I)
_NOT_ALLOWED = re.compile(r"\bnot\s+(?:currently\s+|legally\s+)?(?:authori[sz]ed|eligible)\b", re.I)


def _yes_no(value) -> bool | None:
    """True or False from a YAML value; None when it is blank or unclear."""
    if isinstance(value, bool):
        return value
    word = str(value or "").strip().lower()
    return True if word in ("yes", "true") else False if word in ("no", "false") else None


def _facts(applicant: dict) -> tuple:
    wa = applicant.get("work_authorization") or {}
    return tuple(_yes_no(wa.get(k)) for k in ("needs_sponsorship", "authorized_us", "us_citizen"))


def facts_text(applicant: dict) -> str:
    """The candidate's position in plain words, with the right answer for each way the question is asked. "" when applicant.yaml does not say."""
    needs, allowed, citizen = _facts(applicant)
    if needs is None or allowed is None:
        return ""
    yn = lambda b: "YES" if b else "NO"
    lines = ["WORK AUTHORIZATION (United States jobs; a wrong answer here gets the application rejected, so go by what the question MEANS)"]
    if citizen is not None:
        lines.append(f"- Is the candidate a U.S. citizen? {yn(citizen)}")
    lines += [f"- Does the candidate need visa or immigration sponsorship, now or in the future? {yn(needs)}",
              f'- "Will you now or in the future require sponsorship?" -> {yn(needs)}',
              f'- "Are you legally authorized to work in the United States?" -> {yn(allowed)}',
              f'- "Are you authorized to work in the United States WITHOUT sponsorship?" (the same fact asked the other way round) -> {yn(allowed and not needs)}']
    if allowed and not needs:
        lines.append('- A list of statements: choose the one that means "authorized to work for any employer, no sponsorship needed"'
                     + (' or "U.S. citizen"' if citizen else "") + ". Never one that mentions a visa, a permit, or needing sponsorship.")
    return "\n".join(lines) + "\n\n"


def expected(question: str, applicant: dict) -> bool | None:
    """The right yes or no answer to this question, or None when its meaning is not clear enough to judge."""
    needs, allowed, citizen = _facts(applicant)
    q = " ".join(str(question or "").split())
    if _ELSEWHERE.search(q) and not _US.search(q):          # another country's work permit is another matter
        return None
    without, need, may = _WITHOUT.search(q), _NEEDS.search(q), _ALLOWED.search(q)
    if without:
        if need and not (without.start() <= need.start() < without.end()):          # asks both ways in one question
            return None
        return None if needs is None or allowed is None else allowed and not needs
    if need:
        if may and may.start() < need.start():          # "Are you authorized to work, and will you need sponsorship?": two questions in one
            return None
        return needs
    if re.search(_SPONSOR, q, re.I):
        return None
    if _CITIZEN.search(q):
        return True if citizen else None          # "a citizen or permanent resident" can still be yes for someone who is not a citizen
    return allowed if may else None


def is_wrong(question: str, answer: str, applicant: dict) -> bool:
    """True only when the answer clearly contradicts applicant.yaml."""
    needs, allowed, _ = _facts(applicant)
    a = " ".join(str(answer or "").replace("\u2019", "'").split())
    says_none = bool(_NO_NEED.search(a))
    says_need = not says_none and bool(_NEEDS.search(a))
    if needs is False and says_need or needs is True and says_none:
        return True
    if allowed and _NOT_ALLOWED.search(a):
        return True
    if says_none or says_need:          # a full sentence that agrees with the facts, whatever word it starts with
        return False
    said = re.match(r"(yes|no|true|false)\b", a, re.I)
    want = expected(question, applicant)
    return bool(said) and want is not None and (said.group(1).lower() in ("yes", "true")) != want


def pairs(reply: dict) -> list:
    """The question and answer pairs in the agent's `work_authorization` list, cleaned up."""
    out = []
    items = reply.get("work_authorization")
    for p in items if isinstance(items, list) else []:
        if isinstance(p, dict) and str(p.get("question") or "").strip():
            out.append({"question": str(p["question"]).strip()[:500], "answer": str(p.get("answer") if p.get("answer") is not None else "").strip()[:300]})
    return out


def wrong_answers(items: list, applicant: dict) -> list:
    return [p for p in items if is_wrong(p["question"], p["answer"], applicant)]
