"""Professor-specific email drafts from a template and verified facts (Phase 8a).

task.md §3.8, ADR-026. Rules enforced here:

* **Verified facts only.** The template fills in the professor's name and stated
  title, one attributed paper (title, year, link) or a stated research
  interest, the student's confirmed profile (name, degree, institution,
  internship dates) and at most two of the student's own CV lines that match
  the professor. Nothing is guessed: a missing or unverified detail is left out
  and listed as a flag.
* **Careful wording.** The template never claims something the student did not
  confirm ("your paper ... caught my interest", not "I read" or "I loved").
* **Plain text.** Subject and body are plain text; HTML is never produced or
  stored here, and the screen escapes everything it shows.
* **Versioned and bounded.** Every generation or edit is a new version; only
  the last :data:`MAX_VERSIONS` are kept.
* **Private.** Per-user rows, cascade on account deletion, in the account export;
  audit rows carry ids and hashes only, never subject or body text.
* **No sending.** Nothing here sends email; approval is Phase 8c, sending
  Phase 10.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime

from . import cv, db, discovery, email_accounts, lint, profiles, suppression
from . import faculty as faculty_service
from .cv_suggestions import _line_match
from .errors import CvVersionNotFoundError, DraftError
from .matching import _phrase_credit, _phrases, _tokens

MAX_SUBJECT_LENGTH = 200
MAX_BODY_LENGTH = 10_000
#: Versions kept per draft; older ones are pruned on each new version.
MAX_VERSIONS = 20
#: CV lines quoted in the research paragraph.
MAX_EVIDENCE_LINES = 2

_DEGREE_LABELS = {
    "btech": "B.Tech",
    "be": "B.E.",
    "bs": "B.S.",
    "msc": "M.Sc.",
    "mtech": "M.Tech",
    "dual_degree": "dual-degree",
    "phd": "PhD",
    "other": "",
}


@dataclass(frozen=True, slots=True)
class DraftVersion:
    id: int
    version_no: int
    source: str
    subject: str
    body: str
    recipient: str | None
    cv_version_id: int | None
    #: The connected Gmail account this version is sent from (ADR-027).
    sender_account_id: int | None
    #: Every professor-specific claim and the page it came from.
    evidence: tuple[dict[str, str], ...]
    #: Missing or unverified details, so the student is warned, not misled.
    flags: tuple[str, ...]
    body_norm_sha256: str
    content_sha256: str
    created_at: str
    #: The send this version follows up (Phase 11d), or None for a first email.
    follow_up_of_send_id: int | None = None
    #: The classified reply this version answers (Phase 11e).
    reply_to_reply_id: int | None = None


@dataclass(frozen=True, slots=True)
class Approval:
    version_no: int
    content_sha256: str
    approved_at: str


@dataclass(frozen=True, slots=True)
class DraftSummary:
    """One list row: the current version only, no history (QA n2 on #51)."""

    id: int
    target_id: int
    target_name: str
    subject: str
    version_no: int
    recipient: str | None
    flag_count: int
    approved: bool
    updated_at: str
    #: The current version is a prepared follow-up (Phase 11d).
    follow_up: bool = False
    #: The current version answers a reply and is not yet approved (Phase 11e).
    response: bool = False


@dataclass(frozen=True, slots=True)
class Draft:
    id: int
    target_type: str
    target_id: int
    target_name: str
    created_at: str
    updated_at: str
    current: DraftVersion
    #: Newest first, at most :data:`MAX_VERSIONS`.
    history: tuple[DraftVersion, ...]
    #: Present only while it still matches the current content exactly.
    approval: Approval | None = None


# --------------------------------------------------------------------------- #
# public API
# --------------------------------------------------------------------------- #


def generate(
    connection: sqlite3.Connection,
    *,
    user_id: int,
    faculty_id: int,
    cv_version_id: int | None = None,
    now: datetime | None = None,
) -> Draft:
    """Create (or regenerate) the draft for one professor as a new version."""

    moment = now or datetime.now(UTC)
    profile = profiles.load_profile(connection, user_id)
    member = faculty_service.get_faculty(connection, faculty_id, now=moment)
    attachment = _attachment(connection, user_id, faculty_id, cv_version_id)
    subject, body, evidence, flags = compose(profile, member, attachment)
    recipient = faculty_service.public_email(member) if member.contact_sendable else None
    if recipient is None:
        flags.append(
            "No verified, current email for this professor; the draft cannot be sent "
            "until one is verified."
        )
    sender = _default_sender(connection, user_id, faculty_id)
    return _store(
        connection,
        user_id=user_id,
        faculty_id=faculty_id,
        source="generated",
        subject=subject,
        body=body,
        recipient=recipient,
        cv_version_id=attachment.id if attachment else None,
        evidence=evidence,
        flags=flags,
        sender_account_id=sender,
    )


def set_sender(
    connection: sqlite3.Connection, *, user_id: int, draft_id: int, account_id: int | None
) -> Draft:
    """Choose the connected Gmail account to send from, as a new version.

    Only the student's own connected accounts can be chosen. A change creates a
    new version, so any approval is cleared (it is part of the content hash).
    """

    draft = get_draft(connection, user_id=user_id, draft_id=draft_id)
    if account_id is not None:
        email_accounts.get_account(connection, user_id=user_id, account_id=account_id)
    current = draft.current
    if current.sender_account_id == account_id:
        return draft
    return _store(
        connection,
        user_id=user_id,
        faculty_id=draft.target_id,
        source="edited",
        subject=current.subject,
        body=current.body,
        recipient=current.recipient,
        cv_version_id=current.cv_version_id,
        evidence=list(current.evidence),
        flags=list(current.flags),
        sender_account_id=account_id,
        follow_up_of_send_id=current.follow_up_of_send_id,
        reply_to_reply_id=current.reply_to_reply_id,
    )


def _default_sender(connection: sqlite3.Connection, user_id: int, faculty_id: int) -> int | None:
    """Keep the draft's existing sender, else the only connected account, else none."""

    previous = connection.execute(
        "SELECT v.sender_account_id FROM email_drafts AS d JOIN draft_versions AS v "
        "ON v.draft_id = d.id WHERE d.user_id = ? AND d.target_id = ? "
        "ORDER BY v.version_no DESC LIMIT 1",
        (user_id, faculty_id),
    ).fetchone()
    if previous is not None and previous[0] is not None:
        return int(previous[0])
    accounts = email_accounts.list_accounts(connection, user_id=user_id)
    return accounts[0].id if len(accounts) == 1 else None


def edit(
    connection: sqlite3.Connection,
    *,
    user_id: int,
    draft_id: int,
    subject: str,
    body: str,
) -> Draft:
    """Save the student's own subject and body as a new version."""

    draft = get_draft(connection, user_id=user_id, draft_id=draft_id)
    clean_subject = " ".join(subject.split())
    clean_body = _clean_body(body)
    if not clean_subject or not clean_body:
        raise DraftError("subject and body must not be empty.")
    if len(clean_subject) > MAX_SUBJECT_LENGTH:
        raise DraftError(f"subject must be at most {MAX_SUBJECT_LENGTH} characters.")
    if len(clean_body) > MAX_BODY_LENGTH:
        raise DraftError(f"body must be at most {MAX_BODY_LENGTH} characters.")
    current = draft.current
    if clean_subject == current.subject and clean_body == current.body:
        return draft
    return _store(
        connection,
        user_id=user_id,
        faculty_id=draft.target_id,
        source="edited",
        subject=clean_subject,
        body=clean_body,
        recipient=current.recipient,
        cv_version_id=current.cv_version_id,
        evidence=list(current.evidence),
        flags=list(current.flags),
        sender_account_id=current.sender_account_id,
        follow_up_of_send_id=current.follow_up_of_send_id,
        reply_to_reply_id=current.reply_to_reply_id,
    )


def get_draft(connection: sqlite3.Connection, *, user_id: int, draft_id: int) -> Draft:
    row = connection.execute(
        "SELECT * FROM email_drafts WHERE id = ? AND user_id = ?", (draft_id, user_id)
    ).fetchone()
    if row is None:
        raise DraftError(f"draft {draft_id} does not exist for this account.", code="draft_missing")
    versions = tuple(
        _row_to_version(item)
        for item in connection.execute(
            "SELECT * FROM draft_versions WHERE draft_id = ? AND user_id = ? "
            "ORDER BY version_no DESC",
            (draft_id, user_id),
        )
    )
    name_row = connection.execute(
        "SELECT full_name FROM faculty_members WHERE id = ?", (int(row["target_id"]),)
    ).fetchone()
    current = versions[0]
    return Draft(
        id=int(row["id"]),
        target_type=str(row["target_type"]),
        target_id=int(row["target_id"]),
        target_name="a professor no longer in the cache" if name_row is None else str(name_row[0]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        current=current,
        history=versions,
        approval=_valid_approval(connection, int(row["id"]), current),
    )


def summaries(connection: sqlite3.Connection, *, user_id: int) -> tuple[DraftSummary, ...]:
    """List rows from one query over current versions plus one batched name read.

    Replaces per-draft loading for the list route (QA n2 on #51): no history,
    no evidence, no N+1.
    """

    rows = connection.execute(
        "SELECT d.id, d.target_id, d.updated_at, v.id AS version_id, v.version_no, v.subject, "
        "v.recipient, v.flags_json, v.content_sha256, v.follow_up_of_send_id, "
        "v.reply_to_reply_id, "
        "(SELECT 1 FROM follow_ups AS f WHERE f.send_id = v.follow_up_of_send_id "
        "AND f.status = 'prepared') AS follow_up_prepared, "
        "(SELECT 1 FROM email_replies AS r JOIN email_sends AS rs ON rs.id = r.send_id "
        "WHERE rs.draft_id = d.id AND r.class <> 'out_of_office' LIMIT 1) AS has_reply, "
        "a.draft_version_id AS approved_version, a.content_sha256 AS approved_hash "
        "FROM email_drafts AS d "
        "JOIN draft_versions AS v ON v.draft_id = d.id AND v.version_no = "
        "(SELECT MAX(version_no) FROM draft_versions WHERE draft_id = d.id) "
        "LEFT JOIN email_approvals AS a ON a.draft_id = d.id "
        "WHERE d.user_id = ? ORDER BY d.updated_at DESC, d.id DESC",
        (user_id,),
    ).fetchall()
    names: dict[int, str] = {}
    ids = sorted({int(row["target_id"]) for row in rows})
    for batch in discovery._batches(ids):
        placeholders = ", ".join("?" for _ in batch)
        for name_row in connection.execute(
            f"SELECT id, full_name FROM faculty_members WHERE id IN ({placeholders})",  # noqa: S608
            batch,
        ):
            names[int(name_row["id"])] = str(name_row["full_name"])
    result: list[DraftSummary] = []
    for row in rows:
        # The migration-17 triggers delete an approval on any content change,
        # so the stored hash plus the version id is enough here; no body is
        # read for the list (QA n1 on #53).
        approved = (
            row["approved_version"] is not None
            and int(row["approved_version"]) == int(row["version_id"])
            and row["approved_hash"] == row["content_sha256"]
        )
        result.append(
            DraftSummary(
                id=int(row["id"]),
                target_id=int(row["target_id"]),
                target_name=names.get(int(row["target_id"]), "a professor no longer in the cache"),
                subject=str(row["subject"]),
                version_no=int(row["version_no"]),
                recipient=None if row["recipient"] is None else str(row["recipient"]),
                flag_count=len(json.loads(row["flags_json"])),
                approved=approved,
                updated_at=str(row["updated_at"]),
                follow_up=row["follow_up_of_send_id"] is not None
                and bool(row["follow_up_prepared"])
                and not row["has_reply"],
                response=row["reply_to_reply_id"] is not None and not approved,
            )
        )
    return tuple(result)


@dataclass(frozen=True, slots=True)
class CurrentDraft:
    """A draft's current version and approval, without its history."""

    id: int
    target_id: int
    current: DraftVersion
    approval: Approval | None


def current_drafts(
    connection: sqlite3.Connection, *, user_id: int, draft_ids: Sequence[int]
) -> dict[int, CurrentDraft]:
    """Current versions and valid approvals for many drafts in one query (QA point 1).

    Drafts that are not the student's are simply absent from the result.
    """

    ids = sorted(set(draft_ids))
    if not ids:
        return {}
    placeholders = ", ".join("?" for _ in ids)
    rows = connection.execute(
        f"SELECT d.target_id, v.*, a.draft_version_id AS approved_version, "  # noqa: S608
        f"a.content_sha256 AS approved_hash, a.approved_at AS approved_at "
        f"FROM email_drafts AS d "
        f"JOIN draft_versions AS v ON v.draft_id = d.id AND v.version_no = "
        f"(SELECT MAX(version_no) FROM draft_versions WHERE draft_id = d.id) "
        f"LEFT JOIN email_approvals AS a ON a.draft_id = d.id "
        f"WHERE d.user_id = ? AND d.id IN ({placeholders})",
        (user_id, *ids),
    ).fetchall()
    result: dict[int, CurrentDraft] = {}
    for row in rows:
        version = _row_to_version(row)
        approval = None
        if (
            row["approved_version"] is not None
            and int(row["approved_version"]) == version.id
            and row["approved_hash"] == live_content_hash(version)
        ):
            approval = Approval(
                version_no=version.version_no,
                content_sha256=str(row["approved_hash"]),
                approved_at=str(row["approved_at"]),
            )
        result[int(row["draft_id"])] = CurrentDraft(
            id=int(row["draft_id"]),
            target_id=int(row["target_id"]),
            current=version,
            approval=approval,
        )
    return result


def list_drafts(connection: sqlite3.Connection, *, user_id: int) -> tuple[Draft, ...]:
    return tuple(
        get_draft(connection, user_id=user_id, draft_id=int(row["id"]))
        for row in connection.execute(
            "SELECT id FROM email_drafts WHERE user_id = ? ORDER BY updated_at DESC, id DESC",
            (user_id,),
        )
    )


def duplicates(
    connection: sqlite3.Connection,
    *,
    user_id: int,
    draft_id: int,
    body_norm_sha256: str | None = None,
) -> tuple[int, ...]:
    """Other drafts of this student whose current body is the same (normalised).

    One indexed lookup on ``(user_id, body_norm_sha256)``; the 8b lint blocks
    approval when this is not empty (§14.2). Pass the hash when the version is
    already loaded, to skip reading the draft again.
    """

    if body_norm_sha256 is None:
        body_norm_sha256 = get_draft(
            connection, user_id=user_id, draft_id=draft_id
        ).current.body_norm_sha256
    rows = connection.execute(
        "SELECT DISTINCT v.draft_id FROM draft_versions AS v "
        "WHERE v.user_id = ? AND v.body_norm_sha256 = ? AND v.draft_id <> ? "
        "AND v.version_no = "
        "(SELECT MAX(version_no) FROM draft_versions WHERE draft_id = v.draft_id)",
        (user_id, body_norm_sha256, draft_id),
    ).fetchall()
    return tuple(int(row[0]) for row in rows)


def export_payload(connection: sqlite3.Connection, user_id: int) -> list[dict[str, object]]:
    """Every draft with its kept versions, for the account export."""

    return [
        {
            "id": draft.id,
            "target_type": draft.target_type,
            "target_id": draft.target_id,
            "approval": None
            if draft.approval is None
            else {
                "version_no": draft.approval.version_no,
                "content_sha256": draft.approval.content_sha256,
                "approved_at": draft.approval.approved_at,
            },
            "versions": [
                {
                    "version_no": version.version_no,
                    "source": version.source,
                    "subject": version.subject,
                    "body": version.body,
                    "recipient": version.recipient,
                    "cv_version_id": version.cv_version_id,
                    "flags": list(version.flags),
                    "created_at": version.created_at,
                }
                for version in draft.history
            ],
        }
        for draft in list_drafts(connection, user_id=user_id)
    ]


# --------------------------------------------------------------------------- #
# template
# --------------------------------------------------------------------------- #


def salutation_for(member: faculty_service.FacultyMember) -> str:
    """'Dear Professor X,' only when the verified title says so; else 'Dear X,'."""

    if member.title and "professor" in member.title.casefold():
        return f"Dear Professor {member.full_name},"
    return f"Dear {member.full_name},"


def signature_name(profile: profiles.StudentProfile) -> str:
    return (profile.preferred_name or profile.full_name).strip()


def compose(
    profile: profiles.StudentProfile,
    member: faculty_service.FacultyMember,
    attachment: cv.CvVersion | None,
) -> tuple[str, str, list[dict[str, str]], list[str]]:
    """Subject, body, evidence and flags from verified facts only."""

    evidence: list[dict[str, str]] = []
    flags: list[str] = []
    keywords = _phrases(profile.research_keywords)

    paper, paper_matched = _relevant_paper(member, keywords)
    topic, topic_matched = _relevant_topic(member, keywords)
    if paper is not None:
        year = f" ({paper.year})" if paper.year else ""
        hook = f'Your paper "{paper.title}"{year} caught my interest'
        subject_topic = paper.title
        evidence.append({"claim": f"Paper: {paper.title}", "source": paper.url})
        if not paper_matched:
            flags.append(
                "No paper matches your research keywords; the newest paper is referenced. "
                "Check it fits, or choose another."
            )
    elif topic is not None:
        hook = f"Your work on {topic} caught my interest"
        subject_topic = topic
        evidence.append({"claim": f"Research interest: {topic}", "source": member.profile_url})
        if not topic_matched:
            flags.append(
                "No research interest matches your keywords; the first stated one is used."
            )
        flags.append(
            "No attributed paper for this professor; the draft refers to a research topic."
        )
    else:
        hook = "Your group's research caught my interest"
        subject_topic = "research internship"
        flags.append(
            "No paper or research interest is stated for this professor; add a specific "
            "reference before approving."
        )

    salutation = salutation_for(member)
    evidence.append({"claim": f"Name: {member.full_name}", "source": member.profile_url})

    intro = _introduction(profile, flags)
    lines = _matching_lines(attachment, member, keywords)
    if lines:
        joined = "\n".join(f"- {line}" for line in lines)
        alignment = f"It connects with work I have done:\n{joined}"
        for line in lines:
            source = (
                "your CV approved for this professor"
                if attachment is not None and attachment.kind == "tailored"
                else "your original CV"
            )
            evidence.append({"claim": f"Your CV: {line}", "source": source})
    else:
        alignment = ""
        flags.append("No line of your CV matched this professor; add your own sentence on fit.")

    period = _period(profile)
    ask = f"Would you consider me for a research internship in your group{period}?" + (
        " My CV is attached." if attachment else ""
    )
    name = profile.preferred_name or profile.full_name
    parts = [
        salutation,
        intro,
        f"{hook}." + (f" {alignment}" if alignment and "\n" not in alignment else ""),
    ]
    if alignment and "\n" in alignment:
        parts.append(alignment)
    parts.extend(
        [ask, "Thank you for your time.", f"Kind regards,\n{name}\n{profile.contact_email}"]
    )
    body = "\n\n".join(part for part in parts if part)
    # Kept within the lint's subject limit so a generated draft never warns
    # subject_long (QA n1 on #52); the full title stays in the body.
    subject = _clip(f"Research internship inquiry: {subject_topic}", lint.MAX_SUBJECT_LENGTH)
    if attachment is None:
        flags.append("No CV version is attached; choose your original or an approved version.")
    return subject, body, evidence, flags


def _introduction(profile: profiles.StudentProfile, flags: list[str]) -> str:
    name = profile.preferred_name or profile.full_name
    degree = _DEGREE_LABELS.get(profile.degree_type.value, "") if profile.degree_type else ""
    pieces = [f"My name is {name}"]
    if degree and profile.institution:
        pieces.append(f", a {degree} student at {profile.institution}")
    elif profile.institution:
        pieces.append(f", a student at {profile.institution}")
    elif degree:
        pieces.append(f", a {degree} student")
    else:
        flags.append("Your profile has no degree or institution; the introduction is minimal.")
    if profile.department and profile.institution:
        pieces.append(f" ({profile.department})")
    return "".join(pieces) + "."


def _period(profile: profiles.StudentProfile) -> str:
    if profile.internship_start and profile.internship_end:
        return f" from {_month(profile.internship_start)} to {_month(profile.internship_end)}"
    return ""


def _month(value: date) -> str:
    return value.strftime("%B %Y")


def _relevant_paper(
    member: faculty_service.FacultyMember, keywords: Sequence[str]
) -> tuple[faculty_service.Publication | None, bool]:
    """The newest paper matching the student's keywords, else the newest paper.

    The flag says whether it matched, so a fallback is reported (QA n1 on #51).
    """

    papers = list(member.publications) or list(member.highlighted_publications)
    for paper in papers:  # newest first already
        title = " ".join(_tokens(paper.title))
        if any(_phrase_credit(keyword, (title,))[0] for keyword in keywords):
            return paper, True
    return (papers[0] if papers else None), False


def _relevant_topic(
    member: faculty_service.FacultyMember, keywords: Sequence[str]
) -> tuple[str | None, bool]:
    for interest in member.research_interests:
        phrase = " ".join(_tokens(interest))
        if any(_phrase_credit(keyword, (phrase,))[0] for keyword in keywords):
            return interest, True
    return (member.research_interests[0] if member.research_interests else None), False


def _matching_lines(
    attachment: cv.CvVersion | None,
    member: faculty_service.FacultyMember,
    keywords: Sequence[str],
) -> list[str]:
    if attachment is None:
        return []
    terms = _phrases((*member.research_interests, *(p.title for p in member.publications)))
    scored: list[tuple[float, int, str]] = []
    position = 0
    for section in attachment.sections:
        if section.kind not in ("experience", "projects", "publications"):
            continue
        for line in section.bullets:
            score, _ = _line_match(line, terms)
            if score:
                scored.append((-score, position, line))
            position += 1
    return [line for _, _, line in sorted(scored)[:MAX_EVIDENCE_LINES]]


def _attachment(
    connection: sqlite3.Connection, user_id: int, faculty_id: int, cv_version_id: int | None
) -> cv.CvVersion | None:
    """The chosen CV version, or the approved one for this professor, or the original.

    A tailored version for another target is refused: it was approved for
    someone else (§3.7, ADR-026).
    """

    if cv_version_id is not None:
        version = cv.get_version(connection, user_id=user_id, version_id=cv_version_id)
        if version.kind == "tailored" and (
            version.target_type != "faculty" or version.target_id != faculty_id
        ):
            raise DraftError(
                "that CV version was approved for a different professor or program; "
                "attach your original or the version approved for this professor.",
                code="draft_wrong_cv",
            )
        return version
    rows = connection.execute(
        "SELECT id, kind FROM cv_versions WHERE user_id = ? AND ("
        "(kind = 'tailored' AND target_type = 'faculty' AND target_id = ?) OR kind = 'original'"
        ") ORDER BY kind = 'tailored' DESC, id DESC LIMIT 1",
        (user_id, faculty_id),
    ).fetchone()
    if rows is None:
        return None
    try:
        return cv.get_version(connection, user_id=user_id, version_id=int(rows["id"]))
    except CvVersionNotFoundError:
        return None


# --------------------------------------------------------------------------- #
# storage
# --------------------------------------------------------------------------- #


def _clean_body(body: str) -> str:
    lines = [line.rstrip() for line in body.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return "\n".join(lines).strip()


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def normalised_body_hash(body: str) -> str:
    """Case-, whitespace- and punctuation-insensitive hash for the duplicate check."""

    return hashlib.sha256(" ".join(_tokens(body)).encode("utf-8")).hexdigest()


def content_hash(
    subject: str,
    body: str,
    recipient: str | None,
    cv_version_id: int | None,
    sender_account_id: int | None = None,
) -> str:
    """The exact content an approval binds to: text, recipient, attachment, sender.

    The sender joins the hash only when one is set, so hashes stored before
    Phase 9c (no sender) stay valid.
    """

    parts: list[object] = [subject, body, recipient, cv_version_id]
    if sender_account_id is not None:
        parts.append(sender_account_id)
    payload = json.dumps(parts, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _store(
    connection: sqlite3.Connection,
    *,
    user_id: int,
    faculty_id: int,
    source: str,
    subject: str,
    body: str,
    recipient: str | None,
    cv_version_id: int | None,
    evidence: list[dict[str, str]],
    flags: list[str],
    sender_account_id: int | None = None,
    follow_up_of_send_id: int | None = None,
    own_transaction: bool = True,
    reply_to_reply_id: int | None = None,
) -> Draft:
    stamp = db.utc_now()
    content = content_hash(subject, body, recipient, cv_version_id, sender_account_id)
    with db.transaction(connection) if own_transaction else contextlib.nullcontext():
        connection.execute(
            "INSERT INTO email_drafts (user_id, target_type, target_id, created_at, updated_at) "
            "VALUES (?, 'faculty', ?, ?, ?) ON CONFLICT (user_id, target_type, target_id) "
            "DO UPDATE SET updated_at = excluded.updated_at",
            (user_id, faculty_id, stamp, stamp),
        )
        draft_id = int(
            connection.execute(
                "SELECT id FROM email_drafts WHERE user_id = ? AND target_type = 'faculty' "
                "AND target_id = ?",
                (user_id, faculty_id),
            ).fetchone()[0]
        )
        next_no = int(
            connection.execute(
                "SELECT COALESCE(MAX(version_no), 0) + 1 FROM draft_versions WHERE draft_id = ?",
                (draft_id,),
            ).fetchone()[0]
        )
        connection.execute(
            "INSERT INTO draft_versions (draft_id, user_id, version_no, source, subject, body, "
            "recipient, cv_version_id, sender_account_id, evidence_json, flags_json, "
            "body_norm_sha256, content_sha256, created_at, follow_up_of_send_id, "
            "reply_to_reply_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                draft_id,
                user_id,
                next_no,
                source,
                subject,
                body,
                recipient,
                cv_version_id,
                sender_account_id,
                json.dumps(evidence, ensure_ascii=False),
                json.dumps(list(dict.fromkeys(flags)), ensure_ascii=False),
                normalised_body_hash(body),
                content,
                stamp,
                follow_up_of_send_id,
                reply_to_reply_id,
            ),
        )
        connection.execute(
            "DELETE FROM draft_versions WHERE draft_id = ? AND version_no <= ?",
            (draft_id, next_no - MAX_VERSIONS),
        )
        db.record_audit_event(
            connection,
            actor=f"user:{user_id}",
            action=f"draft.{source}",
            outcome="success",
            target_type="email_draft",
            target_id=str(draft_id),
            metadata={"version_no": next_no, "content_sha256": content},
        )
    return get_draft(connection, user_id=user_id, draft_id=draft_id)


def _row_to_version(row: sqlite3.Row) -> DraftVersion:
    return DraftVersion(
        id=int(row["id"]),
        version_no=int(row["version_no"]),
        source=str(row["source"]),
        subject=str(row["subject"]),
        body=str(row["body"]),
        recipient=None if row["recipient"] is None else str(row["recipient"]),
        cv_version_id=None if row["cv_version_id"] is None else int(row["cv_version_id"]),
        sender_account_id=None
        if row["sender_account_id"] is None
        else int(row["sender_account_id"]),
        evidence=tuple(json.loads(row["evidence_json"])),
        flags=tuple(json.loads(row["flags_json"])),
        body_norm_sha256=str(row["body_norm_sha256"]),
        content_sha256=str(row["content_sha256"]),
        created_at=str(row["created_at"]),
        follow_up_of_send_id=None
        if row["follow_up_of_send_id"] is None
        else int(row["follow_up_of_send_id"]),
        reply_to_reply_id=None
        if row["reply_to_reply_id"] is None
        else int(row["reply_to_reply_id"]),
    )


def references(version: DraftVersion) -> tuple[str, ...]:
    """The verified paper titles and topics the body must still mention."""

    found: list[str] = []
    for item in version.evidence:
        claim = item.get("claim", "")
        for prefix in ("Paper: ", "Research interest: "):
            if claim.startswith(prefix):
                found.append(claim.removeprefix(prefix))
    return tuple(found)


def lint_draft(
    connection: sqlite3.Connection,
    *,
    user_id: int,
    draft_id: int,
    require_sender: bool = False,
) -> tuple[lint.Finding, ...]:
    """§14.2 findings for the draft's current version (one indexed duplicate lookup).

    ``require_sender`` is set when Gmail is enabled: a draft can then only be
    approved with a chosen account, whose real address and display name are
    checked (``sender_noreply``, ``sender_name_missing``).
    """

    draft = get_draft(connection, user_id=user_id, draft_id=draft_id)
    return lint_version(
        connection,
        user_id=user_id,
        draft_id=draft_id,
        version=draft.current,
        require_sender=require_sender,
    )


def lint_version(
    connection: sqlite3.Connection,
    *,
    user_id: int,
    draft_id: int,
    version: DraftVersion,
    require_sender: bool = False,
) -> tuple[lint.Finding, ...]:
    """Lint one already-loaded version (the batch review avoids loading history)."""

    sender = None
    if version.sender_account_id is not None:
        try:
            sender = email_accounts.get_account(
                connection, user_id=user_id, account_id=version.sender_account_id
            )
        except email_accounts.EmailAccountError:
            sender = None
    return lint.lint(
        lint.LintInput(
            subject=version.subject,
            body=version.body,
            recipient=version.recipient,
            attachment_kinds=("cv",) if version.cv_version_id is not None else (),
            duplicate_draft_ids=duplicates(
                connection,
                user_id=user_id,
                draft_id=draft_id,
                body_norm_sha256=version.body_norm_sha256,
            ),
            references=references(version),
            # Google's profile name; None (no name on the Google account) is not
            # checked here: Phase 10 falls back to the student's own name.
            sender_name=None if sender is None else sender.display_name,
            sender_address=None if sender is None else sender.email,
            require_sender=require_sender,
            recipient_suppressed=suppression.reason_for(
                connection, user_id=user_id, address=version.recipient
            )
            is not None,
            follow_up_of=_followed_subject(connection, version.follow_up_of_send_id)
            or _replied_subject(connection, version.reply_to_reply_id),
        )
    )


def _replied_subject(connection: sqlite3.Connection, reply_id: int | None) -> str | None:
    """The subject of our email that a classified reply answered (for a response)."""

    if reply_id is None:
        return None
    row = connection.execute(
        "SELECT send_id FROM email_replies WHERE id = ?", (reply_id,)
    ).fetchone()
    return None if row is None or row[0] is None else _followed_subject(connection, int(row[0]))


def _followed_subject(connection: sqlite3.Connection, send_id: int | None) -> str | None:
    """The subject of the email a follow-up version follows up, if any."""

    if send_id is None:
        return None
    row = connection.execute(
        "SELECT v.subject FROM email_sends AS s JOIN draft_versions AS v "
        "ON v.draft_id = s.draft_id AND v.version_no = s.version_no WHERE s.id = ?",
        (send_id,),
    ).fetchone()
    return None if row is None else str(row[0])


# --------------------------------------------------------------------------- #
# approval (Phase 8c)
# --------------------------------------------------------------------------- #


def live_content_hash(version: DraftVersion) -> str:
    """Recomputed from the row as it is now, never trusted from storage.

    ``cv_version_id`` may have become NULL when a CV version was deleted, so
    the stored ``content_sha256`` can be stale (QA n3 on #51).
    """

    return content_hash(
        version.subject,
        version.body,
        version.recipient,
        version.cv_version_id,
        version.sender_account_id,
    )


def _valid_approval(
    connection: sqlite3.Connection, draft_id: int, current: DraftVersion
) -> Approval | None:
    row = connection.execute(
        "SELECT draft_version_id, content_sha256, approved_at FROM email_approvals "
        "WHERE draft_id = ?",
        (draft_id,),
    ).fetchone()
    if row is None:
        return None
    if int(row["draft_version_id"]) != current.id or row["content_sha256"] != live_content_hash(
        current
    ):
        return None
    return Approval(
        version_no=current.version_no,
        content_sha256=str(row["content_sha256"]),
        approved_at=str(row["approved_at"]),
    )


def approve(
    connection: sqlite3.Connection,
    *,
    user_id: int,
    draft_id: int,
    version_no: int,
    now: datetime | None = None,
    require_sender: bool = False,
    batch_id: str | None = None,
) -> Draft:
    """Approve the exact version the student reviewed, after every check passes.

    * ``version_no`` must still be the current version (``draft_changed``);
    * the recipient must still be the professor's verified, current address
      (``draft_recipient_unverified``);
    * no lint finding may be blocking (``draft_lint_blocked``).

    The approval stores the content hash recomputed from the current row. Any
    later change clears it in the database (migration 17 triggers).
    """

    moment = now or datetime.now(UTC)
    draft = get_draft(connection, user_id=user_id, draft_id=draft_id)
    current = draft.current
    if current.version_no != version_no:
        raise DraftError(
            f"the draft changed since you reviewed it (now version {current.version_no}); "
            "review the latest text before approving.",
            code="draft_changed",
        )
    member = faculty_service.get_faculty(connection, draft.target_id, now=moment)
    verified = faculty_service.public_email(member) if member.contact_sendable else None
    if current.recipient is None or verified != current.recipient:
        raise DraftError(
            "the professor's email is no longer verified and current; regenerate the draft "
            "after it is verified again.",
            code="draft_recipient_unverified",
        )
    blocked = lint.blocking(
        lint_draft(connection, user_id=user_id, draft_id=draft_id, require_sender=require_sender)
    )
    if blocked:
        raise DraftError(
            "fix these before approving: " + ", ".join(f.code for f in blocked) + ".",
            code="draft_lint_blocked",
        )
    digest = live_content_hash(current)
    with db.transaction(connection):
        connection.execute(
            "INSERT INTO email_approvals (draft_id, user_id, draft_version_id, content_sha256, "
            "approved_at) VALUES (?, ?, ?, ?, ?) ON CONFLICT (draft_id) DO UPDATE SET "
            "draft_version_id = excluded.draft_version_id, "
            "content_sha256 = excluded.content_sha256, approved_at = excluded.approved_at",
            (draft_id, user_id, current.id, digest, moment.isoformat()),
        )
        db.record_audit_event(
            connection,
            actor=f"user:{user_id}",
            action="draft.approved",
            outcome="success",
            target_type="email_draft",
            target_id=str(draft_id),
            metadata={
                "version_no": current.version_no,
                "content_sha256": digest,
                **({"batch_id": batch_id} if batch_id else {}),
            },
        )
    return get_draft(connection, user_id=user_id, draft_id=draft_id)


def withdraw_approval(connection: sqlite3.Connection, *, user_id: int, draft_id: int) -> Draft:
    """Undo an approval before anything is sent. A no-op when none exists."""

    get_draft(connection, user_id=user_id, draft_id=draft_id)
    with db.transaction(connection):
        cursor = connection.execute(
            "DELETE FROM email_approvals WHERE draft_id = ? AND user_id = ?", (draft_id, user_id)
        )
        if cursor.rowcount:
            db.record_audit_event(
                connection,
                actor=f"user:{user_id}",
                action="draft.approval_withdrawn",
                outcome="success",
                target_type="email_draft",
                target_id=str(draft_id),
                metadata={},
            )
    return get_draft(connection, user_id=user_id, draft_id=draft_id)
