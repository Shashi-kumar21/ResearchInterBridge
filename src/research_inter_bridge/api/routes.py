"""HTTP routes. Every rule they apply lives in the service modules."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, File, Form, Path, Query, Request, Response, UploadFile, status
from fastapi.responses import RedirectResponse

from .. import (
    account_deletion,
    activity,
    auth,
    batch,
    consent,
    cv_suggestions,
    dashboard,
    discovery,
    documents,
    email_accounts,
    facts,
    followups,
    gmail_oauth,
    matching,
    notifications,
    parsing,
    plans,
    profiles,
    ratelimit,
    recommendations,
    replies,
    send_health,
    send_timing,
    sendpolicy,
    sends,
    suppression,
)
from .. import cv as cv_service
from .. import drafts as drafts_service
from .. import faculty as faculty_service
from .. import shortlist as shortlist_service
from ..errors import (
    AuthError,
    DocumentNotFoundError,
    DocumentTooLargeError,
    FactNotFoundError,
    RateLimitError,
)
from ..health import check_health
from .deps import (
    ClientAddress,
    Connection,
    CurrentAccount,
    CurrentSession,
    SettingsDep,
    Token,
    clear_session_cookie,
    consent_states,
    set_session_cookie,
)
from .schemas import (
    AccountOut,
    AccountRevokeOut,
    ActivityEventOut,
    ActivityOut,
    BatchApproveRequest,
    BatchGenerateRequest,
    BatchItemOut,
    BatchPreviewOut,
    BatchResultOut,
    BatchSendRequest,
    ConsentAcceptedOut,
    ConsentCatalogueItemOut,
    ConsentCatalogueOut,
    ConsentListOut,
    ConsentRequest,
    CvAnalysisOut,
    CvAnalysisRequest,
    CvApprovalOut,
    CvDecisionRequest,
    CvDiffLineOut,
    CvOriginalRequest,
    CvPreviewOut,
    CvSectionOut,
    CvSuggestionOut,
    CvVersionListOut,
    CvVersionOut,
    DashboardOut,
    DeadlineOut,
    DeleteAccountRequest,
    DeletionOut,
    DepartmentListOut,
    DepartmentOut,
    DocumentListOut,
    DocumentOut,
    DraftApprovalOut,
    DraftApproveRequest,
    DraftCreateRequest,
    DraftEditRequest,
    DraftEvidenceOut,
    DraftListOut,
    DraftOut,
    DraftSenderRequest,
    DraftSummaryOut,
    DraftVersionOut,
    EmailAccountListOut,
    EmailAccountOut,
    FactApplyOut,
    FactApplyRequest,
    FactGroupOut,
    FactListOut,
    FactorOut,
    FactOut,
    FactUpdateOut,
    FactUpdateRequest,
    FacultyDetailOut,
    FacultyListOut,
    FacultyMatchListOut,
    FacultyMatchOut,
    FacultyOut,
    GateOut,
    HealthOut,
    InstitutionListOut,
    InstitutionOut,
    LintFindingOut,
    LoginRequest,
    MatchOut,
    MeOut,
    NotificationCountOut,
    NotificationListOut,
    NotificationOut,
    OAuthStartOut,
    ParseOut,
    ProfileOut,
    ProfileRequest,
    ProgramListOut,
    ProgramMatchListOut,
    ProgramMatchOut,
    ProgramOut,
    PublicationDetailOut,
    PublicationOut,
    RegisterRequest,
    ReplyClassRequest,
    ReplyCountOut,
    ReplyListOut,
    ReplyOut,
    ReplyTrackingOut,
    ResponseDraftOut,
    ResumeAllOut,
    ReviewItemOut,
    ReviewOut,
    SendAllowanceOut,
    SendingHealthOut,
    SendListOut,
    SendOut,
    SendRequest,
    SendTimingOut,
    SessionOut,
    ShortlistChangeOut,
    ShortlistChangeRequest,
    ShortlistEntryOut,
    ShortlistListOut,
    ShortlistTarget,
    SnapshotOut,
    SuppressionListOut,
    SuppressionOut,
    SuppressionRemoveRequest,
    SuppressionRequest,
    TimezoneRequest,
)

router = APIRouter(prefix="/api")

#: Stable error codes -> HTTP status. Kept next to the routes so a new service
#: error cannot be added without deciding what it means over HTTP.
AUTH_STATUS_CODES: dict[str, int] = {
    "invalid_input": status.HTTP_400_BAD_REQUEST,
    "invalid_credentials": status.HTTP_401_UNAUTHORIZED,
    "invalid_session": status.HTTP_401_UNAUTHORIZED,
    "account_locked": status.HTTP_429_TOO_MANY_REQUESTS,
    "wrong_password": status.HTTP_403_FORBIDDEN,
    "email_taken": status.HTTP_409_CONFLICT,
    "account_missing": status.HTTP_404_NOT_FOUND,
    "internal_error": status.HTTP_500_INTERNAL_SERVER_ERROR,
}

CONSENT_STATUS_CODES: dict[str, int] = {
    "unknown_consent": status.HTTP_400_BAD_REQUEST,
    "consent_required": status.HTTP_403_FORBIDDEN,
}

PROFILE_STATUS_CODES: dict[str, int] = {
    "invalid_profile": status.HTTP_400_BAD_REQUEST,
    "profile_missing": status.HTTP_404_NOT_FOUND,
    "fact_missing": status.HTTP_404_NOT_FOUND,
}

DOCUMENT_STATUS_CODES: dict[str, int] = {
    "invalid_document": status.HTTP_400_BAD_REQUEST,
    "document_missing": status.HTTP_404_NOT_FOUND,
    "document_too_large": status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
    "unsupported_document": status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
    "document_unreadable": status.HTTP_422_UNPROCESSABLE_ENTITY,
    "deletion_incomplete": status.HTTP_409_CONFLICT,
}

DISCOVERY_STATUS_CODES: dict[str, int] = {
    "invalid_discovery": status.HTTP_400_BAD_REQUEST,
    "program_missing": status.HTTP_404_NOT_FOUND,
    "institution_missing": status.HTTP_404_NOT_FOUND,
    "faculty_missing": status.HTTP_404_NOT_FOUND,
    # No adapter is configured for live discovery; the browse routes never
    # raise this, but a future search route must not turn it into a 500.
    "discovery_unavailable": status.HTTP_503_SERVICE_UNAVAILABLE,
}

CV_STATUS_CODES: dict[str, int] = {
    "invalid_cv": status.HTTP_400_BAD_REQUEST,
    "cv_version_missing": status.HTTP_404_NOT_FOUND,
    "cv_run_missing": status.HTTP_404_NOT_FOUND,
    # A re-analysis pruned the run this id belonged to; the screen reloads the
    # latest analysis (QA n3 on #46).
    "cv_suggestion_missing": status.HTTP_404_NOT_FOUND,
    "cv_nothing_accepted": status.HTTP_409_CONFLICT,
    "cv_nothing_changed": status.HTTP_409_CONFLICT,
}

DRAFT_STATUS_CODES: dict[str, int] = {
    "invalid_draft": status.HTTP_400_BAD_REQUEST,
    "draft_missing": status.HTTP_404_NOT_FOUND,
    "draft_wrong_cv": status.HTTP_409_CONFLICT,
    "draft_changed": status.HTTP_409_CONFLICT,
    "draft_recipient_unverified": status.HTTP_409_CONFLICT,
    "draft_lint_blocked": status.HTTP_409_CONFLICT,
}

EMAIL_ACCOUNT_STATUS_CODES: dict[str, int] = {
    "invalid_email_account": status.HTTP_400_BAD_REQUEST,
    "gmail_disabled": status.HTTP_503_SERVICE_UNAVAILABLE,
    "email_account_missing": status.HTTP_404_NOT_FOUND,
    "email_account_taken": status.HTTP_409_CONFLICT,
    "token_unreadable": status.HTTP_409_CONFLICT,
    "oauth_redirect_invalid": status.HTTP_400_BAD_REQUEST,
    "read_scope_missing": status.HTTP_409_CONFLICT,
}

SEND_STATUS_CODES: dict[str, int] = {
    "invalid_send": status.HTTP_400_BAD_REQUEST,
    "send_missing": status.HTTP_404_NOT_FOUND,
    "send_not_approved": status.HTTP_409_CONFLICT,
    "send_sender_missing": status.HTTP_409_CONFLICT,
    "send_reauth_needed": status.HTTP_409_CONFLICT,
    "send_outcome_unknown": status.HTTP_409_CONFLICT,
    "send_already_undone": status.HTTP_409_CONFLICT,
    "too_late": status.HTTP_409_CONFLICT,
    "send_not_paused": status.HTTP_409_CONFLICT,
    "send_timezone_needed": status.HTTP_409_CONFLICT,
    "follow_up_missing": status.HTTP_404_NOT_FOUND,
    "follow_up_suppressed": status.HTTP_409_CONFLICT,
    "follow_up_unverified": status.HTTP_409_CONFLICT,
    "follow_up_already_sent": status.HTTP_409_CONFLICT,
    "follow_up_skipped": status.HTTP_409_CONFLICT,
    "recipient_suppressed": status.HTTP_409_CONFLICT,
    "invalid_suppression": status.HTTP_400_BAD_REQUEST,
    "suppression_missing": status.HTTP_404_NOT_FOUND,
    "suppression_permanent": status.HTTP_409_CONFLICT,
    "batch_empty": status.HTTP_400_BAD_REQUEST,
    "batch_too_large": status.HTTP_400_BAD_REQUEST,
    "batch_duplicate_item": status.HTTP_400_BAD_REQUEST,
    "reply_missing": status.HTTP_404_NOT_FOUND,
    "invalid_reply_class": status.HTTP_400_BAD_REQUEST,
    "reply_is_bounce": status.HTTP_409_CONFLICT,
    "reply_not_answerable": status.HTTP_409_CONFLICT,
    "reply_response_conflict": status.HTTP_409_CONFLICT,
    "notification_missing": status.HTTP_404_NOT_FOUND,
    "reply_subject_too_long": status.HTTP_409_CONFLICT,
    "send_schedule_invalid": status.HTTP_400_BAD_REQUEST,
    "invalid_timezone": status.HTTP_400_BAD_REQUEST,
    "send_limit_day": status.HTTP_429_TOO_MANY_REQUESTS,
    "send_limit_global": status.HTTP_429_TOO_MANY_REQUESTS,
}

SHORTLIST_STATUS_CODES: dict[str, int] = {
    "invalid_shortlist": status.HTTP_400_BAD_REQUEST,
    "shortlist_full": status.HTTP_409_CONFLICT,
    "shortlist_item_missing": status.HTTP_404_NOT_FOUND,
}

#: Bytes read per call when draining an upload. The whole file is never trusted
#: to fit: Starlette spools it to disk, and this cap stops a hostile upload from
#: being pulled into memory before the service's own size check can run.
_UPLOAD_CHUNK_BYTES = 1 << 20


def _account_out(account: auth.Account) -> AccountOut:
    return AccountOut(
        user_id=account.user_id,
        email=account.email,
        created_at=account.created_at,
    )


def _iso(value: object) -> str | None:
    """Render a date for JSON; profiles keep dates, not datetimes."""

    if value is None:
        return None
    isoformat = getattr(value, "isoformat", None)
    return str(isoformat()) if callable(isoformat) else str(value)


def _profile_out(profile: profiles.StudentProfile) -> ProfileOut:
    report = profiles.completeness(profile)
    return ProfileOut(
        user_id=profile.user_id,
        full_name=profile.full_name,
        contact_email=profile.contact_email,
        preferred_name=profile.preferred_name,
        phone=profile.phone,
        institution=profile.institution,
        department=profile.department,
        country=profile.country,
        degree_type=None if profile.degree_type is None else profile.degree_type.value,
        current_year=profile.current_year,
        expected_graduation=_iso(profile.expected_graduation),
        gpa=profile.gpa,
        gpa_scale=profile.gpa_scale,
        coursework=list(profile.coursework),
        skills=list(profile.skills),
        research_keywords=list(profile.research_keywords),
        target_countries=list(profile.target_countries),
        internship_start=_iso(profile.internship_start),
        internship_end=_iso(profile.internship_end),
        funding_required=profile.funding_required,
        consent_given_at=profile.consent_given_at,
        created_at=profile.created_at,
        updated_at=profile.updated_at,
        completeness_percent=report.percent,
        completeness_missing=list(report.missing),
    )


def _document_out(record: documents.DocumentRecord) -> DocumentOut:
    return DocumentOut(
        id=record.id,
        kind=record.kind,
        display_name=record.display_name,
        media_type=record.media_type,
        size_bytes=record.size_bytes,
        status=record.status,
        sha256=record.sha256,
        uploaded_at=record.uploaded_at,
        parsed_at=record.parsed_at,
        parse_error=record.parse_error,
    )


def _fact_out(candidate: facts.FactCandidate) -> FactOut:
    return FactOut(
        id=candidate.id,
        field=candidate.field_name,
        value=candidate.value,
        source=candidate.source,
        source_name=candidate.source_name,
        status=candidate.status,
        confidence=candidate.confidence,
    )


def _group_out(group: facts.FactGroup) -> FactGroupOut:
    return FactGroupOut(
        field=group.field_name,
        pending=[_fact_out(candidate) for candidate in group.pending],
        confirmed=[_fact_out(candidate) for candidate in group.confirmed],
        has_conflict=group.has_conflict,
    )


def _program_out(program: discovery.Program) -> ProgramOut:
    return ProgramOut(
        id=program.id,
        name=program.name,
        institution=program.institution,
        institution_id=program.institution_id,
        department=program.department,
        department_id=program.department_id,
        country=program.country,
        opportunity_type=program.opportunity_type,
        degree_level=program.degree_level,
        research_areas=list(program.research_areas),
        official_url=program.official_url,
        evidence_urls=list(program.evidence_urls),
        eligibility=list(program.eligibility),
        application_method=program.application_method,
        opening_date=program.opening_date,
        closing_date=program.closing_date,
        start_date=program.start_date,
        duration=program.duration,
        stipend=program.stipend,
        tuition=program.tuition,
        accommodation=program.accommodation,
        required_documents=list(program.required_documents),
        status=program.status,
        confidence=program.confidence,
        last_checked_at=program.last_checked_at,
        stale=program.stale,
    )


def _institution_out(institution: discovery.Institution) -> InstitutionOut:
    return InstitutionOut(
        id=institution.id,
        name=institution.name,
        country=institution.country,
        website_url=institution.website_url,
        program_count=institution.program_count,
        department_count=institution.department_count,
        faculty_count=institution.faculty_count,
        last_checked_at=institution.last_checked_at,
        stale=institution.stale,
    )


def _department_out(department: discovery.Department) -> DepartmentOut:
    return DepartmentOut(
        id=department.id,
        institution_id=department.institution_id,
        name=department.name,
        website_url=department.website_url,
        program_count=department.program_count,
        faculty_count=department.faculty_count,
        last_checked_at=department.last_checked_at,
        stale=department.stale,
    )


def _publication_out(publication: faculty_service.Publication) -> PublicationOut:
    return PublicationOut(
        id=publication.id,
        title=publication.title,
        year=publication.year,
        doi=publication.doi,
        url=publication.url,
        venue=publication.venue,
        authors=list(publication.authors),
        recent=publication.recent,
        last_checked_at=publication.last_checked_at,
        stale=publication.stale,
    )


def _publication_detail_out(publication: faculty_service.Publication) -> PublicationDetailOut:
    return PublicationDetailOut(
        **_publication_out(publication).model_dump(), abstract=publication.abstract
    )


def _faculty_fields(member: faculty_service.FacultyMember) -> dict[str, Any]:
    return {
        "id": member.id,
        "full_name": member.full_name,
        "title": member.title,
        "institution": member.institution,
        "institution_id": member.institution_id,
        "department": member.department,
        "department_id": member.department_id,
        "country": member.country,
        "lab_name": member.lab_name,
        "profile_url": member.profile_url,
        "evidence_urls": list(member.evidence_urls),
        "research_interests": list(member.research_interests),
        # Only a verified address leaves the service layer (ADR-021).
        "email": faculty_service.public_email(member),
        "email_status": member.email_status,
        "email_source_url": member.email_source_url,
        "contact_sendable": member.contact_sendable,
        "orcid": member.orcid,
        "recruitment_evidence_url": member.recruitment_evidence_url,
        "highlighted_publications": [
            _publication_out(publication) for publication in member.highlighted_publications
        ],
        "publication_count": member.publication_count,
        "confidence": member.confidence,
        "last_checked_at": member.last_checked_at,
        "stale": member.stale,
    }


def _faculty_out(member: faculty_service.FacultyMember) -> FacultyOut:
    return FacultyOut(**_faculty_fields(member))


def _faculty_detail_out(member: faculty_service.FacultyMember) -> FacultyDetailOut:
    return FacultyDetailOut(
        **_faculty_fields(member),
        publications=[_publication_detail_out(publication) for publication in member.publications],
    )


def _match_out(result: matching.MatchResult) -> MatchOut:
    return MatchOut(
        score=result.score,
        eligibility=result.eligibility,
        gates=[
            GateOut(key=g.key, label=g.label, status=g.status, reason=g.reason)
            for g in result.gates
        ],
        factors=[
            FactorOut(
                key=f.key,
                label=f.label,
                weight=f.weight,
                credit=f.credit,
                points=f.points,
                status=f.status,
                reason=f.reason,
                matched=list(f.matched),
            )
            for f in result.factors
        ],
        gaps=list(result.gaps),
        scoring_version=result.scoring_version,
        evaluated_on=result.evaluated_on,
    )


def _snapshot_out(snapshot: shortlist_service.Snapshot) -> SnapshotOut:
    stored = snapshot.result
    return SnapshotOut(
        score=snapshot.score,
        eligibility=snapshot.eligibility,  # type: ignore[arg-type]
        scoring_version=snapshot.scoring_version,
        evaluated_on=snapshot.evaluated_on,
        gates=[GateOut(**gate) for gate in stored.get("gates", [])],  # type: ignore[union-attr]
        factors=[FactorOut(**factor) for factor in stored.get("factors", [])],  # type: ignore[union-attr]
        gaps=list(stored.get("gaps", [])),  # type: ignore[call-overload]
        created_at=snapshot.created_at,
    )


def _check_match_budget(connection: sqlite3.Connection, user_id: int) -> None:
    """Count one scoring request against the account's ``match.score`` budget."""

    ratelimit.check(connection, rule=ratelimit.MATCH_RULE, client=ratelimit.user_subject(user_id))


