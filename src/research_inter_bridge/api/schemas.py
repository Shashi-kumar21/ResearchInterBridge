"""Request and response bodies for the JSON API.

Rules enforced here:

* Every request model forbids unknown fields, so a misspelt key fails loudly
  instead of being ignored (a typo must never look like consent).
* The password is a plain :class:`str` on purpose. Password policy lives in
  :func:`research_inter_bridge.auth.validate_password`, and keeping it out of the
  schema means a rejected password is never echoed back in a validation error.
* Response models carry no password, hash, token hash or filesystem path.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _StrictModel(BaseModel):
    """Base model that rejects unknown fields."""

    model_config = ConfigDict(extra="forbid")


class RegisterRequest(_StrictModel):
    email: str
    password: str
    consents: list[str] = Field(default_factory=list)


class LoginRequest(_StrictModel):
    email: str
    password: str


class ConsentRequest(_StrictModel):
    kind: str


class DeleteAccountRequest(_StrictModel):
    password: str
    #: The student types DELETE to confirm (Phase 12d).
    confirm: Literal["DELETE"]


class AccountRevokeOut(BaseModel):
    email: str
    #: revoked, failed, timeout or not_attempted.
    result: str


class DeletionOut(BaseModel):
    """What happened, per Gmail account, so the student knows what is left to do."""

    accounts: list[AccountRevokeOut]
    send_in_flight: bool
    cancelled_sends: int
    google_permissions_url: str


class AccountOut(BaseModel):
    user_id: int
    email: str
    created_at: str


class SessionOut(BaseModel):
    account: AccountOut
    expires_at: str


class ConsentStateOut(BaseModel):
    kind: str
    text: str
    granted: bool


class ConsentCatalogueItemOut(BaseModel):
    kind: str
    text: str
    required_for_registration: bool


class ConsentCatalogueOut(BaseModel):
    policy_version: str
    consents: list[ConsentCatalogueItemOut]


class ConsentListOut(BaseModel):
    policy_version: str
    consents: list[ConsentStateOut]


class ConsentAcceptedOut(BaseModel):
    policy_version: str
    kind: str
    already_granted: bool


class MeOut(BaseModel):
    account: AccountOut
    expires_at: str
    consents: list[ConsentStateOut]


class HealthOut(BaseModel):
    """Deliberately narrow: no paths, no exception text, no settings dump."""

    ok: bool
    schema_version: int
    expected_schema_version: int
    checks: dict[str, bool]


class ErrorDetail(BaseModel):
    code: str
    message: str


class ErrorOut(BaseModel):
    error: ErrorDetail


# --------------------------------------------------------------------------- #
# profile
# --------------------------------------------------------------------------- #


class ProfileRequest(_StrictModel):
    """The profile fields a student may edit.

    ``user_id``, ``consent_given_at`` and the timestamps are deliberately absent:
    the server derives them from the session and the consent ledger, so a payload
    cannot claim a consent or write to another student's row.
    """

    full_name: str
    contact_email: str
    preferred_name: str | None = None
    phone: str | None = None
    institution: str | None = None
    department: str | None = None
    country: str | None = None
    degree_type: str | None = None
    current_year: int | None = None
    expected_graduation: str | None = None
    gpa: float | None = Field(default=None, allow_inf_nan=False)
    gpa_scale: float | None = Field(default=None, allow_inf_nan=False)
    coursework: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    research_keywords: list[str] = Field(default_factory=list)
    target_countries: list[str] = Field(default_factory=list)
    internship_start: str | None = None
    internship_end: str | None = None
    funding_required: bool | None = None


class ProfileOut(_StrictModel):
    user_id: int
    full_name: str
    contact_email: str
    preferred_name: str | None
    phone: str | None
    institution: str | None
    department: str | None
    country: str | None
    degree_type: str | None
    current_year: int | None
    expected_graduation: str | None
    gpa: float | None
    gpa_scale: float | None
    coursework: list[str]
    skills: list[str]
    research_keywords: list[str]
    target_countries: list[str]
    internship_start: str | None
    internship_end: str | None
    funding_required: bool | None
    consent_given_at: str | None
    created_at: str | None
    updated_at: str | None
    completeness_percent: int
    completeness_missing: list[str]


# --------------------------------------------------------------------------- #
# documents
# --------------------------------------------------------------------------- #


class DocumentOut(BaseModel):
    """One stored document. Never carries ``storage_path`` or the file bytes."""

    id: int
    kind: str
    display_name: str
    media_type: str
    size_bytes: int
    status: str
    sha256: str
    uploaded_at: str
    parsed_at: str | None
    parse_error: str | None


class DocumentListOut(BaseModel):
    documents: list[DocumentOut]


class ParseOut(BaseModel):
    document: DocumentOut
    character_count: int
    fact_count: int


# --------------------------------------------------------------------------- #
# facts
# --------------------------------------------------------------------------- #


class FactOut(BaseModel):
    id: int
    field: str
    value: str
    source: str
    source_name: str | None = None
    status: str
    confidence: float | None


class FactGroupOut(BaseModel):
    field: str
    pending: list[FactOut]
    confirmed: list[FactOut]
    has_conflict: bool


class FactListOut(BaseModel):
    groups: list[FactGroupOut]


class FactUpdateRequest(_StrictModel):
    """Confirm or reject one candidate.

    ``corrected_value`` replaces the extracted text instead of accepting it; it is
    only meaningful when confirming, and the service rejects a blank value.
    """

    status: Literal["confirmed", "rejected"]
    corrected_value: str | None = None


class FactUpdateOut(BaseModel):
    fact_id: int
    status: str
    already_set: bool


class FactApplyRequest(_StrictModel):
    fields: list[str] | None = None
    overwrite: bool = False


class FactApplyOut(BaseModel):
    applied: list[str]


# --------------------------------------------------------------------------- #
# research browsing (§13.2)
# --------------------------------------------------------------------------- #


class ProgramOut(BaseModel):
    """A cached program with everything the browse/detail screen needs.

    ``stale`` is per row: a stale program may be shown for orientation but is
    never presented as verified for outreach or deadline decisions.
    """

    id: int
    name: str
    institution: str | None
    institution_id: int | None
    department: str | None
    department_id: int | None
    country: str | None
    opportunity_type: str | None
    degree_level: str | None
    research_areas: list[str]
    official_url: str
    evidence_urls: list[str]
    eligibility: list[str]
    application_method: str | None
    opening_date: str | None
    closing_date: str | None
    start_date: str | None
    duration: str | None
    stipend: str | None
    tuition: str | None
    accommodation: str | None
    required_documents: list[str]
    status: str
    confidence: float | None
    last_checked_at: str | None
    stale: bool


class ProgramListOut(BaseModel):
    programs: list[ProgramOut]
    total: int
    limit: int
    offset: int


class InstitutionOut(BaseModel):
    id: int
    name: str
    country: str | None
    website_url: str | None
    program_count: int
    department_count: int
    faculty_count: int
    last_checked_at: str | None
    stale: bool


class InstitutionListOut(BaseModel):
    institutions: list[InstitutionOut]
    total: int
    limit: int
    offset: int


class DepartmentOut(BaseModel):
    id: int
    institution_id: int
    name: str
    website_url: str | None
    program_count: int
    faculty_count: int
    last_checked_at: str | None
    stale: bool


class DepartmentListOut(BaseModel):
    institution: InstitutionOut
    departments: list[DepartmentOut]
    total: int
    limit: int
    offset: int


class PublicationOut(BaseModel):
    """A paper attributed to a faculty member by a stated identifier (ADR-020)."""

    id: int
    title: str
    year: int | None
    doi: str | None
    url: str
    venue: str | None
    authors: list[str]
    recent: bool
    last_checked_at: str | None
    stale: bool


class PublicationDetailOut(PublicationOut):
    abstract: str | None


class FacultyOut(BaseModel):
    """A cached faculty profile for the browse screen.

    ``email`` is set only for a verified address (ADR-021); an unverified one is
    represented by ``email_status`` and ``email_source_url`` alone. Outreach
    must gate on ``contact_sendable``, never on the presence of ``email``: a
    stale record keeps its verified address visible but is not sendable.
    """

    id: int
    full_name: str
    title: str | None
    institution: str
    institution_id: int
    department: str | None
    department_id: int | None
    country: str | None
    lab_name: str | None
    profile_url: str
    evidence_urls: list[str]
    research_interests: list[str]
    email: str | None
    email_status: Literal["verified", "unverified", "unavailable"]
    email_source_url: str | None
    contact_sendable: bool
    orcid: str | None
    recruitment_evidence_url: str | None
    highlighted_publications: list[PublicationOut]
    publication_count: int
    confidence: float | None
    last_checked_at: str | None
    stale: bool


class FacultyDetailOut(FacultyOut):
    """One faculty member with every attributed paper, newest first."""

    publications: list[PublicationDetailOut]


class FacultyListOut(BaseModel):
    faculty: list[FacultyOut]
    total: int
    limit: int
    offset: int


# --------------------------------------------------------------------------- #
# matching and shortlist (Phase 6, ADR-022)
# --------------------------------------------------------------------------- #


class GateOut(BaseModel):
    """A hard eligibility condition. ``unknown`` means the source did not say."""

    key: str
    label: str
    status: Literal["pass", "fail", "unknown"]
    reason: str


class FactorOut(BaseModel):
    key: str
    label: str
    weight: float
    credit: float
    points: float
    status: Literal["met", "partial", "unmet", "unknown", "not_applicable"]
    reason: str
    matched: list[str]


class MatchOut(BaseModel):
    """An explained 0-100 score. An ``ineligible`` result is always ranked last."""

    score: int
    eligibility: Literal["eligible", "ineligible", "unknown", "not_assessed"]
    gates: list[GateOut]
    factors: list[FactorOut]
    gaps: list[str]
    scoring_version: str
    evaluated_on: str


class FacultyMatchOut(BaseModel):
    faculty: FacultyOut
    match: MatchOut
    shortlist_status: Literal["shortlisted", "excluded"] | None


class FacultyMatchListOut(BaseModel):
    items: list[FacultyMatchOut]
    total: int
    limit: int
    offset: int
    #: True when more records matched than one request scores.
    truncated: bool


class ProgramMatchOut(BaseModel):
    program: ProgramOut
    match: MatchOut
    shortlist_status: Literal["shortlisted", "excluded"] | None


class ProgramMatchListOut(BaseModel):
    items: list[ProgramMatchOut]
    total: int
    limit: int
    offset: int
    truncated: bool


class ShortlistTarget(_StrictModel):
    type: Literal["faculty", "program"]
    id: int = Field(ge=1)


class ShortlistChangeRequest(_StrictModel):
    """A multi-select change; at most 50 targets per request."""

    items: list[ShortlistTarget] = Field(min_length=1, max_length=50)


class ShortlistChangeOut(BaseModel):
    changed: list[ShortlistTarget]
    unchanged: list[ShortlistTarget]


class SnapshotOut(BaseModel):
    """The explained score stored when the target was shortlisted or refreshed."""

    score: int
    eligibility: Literal["eligible", "ineligible", "unknown", "not_assessed"]
    scoring_version: str
    evaluated_on: str
    gates: list[GateOut]
    factors: list[FactorOut]
    gaps: list[str]
    created_at: str


class ShortlistEntryOut(BaseModel):
    id: int
    target_type: Literal["faculty", "program"]
    target_id: int
    #: ``None`` when the cached record no longer exists.
    target_name: str | None
    status: Literal["shortlisted", "excluded"]
    snapshot: SnapshotOut | None
    #: False when the profile or record changed since the snapshot; refresh to
    #: store a new one. ``None`` when there is nothing to compare.
    current: bool | None
    created_at: str
    updated_at: str


class ShortlistListOut(BaseModel):
    items: list[ShortlistEntryOut]


# --------------------------------------------------------------------------- #
# CV versions and suggestions (Phase 7, ADR-024)
# --------------------------------------------------------------------------- #


class CvSectionOut(BaseModel):
    kind: str
    heading: str | None
    bullets: list[str]


class CvVersionOut(BaseModel):
    """A CV version. ``original`` is immutable; ``tailored`` exists only after approval."""

    id: int
    document_id: int
    kind: Literal["original", "tailored"]
    parent_version_id: int | None
    target_type: Literal["faculty", "program"] | None
    target_id: int | None
    #: The professor's or program's name for a tailored version (QA n1 on #48).
    target_name: str | None = None
    sections: list[CvSectionOut]
    created_at: str
    approved_at: str | None


class CvVersionListOut(BaseModel):
    versions: list[CvVersionOut]


class CvOriginalRequest(_StrictModel):
    document_id: int = Field(ge=1)


class CvAnalysisRequest(_StrictModel):
    version_id: int = Field(ge=1)
    target_type: Literal["faculty", "program"]
    target_id: int = Field(ge=1)


class CvSuggestionOut(BaseModel):
    """A pending or decided suggestion. ``after`` reuses only the student's content."""

    id: int
    kind: Literal["reorder_sections", "reorder_bullets", "surface_skill", "flag_vague"]
    section: int | None
    bullet: int | None
    before: list[str]
    after: list[str]
    reason: str
    evidence: list[str]
    status: Literal["pending", "accepted", "rejected", "edited"]
    edited_text: str | None


