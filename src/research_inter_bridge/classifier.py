"""Reply classifier: deterministic, explainable rules (Phase 11c, ADR-031).

Order of work:

1. **Headers first.**
   * A delivery report (``multipart/report; report-type=delivery-status``, a
     ``message/delivery-status`` part, or a mailer-daemon or postmaster
     sender) is a **bounce**. Its ``Status:`` code is read deterministically:
     * only ``5.1.1``, ``5.1.2``, ``5.1.3`` and ``5.1.10`` (no such address or
       domain) are a *global* hard bounce;
     * any other ``5.x.x`` (policy, mailbox full) marks just that send;
     * ``4.x.x`` is soft.
   * ``Auto-Submitted: auto-replied``, ``X-Autoreply`` and similar headers
     mean **out of office**.
2. **Strip** quoted history (``>`` lines, "On … wrote:", "Original
   Message", a forwarded or replied header block) and the signature (from
   ``-- `` onwards). Only the professor's own new text is read.
3. **Phrase rules.** Each rule has an id, a class, a canonical phrase and a
   weight. A class scores the sum of its matched weights, capped at 1.0.
   * The top class must reach its threshold: 0.6 for the labelling classes,
     **0.8 for rejection and stop**, because those block an address.
   * A tie, or a score under the threshold, is **needs_review**, with no
     effect.
   * Stop outranks the others when it reaches its threshold, because it is
     the professor's explicit wish.

What is stored is the rule ids and their **canonical phrases**, never text
from the message (QA answer 2 on #74).

The rules are English. Other languages fall through to needs_review, which
is stated honestly in the audit note.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

RULESET_VERSION = "2026-12-14.3"

THRESHOLDS = {
    "positive": 0.6,
    "meeting": 0.6,
    "documents": 0.6,
    "neutral": 0.6,
    "out_of_office": 0.6,
    "rejection": 0.8,
    "stop": 0.8,
}
#: The hard-bounce codes that suppress an address for everyone (QA B2 on #74).
GLOBAL_HARD_BOUNCES = frozenset({"5.1.1", "5.1.2", "5.1.3", "5.1.10"})


@dataclass(frozen=True, slots=True)
class Rule:
    id: str
    cls: str
    phrase: str  # the canonical phrase stored as evidence
    pattern: str
    weight: float


#: The versioned rule table. Change RULESET_VERSION with any edit.
RULES: tuple[Rule, ...] = (
    # stop: explicit wish not to be contacted
    Rule(
        "stop.do_not_contact",
        "stop",
        "do not contact me",
        r"\b(do not|don't|dont) (contact|email|e-mail|write to) me\b",
        0.9,
    ),
    Rule(
        "stop.remove_me", "stop", "remove me from your list", r"\bremove me\b|\btake me off\b", 0.8
    ),
    Rule("stop.unsubscribe", "stop", "unsubscribe", r"\bunsubscribe\b", 0.8),
    Rule(
        "stop.stop_emailing",
        "stop",
        "stop emailing me",
        r"\bstop (emailing|contacting|writing to|sending) me\b",
        0.9,
    ),
    Rule(
        "stop.no_further",
        "stop",
        "no further emails",
        r"\b(no|any) further (emails|e-mails|messages|contact)\b",
        0.6,
    ),
    # rejection: no position / declines
    Rule(
        "rej.no_positions",
        "rejection",
        "no positions available",
        r"\bno (open |available )?(positions|openings|vacancies|spots|places)\b",
        0.8,
    ),
    Rule(
        "rej.not_taking",
        "rejection",
        "not taking interns",
        r"\bnot (taking|accepting|hosting|recruiting) (any )?(new )?(interns|students|visitors)\b",
        0.8,
    ),
    Rule(
        "rej.unable_offer",
        "rejection",
        "unable to offer",
        r"\b(unable|not able) to (offer|host|accommodate|take)\b",
        0.8,
    ),
    Rule("rej.unfortunately", "rejection", "unfortunately", r"\bunfortunately\b", 0.3),
    Rule(
        "rej.lab_full",
        "rejection",
        "my group is full",
        r"\b(my|our) (group|lab|team) is (currently )?full\b",
        0.8,
    ),
    Rule("rej.not_possible", "rejection", "not possible", r"\b(is|would be) not possible\b", 0.4),
    Rule(
        "rej.wish_luck",
        "rejection",
        "best of luck",
        r"\b(best of luck|good luck) (with|in) your\b",
        0.3,
    ),
    # meeting: call / interview
    Rule(
        "meet.schedule_call",
        "meeting",
        "schedule a call",
        r"\b(schedule|set up|arrange|have) a (call|meeting|chat|zoom|video call)\b",
        0.7,
    ),
    Rule(
        "meet.available_on",
        "meeting",
        "are you available",
        r"\b(are you|would you be) (available|free)\b",
        0.5,
    ),
    Rule(
        "meet.time_slot",
        "meeting",
        "a proposed time",
        r"\b(mon|tues|wednes|thurs|fri)day\b.*\b\d{1,2}(:\d{2})?\s?(am|pm)\b|\b\d{1,2}:\d{2}\b",
        0.3,
    ),
    Rule(
        "meet.calendar_link",
        "meeting",
        "a calendar link",
        r"calendly\.com|cal\.com/|zoom\.us/j/|meet\.google\.com",
        0.5,
    ),
    Rule("meet.interview", "meeting", "interview", r"\binterview\b", 0.4),
    # documents: requests for files
    Rule(
        "doc.send_cv",
        "documents",
        "send your CV",
        r"\b(send|share|attach|forward) (me )?(your|an updated|a) (cv|resume|résumé)\b",
        0.7,
    ),
    Rule("doc.transcript", "documents", "transcript", r"\btranscripts?\b", 0.5),
    Rule(
        "doc.recommendation",
        "documents",
        "recommendation letter",
        r"\b(recommendation|reference) letters?\b|\bletters? of (recommendation|reference)\b",
        0.5,
    ),
    Rule(
        "doc.statement",
        "documents",
        "research statement",
        r"\b(research|personal) statement\b|\bstatement of purpose\b",
        0.5,
    ),
    Rule("doc.please_send", "documents", "please send", r"\bplease send\b", 0.2),
    # positive: interest
    Rule(
        "pos.happy_to",
        "positive",
        "happy to",
        r"\b(happy|glad|delighted|pleased) to (discuss|talk|host|have you|consider|chat)\b",
        0.7,
    ),
    Rule(
        "pos.interested",
        "positive",
        "interested in your application",
        r"\b(i am|i'm|we are|we're) (very )?interested\b",
        0.6,
    ),
    Rule(
        "pos.sounds_good",
        "positive",
        "sounds interesting",
        r"\b(sounds|looks) (interesting|great|promising|good)\b",
        0.4,
    ),
    Rule(
        "pos.lets_discuss",
        "positive",
        "let's discuss",
        r"\b(let's|let us) (discuss|talk|chat)\b",
        0.6,
    ),
    Rule(
        "pos.welcome",
        "positive",
        "you would be welcome",
        r"\b(you would be|you are) (very )?welcome\b",
        0.6,
    ),
    # neutral: acknowledgement
    Rule(
        "neu.thanks_email",
        "neutral",
        "thank you for your email",
        r"\bthank(s| you) for (your|the) (email|e-mail|message|interest|note)\b",
        0.4,
    ),
    Rule(
        "neu.received",
        "neutral",
        "received your email",
        r"\b(received|got) your (email|e-mail|message|application)\b",
        0.3,
    ),
    Rule(
        "neu.will_review",
        "neutral",
        "will get back to you",
        r"\b(will|i'll) (get back to you|review|look at|take a look)\b",
        0.4,
    ),
    Rule(
        "neu.forwarded",
        "neutral",
        "forwarded to a colleague",
        r"\b(forwarded|passed) (it |this |your email )?(on )?to\b",
        0.3,
    ),
    # out of office (body)
    Rule("ooo.out_of_office", "out_of_office", "out of office", r"\bout of (the )?office\b", 0.7),
    Rule(
        "ooo.on_leave",
        "out_of_office",
        "on leave",
        r"\b(on (annual |sabbatical |parental )?leave|on vacation|on holiday)\b",
        0.6,
    ),
    Rule(
        "ooo.away_until",
        "out_of_office",
        "away until",
        r"\b(away|travelling|traveling) (until|till|through)\b|\bback (on|in the office on)\b",
        0.5,
    ),
    Rule(
        "ooo.limited_access",
        "out_of_office",
        "limited access to email",
        r"\blimited access to (my )?(email|e-mail)\b",
        0.6,
    ),
    # QA n2 on #77: "I'm away" leans toward out of office.
    Rule(
        "ooo.away", "out_of_office", "I am away", r"\b(i am|i'm|i will be) (currently )?away\b", 0.7
    ),
)
_COMPILED = tuple((rule, re.compile(rule.pattern, re.IGNORECASE)) for rule in RULES)

_STATUS = re.compile(r"\bStatus:\s*([245]\.\d{1,3}\.\d{1,3})", re.IGNORECASE)
_STATUS_IN_TEXT = re.compile(r"\b([45]\.\d{1,3}\.\d{1,3})\b")
_RECIPIENT = re.compile(
    r"^final-recipient:\s*rfc822\s*;\s*<?([^\s<>;]+@[^\s<>;]+)>?",
    re.IGNORECASE | re.MULTILINE,
)
_QUOTE_STARTS = (
    re.compile(r"^on .{0,200}wrote:\s*$", re.IGNORECASE),
    re.compile(r"^-{2,}\s*original message\s*-{2,}", re.IGNORECASE),
    re.compile(r"^(from|von|de):\s.+", re.IGNORECASE),
    re.compile(r"^_{5,}\s*$"),
)


@dataclass(frozen=True, slots=True)
class Classification:
    cls: str
    confidence: float
    rules: tuple[str, ...] = ()
    phrases: tuple[str, ...] = ()
    bounce_status: str | None = None
    #: For bounces: 'global' (address does not exist), 'send' or 'soft'.
    bounce_kind: str | None = None
    #: For out_of_office: a parsed return date as (month, day), or (year, month, day).
    return_date: tuple[int, ...] | None = None
    #: Final-Recipient(s) from the delivery report, lower-case: the address that
    #: actually failed. Original-Recipient is ignored on purpose: in a forward it is
    #: the professor's working address (QA on #77).
    bounce_recipients: tuple[str, ...] = ()
    scores: dict[str, float] = field(default_factory=dict)


_MONTHS = {
    name: index
    for index, names in enumerate(
        (
            ("january", "jan"),
            ("february", "feb"),
            ("march", "mar"),
            ("april", "apr"),
            ("may",),
            ("june", "jun"),
            ("july", "jul"),
            ("august", "aug"),
            ("september", "sep", "sept"),
            ("october", "oct"),
            ("november", "nov"),
            ("december", "dec"),
        ),
        start=1,
    )
    for name in names
}
_MONTH = "(" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")\.?"
_LEAD = (
    r"\b(?:until|till|through|back(?: in the office)? on|returning(?: on)?"
    r"|return(?:ing)? on|back)\s+"
    r"(?:(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)[a-z]*,?\s+)?"
)
_RETURN_DAY_MONTH = re.compile(_LEAD + r"(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?" + _MONTH, re.I)
_RETURN_MONTH_DAY = re.compile(_LEAD + _MONTH + r"\s+(\d{1,2})(?:st|nd|rd|th)?\b", re.I)
_RETURN_ISO = re.compile(_LEAD + r"(\d{4})-(\d{2})-(\d{2})\b", re.I)


def return_date(text: str) -> tuple[int, ...] | None:
    """A return date stated in an out-of-office reply: (year, month, day) or (month, day)."""

    if match := _RETURN_ISO.search(text):
        return int(match.group(1)), int(match.group(2)), int(match.group(3))
    if match := _RETURN_DAY_MONTH.search(text):
        day, month = int(match.group(1)), _MONTHS[match.group(2).lower().rstrip(".")]
        return (month, day) if 1 <= day <= 31 else None
    if match := _RETURN_MONTH_DAY.search(text):
        month, day = _MONTHS[match.group(1).lower().rstrip(".")], int(match.group(2))
        return (month, day) if 1 <= day <= 31 else None
    return None


def new_text(text: str) -> str:
    """The professor's own new text: quoted history and signature removed."""

    kept: list[str] = []
    for line in text.replace("\r\n", "\n").split("\n"):
        stripped = line.strip()
        if stripped == "--" or line.startswith("-- "):
            break  # signature
        if any(pattern.match(stripped) for pattern in _QUOTE_STARTS):
            break  # the rest is quoted history
        if stripped.startswith(">"):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def _bounce(headers: dict[str, str], report: str, text: str) -> Classification | None:
    sender = headers.get("from", "").lower()
    content_type = headers.get("content-type", "").lower()
    is_report = (
        bool(report)
        or ("multipart/report" in content_type and "delivery-status" in content_type)
        or "mailer-daemon" in sender
        or "postmaster" in sender
    )
    if not is_report:
        return None
    match = _STATUS.search(report) or _STATUS_IN_TEXT.search(text)
    status = match.group(1) if match else None
    if status in GLOBAL_HARD_BOUNCES:
        kind = "global"
    elif status and status.startswith("5."):
        kind = "send"
    elif status and status.startswith("4."):
        kind = "soft"
    else:
        kind = "send"  # a report without a readable code: this send only
    return Classification(
        cls="bounce",
        confidence=1.0,
        rules=("bounce.delivery_report",),
        phrases=("delivery status notification",),
        bounce_status=status,
        bounce_kind=kind,
        bounce_recipients=tuple(
            dict.fromkeys(address.lower() for address in _RECIPIENT.findall(report))
        ),
    )