def _targets(payload: ShortlistChangeRequest) -> list[shortlist_service.Target]:
    return [shortlist_service.Target(item.type, item.id) for item in payload.items]


def _change_out(result: shortlist_service.ChangeResult) -> ShortlistChangeOut:
    return ShortlistChangeOut(
        changed=[ShortlistTarget(type=t.type, id=t.id) for t in result.changed],  # type: ignore[arg-type]
        unchanged=[ShortlistTarget(type=t.type, id=t.id) for t in result.unchanged],  # type: ignore[arg-type]
    )


def _read_upload(upload: UploadFile) -> bytes:
    """Read at most :data:`documents.MAX_DOCUMENT_BYTES` from an upload.

    Reading in chunks means an oversized upload is refused before the whole body
    is held in memory, even though Starlette has already spooled it to disk.
    """

    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = upload.file.read(_UPLOAD_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > documents.MAX_DOCUMENT_BYTES:
            raise DocumentTooLargeError(
                f"{upload.filename or 'the upload'} is larger than the "
                f"{documents.MAX_DOCUMENT_BYTES} byte limit."
            )
        chunks.append(chunk)
    return b"".join(chunks)


@router.get("/health", response_model=HealthOut, tags=["system"])
def health(settings: SettingsDep, response: Response) -> HealthOut:
    """Read-only readiness probe.

    Unauthenticated by design (a monitor has no account) and deliberately narrow:
    it reports schema state and which checks passed, never paths or exception
    text. The CLI ``health`` command prints the full report for an operator.
    """

    report = check_health(settings)
    if not report.ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return HealthOut(
        ok=report.ok,
        schema_version=report.schema_version,
        expected_schema_version=report.expected_schema_version,
        checks=dict(report.checks),
    )


@router.get("/consents/catalogue", response_model=ConsentCatalogueOut, tags=["consent"])
def consent_catalogue() -> ConsentCatalogueOut:
    """Public consent texts, so the registration screen renders our wording.

    No user data and no session are involved: this is the same text the CLI
    prints and the database records against a policy version.
    """

    return ConsentCatalogueOut(
        policy_version=consent.POLICY_VERSION,
        consents=[
            ConsentCatalogueItemOut(
                kind=kind,
                text=text,
                required_for_registration=kind in consent.REQUIRED_CONSENTS,
            )
            for kind, text in sorted(consent.CONSENT_TEXTS.items())
        ],
    )


@router.post(
    "/auth/register",
    response_model=SessionOut,
    status_code=status.HTTP_201_CREATED,
    tags=["auth"],
)
def register(
    payload: RegisterRequest,
    response: Response,
    connection: Connection,
    settings: SettingsDep,
    client: ClientAddress,
) -> SessionOut:
    """Create an account and sign it in.

    Consent is required *before* the account exists, so the service refuses an
    incomplete registration rather than creating a half-consented account.
    The rate check runs first: an automated flood must not cost one scrypt hash
    per request.

    A duplicate email answers ``409 email_taken``, so registration does reveal
    whether an address already has an account. That is unavoidable for an
    endpoint whose job is to reject duplicates; login is the route that tries to
    stay non-enumerable.
    """

    ratelimit.check(connection, rule=ratelimit.REGISTER_RULE, client=client)
    account = auth.register(
        connection,
        email=payload.email,
        password=payload.password,
        consents=set(payload.consents),
    )
    session = auth.create_session(connection, user_id=account.user_id)
    if session.token is None:  # pragma: no cover - create_session always returns one
        raise AuthError("session token was not created.", code="internal_error")
    set_session_cookie(response, settings, session.token)
    # The body carries an account and the response sets a cookie: never cache it.
    response.headers["Cache-Control"] = "no-store"
    return SessionOut(account=_account_out(account), expires_at=session.expires_at)


@router.post("/auth/login", response_model=SessionOut, tags=["auth"])
def login(
    payload: LoginRequest,
    response: Response,
    connection: Connection,
    settings: SettingsDep,
    client: ClientAddress,
) -> SessionOut:
    """Verify credentials and set the session cookie.

    Unknown email and wrong password return one identical body and status, so a
    probe cannot tell registered addresses from unknown ones. Three residual
    signals remain on purpose, and are documented rather than hidden:

    * a locked account answers ``429 account_locked``, but only after five wrong
      guesses and only for an address that exists;
    * this route's own rate limit answers ``429 rate_limited`` uniformly, before
      the account is read;
    * response timing is equalised by hashing a placeholder for unknown emails.

    ``Cache-Control: no-store`` keeps a shared cache from storing a session
    response.
    """

    ratelimit.check(connection, rule=ratelimit.LOGIN_RULE, client=client)
    session = auth.authenticate(connection, email=payload.email, password=payload.password)
    account = auth.get_account(connection, session.user_id)
    if session.token is None:  # pragma: no cover - authenticate always returns one
        raise AuthError("session token was not created.", code="internal_error")
    set_session_cookie(response, settings, session.token)
    response.headers["Cache-Control"] = "no-store"
    return SessionOut(account=_account_out(account), expires_at=session.expires_at)


@router.post(
    "/auth/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    tags=["auth"],
)
def logout(
    request: Request,
    response: Response,
    connection: Connection,
    settings: SettingsDep,
) -> None:
    """Revoke the current session and clear the cookie.

    Idempotent: a missing, expired or already-revoked cookie is not an error, and
    the cookie is cleared in every case so a stale token cannot linger.
    """

    token = request.cookies.get(settings.session_cookie_name)
    if token:
        auth.revoke_session(connection, token)
    clear_session_cookie(response, settings)


@router.get("/auth/me", response_model=MeOut, tags=["auth"])
def me(
    session: CurrentSession,
    account: CurrentAccount,
    connection: Connection,
    response: Response,
) -> MeOut:
    """Describe the signed-in account and its consent state."""

    response.headers["Cache-Control"] = "no-store"
    return MeOut(
        account=_account_out(account),
        expires_at=session.expires_at,
        consents=consent_states(connection, account.user_id),
    )


@router.get("/auth/export", response_model=dict[str, Any], tags=["auth"])
def export_data(
    account: CurrentAccount,
    connection: Connection,
    response: Response,
) -> dict[str, Any]:
    """Everything this instance holds for the signed-in account.

    Excludes password hashes, session tokens and document file contents: the
    export is the same structure the CLI and the deletion guarantee describe.
    """

    response.headers["Cache-Control"] = "no-store"
    return auth.export_account_data(connection, account.user_id)


@router.delete("/auth/account", response_model=DeletionOut, tags=["auth"])
def delete_account(
    payload: DeleteAccountRequest,
    account: CurrentAccount,
    connection: Connection,
    settings: SettingsDep,
    response: Response,
) -> DeletionOut:
    """Delete the account and its data at once, after re-checking the password.

    The password is required again because a stolen session must not be enough
    to destroy a student's work; tries are rate-limited. Queued sends are
    cancelled, a send in flight gets a bounded wait, and every Gmail account is
    revoked at Google concurrently with a capped total; the result says, per
    account, whether access was removed (Phase 12d).
    """

    ratelimit.check(
        connection, rule=ratelimit.DELETE_RULE, client=ratelimit.user_subject(account.user_id)
    )
    outcome = account_deletion.delete(
        connection,
        settings,
        user_id=account.user_id,
        password=payload.password,
        data_directory=settings.data_directory,
        revoke=gmail_oauth.revoke,
    )
    clear_session_cookie(response, settings)
    response.headers["Cache-Control"] = "no-store"
    return DeletionOut(
        accounts=[AccountRevokeOut(email=a.email, result=a.result) for a in outcome.accounts],
        send_in_flight=outcome.send_in_flight,
        cancelled_sends=outcome.cancelled_sends,
        google_permissions_url=account_deletion.GOOGLE_PERMISSIONS_URL,
    )


@router.get("/consents", response_model=ConsentListOut, tags=["consent"])
def list_consents(
    account: CurrentAccount, connection: Connection, response: Response
) -> ConsentListOut:
    """Consent state for the signed-in account."""

    response.headers["Cache-Control"] = "no-store"
    return ConsentListOut(
        policy_version=consent.POLICY_VERSION,
        consents=consent_states(connection, account.user_id),
    )


@router.post("/consents", response_model=ConsentAcceptedOut, tags=["consent"])
def accept_consent(
    payload: ConsentRequest,
    account: CurrentAccount,
    connection: Connection,
) -> ConsentAcceptedOut:
    """Record one consent for the signed-in account.

    Recording is idempotent, so a retried request reports
    ``already_granted: true`` instead of failing or writing a duplicate row. The
    service writes the single audit row, so this route does not add another.
    """

    created = consent.record_consent(
        connection,
        user_id=account.user_id,
        kind=payload.kind,
        actor=f"user:{account.user_id}",
    )
    return ConsentAcceptedOut(
        policy_version=consent.POLICY_VERSION,
        kind=payload.kind,
        already_granted=not created,
    )


# --------------------------------------------------------------------------- #
# profile
# --------------------------------------------------------------------------- #


@router.get("/profile", response_model=ProfileOut, tags=["profile"])
def get_profile(account: CurrentAccount, connection: Connection, response: Response) -> ProfileOut:
    """Return the signed-in student's profile and its completeness.

    A student who has not saved one yet gets ``404 profile_missing``: an empty
    profile is not invented here, because the onboarding screen must distinguish
    "not started" from "saved with blank fields".
    """

    response.headers["Cache-Control"] = "no-store"
    return _profile_out(profiles.load_profile(connection, account.user_id))


@router.put("/profile", response_model=ProfileOut, tags=["profile"])
def put_profile(
    payload: ProfileRequest,
    account: CurrentAccount,
    connection: Connection,
    response: Response,
) -> ProfileOut:
    """Create or replace the signed-in student's profile.

    ``PUT`` is a full replacement, so an omitted optional field is cleared. The
    server fills ``user_id`` from the session and ``consent_given_at`` from the
    consent ledger; neither is accepted from the request body.
    """

    response.headers["Cache-Control"] = "no-store"
    profile = profiles.StudentProfile(
        user_id=account.user_id,
        full_name=payload.full_name,
        contact_email=payload.contact_email,
        preferred_name=payload.preferred_name,
        phone=payload.phone,
        institution=payload.institution,
        department=payload.department,
        country=payload.country,
        degree_type=payload.degree_type,
        current_year=payload.current_year,
        expected_graduation=payload.expected_graduation,
        gpa=payload.gpa,
        gpa_scale=payload.gpa_scale,
        coursework=tuple(payload.coursework),
        skills=tuple(payload.skills),
        research_keywords=tuple(payload.research_keywords),
        target_countries=tuple(payload.target_countries),
        internship_start=payload.internship_start,
        internship_end=payload.internship_end,
        funding_required=payload.funding_required,
        consent_given_at=consent.granted_at(connection, account.user_id, "document_processing"),
    )
    stored = profiles.save_profile(connection, profile, actor=f"user:{account.user_id}")
    return _profile_out(stored)


# --------------------------------------------------------------------------- #
# documents
# --------------------------------------------------------------------------- #


@router.get("/documents", response_model=DocumentListOut, tags=["documents"])
def list_documents(
    account: CurrentAccount, connection: Connection, response: Response
) -> DocumentListOut:
    """List the signed-in student's documents, newest first."""

    response.headers["Cache-Control"] = "no-store"
    records = documents.list_documents(connection, account.user_id)
    return DocumentListOut(documents=[_document_out(record) for record in records])


@router.post(
    "/documents",
    response_model=DocumentOut,
    status_code=status.HTTP_201_CREATED,
    tags=["documents"],
)
def upload_document(
    file: Annotated[UploadFile, File()],
    account: CurrentAccount,
    connection: Connection,
    settings: SettingsDep,
    response: Response,
    kind: Annotated[str, Form()] = "cv",
) -> DocumentOut:
    """Validate, store and record one CV/transcript/other document.

    The service enforces the ``document_processing`` consent, the extension and
    content checks, the size limit and re-upload de-duplication. This route only
    drains the upload with a hard cap and maps the result.
    """

    response.headers["Cache-Control"] = "no-store"
    payload = _read_upload(file)
    record = documents.save_document(
        connection,
        user_id=account.user_id,
        display_name=file.filename or "",
        payload=payload,
        data_directory=settings.data_directory,
        kind=kind,
        declared_media_type=file.content_type,
        actor=f"user:{account.user_id}",
    )
    return _document_out(record)


@router.get("/documents/{document_id}", response_model=DocumentOut, tags=["documents"])
def get_document(
    document_id: int,
    account: CurrentAccount,
    connection: Connection,
    response: Response,
) -> DocumentOut:
    """Return one document owned by the signed-in student."""

    response.headers["Cache-Control"] = "no-store"
    return _document_out(
        documents.get_document(connection, document_id=document_id, user_id=account.user_id)
    )


@router.post("/documents/{document_id}/parse", response_model=ParseOut, tags=["documents"])
def parse_document(
    document_id: int,
    account: CurrentAccount,
    connection: Connection,
    settings: SettingsDep,
    response: Response,
) -> ParseOut:
    """Extract text and candidate facts, leaving every fact pending confirmation.

    Re-parsing is idempotent: stored facts are de-duplicated by
    ``(user, field, value, source)``, so a retry neither duplicates a candidate
    nor confirms one.
    """

    response.headers["Cache-Control"] = "no-store"
    result = parsing.parse_document(
        connection,
        document_id=document_id,
        user_id=account.user_id,
        data_directory=settings.data_directory,
        actor=f"user:{account.user_id}",
    )
    return ParseOut(
        document=_document_out(result.document),
        character_count=result.character_count,
        fact_count=len(result.fact_ids),
    )


@router.delete(
    "/documents/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    tags=["documents"],
)
def delete_document(
    document_id: int,
    account: CurrentAccount,
    connection: Connection,
    settings: SettingsDep,
) -> None:
    """Delete one document and its stored file.

    Extracted facts are kept: a fact the student confirmed is profile data in its
    own right, not a copy of the file.
    """

    deleted = documents.delete_document(
        connection,
        document_id=document_id,
        user_id=account.user_id,
        data_directory=settings.data_directory,
        actor=f"user:{account.user_id}",
    )
    if not deleted:
        raise DocumentNotFoundError(f"document {document_id} does not exist for this account.")


# --------------------------------------------------------------------------- #
# facts
# --------------------------------------------------------------------------- #


@router.get("/facts", response_model=FactListOut, tags=["facts"])
def list_facts(account: CurrentAccount, connection: Connection, response: Response) -> FactListOut:
    """Group the student's fact candidates by field, conflicts included."""

    response.headers["Cache-Control"] = "no-store"
    groups = facts.fact_groups(connection, account.user_id)
    return FactListOut(groups=[_group_out(group) for group in groups])


@router.post("/facts/apply", response_model=FactApplyOut, tags=["facts"])
def apply_facts(
    payload: FactApplyRequest,
    account: CurrentAccount,
    connection: Connection,
    response: Response,
) -> FactApplyOut:
    """Copy confirmed facts into the profile.

    Only bound fields are applicable, and a value the student typed is kept
    unless ``overwrite`` is explicitly true, so applying facts cannot silently
    replace their work.
    """

    response.headers["Cache-Control"] = "no-store"
    applied = facts.apply_confirmed_facts_to_profile(
        connection,
        user_id=account.user_id,
        actor=f"user:{account.user_id}",
        fields=None if payload.fields is None else frozenset(payload.fields),
        overwrite=payload.overwrite,
    )
    return FactApplyOut(applied=list(applied))


@router.patch("/facts/{fact_id}", response_model=FactUpdateOut, tags=["facts"])
def update_fact(
    fact_id: int,
    payload: FactUpdateRequest,
    account: CurrentAccount,
    connection: Connection,
    response: Response,
) -> FactUpdateOut:
    """Confirm (optionally with a correction) or reject one fact candidate."""

    response.headers["Cache-Control"] = "no-store"
    current = facts.fact_status(connection, user_id=account.user_id, fact_id=fact_id)
    if current is None:
        raise FactNotFoundError(f"fact {fact_id} does not exist for this account.")
    already_set = current == payload.status

    found = facts.update_fact(
        connection,
        user_id=account.user_id,
        fact_id=fact_id,
        actor=f"user:{account.user_id}",
        status=payload.status,
        corrected_value=payload.corrected_value,
    )
    if not found:  # pragma: no cover - the row was just read in this transaction
        raise FactNotFoundError(f"fact {fact_id} does not exist for this account.")

    return FactUpdateOut(fact_id=fact_id, status=payload.status, already_set=already_set)


# --------------------------------------------------------------------------- #
# research browsing (§13.2)
# --------------------------------------------------------------------------- #


@router.get("/research/programs", response_model=ProgramListOut, tags=["research"])
def list_research_programs(
    account: CurrentAccount,
    connection: Connection,
    response: Response,
    area: Annotated[str | None, Query(max_length=200)] = None,
    country: Annotated[str | None, Query(max_length=200)] = None,
    department: Annotated[str | None, Query(max_length=200)] = None,
    degree_level: Annotated[str | None, Query(max_length=200)] = None,
    institution_id: Annotated[int | None, Query(ge=1)] = None,
    department_id: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=discovery.MAX_BROWSE_LIMIT)] = (
        discovery.DEFAULT_BROWSE_LIMIT
    ),
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ProgramListOut:
    """Browse the shared program cache; this never calls a source.

    Cache rows are public research data (§13.4), but the endpoint still requires
    a session so the browse screens are not an anonymous quota-free proxy.
    A row with ``stale: true`` is orientation only, not verified for outreach.
    """

    response.headers["Cache-Control"] = "no-store"
    page = discovery.browse_programs(
        connection,
        discovery.ProgramFilters(
            research_area=area,
            country=country,
            department=department,
            degree_level=degree_level,
            institution_id=institution_id,
            department_id=department_id,
        ),
        limit=limit,
        offset=offset,
    )
    return ProgramListOut(
        programs=[_program_out(program) for program in page.programs],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/research/programs/{program_id}", response_model=ProgramOut, tags=["research"])
def get_research_program(
    program_id: int,
    account: CurrentAccount,
    connection: Connection,
    response: Response,
) -> ProgramOut:
    """Return one cached program; an unknown id is ``404 program_missing``."""

    response.headers["Cache-Control"] = "no-store"
    return _program_out(discovery.get_program(connection, program_id))


@router.get("/research/institutions", response_model=InstitutionListOut, tags=["research"])
def list_research_institutions(
    account: CurrentAccount,
    connection: Connection,
    response: Response,
    country: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=discovery.MAX_BROWSE_LIMIT)] = (
        discovery.DEFAULT_BROWSE_LIMIT
    ),
    offset: Annotated[int, Query(ge=0)] = 0,
) -> InstitutionListOut:
    """Browse cached institutions with their program/department counts."""

    response.headers["Cache-Control"] = "no-store"
    page = discovery.browse_institutions(connection, country=country, limit=limit, offset=offset)
    return InstitutionListOut(
        institutions=[_institution_out(institution) for institution in page.institutions],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get(
    "/research/institutions/{institution_id}/departments",
    response_model=DepartmentListOut,
    tags=["research"],
)
def list_research_departments(
    institution_id: int,
    account: CurrentAccount,
    connection: Connection,
    response: Response,
    limit: Annotated[int, Query(ge=1, le=discovery.MAX_BROWSE_LIMIT)] = (
        discovery.DEFAULT_BROWSE_LIMIT
    ),
    offset: Annotated[int, Query(ge=0)] = 0,
) -> DepartmentListOut:
    """Browse one institution's cached departments.

    An unknown institution is ``404 institution_missing``; a known institution
    with no cached departments is an empty page, which the screen can explain.
    """

    response.headers["Cache-Control"] = "no-store"
    institution = discovery.get_institution(connection, institution_id)
    page = discovery.browse_departments(connection, institution_id, limit=limit, offset=offset)
    return DepartmentListOut(
        institution=_institution_out(institution),
        departments=[_department_out(department) for department in page.departments],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/research/faculty", response_model=FacultyListOut, tags=["research"])
def list_research_faculty(
    account: CurrentAccount,
    connection: Connection,
    response: Response,
    area: Annotated[str | None, Query(max_length=200)] = None,
    country: Annotated[str | None, Query(max_length=200)] = None,
    institution_id: Annotated[int | None, Query(ge=1)] = None,
    department_id: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=discovery.MAX_BROWSE_LIMIT)] = (
        discovery.DEFAULT_BROWSE_LIMIT
    ),
    offset: Annotated[int, Query(ge=0)] = 0,
) -> FacultyListOut:
    """Browse the shared faculty cache; this never calls a source (ADR-021).

    ``institution_id`` then ``department_id`` gives the university ->
    department -> faculty hierarchy. ``email`` is present only when verified;
    outreach must gate on ``contact_sendable``.
    """

    response.headers["Cache-Control"] = "no-store"
    page = faculty_service.browse_faculty(
        connection,
        faculty_service.FacultyFilters(
            research_area=area,
            country=country,
            institution_id=institution_id,
            department_id=department_id,
        ),
        limit=limit,
        offset=offset,
        include_publications=False,
    )
    return FacultyListOut(
        faculty=[_faculty_out(member) for member in page.faculty],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/research/faculty/{faculty_id}", response_model=FacultyDetailOut, tags=["research"])
def get_research_faculty(
    faculty_id: int,
    account: CurrentAccount,
    connection: Connection,
    response: Response,
) -> FacultyDetailOut:
    """Return one cached faculty member; an unknown id is ``404 faculty_missing``."""

    response.headers["Cache-Control"] = "no-store"
    return _faculty_detail_out(faculty_service.get_faculty(connection, faculty_id))


# --------------------------------------------------------------------------- #
# matching and shortlist (Phase 6, ADR-022)
# --------------------------------------------------------------------------- #


@router.get("/match/faculty", response_model=FacultyMatchListOut, tags=["matching"])
def match_faculty(
    account: CurrentAccount,
    connection: Connection,
    response: Response,
    area: Annotated[str | None, Query(max_length=200)] = None,
    country: Annotated[str | None, Query(max_length=200)] = None,
    institution_id: Annotated[int | None, Query(ge=1)] = None,
    department_id: Annotated[int | None, Query(ge=1)] = None,
    include_excluded: bool = False,
    limit: Annotated[int, Query(ge=1, le=discovery.MAX_BROWSE_LIMIT)] = (
        discovery.DEFAULT_BROWSE_LIMIT
    ),
    offset: Annotated[int, Query(ge=0)] = 0,
) -> FacultyMatchListOut:
    """Cached faculty ranked for the signed-in student, every point explained.

    Cache-only; nothing is stored. A missing profile is ``404 profile_missing``.
    Shares the per-account ``match.score`` budget (``429 rate_limited``).
    """

    response.headers["Cache-Control"] = "no-store"
    _check_match_budget(connection, account.user_id)
    page = recommendations.faculty_matches(
        connection,
        account.user_id,
        faculty_service.FacultyFilters(
            research_area=area,
            country=country,
            institution_id=institution_id,
            department_id=department_id,
        ),
        limit=limit,
        offset=offset,
        include_excluded=include_excluded,
    )
    return FacultyMatchListOut(
        items=[
            FacultyMatchOut(
                faculty=_faculty_out(item.record),
                match=_match_out(item.result),
                shortlist_status=item.shortlist_status,  # type: ignore[arg-type]
            )
            for item in page.items
        ],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
        truncated=page.truncated,
    )


@router.get("/match/programs", response_model=ProgramMatchListOut, tags=["matching"])
def match_programs(
    account: CurrentAccount,
    connection: Connection,
    response: Response,
    area: Annotated[str | None, Query(max_length=200)] = None,
    country: Annotated[str | None, Query(max_length=200)] = None,
    department: Annotated[str | None, Query(max_length=200)] = None,
    degree_level: Annotated[str | None, Query(max_length=200)] = None,
    institution_id: Annotated[int | None, Query(ge=1)] = None,
    department_id: Annotated[int | None, Query(ge=1)] = None,
    include_excluded: bool = False,
    limit: Annotated[int, Query(ge=1, le=discovery.MAX_BROWSE_LIMIT)] = (
        discovery.DEFAULT_BROWSE_LIMIT
    ),
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ProgramMatchListOut:
    """Cached programs ranked for the signed-in student; ineligible ones last."""

    response.headers["Cache-Control"] = "no-store"
    _check_match_budget(connection, account.user_id)
    page = recommendations.program_matches(
        connection,
        account.user_id,
        discovery.ProgramFilters(
            research_area=area,
            country=country,
            department=department,
            degree_level=degree_level,
            institution_id=institution_id,
            department_id=department_id,
        ),
        limit=limit,
        offset=offset,
        include_excluded=include_excluded,
    )
    return ProgramMatchListOut(
        items=[
            ProgramMatchOut(
                program=_program_out(item.record),
                match=_match_out(item.result),
                shortlist_status=item.shortlist_status,  # type: ignore[arg-type]
            )
            for item in page.items
        ],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
        truncated=page.truncated,
    )


@router.get("/shortlist", response_model=ShortlistListOut, tags=["matching"])
def list_shortlist(
    account: CurrentAccount,
    connection: Connection,
    response: Response,
    status_filter: Annotated[
        Literal["shortlisted", "excluded"] | None, Query(alias="status")
    ] = None,
) -> ShortlistListOut:
    """The signed-in student's shortlist with stored snapshots, best first."""

    response.headers["Cache-Control"] = "no-store"
    # Listing no longer re-scores (two light reads), so it is not counted against
    # the scoring budget; one Shortlist click spends one unit (QA n5 on #39).
    entries = shortlist_service.list_items(connection, account.user_id, status=status_filter)
    return ShortlistListOut(
        items=[
            ShortlistEntryOut(
                id=entry.id,
                target_type=entry.target_type,  # type: ignore[arg-type]
                target_id=entry.target_id,
                target_name=entry.target_name,
                status=entry.status,  # type: ignore[arg-type]
                snapshot=None if entry.snapshot is None else _snapshot_out(entry.snapshot),
                current=entry.current,
                created_at=entry.created_at,
                updated_at=entry.updated_at,
            )
            for entry in entries
        ]
    )


@router.post("/shortlist", response_model=ShortlistChangeOut, tags=["matching"])
def add_to_shortlist(
    payload: ShortlistChangeRequest, account: CurrentAccount, connection: Connection
) -> ShortlistChangeOut:
    """Shortlist several targets at once; each gets a stored, explained score.

    All or nothing: an unknown id (``404 faculty_missing``/``program_missing``)
    or a missing profile adds nothing.
    """

    _check_match_budget(connection, account.user_id)
    return _change_out(shortlist_service.add(connection, account.user_id, _targets(payload)))


@router.post("/shortlist/exclude", response_model=ShortlistChangeOut, tags=["matching"])
def exclude_from_matches(
    payload: ShortlistChangeRequest, account: CurrentAccount, connection: Connection
) -> ShortlistChangeOut:
    """Hide targets from this student's matches (``include_excluded`` shows them)."""

    return _change_out(shortlist_service.exclude(connection, account.user_id, _targets(payload)))


@router.post("/shortlist/refresh", response_model=ShortlistChangeOut, tags=["matching"])
def refresh_shortlist(account: CurrentAccount, connection: Connection) -> ShortlistChangeOut:
    """Re-score shortlisted targets; a snapshot is stored only where it changed."""

    _check_match_budget(connection, account.user_id)
    return _change_out(shortlist_service.refresh(connection, account.user_id))


@router.delete(
    "/shortlist/{target_type}/{target_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    tags=["matching"],
)
def remove_from_shortlist(
    target_type: Literal["faculty", "program"],
    target_id: Annotated[int, Path(ge=1)],
    account: CurrentAccount,
    connection: Connection,
) -> None:
    """Forget one row, shortlisted or excluded, with its snapshots."""

    shortlist_service.remove(
        connection, account.user_id, shortlist_service.Target(target_type, target_id)
    )


# --------------------------------------------------------------------------- #
# CV versions and suggestions (Phase 7, ADR-024)
# --------------------------------------------------------------------------- #


def _cv_sections_out(sections: Sequence[cv_service.CvSection]) -> list[CvSectionOut]:
    return [
        CvSectionOut(kind=section.kind, heading=section.heading, bullets=list(section.bullets))
        for section in sections
    ]


def _cv_version_out(
    version: cv_service.CvVersion, names: dict[tuple[str, int], str] | None = None
) -> CvVersionOut:
    name = None
    if version.target_type is not None and version.target_id is not None:
        name = (names or {}).get((version.target_type, version.target_id))
    return CvVersionOut(
        id=version.id,
        document_id=version.document_id,
        kind=version.kind,  # type: ignore[arg-type]
        parent_version_id=version.parent_version_id,
        target_type=version.target_type,  # type: ignore[arg-type]
        target_id=version.target_id,
        target_name=name,
        sections=_cv_sections_out(version.sections),
        created_at=version.created_at,
        approved_at=version.approved_at,
    )


def _cv_suggestion_out(item: cv_suggestions.Suggestion) -> CvSuggestionOut:
    return CvSuggestionOut(
        id=item.id,
        kind=item.kind,  # type: ignore[arg-type]
        section=item.section,
        bullet=item.bullet,
        before=list(item.before),
        after=list(item.after),
        reason=item.reason,
        evidence=list(item.evidence),
        status=item.status,  # type: ignore[arg-type]
        edited_text=item.edited_text,
    )


def _cv_run_out(run: cv_suggestions.AnalysisRun) -> CvAnalysisOut:
    return CvAnalysisOut(
        id=run.id,
        version_id=run.version_id,
        target_type=run.target_type,  # type: ignore[arg-type]
        target_id=run.target_id,
        target_name=run.target_name,
        rules_version=run.rules_version,
        created_at=run.created_at,
        suggestions=[_cv_suggestion_out(item) for item in run.suggestions],
    )


def _cv_diff_out(changes: list[dict[str, object]]) -> list[CvDiffLineOut]:
    return [CvDiffLineOut(op=c["op"], line=str(c["line"])) for c in changes]  # type: ignore[arg-type]


def _check_cv_budget(connection: sqlite3.Connection, user_id: int) -> None:
    ratelimit.check(connection, rule=ratelimit.CV_RULE, client=ratelimit.user_subject(user_id))


@router.get("/cv/versions", response_model=CvVersionListOut, tags=["cv"])
def list_cv_versions(
    account: CurrentAccount, connection: Connection, response: Response
) -> CvVersionListOut:
    """The student's CV versions: originals and approved tailored ones."""

    response.headers["Cache-Control"] = "no-store"
    versions = cv_service.list_versions(connection, user_id=account.user_id)
    names = cv_suggestions.target_names(
        connection,
        [
            (version.target_type, version.target_id)
            for version in versions
            if version.target_type is not None and version.target_id is not None
        ],
    )
    return CvVersionListOut(versions=[_cv_version_out(version, names) for version in versions])


@router.post("/cv/originals", response_model=CvVersionOut, tags=["cv"])
def create_cv_original(
    payload: CvOriginalRequest,
    account: CurrentAccount,
    connection: Connection,
    settings: SettingsDep,
) -> CvVersionOut:
    """Split an uploaded CV into its immutable original version (idempotent)."""

    _check_cv_budget(connection, account.user_id)
    version = cv_service.create_original(
        connection,
        user_id=account.user_id,
        document_id=payload.document_id,
        data_directory=settings.data_directory,
    )
    return _cv_version_out(version)


@router.post("/cv/analyses", response_model=CvAnalysisOut, tags=["cv"])
def create_cv_analysis(
    payload: CvAnalysisRequest, account: CurrentAccount, connection: Connection
) -> CvAnalysisOut:
    """Rule-based suggestions for one version and one target; reused when unchanged."""

    _check_cv_budget(connection, account.user_id)
    run = cv_suggestions.analyse(
        connection,
        user_id=account.user_id,
        version_id=payload.version_id,
        target_type=payload.target_type,
        target_id=payload.target_id,
    )
    return _cv_run_out(run)


@router.get("/cv/analyses/{run_id}", response_model=CvAnalysisOut, tags=["cv"])
def get_cv_analysis(
    run_id: Annotated[int, Path(ge=1)],
    account: CurrentAccount,
    connection: Connection,
    response: Response,
) -> CvAnalysisOut:
    response.headers["Cache-Control"] = "no-store"
    return _cv_run_out(cv_suggestions.get_run(connection, user_id=account.user_id, run_id=run_id))


@router.patch("/cv/suggestions/{suggestion_id}", response_model=CvSuggestionOut, tags=["cv"])
def decide_cv_suggestion(
    suggestion_id: Annotated[int, Path(ge=1)],
    payload: CvDecisionRequest,
    account: CurrentAccount,
    connection: Connection,
) -> CvSuggestionOut:
    """Accept, reject, edit or undo one suggestion. Nothing is applied yet."""

    _check_cv_budget(connection, account.user_id)
    item = cv_suggestions.decide(
        connection,
        user_id=account.user_id,
        suggestion_id=suggestion_id,
        status=payload.status,
        edited_text=payload.edited_text,
    )
    return _cv_suggestion_out(item)


@router.get("/cv/analyses/{run_id}/preview", response_model=CvPreviewOut, tags=["cv"])
def preview_cv_analysis(
    run_id: Annotated[int, Path(ge=1)],
    account: CurrentAccount,
    connection: Connection,
    response: Response,
) -> CvPreviewOut:
    """What approving now would produce, with a line diff against the parent."""

    response.headers["Cache-Control"] = "no-store"
    run = cv_suggestions.get_run(connection, user_id=account.user_id, run_id=run_id)
    parent = cv_service.get_version(connection, user_id=account.user_id, version_id=run.version_id)
    # The run is passed in so it is read once (QA n2 on #47).
    sections = cv_suggestions.preview(connection, user_id=account.user_id, run_id=run_id, run=run)
    return CvPreviewOut(
        sections=_cv_sections_out(sections),
        diff=_cv_diff_out(cv_suggestions.diff(parent.sections, sections)),
        applied=sum(1 for item in run.suggestions if item.status in ("accepted", "edited")),
    )


@router.post("/cv/analyses/{run_id}/approve", response_model=CvApprovalOut, tags=["cv"])
def approve_cv_analysis(
    run_id: Annotated[int, Path(ge=1)], account: CurrentAccount, connection: Connection
) -> CvApprovalOut:
    """Explicitly approve the accepted changes as a version for this target."""

    _check_cv_budget(connection, account.user_id)
    version = cv_suggestions.approve(connection, user_id=account.user_id, run_id=run_id)
    parent = cv_service.get_version(
        connection, user_id=account.user_id, version_id=version.parent_version_id or 0
    )
    names = cv_suggestions.target_names(
        connection, [(version.target_type or "", version.target_id or 0)]
    )
    return CvApprovalOut(
        version=_cv_version_out(version, names),
        diff=_cv_diff_out(cv_suggestions.diff(parent.sections, version.sections)),
    )


# --------------------------------------------------------------------------- #
# email drafts (Phase 8, ADR-026)
# --------------------------------------------------------------------------- #


def _draft_version_out(
    version: drafts_service.DraftVersion, senders: dict[int, str] | None = None
) -> DraftVersionOut:
    return DraftVersionOut(
        version_no=version.version_no,
        source=version.source,  # type: ignore[arg-type]
        subject=version.subject,
        body=version.body,
        recipient=version.recipient,
        cv_version_id=version.cv_version_id,
        sender_account_id=version.sender_account_id,
        follow_up_of_send_id=version.follow_up_of_send_id,
        reply_to_reply_id=version.reply_to_reply_id,
        sender_email=None
        if version.sender_account_id is None or senders is None
        else senders.get(version.sender_account_id),
        evidence=[DraftEvidenceOut(**item) for item in version.evidence],
        flags=list(version.flags),
        created_at=version.created_at,
    )


def _draft_out(
    connection: sqlite3.Connection,
    draft: drafts_service.Draft,
    user_id: int,
    require_sender: bool = False,
) -> DraftOut:
    findings = drafts_service.lint_draft(
        connection, user_id=user_id, draft_id=draft.id, require_sender=require_sender
    )
    # One small indexed read for every sender address shown in the history.
    senders = {
        item.id: item.email for item in email_accounts.list_accounts(connection, user_id=user_id)
    }
    return DraftOut(
        id=draft.id,
        target_type="faculty",
        target_id=draft.target_id,
        target_name=draft.target_name,
        current=_draft_version_out(draft.current, senders),
        history=[_draft_version_out(version, senders) for version in draft.history],
        lint=[LintFindingOut(code=f.code, level=f.level, message=f.message) for f in findings],
        approval=None
        if draft.approval is None
        else DraftApprovalOut(
            version_no=draft.approval.version_no,
            content_sha256=draft.approval.content_sha256,
            approved_at=draft.approval.approved_at,
        ),
        created_at=draft.created_at,
        updated_at=draft.updated_at,
    )


def _check_draft_budget(connection: sqlite3.Connection, user_id: int) -> None:
    ratelimit.check(connection, rule=ratelimit.DRAFT_RULE, client=ratelimit.user_subject(user_id))


@router.get("/drafts", response_model=DraftListOut, tags=["drafts"])
def list_email_drafts(
    account: CurrentAccount, connection: Connection, response: Response
) -> DraftListOut:
    """The student's drafts: current versions only, names batched (no history)."""

    response.headers["Cache-Control"] = "no-store"
    rows = drafts_service.summaries(connection, user_id=account.user_id)
    statuses = sends.latest_status(connection, user_id=account.user_id)
    return DraftListOut(
        drafts=[
            DraftSummaryOut(
                id=row.id,
                target_id=row.target_id,
                target_name=row.target_name,
                subject=row.subject,
                version_no=row.version_no,
                recipient=row.recipient,
                flag_count=row.flag_count,
                approved=row.approved,
                send_status=statuses.get(row.id),  # type: ignore[arg-type]
                follow_up=row.follow_up,
                response=row.response,
                updated_at=row.updated_at,
            )
            for row in rows
        ]
    )


@router.post("/drafts", response_model=DraftOut, tags=["drafts"])
def create_email_draft(
    payload: DraftCreateRequest,
    account: CurrentAccount,
    connection: Connection,
    settings: SettingsDep,
) -> DraftOut:
    """Generate (or regenerate) the draft for one professor from verified facts."""

    _check_draft_budget(connection, account.user_id)
    draft = drafts_service.generate(
        connection,
        user_id=account.user_id,
        faculty_id=payload.faculty_id,
        cv_version_id=payload.cv_version_id,
    )
    return _draft_out(connection, draft, account.user_id, settings.gmail_enabled)


@router.get("/drafts/{draft_id}", response_model=DraftOut, tags=["drafts"])
def get_email_draft(
    draft_id: Annotated[int, Path(ge=1)],
    account: CurrentAccount,
    connection: Connection,
    settings: SettingsDep,
    response: Response,
) -> DraftOut:
    response.headers["Cache-Control"] = "no-store"
    draft = drafts_service.get_draft(connection, user_id=account.user_id, draft_id=draft_id)
    return _draft_out(connection, draft, account.user_id, settings.gmail_enabled)


@router.put("/drafts/{draft_id}", response_model=DraftOut, tags=["drafts"])
def edit_email_draft(
    draft_id: Annotated[int, Path(ge=1)],
    payload: DraftEditRequest,
    account: CurrentAccount,
    connection: Connection,
    settings: SettingsDep,
) -> DraftOut:
    """Save the student's subject and body as a new version; clears any approval."""

    _check_draft_budget(connection, account.user_id)
    draft = drafts_service.edit(
        connection,
        user_id=account.user_id,
        draft_id=draft_id,
        subject=payload.subject,
        body=payload.body,
    )
    return _draft_out(connection, draft, account.user_id, settings.gmail_enabled)


@router.put("/drafts/{draft_id}/sender", response_model=DraftOut, tags=["drafts"])
def set_email_draft_sender(
    draft_id: Annotated[int, Path(ge=1)],
    payload: DraftSenderRequest,
    account: CurrentAccount,
    connection: Connection,
    settings: SettingsDep,
) -> DraftOut:
    """Choose which connected Gmail account sends this draft; clears any approval."""

    _check_draft_budget(connection, account.user_id)
    draft = drafts_service.set_sender(
        connection, user_id=account.user_id, draft_id=draft_id, account_id=payload.account_id
    )
    return _draft_out(connection, draft, account.user_id, settings.gmail_enabled)


@router.post("/drafts/{draft_id}/approve", response_model=DraftOut, tags=["drafts"])
def approve_email_draft(
    draft_id: Annotated[int, Path(ge=1)],
    payload: DraftApproveRequest,
    account: CurrentAccount,
    connection: Connection,
    settings: SettingsDep,
) -> DraftOut:
    """Approve the exact reviewed version. Sending is a separate step (POST .../send)."""

    _check_draft_budget(connection, account.user_id)
    draft = drafts_service.approve(
        connection,
        user_id=account.user_id,
        draft_id=draft_id,
        version_no=payload.version_no,
        require_sender=settings.gmail_enabled,
    )
    return _draft_out(connection, draft, account.user_id, settings.gmail_enabled)


@router.delete("/drafts/{draft_id}/approval", response_model=DraftOut, tags=["drafts"])
def withdraw_email_draft_approval(
    draft_id: Annotated[int, Path(ge=1)],
    account: CurrentAccount,
    connection: Connection,
    settings: SettingsDep,
) -> DraftOut:
    """Undo an approval before sending."""

    _check_draft_budget(connection, account.user_id)
    draft = drafts_service.withdraw_approval(connection, user_id=account.user_id, draft_id=draft_id)
    return _draft_out(connection, draft, account.user_id, settings.gmail_enabled)


# --------------------------------------------------------------------------- #
# connected email accounts (Phase 9, ADR-027)
# --------------------------------------------------------------------------- #


def _email_account_out(
    account: email_accounts.ConnectedAccount,
    connection: sqlite3.Connection | None = None,
    user_id: int | None = None,
    plan_cap: int = 20,
) -> EmailAccountOut:
    usage = (
        sendpolicy.account_usage(
            connection, account_id=account.id, plan_cap=plan_cap, now=datetime.now(UTC)
        )
        if connection is not None
        else None
    )
    return EmailAccountOut(
        id=account.id,
        provider="gmail",
        email=account.email,
        display_name=account.display_name,
        scopes=list(account.scopes),
        connected_at=account.connected_at,
        needs_reauth=account.needs_reauth,
        reply_tracking=account.reply_tracking,
        read_permission=account.can_read,
        warmup_day=usage.warmup_day if usage else None,
        daily_ceiling=usage.ceiling if usage else plan_cap,
        sent_last_24h=usage.sent_last_24h if usage else 0,
        paused_sends=sends.paused_count(connection, user_id=user_id, account_id=account.id)
        if connection is not None and user_id is not None
        else 0,
    )


def _check_oauth_budget(connection: sqlite3.Connection, user_id: int) -> None:
    ratelimit.check(connection, rule=ratelimit.OAUTH_RULE, client=ratelimit.user_subject(user_id))


@router.get("/email-accounts", response_model=EmailAccountListOut, tags=["email-accounts"])
def list_email_accounts(
    account: CurrentAccount, connection: Connection, settings: SettingsDep, response: Response
) -> EmailAccountListOut:
    response.headers["Cache-Control"] = "no-store"
    accounts = email_accounts.list_accounts(connection, user_id=account.user_id)
    plan_cap = plans.limits_for(connection, settings, user_id=account.user_id).user_daily
    return EmailAccountListOut(
        accounts=[
            _email_account_out(item, connection, account.user_id, plan_cap) for item in accounts
        ],
        enabled=settings.gmail_enabled,
    )


@router.post("/email-accounts/google/start", response_model=OAuthStartOut, tags=["email-accounts"])
def start_gmail_connection(
    account: CurrentAccount, token: Token, connection: Connection, settings: SettingsDep
) -> OAuthStartOut:
    """Begin connecting a Gmail account (send-only scope, PKCE, single-use state)."""

    _check_oauth_budget(connection, account.user_id)
    started = gmail_oauth.start(
        connection,
        email_accounts.vault_from_settings(settings),
        settings,
        user_id=account.user_id,
        session_token=token,
    )
    return OAuthStartOut(authorization_url=started.authorization_url)


@router.get("/email-accounts/google/callback", tags=["email-accounts"], response_model=None)
def finish_gmail_connection(
    request: Request,
    connection: Connection,
    settings: SettingsDep,
    state: Annotated[str | None, Query(max_length=200)] = None,
    code: Annotated[str | None, Query(max_length=2000)] = None,
    error: Annotated[str | None, Query(max_length=100)] = None,
) -> RedirectResponse:
    """Google redirects here. The browser is always sent back to the accounts page
    with a short status code (an expired session or a rate limit included): no
    code, state or token ever appears in the redirect or a log line."""

    def back(query: str) -> RedirectResponse:
        return RedirectResponse(f"{settings.gmail_return_url}?{query}", status_code=303)

    token = request.cookies.get(settings.session_cookie_name)
    if not token:
        return back("gmail_error=session_expired")
    try:
        user_id = auth.resolve_session(connection, token).user_id
    except AuthError:
        return back("gmail_error=session_expired")
    purpose = gmail_oauth.purpose_of(connection, state)
    try:
        _check_oauth_budget(connection, user_id)
        gmail_oauth.callback(
            connection,
            email_accounts.vault_from_settings(settings),
            settings,
            user_id=user_id,
            session_token=token,
            state=state,
            code=code,
            error=error,
        )
    except RateLimitError:
        return back("gmail_error=rate_limited")
    except email_accounts.EmailAccountError as exc:
        return back(f"gmail_error={exc.code}")
    return back("gmail=tracking_on" if purpose == "read" else "gmail=connected")


@router.delete(
    "/email-accounts/{account_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    tags=["email-accounts"],
)
def disconnect_email_account(
    account_id: Annotated[int, Path(ge=1)],
    account: CurrentAccount,
    connection: Connection,
    settings: SettingsDep,
) -> None:
    """Revoke the account at Google, then remove it (removed even if Google is unreachable)."""

    email_accounts.disconnect(
        connection,
        email_accounts.vault_from_settings(settings),
        user_id=account.user_id,
        account_id=account_id,
        revoke=gmail_oauth.revoke,
    )


# --------------------------------------------------------------------------- #
# sending (Phase 10, ADR-028)
# --------------------------------------------------------------------------- #


def _send_out(send: sends.Send) -> SendOut:
    return SendOut(
        id=send.id,
        draft_id=send.draft_id,
        version_no=send.version_no,
        status=send.status,  # type: ignore[arg-type]
        send_after=send.send_after,
        attempts=send.attempts,
        error_code=send.error_code,
        hold_reason=send.hold_reason,
        created_at=send.created_at,
        updated_at=send.updated_at,
    )


def _check_send_budget(connection: sqlite3.Connection, user_id: int) -> None:
    ratelimit.check(connection, rule=ratelimit.SEND_RULE, client=ratelimit.user_subject(user_id))


@router.post(
    "/drafts/{draft_id}/send",
    response_model=SendOut,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["sending"],
)
def send_email_draft(
    draft_id: Annotated[int, Path(ge=1)],
    payload: SendRequest,
    account: CurrentAccount,
    connection: Connection,
    settings: SettingsDep,
) -> SendOut:
    """Queue the approved version. It is sent after a 60-second undo window."""

    _check_send_budget(connection, account.user_id)
    if not settings.gmail_enabled:
        raise email_accounts.EmailAccountError(
            "Gmail sending is turned off on this server.", code="gmail_disabled"
        )
    send_at = (
        send_timing.recommended_send_at(
            connection, settings, user_id=account.user_id, draft_id=draft_id
        )
        if payload.when == "recommended"
        else None
    )
    send = sends.queue(
        connection,
        user_id=account.user_id,
        draft_id=draft_id,
        confirm_resend=payload.confirm_resend,
        send_at=send_at,
        limits=plans.limits_for(connection, settings, user_id=account.user_id, promote=True),
    )
    return _send_out(send)


@router.get("/drafts/{draft_id}/sends", response_model=SendListOut, tags=["sending"])
def list_draft_sends(
    draft_id: Annotated[int, Path(ge=1)],
    account: CurrentAccount,
    connection: Connection,
    settings: SettingsDep,
    response: Response,
) -> SendListOut:
    response.headers["Cache-Control"] = "no-store"
    drafts_service.get_draft(connection, user_id=account.user_id, draft_id=draft_id)
    left = sends.allowance(
        connection,
        user_id=account.user_id,
        limits=plans.limits_for(connection, settings, user_id=account.user_id),
    )
    return SendListOut(
        sends=[
            _send_out(item)
            for item in sends.for_draft(connection, user_id=account.user_id, draft_id=draft_id)
        ],
        allowance=SendAllowanceOut(
            plan=left.plan,  # type: ignore[arg-type]
            daily_cap=left.daily_cap,
            day_left=left.day_left,
        ),
    )


@router.delete("/sends/{send_id}", response_model=SendOut, tags=["sending"])
def undo_send(
    send_id: Annotated[int, Path(ge=1)], account: CurrentAccount, connection: Connection
) -> SendOut:
    """Undo a queued send; 409 ``too_late`` once it is being sent."""

    _check_send_budget(connection, account.user_id)
    return _send_out(sends.cancel(connection, user_id=account.user_id, send_id=send_id))


@router.post("/sends/{send_id}/resume", response_model=SendOut, tags=["sending"])
def resume_send(
    send_id: Annotated[int, Path(ge=1)], account: CurrentAccount, connection: Connection
) -> SendOut:
    """Re-queue a paused send (after reconnecting), with a fresh undo window."""

    _check_send_budget(connection, account.user_id)
    return _send_out(sends.resume(connection, user_id=account.user_id, send_id=send_id))


def _timing_out(advice: send_timing.Timing) -> SendTimingOut:
    return SendTimingOut(
        zone=advice.zone,
        zone_source=advice.zone_source,  # type: ignore[arg-type]
        country_code=advice.country_code,
        zone_options=list(advice.zone_options) if advice.zone_source != "country" else [],
        suggested_zone=advice.suggested_zone,
        recipient_now=None if advice.recipient_now is None else advice.recipient_now.isoformat(),
        advice_now=list(advice.advice_now),
        recommended_at=None
        if advice.recommended_at is None
        else advice.recommended_at.astimezone(UTC).isoformat(),
        recommended_reasons=list(advice.recommended_reasons),
    )


@router.get("/drafts/{draft_id}/timing", response_model=SendTimingOut, tags=["sending"])
def draft_send_timing(
    draft_id: Annotated[int, Path(ge=1)],
    account: CurrentAccount,
    connection: Connection,
    settings: SettingsDep,
    response: Response,
) -> SendTimingOut:
    """The professor's local time, why now may not be ideal, and the recommended slot."""

    response.headers["Cache-Control"] = "no-store"
    return _timing_out(
        send_timing.timing(connection, settings, user_id=account.user_id, draft_id=draft_id)
    )


@router.put("/drafts/{draft_id}/timezone", response_model=SendTimingOut, tags=["sending"])
def confirm_draft_timezone(
    draft_id: Annotated[int, Path(ge=1)],
    payload: TimezoneRequest,
    account: CurrentAccount,
    connection: Connection,
    settings: SettingsDep,
) -> SendTimingOut:
    """Store the professor's university timezone (multi-zone countries), once per university."""

    _check_send_budget(connection, account.user_id)
    send_timing.confirm_zone(
        connection, user_id=account.user_id, draft_id=draft_id, zone=payload.zone
    )
    return _timing_out(
        send_timing.timing(connection, settings, user_id=account.user_id, draft_id=draft_id)
    )


@router.get("/suppressions", response_model=SuppressionListOut, tags=["sending"])
def list_suppressions(
    account: CurrentAccount, connection: Connection, response: Response
) -> SuppressionListOut:
    response.headers["Cache-Control"] = "no-store"
    return SuppressionListOut(
        entries=[
            SuppressionOut(address=e.address, reason=e.reason, created_at=e.created_at)  # type: ignore[arg-type]
            for e in suppression.entries(connection, user_id=account.user_id)
        ]
    )


@router.post(
    "/suppressions",
    response_model=SuppressionOut,
    status_code=status.HTTP_201_CREATED,
    tags=["sending"],
)
def add_suppression(
    payload: SuppressionRequest, account: CurrentAccount, connection: Connection
) -> SuppressionOut:
    """Never email this address again from this account. Permanent by design."""

    _check_send_budget(connection, account.user_id)
    entry = suppression.add(connection, user_id=account.user_id, address=payload.address)
    return SuppressionOut(address=entry.address, reason=entry.reason, created_at=entry.created_at)  # type: ignore[arg-type]


@router.post("/suppressions/remove", response_model=SuppressionListOut, tags=["sending"])
def remove_suppression(
    payload: SuppressionRemoveRequest, account: CurrentAccount, connection: Connection
) -> SuppressionListOut:
    """Remove your own manual opt-out. Entries from professors' replies are permanent."""

    _check_send_budget(connection, account.user_id)
    suppression.remove_opt_out(connection, user_id=account.user_id, address=payload.address)
    return SuppressionListOut(
        entries=[
            SuppressionOut(address=e.address, reason=e.reason, created_at=e.created_at)  # type: ignore[arg-type]
            for e in suppression.entries(connection, user_id=account.user_id)
        ]
    )


@router.post("/email-accounts/{account_id}/resume", response_model=ResumeAllOut, tags=["sending"])
def resume_account_sends(
    account_id: Annotated[int, Path(ge=1)], account: CurrentAccount, connection: Connection
) -> ResumeAllOut:
    """Re-queue every paused send from this account (after reconnecting)."""

    _check_send_budget(connection, account.user_id)
    return ResumeAllOut(
        resumed=sends.resume_account(connection, user_id=account.user_id, account_id=account_id)
    )


# --------------------------------------------------------------------------- #
# batch review and approval (task.md §3.9, ADR-030)
# --------------------------------------------------------------------------- #


def _check_batch_budget(connection: sqlite3.Connection, user_id: int) -> None:
    ratelimit.check(connection, rule=ratelimit.BATCH_RULE, client=ratelimit.user_subject(user_id))


def _items_out(items: Sequence[batch.ItemResult]) -> list[BatchItemOut]:
    return [
        BatchItemOut(
            id=item.id,
            ok=item.ok,
            code=item.code,
            message=item.message,
            draft_id=item.draft_id,
            send_id=item.send_id,
            send_after=item.send_after,
        )
        for item in items
    ]


@router.post("/batch/generate", response_model=BatchResultOut, tags=["drafts"])
def batch_generate_drafts(
    payload: BatchGenerateRequest, account: CurrentAccount, connection: Connection
) -> BatchResultOut:
    """Generate (or regenerate) a draft for each selected professor; results per item."""

    _check_batch_budget(connection, account.user_id)
    return BatchResultOut(
        items=_items_out(
            batch.generate(connection, user_id=account.user_id, faculty_ids=payload.faculty_ids)
        )
    )


@router.get("/batch/review", response_model=ReviewOut, tags=["drafts"])
def review_drafts(
    account: CurrentAccount,
    connection: Connection,
    settings: SettingsDep,
    response: Response,
    ids: Annotated[str, Query(min_length=1, max_length=300, pattern=r"^\d+(,\d+)*$")],
) -> ReviewOut:
    """The consolidated review: current versions only, batched reads (no history)."""

    response.headers["Cache-Control"] = "no-store"
    draft_ids = [int(part) for part in ids.split(",")]
    items = batch.review(connection, settings, user_id=account.user_id, draft_ids=draft_ids)
    return ReviewOut(
        items=[
            ReviewItemOut(
                draft_id=item.draft_id,
                version_no=item.version_no,
                target_id=item.target_id,
                professor=item.professor,
                university=item.university,
                recipient=item.recipient,
                subject=item.subject,
                body=item.body,
                sender_email=item.sender_email,
                cv_label=item.cv_label,
                evidence=[DraftEvidenceOut(**e) for e in item.evidence],
                flags=list(item.flags),
                lint=[
                    LintFindingOut(code=f.code, level=f.level, message=f.message) for f in item.lint
                ],
                approved=item.approved,
                zone=item.zone,
                recommended_at=item.recommended_at,
                recommended_reasons=list(item.recommended_reasons),
            )
            for item in items
        ]
    )


@router.post("/batch/approve", response_model=BatchResultOut, tags=["drafts"])
def batch_approve_drafts(
    payload: BatchApproveRequest,
    account: CurrentAccount,
    connection: Connection,
    settings: SettingsDep,
) -> BatchResultOut:
    """One approval per listed draft at the listed version; never blanket."""

    _check_batch_budget(connection, account.user_id)
    return BatchResultOut(
        items=_items_out(
            batch.approve(
                connection,
                settings,
                user_id=account.user_id,
                items=[(item.draft_id, item.version_no) for item in payload.items],
            )
        )
    )


@router.post("/batch/send/preview", response_model=BatchPreviewOut, tags=["sending"])
def preview_batch_send(
    payload: BatchSendRequest,
    account: CurrentAccount,
    connection: Connection,
    settings: SettingsDep,
) -> BatchPreviewOut:
    """A dry run: when each draft would go and what the limits would do. Writes nothing."""

    result = batch.preview(
        connection,
        settings,
        user_id=account.user_id,
        draft_ids=payload.draft_ids,
        when=payload.when,
    )
    return BatchPreviewOut(items=_items_out(result.items), summary=result.summary)


@router.post("/batch/send", response_model=BatchResultOut, tags=["sending"])
def batch_send_drafts(
    payload: BatchSendRequest,
    account: CurrentAccount,
    connection: Connection,
    settings: SettingsDep,
) -> BatchResultOut:
    """Queue each approved draft (idempotent per approval); results per item."""

    _check_batch_budget(connection, account.user_id)
    if not settings.gmail_enabled:
        raise email_accounts.EmailAccountError(
            "Gmail sending is turned off on this server.", code="gmail_disabled"
        )
    return BatchResultOut(
        items=_items_out(
            batch.send(
                connection,
                settings,
                user_id=account.user_id,
                draft_ids=payload.draft_ids,
                when=payload.when,
            )
        )
    )


# --------------------------------------------------------------------------- #
# reply tracking (Phase 11a, ADR-031)
# --------------------------------------------------------------------------- #


@router.post(
    "/email-accounts/{account_id}/reply-tracking",
    response_model=ReplyTrackingOut,
    tags=["email-accounts"],
)
def enable_reply_tracking(
    account_id: Annotated[int, Path(ge=1)],
    account: CurrentAccount,
    token: Token,
    connection: Connection,
    settings: SettingsDep,
) -> ReplyTrackingOut:
    """Turn reply tracking on. If Google has not granted read access yet, return the
    consent URL (incremental: the send permission stays)."""

    _check_oauth_budget(connection, account.user_id)
    vault = email_accounts.vault_from_settings(settings)
    target = email_accounts.get_account(connection, user_id=account.user_id, account_id=account_id)
    if target.can_read:
        email_accounts.set_reply_tracking(
            connection, user_id=account.user_id, account_id=account_id, enabled=True
        )
        return ReplyTrackingOut(enabled=True)
    started = gmail_oauth.start(
        connection,
        vault,
        settings,
        user_id=account.user_id,
        session_token=token,
        purpose="read",
        account_id=account_id,
    )
    return ReplyTrackingOut(enabled=False, authorization_url=started.authorization_url)


@router.delete(
    "/email-accounts/{account_id}/reply-tracking",
    response_model=EmailAccountOut,
    tags=["email-accounts"],
)
def disable_reply_tracking(
    account_id: Annotated[int, Path(ge=1)], account: CurrentAccount, connection: Connection
) -> EmailAccountOut:
    """Stop reading and delete the history cursor. No Google revoke: that would also
    remove the send permission (QA B1 on #74). Disconnect to remove read access."""

    updated = email_accounts.set_reply_tracking(
        connection, user_id=account.user_id, account_id=account_id, enabled=False
    )
    return _email_account_out(updated, connection, account.user_id)


@router.post(
    "/drafts/{draft_id}/follow-up/skip",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    tags=["drafts"],
)
def skip_follow_up(
    draft_id: Annotated[int, Path(ge=1)], account: CurrentAccount, connection: Connection
) -> None:
    """Decline the prepared follow-up; it will not be offered again for that email."""

    _check_draft_budget(connection, account.user_id)
    followups.skip(connection, user_id=account.user_id, draft_id=draft_id)


# --------------------------------------------------------------------------- #
# replies (Phase 11e, ADR-031)
# --------------------------------------------------------------------------- #


def _reply_out(item: replies.ReplyItem) -> ReplyOut:
    reply = item.reply
    return ReplyOut(
        id=reply.id,
        draft_id=item.draft_id,
        professor=item.professor,
        reply_class=reply.cls,  # type: ignore[arg-type]
        confidence=reply.confidence,
        why=list(reply.evidence),
        bounce_status=reply.bounce_status,
        return_date=item.return_date,
        received_at=reply.received_at,
        reviewed=reply.reviewed,
        answerable=reply.cls in replies.ANSWERABLE,
    )


def _new_count(items: Sequence[replies.ReplyItem]) -> int:
    """Unread replies that may need the student: answerable ones and unsure ones (QA n3)."""

    wanted = (*replies.ANSWERABLE, "needs_review")
    return sum(1 for item in items if not item.reply.reviewed and item.reply.cls in wanted)


@router.get("/activity", response_model=ActivityOut, tags=["dashboard"])
def list_activity(
    account: CurrentAccount,
    connection: Connection,
    response: Response,
    before: Annotated[int | None, Query(ge=1)] = None,
) -> ActivityOut:
    """The student's own events from an allowlist, newest first, 50 a page."""

    response.headers["Cache-Control"] = "no-store"
    events, following = activity.page(connection, user_id=account.user_id, before=before)
    return ActivityOut(events=[ActivityEventOut(**vars(e)) for e in events], next_before=following)


@router.get("/dashboard", response_model=DashboardOut, tags=["dashboard"])
def get_dashboard(
    account: CurrentAccount, connection: Connection, settings: SettingsDep, response: Response
) -> DashboardOut:
    """Every workflow's state in one read; counts only, never promotes a plan."""

    response.headers["Cache-Control"] = "no-store"
    home = dashboard.build(connection, settings, user_id=account.user_id)
    return DashboardOut(
        has_profile=home.has_profile,
        profile_percent=home.profile_percent,
        profile_missing=list(home.profile_missing),
        facts=home.facts,
        documents=home.documents,
        cv_versions=home.cv_versions,
        cv_approved=home.cv_approved,
        cv_suggestions_pending=home.cv_suggestions_pending,
        shortlist=home.shortlist,
        deadlines=[DeadlineOut(**vars(d)) for d in home.deadlines],
        drafts=home.drafts,
        sends=home.sends,
        replies=home.replies,
        follow_ups_pending=home.follow_ups_pending,
        accounts=home.accounts,
        plan=home.plan,
        daily_cap=home.daily_cap,
        health_reasons=list(home.health_reasons),
        notifications_unread=home.notifications_unread,
    )


# --------------------------------------------------------------------------- #
# notifications (Phase 12a, ADR-033)
# --------------------------------------------------------------------------- #


@router.get("/notifications", response_model=NotificationListOut, tags=["notifications"])
def list_notifications(
    account: CurrentAccount, connection: Connection, response: Response
) -> NotificationListOut:
    """The newest notifications, in-app only. No content: kinds and targets."""

    response.headers["Cache-Control"] = "no-store"
    items = notifications.listing(connection, user_id=account.user_id)
    return NotificationListOut(
        notifications=[
            NotificationOut(
                id=n.id,
                kind=n.kind,
                target_type=n.target_type,
                target_id=n.target_id,
                created_at=n.created_at,
                read_at=n.read_at,
                available=n.available,
                draft_id=n.draft_id,
            )
            for n in items
        ],
        unread=notifications.unread_count(connection, user_id=account.user_id),
    )


@router.get("/notifications/count", response_model=NotificationCountOut, tags=["notifications"])
def count_notifications(
    account: CurrentAccount, connection: Connection, response: Response
) -> NotificationCountOut:
    response.headers["Cache-Control"] = "no-store"
    return NotificationCountOut(
        unread=notifications.unread_count(connection, user_id=account.user_id)
    )


@router.post(
    "/notifications/{notification_id}/read",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    tags=["notifications"],
)
def read_notification(
    notification_id: Annotated[int, Path(ge=1)], account: CurrentAccount, connection: Connection
) -> None:
    _check_draft_budget(connection, account.user_id)
    notifications.mark_read(connection, user_id=account.user_id, notification_id=notification_id)


@router.post("/notifications/read-all", response_model=NotificationCountOut, tags=["notifications"])
def read_all_notifications(account: CurrentAccount, connection: Connection) -> NotificationCountOut:
    _check_draft_budget(connection, account.user_id)
    notifications.mark_all_read(connection, user_id=account.user_id)
    return NotificationCountOut(unread=0)


@router.get("/sending/health", response_model=SendingHealthOut, tags=["sends"])
def sending_health(
    account: CurrentAccount, connection: Connection, settings: SettingsDep, response: Response
) -> SendingHealthOut:
    """Bounces, stops and coverage behind the plan; read-only, never promotes."""

    response.headers["Cache-Control"] = "no-store"
    health = send_health.measure(connection, user_id=account.user_id, now=datetime.now(UTC))
    return SendingHealthOut(
        plan=plans.plan_of(connection, account.user_id),  # type: ignore[arg-type]
        sent=health.sent,
        first_sent_at=health.first_sent_at,
        window=health.window,
        hard_bounces=health.hard_bounces,
        hard_bounce_rate=health.hard_bounce_rate,
        stops_recent=health.stops_recent,
        unclear_recent=health.unclear_recent,
        uncovered=health.uncovered,
        reasons=list(health.reasons),
        auto_promotion=settings.plan_auto_promotion,
    )


@router.get("/replies/count", response_model=ReplyCountOut, tags=["replies"])
def count_replies(
    account: CurrentAccount, connection: Connection, response: Response
) -> ReplyCountOut:
    """For the header badge: one cheap count, fetched once per page."""

    response.headers["Cache-Control"] = "no-store"
    row = connection.execute(
        "SELECT COUNT(*) FROM email_replies WHERE user_id = ? AND reviewed = 0 AND class IN "
        "('positive', 'meeting', 'documents', 'needs_review')",
        (account.user_id,),
    ).fetchone()
    return ReplyCountOut(new_count=int(row[0]))


@router.get("/replies", response_model=ReplyListOut, tags=["replies"])
def list_replies(
    account: CurrentAccount, connection: Connection, response: Response
) -> ReplyListOut:
    """Classified replies with the type and why; never the email text."""

    response.headers["Cache-Control"] = "no-store"
    items = replies.listing(connection, user_id=account.user_id)
    return ReplyListOut(
        replies=[_reply_out(item) for item in items],
        new_count=_new_count(items),
    )


def _one(connection: sqlite3.Connection, user_id: int, reply_id: int) -> ReplyOut:
    return _reply_out(replies.item(connection, user_id=user_id, reply_id=reply_id))


@router.put("/replies/{reply_id}", response_model=ReplyOut, tags=["replies"])
def reclassify_reply(
    reply_id: Annotated[int, Path(ge=1)],
    payload: ReplyClassRequest,
    account: CurrentAccount,
    connection: Connection,
) -> ReplyOut:
    """Change the type. Blocks the classifier added for this reply are removed."""

    _check_draft_budget(connection, account.user_id)
    replies.change_class(
        connection, user_id=account.user_id, reply_id=reply_id, new_class=payload.reply_class
    )
    return _one(connection, account.user_id, reply_id)


@router.post("/replies/{reply_id}/reviewed", response_model=ReplyOut, tags=["replies"])
def mark_reply_reviewed(
    reply_id: Annotated[int, Path(ge=1)], account: CurrentAccount, connection: Connection
) -> ReplyOut:
    _check_draft_budget(connection, account.user_id)
    replies.mark_reviewed(connection, user_id=account.user_id, reply_id=reply_id)
    return _one(connection, account.user_id, reply_id)


@router.post("/replies/{reply_id}/response", response_model=ResponseDraftOut, tags=["replies"])
def prepare_reply_response(
    reply_id: Annotated[int, Path(ge=1)], account: CurrentAccount, connection: Connection
) -> ResponseDraftOut:
    """Prepare a response draft; it needs fresh approval and is never sent automatically."""

    _check_draft_budget(connection, account.user_id)
    replaced = replies.replaces_unapproved_response(
        connection, user_id=account.user_id, reply_id=reply_id
    )
    draft = replies.response_draft(connection, user_id=account.user_id, reply_id=reply_id)
    return ResponseDraftOut(draft_id=draft.id, replaced_unapproved=replaced)