class CvAnalysisOut(BaseModel):
    id: int
    version_id: int
    target_type: Literal["faculty", "program"]
    target_id: int
    target_name: str
    rules_version: str
    created_at: str
    suggestions: list[CvSuggestionOut]


class CvDecisionRequest(_StrictModel):
    status: Literal["pending", "accepted", "rejected", "edited"]
    edited_text: str | None = Field(default=None, max_length=500)


class CvDiffLineOut(BaseModel):
    op: Literal["same", "added", "removed"]
    line: str


class CvPreviewOut(BaseModel):
    """What approving now would produce, as sections and a line diff vs the parent."""

    sections: list[CvSectionOut]
    diff: list[CvDiffLineOut]
    applied: int


class CvApprovalOut(BaseModel):
    version: CvVersionOut
    diff: list[CvDiffLineOut]


# --------------------------------------------------------------------------- #
# email drafts (Phase 8, ADR-026)
# --------------------------------------------------------------------------- #


class DraftCreateRequest(_StrictModel):
    faculty_id: int = Field(ge=1)
    cv_version_id: int | None = Field(default=None, ge=1)


class DraftEditRequest(_StrictModel):
    subject: str = Field(max_length=200)
    body: str = Field(max_length=10_000)


class DraftSenderRequest(_StrictModel):
    """One of the student's connected accounts, or null to clear the choice."""

    account_id: int | None = Field(default=None, ge=1)