def _auto_reply(headers: dict[str, str]) -> bool:
    auto = headers.get("auto-submitted", "").lower()
    return (
        auto.startswith("auto-replied")
        or auto.startswith("auto-generated")
        or "x-autoreply" in headers
        or "x-autorespond" in headers
        or headers.get("precedence", "").lower() in {"auto_reply", "auto-reply"}
    )


def classify(headers: dict[str, str], text: str, report: str = "") -> Classification:
    """Classify one message. ``headers`` keys are lower-case."""

    bounce = _bounce(headers, report, text)
    if bounce is not None:
        return bounce
    if _auto_reply(headers):
        return Classification(
            cls="out_of_office",
            confidence=0.95,
            rules=("ooo.auto_submitted_header",),
            phrases=("automatic reply",),
            return_date=return_date(new_text(text) or text),
        )
    body = new_text(text)
    scores: dict[str, float] = {}
    fired: dict[str, list[Rule]] = {}
    for rule, pattern in _COMPILED:
        if pattern.search(body):
            scores[rule.cls] = min(1.0, scores.get(rule.cls, 0.0) + rule.weight)
            fired.setdefault(rule.cls, []).append(rule)
    if not scores:
        return Classification(cls="needs_review", confidence=0.0, scores={})
    # Stop wins when it reaches its threshold: it is the professor's explicit wish.
    if scores.get("stop", 0.0) >= THRESHOLDS["stop"]:
        top = "stop"
    else:
        ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
        top = ranked[0][0]
        if len(ranked) > 1 and abs(ranked[0][1] - ranked[1][1]) < 1e-9:
            return Classification(cls="needs_review", confidence=ranked[0][1], scores=dict(scores))
    score = scores[top]
    if score < THRESHOLDS[top]:
        return Classification(cls="needs_review", confidence=round(score, 3), scores=dict(scores))
    rules = fired[top]
    return Classification(
        cls=top,
        confidence=round(score, 3),
        rules=tuple(rule.id for rule in rules),
        phrases=tuple(rule.phrase for rule in rules),
        scores=dict(scores),
        return_date=return_date(body) if top == "out_of_office" else None,
    )