class DraftApproveRequest(_StrictModel):
    """The version number the student reviewed; approval fails if it changed."""

    version_no: int = Field(ge=1)


class LintFindingOut(BaseModel):
    code: str
    level: Literal["block", "warn"]
    message: str


class DraftEvidenceOut(BaseModel):
    claim: str
    source: str


class DraftVersionOut(BaseModel):
    version_no: int
    source: Literal["generated", "edited"]
    subject: str
    body: str
    recipient: str | None
    cv_version_id: int | None
    #: The connected Gmail account this version is sent from; None if not chosen
    #: or disconnected since.
    sender_account_id: int | None
    sender_email: str | None
    #: Set when this version is the follow-up to an earlier send (Phase 11d).
    follow_up_of_send_id: int | None = None
    #: Set when this version answers a classified reply (Phase 11e).
    reply_to_reply_id: int | None = None
    evidence: list[DraftEvidenceOut]
    flags: list[str]
    created_at: str


class DraftApprovalOut(BaseModel):
    version_no: int
    content_sha256: str
    approved_at: str


class DraftOut(BaseModel):
    """A draft with its current version, history and live lint. Text is plain."""

    id: int
    target_type: Literal["faculty"]
    target_id: int
    target_name: str
    current: DraftVersionOut
    history: list[DraftVersionOut]
    lint: list[LintFindingOut]
    approval: DraftApprovalOut | None
    created_at: str
    updated_at: str


class DraftSummaryOut(BaseModel):
    id: int
    target_id: int
    target_name: str
    subject: str
    version_no: int
    recipient: str | None
    flag_count: int
    approved: bool
    #: The current version is a prepared follow-up awaiting approval (Phase 11d).
    follow_up: bool = False
    #: The current version is a response to a reply, not yet approved (Phase 11e).
    response: bool = False
    #: The latest send's status, or None if never sent (Phase 10).
    send_status: (
        Literal["queued", "sending", "sent", "failed", "cancelled", "unknown", "paused"] | None
    ) = None
    updated_at: str


class DraftListOut(BaseModel):
    drafts: list[DraftSummaryOut]


# --------------------------------------------------------------------------- #
# connected email accounts (Phase 9, ADR-027)
# --------------------------------------------------------------------------- #


class EmailAccountOut(BaseModel):
    """A connected account. No token is ever part of a response."""

    id: int
    provider: Literal["gmail"]
    email: str
    display_name: str | None
    scopes: list[str]
    connected_at: str
    #: Google refused the stored token: reconnect before sending from it.
    needs_reauth: bool
    #: Warm-up (ADR-029): day 1-7 while ramping, None once done.
    warmup_day: int | None = None
    #: Emails this account may send in 24 hours right now (min of plan and warm-up).
    daily_ceiling: int = 0
    sent_last_24h: int = 0
    #: Sends paused because of this account (reconnect, then resume all).
    paused_sends: int = 0
    #: Reply tracking is on (ADR-031), and whether Google granted read access.
    reply_tracking: bool = False
    read_permission: bool = False


class EmailAccountListOut(BaseModel):
    accounts: list[EmailAccountOut]
    #: False when this server has Gmail turned off.
    enabled: bool


class OAuthStartOut(BaseModel):
    authorization_url: str


class ReplyTrackingOut(BaseModel):
    """Either tracking is now on, or Google must be asked once for read access."""

    enabled: bool
    authorization_url: str | None = None


# --------------------------------------------------------------------------- #
# sending (Phase 10, ADR-028)
# --------------------------------------------------------------------------- #


class SendRequest(_StrictModel):
    """``confirm_resend`` is needed only after an attempt whose outcome is unknown.

    ``when``: ``now`` (after the 60-second undo window) or ``recommended`` (the
    recipient's next recommended slot, computed on the server; cancellable for
    the whole wait).
    """

    confirm_resend: bool = False
    when: Literal["now", "recommended"] = "now"


class TimezoneRequest(_StrictModel):
    zone: str = Field(min_length=1, max_length=64)


class SendTimingOut(BaseModel):
    """Advice only: the student may always send now."""

    zone: str | None
    zone_source: Literal["confirmed", "country"] | None
    country_code: str | None
    #: Zones to choose from when the country has several (empty otherwise).
    zone_options: list[str]
    suggested_zone: str | None = None
    recipient_now: str | None
    advice_now: list[str]
    recommended_at: str | None
    recommended_reasons: list[str]


class SendOut(BaseModel):
    """A send attempt. Ids, status and times only; never the text."""

    id: int
    draft_id: int
    version_no: int
    status: Literal["queued", "sending", "sent", "failed", "cancelled", "unknown", "paused"]
    send_after: str
    attempts: int
    error_code: str | None
    #: Why a due send is waiting: spacing, account_ceiling or university_cap.
    hold_reason: str | None
    created_at: str
    updated_at: str


class SendAllowanceOut(BaseModel):
    plan: Literal["free", "established"]
    daily_cap: int
    day_left: int


class SendListOut(BaseModel):
    sends: list[SendOut]
    allowance: SendAllowanceOut


class SuppressionRequest(_StrictModel):
    """A manual opt-out: never email this address from this account again."""

    address: str = Field(min_length=3, max_length=254)


class SuppressionOut(BaseModel):
    address: str
    reason: Literal["opt_out", "rejection", "not_interested", "stop"]
    created_at: str


class SuppressionRemoveRequest(_StrictModel):
    address: str = Field(min_length=3, max_length=254)


class ResumeAllOut(BaseModel):
    resumed: int


class SuppressionListOut(BaseModel):
    """Your own list. Global entries (bounces, stop requests) are enforced, not listed."""

    entries: list[SuppressionOut]


# --------------------------------------------------------------------------- #
# batch review and approval (task.md §3.9, ADR-030)
# --------------------------------------------------------------------------- #


class BatchGenerateRequest(_StrictModel):
    faculty_ids: list[int] = Field(min_length=1, max_length=25)


class BatchApproveItem(_StrictModel):
    draft_id: int = Field(ge=1)
    #: The exact version the student reviewed; a newer one is never approved.
    version_no: int = Field(ge=1)


class BatchApproveRequest(_StrictModel):
    items: list[BatchApproveItem] = Field(min_length=1, max_length=25)


class BatchSendRequest(_StrictModel):
    draft_ids: list[int] = Field(min_length=1, max_length=25)
    when: Literal["now", "recommended"] = "recommended"


class BatchItemOut(BaseModel):
    """One item's final state, so nothing about the batch is left to guess."""

    id: int
    ok: bool
    code: str | None
    message: str | None
    draft_id: int | None
    send_id: int | None
    send_after: str | None


class BatchResultOut(BaseModel):
    items: list[BatchItemOut]


class BatchPreviewOut(BaseModel):
    items: list[BatchItemOut]
    #: e.g. {"scheduled": 18, "send_limit_day": 2, "university_cap": 3}
    summary: dict[str, int]


class ReviewItemOut(BaseModel):
    draft_id: int
    version_no: int
    target_id: int
    professor: str
    university: str | None
    recipient: str | None
    subject: str
    body: str
    sender_email: str | None
    cv_label: str | None
    evidence: list[DraftEvidenceOut]
    flags: list[str]
    lint: list[LintFindingOut]
    approved: bool
    zone: str | None
    recommended_at: str | None
    recommended_reasons: list[str]


class ReviewOut(BaseModel):
    items: list[ReviewItemOut]


# --------------------------------------------------------------------------- #
# replies (Phase 11e, ADR-031)
# --------------------------------------------------------------------------- #


ReplyClass = Literal[
    "positive",
    "meeting",
    "documents",
    "neutral",
    "rejection",
    "out_of_office",
    "bounce",
    "stop",
    "needs_review",
]


class ReplyOut(BaseModel):
    """A classified reply: the type and why, never the message text."""

    id: int
    draft_id: int | None
    professor: str
    reply_class: ReplyClass
    confidence: float
    #: Canonical phrases from our rule table that explain the type.
    why: list[str]
    bounce_status: str | None
    return_date: str | None
    received_at: str
    reviewed: bool
    answerable: bool


class ReplyListOut(BaseModel):
    replies: list[ReplyOut]
    #: Unreviewed positive, meeting and document replies (for the notice).
    new_count: int


class ReplyClassRequest(_StrictModel):
    reply_class: ReplyClass


class SendingHealthOut(BaseModel):
    """The student's own sending signals (Phase 11f). Complaints are not visible."""

    plan: Literal["free", "established"]
    sent: int
    first_sent_at: str | None
    window: int
    hard_bounces: int
    hard_bounce_rate: float | None
    stops_recent: int
    unclear_recent: int
    complaints: int | None = None
    complaints_note: str = "Spam complaints are not visible through the Gmail API."
    uncovered: int
    reasons: list[str]
    auto_promotion: bool


class ActivityEventOut(BaseModel):
    """One event about the student: no metadata, ever (ADR-033)."""

    id: int
    action: str
    outcome: str
    occurred_at: str
    target_type: str | None
    target_id: str | None


class ActivityOut(BaseModel):
    events: list[ActivityEventOut]
    #: Pass as ``before`` for the next page; None at the end.
    next_before: int | None


class DeadlineOut(BaseModel):
    program_id: int
    name: str
    closing_date: str
    status: str
    official_url: str | None
    last_checked_at: str | None


class DashboardOut(BaseModel):
    """Counts of stored rows only; each block names its source (Phase 12b)."""

    has_profile: bool
    profile_percent: int
    profile_missing: list[str]
    facts: dict[str, int]
    documents: dict[str, int]
    cv_versions: int
    cv_approved: int
    cv_suggestions_pending: int
    shortlist: dict[str, int]
    deadlines: list[DeadlineOut]
    drafts: dict[str, int]
    sends: dict[str, int]
    replies: dict[str, int]
    follow_ups_pending: int
    accounts: dict[str, int]
    plan: str
    daily_cap: int
    health_reasons: list[str]
    notifications_unread: int


class NotificationOut(BaseModel):
    """What happened and what it points at; never content (ADR-033)."""

    id: int
    kind: str
    target_type: str
    target_id: int | None
    created_at: str
    read_at: str | None
    #: False when the target was deleted since.
    available: bool
    #: For a send target, its draft, so the link opens it.
    draft_id: int | None = None


class NotificationListOut(BaseModel):
    notifications: list[NotificationOut]
    unread: int


class NotificationCountOut(BaseModel):
    unread: int


class ReplyCountOut(BaseModel):
    new_count: int


class ResponseDraftOut(BaseModel):
    draft_id: int
    #: An unapproved response to another reply was set aside; it stays in the history.
    replaced_unapproved: bool = False
