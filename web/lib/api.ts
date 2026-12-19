/**
 * Browser client for the Python JSON API (ADR-012).
 *
 * The API is a separate origin in development (`localhost:8000`), so every call
 * uses `credentials: "include"`: the session cookie is HttpOnly and host-scoped
 * to the API, and the browser is the only thing allowed to attach it. No token
 * ever passes through JavaScript, which is the point of the cookie design.
 *
 * Errors are normalised into :class:`ApiError` so a form can branch on the stable
 * `code` from the API instead of matching message text. The message is shown to
 * the student; it never contains a password or a session token.
 */

export const DEFAULT_API_BASE_URL = "http://localhost:8000";

/**
 * Normalise `NEXT_PUBLIC_API_BASE_URL`: trim, drop trailing slashes, and fall
 * back to the local development API. Kept pure so the rule is unit-tested
 * without reading the environment.
 */
export function resolveApiBaseUrl(value: string | undefined): string {
  const trimmed = (value ?? "").trim();
  if (!trimmed) {
    return DEFAULT_API_BASE_URL;
  }
  return trimmed.replace(/\/+$/, "");
}

/** Resolved at build time: Next inlines `NEXT_PUBLIC_*` for client bundles. */
export const API_BASE_URL = resolveApiBaseUrl(process.env.NEXT_PUBLIC_API_BASE_URL);

export interface AccountSummary {
  readonly user_id: number;
  readonly email: string;
  readonly created_at: string;
}

export interface SessionResponse {
  readonly account: AccountSummary;
  readonly expires_at: string;
}

export interface ConsentCatalogueItem {
  readonly kind: string;
  readonly text: string;
  readonly required_for_registration: boolean;
}

export interface ConsentCatalogue {
  readonly policy_version: string;
  readonly consents: readonly ConsentCatalogueItem[];
}

export interface ConsentState {
  readonly kind: string;
  readonly text: string;
  readonly granted: boolean;
}

export interface ConsentList {
  readonly policy_version: string;
  readonly consents: readonly ConsentState[];
}

export interface ConsentAccepted {
  readonly policy_version: string;
  readonly kind: string;
  readonly already_granted: boolean;
}

export interface ApiErrorOptions {
  readonly status: number;
  readonly code: string;
  readonly retryAfterSeconds?: number | null;
}

export class ApiError extends Error {
  /** HTTP status, or 0 when the request never reached the server. */
  readonly status: number;
  /** Stable code from the API envelope (`rate_limited`, `email_taken`, ...). */
  readonly code: string;
  /** Whole seconds from `Retry-After`, when the API sent one. */
  readonly retryAfterSeconds: number | null;

  constructor(message: string, options: ApiErrorOptions) {
    super(message);
    this.name = "ApiError";
    this.status = options.status;
    this.code = options.code;
    this.retryAfterSeconds = options.retryAfterSeconds ?? null;
  }
}

interface ErrorEnvelope {
  readonly error?: {
    readonly code?: unknown;
    readonly message?: unknown;
  };
}

/** Parse a whole-seconds `Retry-After`, ignoring HTTP-date and junk values. */
export function parseRetryAfter(value: string | null): number | null {
  if (!value) {
    return null;
  }
  const seconds = Number(value.trim());
  if (!Number.isFinite(seconds) || seconds <= 0) {
    return null;
  }
  return Math.ceil(seconds);
}

async function readError(response: Response): Promise<ApiError> {
  let code = "http_error";
  let message = `The request failed with status ${response.status}.`;
  try {
    const body = (await response.json()) as ErrorEnvelope;
    if (typeof body.error?.code === "string") {
      code = body.error.code;
    }
    if (typeof body.error?.message === "string" && body.error.message.trim()) {
      message = body.error.message;
    }
  } catch {
    // A proxy or crash can return HTML; the status is still actionable.
  }
  return new ApiError(message, {
    status: response.status,
    code,
    retryAfterSeconds: parseRetryAfter(response.headers.get("retry-after")),
  });
}

interface RequestOptions {
  readonly method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  readonly body?: unknown;
}

async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  // `FormData` must set its own multipart boundary. Setting a JSON type here
  // would make Starlette parse the upload as JSON and reject the request.
  const isMultipart = typeof FormData !== "undefined" && options.body instanceof FormData;
  if (options.body !== undefined && !isMultipart) {
    headers["Content-Type"] = "application/json";
  }

  let response: Response;
  try {
    response = await fetch(`${API_BASE_URL}${path}`, {
      method: options.method ?? "GET",
      headers,
      credentials: "include",
      cache: "no-store",
      body:
        options.body === undefined
          ? undefined
          : isMultipart
            ? (options.body as FormData)
            : JSON.stringify(options.body),
    });
  } catch {
    throw new ApiError(
      "Could not reach the API. Check that the backend is running and that the site is allowed by RIB_CORS_ORIGINS.",
      { status: 0, code: "network_error" },
    );
  }

  if (!response.ok) {
    throw await readError(response);
  }
  if (response.status === 204) {
    return undefined as T;
  }
  try {
    return (await response.json()) as T;
  } catch {
    throw new ApiError("The API returned a response this page could not read.", {
      status: response.status,
      code: "invalid_response",
    });
  }
}

export function fetchConsentCatalogue(): Promise<ConsentCatalogue> {
  return request<ConsentCatalogue>("/api/consents/catalogue");
}

export interface RegisterInput {
  readonly email: string;
  readonly password: string;
  readonly consents: readonly string[];
}

export function registerAccount(input: RegisterInput): Promise<SessionResponse> {
  return request<SessionResponse>("/api/auth/register", {
    method: "POST",
    body: {
      email: input.email,
      password: input.password,
      consents: [...input.consents],
    },
  });
}

export interface LoginInput {
  readonly email: string;
  readonly password: string;
}

export function loginAccount(input: LoginInput): Promise<SessionResponse> {
  return request<SessionResponse>("/api/auth/login", {
    method: "POST",
    body: { email: input.email, password: input.password },
  });
}

/** Everything stored about the student, as JSON (no password hash, no tokens). */
export function exportAccount(): Promise<Record<string, unknown>> {
  return request("/api/auth/export");
}

export interface AccountRevoke {
  readonly email: string;
  readonly result: "revoked" | "failed" | "timeout" | "not_attempted";
}

export interface DeletionResult {
  readonly accounts: readonly AccountRevoke[];
  readonly send_in_flight: boolean;
  readonly cancelled_sends: number;
  readonly google_permissions_url: string;
}

/** Delete the account at once; the student re-enters the password and types DELETE. */
export function deleteAccount(password: string): Promise<DeletionResult> {
  return request("/api/auth/account", { method: "DELETE", body: { password, confirm: "DELETE" } });
}

export function signOut(): Promise<void> {
  return request<void>("/api/auth/logout", { method: "POST" });
}

export function fetchConsents(): Promise<ConsentList> {
  return request<ConsentList>("/api/consents");
}

export function grantConsent(kind: string): Promise<ConsentAccepted> {
  return request<ConsentAccepted>("/api/consents", {
    method: "POST",
    body: { kind },
  });
}

// --------------------------------------------------------------------------- //
// profile
// --------------------------------------------------------------------------- //

/** Degree values accepted by `profiles.DegreeType`. */
export type DegreeType =
  | "btech"
  | "be"
  | "bs"
  | "msc"
  | "mtech"
  | "dual_degree"
  | "phd"
  | "other";

/**
 * The body of `PUT /api/profile`.
 *
 * `PUT` is a full replacement, so every editable field is required here: a
 * caller must decide explicitly whether a value is cleared or kept. The server
 * derives `user_id`, `consent_given_at` and the timestamps, so they are absent.
 */
export interface ProfileInput {
  readonly full_name: string;
  readonly contact_email: string;
  readonly preferred_name: string | null;
  readonly phone: string | null;
  readonly institution: string | null;
  readonly department: string | null;
  readonly country: string | null;
  readonly degree_type: DegreeType | null;
  readonly current_year: number | null;
  readonly expected_graduation: string | null;
  readonly gpa: number | null;
  readonly gpa_scale: number | null;
  readonly coursework: readonly string[];
  readonly skills: readonly string[];
  readonly research_keywords: readonly string[];
  readonly target_countries: readonly string[];
  readonly internship_start: string | null;
  readonly internship_end: string | null;
  readonly funding_required: boolean | null;
}

export interface StudentProfile extends ProfileInput {
  readonly user_id: number;
  readonly consent_given_at: string | null;
  readonly created_at: string | null;
  readonly updated_at: string | null;
  readonly completeness_percent: number;
  readonly completeness_missing: readonly string[];
}

export function fetchProfile(): Promise<StudentProfile> {
  return request<StudentProfile>("/api/profile");
}

export function saveProfile(input: ProfileInput): Promise<StudentProfile> {
  return request<StudentProfile>("/api/profile", { method: "PUT", body: input });
}

// --------------------------------------------------------------------------- //
// documents
// --------------------------------------------------------------------------- //

export type DocumentKind = "cv" | "transcript" | "other";

export interface DocumentRecord {
  readonly id: number;
  readonly kind: string;
  readonly display_name: string;
  readonly media_type: string;
  readonly size_bytes: number;
  readonly status: string;
  readonly sha256: string;
  readonly uploaded_at: string;
  readonly parsed_at: string | null;
  readonly parse_error: string | null;
}

export interface DocumentList {
  readonly documents: readonly DocumentRecord[];
}

export interface ParseResult {
  readonly document: DocumentRecord;
  readonly character_count: number;
  readonly fact_count: number;
}

export function listDocuments(): Promise<DocumentList> {
  return request<DocumentList>("/api/documents");
}

export function uploadDocument(file: File, kind: DocumentKind): Promise<DocumentRecord> {
  const form = new FormData();
  form.append("file", file, file.name);
  form.append("kind", kind);
  return request<DocumentRecord>("/api/documents", { method: "POST", body: form });
}

export function parseDocument(documentId: number): Promise<ParseResult> {
  return request<ParseResult>(`/api/documents/${documentId}/parse`, { method: "POST" });
}

export function deleteDocument(documentId: number): Promise<void> {
  return request<void>(`/api/documents/${documentId}`, { method: "DELETE" });
}

// --------------------------------------------------------------------------- //
// facts
// --------------------------------------------------------------------------- //

export interface FactCandidate {
  readonly id: number;
  readonly field: string;
  readonly value: string;
  readonly source: string;
  /** Display name of the source document; `null` once that document is deleted. */
  readonly source_name: string | null;
  readonly status: string;
  readonly confidence: number | null;
}

export interface FactGroup {
  readonly field: string;
  readonly pending: readonly FactCandidate[];
  readonly confirmed: readonly FactCandidate[];
  readonly has_conflict: boolean;
}

export interface FactList {
  readonly groups: readonly FactGroup[];
}

export interface FactUpdateInput {
  readonly status: "confirmed" | "rejected";
  /** Replaces the extracted text when confirming; ignored when rejecting. */
  readonly correctedValue?: string | null;
}

export interface FactUpdateResult {
  readonly fact_id: number;
  readonly status: string;
  readonly already_set: boolean;
}

export interface FactApplyInput {
  readonly fields?: readonly string[] | null;
  readonly overwrite?: boolean;
}

export interface FactApplyResult {
  readonly applied: readonly string[];
}

export function listFacts(): Promise<FactList> {
  return request<FactList>("/api/facts");
}

export function updateFact(factId: number, input: FactUpdateInput): Promise<FactUpdateResult> {
  const body: { status: string; corrected_value?: string } = { status: input.status };
  const correction = input.correctedValue?.trim();
  if (input.status === "confirmed" && correction) {
    body.corrected_value = correction;
  }
  return request<FactUpdateResult>(`/api/facts/${factId}`, { method: "PATCH", body });
}

export function applyFacts(input: FactApplyInput = {}): Promise<FactApplyResult> {
  return request<FactApplyResult>("/api/facts/apply", {
    method: "POST",
    body: { fields: input.fields ?? null, overwrite: input.overwrite ?? false },
  });
}

// --------------------------------------------------------------------------- //
// research browsing (§13.2)
// --------------------------------------------------------------------------- //

/**
 * A cached program. Every field mirrors the API row, including `stale`: a stale
 * record may be shown for orientation but must not be treated as verified for
 * outreach or deadline decisions. `null` means the source did not state it.
 */
export interface ResearchProgram {
  readonly id: number;
  readonly name: string;
  readonly institution: string | null;
  readonly institution_id: number | null;
  readonly department: string | null;
  readonly department_id: number | null;
  readonly country: string | null;
  readonly opportunity_type: string | null;
  readonly degree_level: string | null;
  readonly research_areas: readonly string[];
  readonly official_url: string;
  readonly evidence_urls: readonly string[];
  readonly eligibility: readonly string[];
  readonly application_method: string | null;
  readonly opening_date: string | null;
  readonly closing_date: string | null;
  readonly start_date: string | null;
  readonly duration: string | null;
  readonly stipend: string | null;
  readonly tuition: string | null;
  readonly accommodation: string | null;
  readonly required_documents: readonly string[];
  readonly status: string;
  readonly confidence: number | null;
  readonly last_checked_at: string | null;
  readonly stale: boolean;
}

export interface ResearchProgramPage {
  readonly programs: readonly ResearchProgram[];
  readonly total: number;
  readonly limit: number;
  readonly offset: number;
}

export interface ResearchInstitution {
  readonly id: number;
  readonly name: string;
  readonly country: string | null;
  readonly website_url: string | null;
  readonly program_count: number;
  readonly department_count: number;
  readonly faculty_count: number;
  readonly last_checked_at: string | null;
  readonly stale: boolean;
}

export interface ResearchInstitutionPage {
  readonly institutions: readonly ResearchInstitution[];
  readonly total: number;
  readonly limit: number;
  readonly offset: number;
}

export interface ResearchDepartment {
  readonly id: number;
  readonly institution_id: number;
  readonly name: string;
  readonly website_url: string | null;
  readonly program_count: number;
  readonly faculty_count: number;
  readonly last_checked_at: string | null;
  readonly stale: boolean;
}

export interface ResearchDepartmentPage {
  readonly institution: ResearchInstitution;
  readonly departments: readonly ResearchDepartment[];
  readonly total: number;
  readonly limit: number;
  readonly offset: number;
}

export interface ResearchProgramFilters {
  readonly area?: string;
  readonly country?: string;
  readonly department?: string;
  readonly degree_level?: string;
  readonly institution_id?: number;
  readonly department_id?: number;
  readonly limit?: number;
  readonly offset?: number;
}

export interface ResearchInstitutionFilters {
  readonly country?: string;
  readonly limit?: number;
  readonly offset?: number;
}

/** Build a query string, omitting empty filters instead of sending `?country=`. */
export function researchQuery(
  values: Readonly<Record<string, string | number | undefined>>,
): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(values)) {
    if (value === undefined || value === "") {
      continue;
    }
    search.set(key, String(value));
  }
  const encoded = search.toString();
  return encoded ? `?${encoded}` : "";
}

export function listResearchPrograms(
  filters: ResearchProgramFilters = {},
): Promise<ResearchProgramPage> {
  const query = researchQuery({
    area: filters.area,
    country: filters.country,
    department: filters.department,
    degree_level: filters.degree_level,
    institution_id: filters.institution_id,
    department_id: filters.department_id,
    limit: filters.limit,
    offset: filters.offset,
  });
  return request<ResearchProgramPage>(`/api/research/programs${query}`);
}

export function getResearchProgram(programId: number): Promise<ResearchProgram> {
  return request<ResearchProgram>(`/api/research/programs/${programId}`);
}

export function listResearchInstitutions(
  filters: ResearchInstitutionFilters = {},
): Promise<ResearchInstitutionPage> {
  const query = researchQuery({
    country: filters.country,
    limit: filters.limit,
    offset: filters.offset,
  });
  return request<ResearchInstitutionPage>(`/api/research/institutions${query}`);
}

export function listInstitutionDepartments(
  institutionId: number,
  filters: { readonly limit?: number; readonly offset?: number } = {},
): Promise<ResearchDepartmentPage> {
  const query = researchQuery({ limit: filters.limit, offset: filters.offset });
  return request<ResearchDepartmentPage>(
    `/api/research/institutions/${institutionId}/departments${query}`,
  );
}

/** A paper attributed to a faculty member by a stated ORCID iD (ADR-020). */
export interface ResearchPublication {
  readonly id: number;
  readonly title: string;
  readonly year: number | null;
  readonly doi: string | null;
  readonly url: string;
  readonly venue: string | null;
  readonly authors: readonly string[];
  readonly recent: boolean;
  readonly last_checked_at: string | null;
  readonly stale: boolean;
}

export interface ResearchPublicationDetail extends ResearchPublication {
  readonly abstract: string | null;
}

export type EmailStatus = "verified" | "unverified" | "unavailable";

/**
 * A cached faculty profile. `email` is set only for a verified address
 * (ADR-021); an unverified one arrives as `email: null` plus its status and
 * source page. Only `contact_sendable` may ever gate outreach: a stale record
 * keeps its verified address visible but is not sendable.
 */
export interface ResearchFaculty {
  readonly id: number;
  readonly full_name: string;
  readonly title: string | null;
  readonly institution: string;
  readonly institution_id: number;
  readonly department: string | null;
  readonly department_id: number | null;
  readonly country: string | null;
  readonly lab_name: string | null;
  readonly profile_url: string;
  readonly evidence_urls: readonly string[];
  readonly research_interests: readonly string[];
  readonly email: string | null;
  readonly email_status: EmailStatus;
  readonly email_source_url: string | null;
  readonly contact_sendable: boolean;
  readonly orcid: string | null;
  readonly recruitment_evidence_url: string | null;
  readonly highlighted_publications: readonly ResearchPublication[];
  readonly publication_count: number;
  readonly confidence: number | null;
  readonly last_checked_at: string | null;
  readonly stale: boolean;
}

export interface ResearchFacultyDetail extends ResearchFaculty {
  readonly publications: readonly ResearchPublicationDetail[];
}

export interface ResearchFacultyPage {
  readonly faculty: readonly ResearchFaculty[];
  readonly total: number;
  readonly limit: number;
  readonly offset: number;
}

export interface ResearchFacultyFilters {
  readonly area?: string;
  readonly country?: string;
  readonly institution_id?: number;
  readonly department_id?: number;
  readonly limit?: number;
  readonly offset?: number;
}

export function listResearchFaculty(
  filters: ResearchFacultyFilters = {},
): Promise<ResearchFacultyPage> {
  const query = researchQuery({
    area: filters.area,
    country: filters.country,
    institution_id: filters.institution_id,
    department_id: filters.department_id,
    limit: filters.limit,
    offset: filters.offset,
  });
  return request<ResearchFacultyPage>(`/api/research/faculty${query}`);
}

export function getResearchFaculty(facultyId: number): Promise<ResearchFacultyDetail> {
  return request<ResearchFacultyDetail>(`/api/research/faculty/${facultyId}`);
}

// --------------------------------------------------------------------------- //
// matching and shortlist (Phase 6, ADR-022)
// --------------------------------------------------------------------------- //

export type GateStatus = "pass" | "fail" | "unknown";
export type FactorStatus = "met" | "partial" | "unmet" | "unknown" | "not_applicable";
export type Eligibility = "eligible" | "ineligible" | "unknown" | "not_assessed";
export type ShortlistStatus = "shortlisted" | "excluded";
export type MatchTargetType = "faculty" | "program";

/** A hard eligibility condition; `unknown` means the source did not state it. */
export interface MatchGate {
  readonly key: string;
  readonly label: string;
  readonly status: GateStatus;
  readonly reason: string;
}

export interface MatchFactor {
  readonly key: string;
  readonly label: string;
  readonly weight: number;
  readonly credit: number;
  readonly points: number;
  readonly status: FactorStatus;
  readonly reason: string;
  readonly matched: readonly string[];
}

/** An explained 0-100 score. An `ineligible` result is always ranked last. */
export interface MatchExplanation {
  readonly score: number;
  readonly eligibility: Eligibility;
  readonly gates: readonly MatchGate[];
  readonly factors: readonly MatchFactor[];
  readonly gaps: readonly string[];
  readonly scoring_version: string;
  readonly evaluated_on: string;
}

export interface FacultyMatch {
  readonly faculty: ResearchFaculty;
  readonly match: MatchExplanation;
  readonly shortlist_status: ShortlistStatus | null;
}

export interface ProgramMatch {
  readonly program: ResearchProgram;
  readonly match: MatchExplanation;
  readonly shortlist_status: ShortlistStatus | null;
}

export interface MatchPage<T> {
  readonly items: readonly T[];
  readonly total: number;
  readonly limit: number;
  readonly offset: number;
  /** True when more records matched than one request scores. */
  readonly truncated: boolean;
}

export interface MatchFilters {
  readonly area?: string;
  readonly country?: string;
  readonly include_excluded?: boolean;
  readonly limit?: number;
  readonly offset?: number;
}

export interface ShortlistTarget {
  readonly type: MatchTargetType;
  readonly id: number;
}

export interface ShortlistChange {
  readonly changed: readonly ShortlistTarget[];
  readonly unchanged: readonly ShortlistTarget[];
}

export interface ShortlistSnapshot {
  readonly score: number;
  readonly eligibility: Eligibility;
  readonly scoring_version: string;
  readonly evaluated_on: string;
  readonly gates: readonly MatchGate[];
  readonly factors: readonly MatchFactor[];
  readonly gaps: readonly string[];
  readonly created_at: string;
}

export interface ShortlistEntry {
  readonly id: number;
  readonly target_type: MatchTargetType;
  readonly target_id: number;
  /** `null` when the cached record no longer exists. */
  readonly target_name: string | null;
  readonly status: ShortlistStatus;
  readonly snapshot: ShortlistSnapshot | null;
  /** `false` when the profile or record changed since the snapshot. */
  readonly current: boolean | null;
  readonly created_at: string;
  readonly updated_at: string;
}

export interface ShortlistList {
  readonly items: readonly ShortlistEntry[];
}

function matchQuery(filters: MatchFilters): string {
  return researchQuery({
    area: filters.area,
    country: filters.country,
    include_excluded: filters.include_excluded ? "true" : undefined,
    limit: filters.limit,
    offset: filters.offset,
  });
}

export function listFacultyMatches(filters: MatchFilters = {}): Promise<MatchPage<FacultyMatch>> {
  return request<MatchPage<FacultyMatch>>(`/api/match/faculty${matchQuery(filters)}`);
}

export function listProgramMatches(filters: MatchFilters = {}): Promise<MatchPage<ProgramMatch>> {
  return request<MatchPage<ProgramMatch>>(`/api/match/programs${matchQuery(filters)}`);
}

export function fetchShortlist(status?: ShortlistStatus): Promise<ShortlistList> {
  return request<ShortlistList>(`/api/shortlist${researchQuery({ status })}`);
}

export function addToShortlist(items: readonly ShortlistTarget[]): Promise<ShortlistChange> {
  return request<ShortlistChange>("/api/shortlist", { method: "POST", body: { items } });
}

export function excludeFromMatches(items: readonly ShortlistTarget[]): Promise<ShortlistChange> {
  return request<ShortlistChange>("/api/shortlist/exclude", { method: "POST", body: { items } });
}

export function refreshShortlist(): Promise<ShortlistChange> {
  return request<ShortlistChange>("/api/shortlist/refresh", { method: "POST" });
}

export function removeFromShortlist(target: ShortlistTarget): Promise<void> {
  return request<void>(`/api/shortlist/${target.type}/${target.id}`, { method: "DELETE" });
}

// --------------------------------------------------------------------------- //
// CV versions and suggestions (Phase 7, ADR-024)
// --------------------------------------------------------------------------- //

export interface CvSection {
  readonly kind: string;
  readonly heading: string | null;
  readonly bullets: readonly string[];
}

export interface CvVersion {
  readonly id: number;
  readonly document_id: number;
  readonly kind: "original" | "tailored";
  readonly parent_version_id: number | null;
  readonly target_type: MatchTargetType | null;
  readonly target_id: number | null;
  /** The professor's or program's name for a tailored version. */
  readonly target_name: string | null;
  readonly sections: readonly CvSection[];
  readonly created_at: string;
  readonly approved_at: string | null;
}

export type CvSuggestionKind =
  | "reorder_sections"
  | "reorder_bullets"
  | "surface_skill"
  | "flag_vague";

export type CvSuggestionStatus = "pending" | "accepted" | "rejected" | "edited";

/** A suggestion reuses only the student's own content; `evidence` says why. */
export interface CvSuggestion {
  readonly id: number;
  readonly kind: CvSuggestionKind;
  readonly section: number | null;
  readonly bullet: number | null;
  readonly before: readonly string[];
  readonly after: readonly string[];
  readonly reason: string;
  readonly evidence: readonly string[];
  readonly status: CvSuggestionStatus;
  readonly edited_text: string | null;
}

export interface CvAnalysis {
  readonly id: number;
  readonly version_id: number;
  readonly target_type: MatchTargetType;
  readonly target_id: number;
  readonly target_name: string;
  readonly rules_version: string;
  readonly created_at: string;
  readonly suggestions: readonly CvSuggestion[];
}

export interface CvDiffLine {
  readonly op: "same" | "added" | "removed";
  readonly line: string;
}

export interface CvPreview {
  readonly sections: readonly CvSection[];
  readonly diff: readonly CvDiffLine[];
  readonly applied: number;
}

export interface CvApproval {
  readonly version: CvVersion;
  readonly diff: readonly CvDiffLine[];
}

export function listCvVersions(): Promise<{ readonly versions: readonly CvVersion[] }> {
  return request<{ readonly versions: readonly CvVersion[] }>("/api/cv/versions");
}

export function createCvOriginal(documentId: number): Promise<CvVersion> {
  return request<CvVersion>("/api/cv/originals", {
    method: "POST",
    body: { document_id: documentId },
  });
}

export function createCvAnalysis(
  versionId: number,
  target: ShortlistTarget,
): Promise<CvAnalysis> {
  return request<CvAnalysis>("/api/cv/analyses", {
    method: "POST",
    body: { version_id: versionId, target_type: target.type, target_id: target.id },
  });
}

export function decideCvSuggestion(
  suggestionId: number,
  status: CvSuggestionStatus,
  editedText?: string,
): Promise<CvSuggestion> {
  return request<CvSuggestion>(`/api/cv/suggestions/${suggestionId}`, {
    method: "PATCH",
    body: editedText === undefined ? { status } : { status, edited_text: editedText },
  });
}

export function previewCvAnalysis(runId: number): Promise<CvPreview> {
  return request<CvPreview>(`/api/cv/analyses/${runId}/preview`);
}

export function approveCvAnalysis(runId: number): Promise<CvApproval> {
  return request<CvApproval>(`/api/cv/analyses/${runId}/approve`, { method: "POST" });
}

// --------------------------------------------------------------------------- //
// email drafts (Phase 8, ADR-026)
// --------------------------------------------------------------------------- //

export interface LintFinding {
  readonly code: string;
  readonly level: "block" | "warn";
  readonly message: string;
}

export interface DraftEvidence {
  readonly claim: string;
  readonly source: string;
}

export interface DraftVersion {
  readonly version_no: number;
  readonly source: "generated" | "edited";
  readonly subject: string;
  readonly body: string;
  readonly recipient: string | null;
  readonly cv_version_id: number | null;
  /** The connected Gmail account this version is sent from (Phase 9c). */
  readonly sender_account_id: number | null;
  readonly sender_email: string | null;
  /** Set when this version follows up an earlier email (Phase 11d). */
  readonly follow_up_of_send_id?: number | null;
  /** Set when this version answers a professor's reply (Phase 11e). */
  readonly reply_to_reply_id?: number | null;
  readonly evidence: readonly DraftEvidence[];
  readonly flags: readonly string[];
  readonly created_at: string;
}

export interface DraftApproval {
  readonly version_no: number;
  readonly content_sha256: string;
  readonly approved_at: string;
}

/** Plain text only: the screen renders subject and body as text, never HTML. */
export interface EmailDraft {
  readonly id: number;
  readonly target_type: "faculty";
  readonly target_id: number;
  readonly target_name: string;
  readonly current: DraftVersion;
  readonly history: readonly DraftVersion[];
  readonly lint: readonly LintFinding[];
  readonly approval: DraftApproval | null;
  readonly created_at: string;
  readonly updated_at: string;
}

export interface DraftSummary {
  readonly id: number;
  readonly target_id: number;
  readonly target_name: string;
  readonly subject: string;
  readonly version_no: number;
  readonly recipient: string | null;
  readonly flag_count: number;
  readonly approved: boolean;
  /** The latest send's status, or null if never sent (Phase 10). */
  readonly send_status?: SendStatus | null;
  /** A prepared follow-up is waiting for approval (Phase 11d). */
  readonly follow_up?: boolean;
  /** A response to a reply is waiting for approval (Phase 11e). */
  readonly response?: boolean;
  readonly updated_at: string;
}

export function listDrafts(): Promise<{ readonly drafts: readonly DraftSummary[] }> {
  return request<{ readonly drafts: readonly DraftSummary[] }>("/api/drafts");
}

export function createDraft(facultyId: number, cvVersionId?: number): Promise<EmailDraft> {
  return request<EmailDraft>("/api/drafts", {
    method: "POST",
    body: cvVersionId === undefined ? { faculty_id: facultyId } : { faculty_id: facultyId, cv_version_id: cvVersionId },
  });
}

export function getDraft(draftId: number): Promise<EmailDraft> {
  return request<EmailDraft>(`/api/drafts/${draftId}`);
}

export function saveDraft(draftId: number, subject: string, body: string): Promise<EmailDraft> {
  return request<EmailDraft>(`/api/drafts/${draftId}`, { method: "PUT", body: { subject, body } });
}

export function approveDraft(draftId: number, versionNo: number): Promise<EmailDraft> {
  return request<EmailDraft>(`/api/drafts/${draftId}/approve`, {
    method: "POST",
    body: { version_no: versionNo },
  });
}

/** Choose the connected Gmail account that sends this draft; null clears it. */
export function setDraftSender(draftId: number, accountId: number | null): Promise<EmailDraft> {
  return request<EmailDraft>(`/api/drafts/${draftId}/sender`, {
    method: "PUT",
    body: { account_id: accountId },
  });
}

/** Decline a prepared follow-up (Phase 11d). */
export function skipFollowUp(draftId: number): Promise<void> {
  return request<void>(`/api/drafts/${draftId}/follow-up/skip`, { method: "POST" });
}

export function withdrawDraftApproval(draftId: number): Promise<EmailDraft> {
  return request<EmailDraft>(`/api/drafts/${draftId}/approval`, { method: "DELETE" });
}

// --------------------------------------------------------------------------- //
// connected Gmail accounts (Phase 9, ADR-027)
// --------------------------------------------------------------------------- //

/** A connected account. The API never returns a token. */
export interface EmailAccount {
  readonly id: number;
  readonly provider: "gmail";
  readonly email: string;
  readonly display_name: string | null;
  readonly scopes: readonly string[];
  readonly connected_at: string;
  /** Google refused the stored token: reconnect before sending from it. */
  readonly needs_reauth: boolean;
  /** Warm-up day 1-7 while ramping; null once fully warmed up (Phase 10g). */
  readonly warmup_day?: number | null;
  /** Emails this account may send in 24 hours right now. */
  readonly daily_ceiling?: number;
  readonly sent_last_24h?: number;
  /** Sends paused because of this account (reconnect, then resume all). */
  readonly paused_sends?: number;
  /** Reply tracking is on (Phase 11, ADR-031). */
  readonly reply_tracking?: boolean;
  /** Google has granted read access for reply tracking. */
  readonly read_permission?: boolean;
}

/** Turn reply tracking on; returns a Google consent URL the first time. */
export function enableReplyTracking(
  accountId: number,
): Promise<{ readonly enabled: boolean; readonly authorization_url: string | null }> {
  return request<{ readonly enabled: boolean; readonly authorization_url: string | null }>(
    `/api/email-accounts/${accountId}/reply-tracking`,
    { method: "POST" },
  );
}

/** Stop reading replies (no Google revoke: sending keeps working). */
export function disableReplyTracking(accountId: number): Promise<EmailAccount> {
  return request<EmailAccount>(`/api/email-accounts/${accountId}/reply-tracking`, { method: "DELETE" });
}

/** Re-queue every paused send from this account (after reconnecting). */
export function resumeAccountSends(accountId: number): Promise<{ readonly resumed: number }> {
  return request<{ readonly resumed: number }>(`/api/email-accounts/${accountId}/resume`, {
    method: "POST",
  });
}

export interface SuppressionEntry {
  readonly address: string;
  readonly reason: "opt_out" | "rejection" | "not_interested" | "stop";
  readonly created_at: string;
}

export function listSuppressions(): Promise<{ readonly entries: readonly SuppressionEntry[] }> {
  return request<{ readonly entries: readonly SuppressionEntry[] }>("/api/suppressions");
}

export function addSuppression(address: string): Promise<SuppressionEntry> {
  return request<SuppressionEntry>("/api/suppressions", { method: "POST", body: { address } });
}

/** Remove your own manual opt-out; entries from professors' replies are permanent. */
export function removeSuppression(address: string): Promise<{ readonly entries: readonly SuppressionEntry[] }> {
  return request<{ readonly entries: readonly SuppressionEntry[] }>("/api/suppressions/remove", {
    method: "POST",
    body: { address },
  });
}

export interface EmailAccountList {
  readonly accounts: readonly EmailAccount[];
  /** False when Gmail is turned off on this server. */
  readonly enabled: boolean;
}

export function listEmailAccounts(): Promise<EmailAccountList> {
  return request<EmailAccountList>("/api/email-accounts");
}

export function startGmailConnection(): Promise<{ readonly authorization_url: string }> {
  return request<{ readonly authorization_url: string }>("/api/email-accounts/google/start", {
    method: "POST",
  });
}

export function disconnectEmailAccount(accountId: number): Promise<void> {
  return request<void>(`/api/email-accounts/${accountId}`, { method: "DELETE" });
}

/** Only Google's own sign-in page may be opened from the Connect button. */
export function isGoogleAuthorizationUrl(url: string): boolean {
  try {
    const parsed = new URL(url);
    return parsed.protocol === "https:" && parsed.hostname === "accounts.google.com";
  } catch {
    return false;
  }
}


// --------------------------------------------------------------------------- //
// sending (Phase 10, ADR-028)
// --------------------------------------------------------------------------- //

export type SendStatus = "queued" | "sending" | "sent" | "failed" | "cancelled" | "unknown" | "paused";

/** One send attempt. Ids, status and times only; the text stays in the draft. */
export interface SendRecord {
  readonly id: number;
  readonly draft_id: number;
  readonly version_no: number;
  readonly status: SendStatus;
  readonly send_after: string;
  readonly attempts: number;
  readonly error_code: string | null;
  /** Why a due send is waiting: spacing, account_ceiling or university_cap. */
  readonly hold_reason?: string | null;
  readonly created_at: string;
  readonly updated_at: string;
}

export interface SendList {
  readonly sends: readonly SendRecord[];
  readonly allowance: {
    readonly plan: "free" | "established";
    readonly daily_cap: number;
    readonly day_left: number;
  };
}

/**
 * Queue the approved version: `now` sends after the 60-second undo window,
 * `recommended` at the professor's next recommended slot (cancellable until then).
 */
export function sendDraft(
  draftId: number,
  confirmResend = false,
  when: "now" | "recommended" = "now",
): Promise<SendRecord> {
  return request<SendRecord>(`/api/drafts/${draftId}/send`, {
    method: "POST",
    body: { confirm_resend: confirmResend, when },
  });
}

/** Advice only: the professor's local time and the recommended slot (Phase 10h). */
export interface SendTiming {
  readonly zone: string | null;
  readonly zone_source: "confirmed" | "country" | null;
  readonly country_code: string | null;
  readonly zone_options: readonly string[];
  /** Pre-selected in the picker (capital's zone), still confirmed by the student. */
  readonly suggested_zone?: string | null;
  readonly recipient_now: string | null;
  readonly advice_now: readonly string[];
  readonly recommended_at: string | null;
  readonly recommended_reasons: readonly string[];
}

export function getDraftTiming(draftId: number): Promise<SendTiming> {
  return request<SendTiming>(`/api/drafts/${draftId}/timing`);
}

/** Store the professor's university timezone once (multi-zone countries). */
export function confirmDraftTimezone(draftId: number, zone: string): Promise<SendTiming> {
  return request<SendTiming>(`/api/drafts/${draftId}/timezone`, { method: "PUT", body: { zone } });
}

export function listDraftSends(draftId: number): Promise<SendList> {
  return request<SendList>(`/api/drafts/${draftId}/sends`);
}

/** Re-queue a paused send after the account is reconnected. */
export function resumeSend(sendId: number): Promise<SendRecord> {
  return request<SendRecord>(`/api/sends/${sendId}/resume`, { method: "POST" });
}

export function undoSend(sendId: number): Promise<SendRecord> {
  return request<SendRecord>(`/api/sends/${sendId}`, { method: "DELETE" });
}

// --------------------------------------------------------------------------- //
// batch review and approval (task.md §3.9, ADR-030)
// --------------------------------------------------------------------------- //

/** One item's final state in a batch call. */
export interface BatchItem {
  readonly id: number;
  readonly ok: boolean;
  readonly code: string | null;
  readonly message: string | null;
  readonly draft_id: number | null;
  readonly send_id: number | null;
  readonly send_after: string | null;
}

export interface ReviewItem {
  readonly draft_id: number;
  readonly version_no: number;
  readonly target_id: number;
  readonly professor: string;
  readonly university: string | null;
  readonly recipient: string | null;
  readonly subject: string;
  readonly body: string;
  readonly sender_email: string | null;
  readonly cv_label: string | null;
  readonly evidence: readonly DraftEvidence[];
  readonly flags: readonly string[];
  readonly lint: readonly LintFinding[];
  readonly approved: boolean;
  readonly zone: string | null;
  readonly recommended_at: string | null;
  readonly recommended_reasons: readonly string[];
}

export function batchGenerate(facultyIds: readonly number[]): Promise<{ readonly items: readonly BatchItem[] }> {
  return request<{ readonly items: readonly BatchItem[] }>("/api/batch/generate", {
    method: "POST",
    body: { faculty_ids: facultyIds },
  });
}

export function batchReview(draftIds: readonly number[]): Promise<{ readonly items: readonly ReviewItem[] }> {
  return request<{ readonly items: readonly ReviewItem[] }>(`/api/batch/review?ids=${draftIds.join(",")}`);
}

export function batchApprove(
  items: readonly { readonly draft_id: number; readonly version_no: number }[],
): Promise<{ readonly items: readonly BatchItem[] }> {
  return request<{ readonly items: readonly BatchItem[] }>("/api/batch/approve", { method: "POST", body: { items } });
}

export function batchPreview(
  draftIds: readonly number[],
): Promise<{ readonly items: readonly BatchItem[]; readonly summary: Readonly<Record<string, number>> }> {
  return request<{ readonly items: readonly BatchItem[]; readonly summary: Readonly<Record<string, number>> }>(
    "/api/batch/send/preview",
    { method: "POST", body: { draft_ids: draftIds, when: "recommended" } },
  );
}

export function batchSend(draftIds: readonly number[]): Promise<{ readonly items: readonly BatchItem[] }> {
  return request<{ readonly items: readonly BatchItem[] }>("/api/batch/send", {
    method: "POST",
    body: { draft_ids: draftIds, when: "recommended" },
  });
}

// --------------------------------------------------------------------------- //
// replies (Phase 11e, ADR-031)
// --------------------------------------------------------------------------- //

export type ReplyClass =
  | "positive"
  | "meeting"
  | "documents"
  | "neutral"
  | "rejection"
  | "out_of_office"
  | "bounce"
  | "stop"
  | "needs_review";

/** A classified reply: the type and why, never the email text. */
export interface ReplyItem {
  readonly id: number;
  readonly draft_id: number | null;
  readonly professor: string;
  readonly reply_class: ReplyClass;
  readonly confidence: number;
  readonly why: readonly string[];
  readonly bounce_status: string | null;
  readonly return_date: string | null;
  readonly received_at: string;
  readonly reviewed: boolean;
  readonly answerable: boolean;
}

export function listReplies(): Promise<{ readonly replies: readonly ReplyItem[]; readonly new_count: number }> {
  return request<{ readonly replies: readonly ReplyItem[]; readonly new_count: number }>("/api/replies");
}

export function changeReplyClass(replyId: number, replyClass: ReplyClass): Promise<ReplyItem> {
  return request<ReplyItem>(`/api/replies/${replyId}`, { method: "PUT", body: { reply_class: replyClass } });
}

export interface DashboardDeadline {
  readonly program_id: number;
  readonly name: string;
  readonly closing_date: string;
  readonly status: string;
  readonly official_url: string | null;
  readonly last_checked_at: string | null;
}

/** Counts of stored rows for every workflow (Phase 12b); nothing is estimated. */
export interface DashboardData {
  /** False for a new student who has not saved a profile yet. */
  readonly has_profile: boolean;
  readonly profile_percent: number;
  readonly profile_missing: readonly string[];
  readonly facts: Readonly<Record<string, number>>;
  readonly documents: Readonly<Record<string, number>>;
  readonly cv_versions: number;
  readonly cv_approved: number;
  readonly cv_suggestions_pending: number;
  readonly shortlist: Readonly<Record<string, number>>;
  readonly deadlines: readonly DashboardDeadline[];
  readonly drafts: Readonly<Record<string, number>>;
  readonly sends: Readonly<Record<string, number>>;
  readonly replies: Readonly<Record<string, number>>;
  readonly follow_ups_pending: number;
  readonly accounts: Readonly<Record<string, number>>;
  readonly plan: string;
  readonly daily_cap: number;
  readonly health_reasons: readonly string[];
  readonly notifications_unread: number;
}

export function getDashboard(): Promise<DashboardData> {
  return request<DashboardData>("/api/dashboard");
}

export type NotificationKind =
  | "reply_answerable"
  | "reply_needs_review"
  | "follow_up_ready"
  | "send_failed"
  | "send_bounced"
  | "send_unknown"
  | "send_cancelled"
  | "account_needs_reauth"
  | "reply_tracking_lost"
  | "plan_changed";

/** What happened and what it points at; never content (ADR-033). */
export interface NotificationItem {
  readonly id: number;
  readonly kind: NotificationKind;
  readonly target_type: string;
  readonly target_id: number | null;
  readonly created_at: string;
  readonly read_at: string | null;
  readonly available: boolean;
  /** For a send target, its draft, so the link opens it. */
  readonly draft_id?: number | null;
}

/** One event about the student; never metadata (ADR-033). */
export interface ActivityEvent {
  readonly id: number;
  readonly action: string;
  readonly outcome: string;
  readonly occurred_at: string;
  readonly target_type: string | null;
  readonly target_id: string | null;
}

export function listActivity(
  before?: number,
): Promise<{ readonly events: readonly ActivityEvent[]; readonly next_before: number | null }> {
  return request(before ? `/api/activity?before=${before}` : "/api/activity");
}

export function listNotifications(): Promise<{
  readonly notifications: readonly NotificationItem[];
  readonly unread: number;
}> {
  return request("/api/notifications");
}

export function countNotifications(): Promise<{ readonly unread: number }> {
  return request<{ readonly unread: number }>("/api/notifications/count");
}

export function readNotification(id: number): Promise<void> {
  return request<void>(`/api/notifications/${id}/read`, { method: "POST" });
}

export function readAllNotifications(): Promise<{ readonly unread: number }> {
  return request<{ readonly unread: number }>("/api/notifications/read-all", { method: "POST" });
}

export function markReplyReviewed(replyId: number): Promise<ReplyItem> {
  return request<ReplyItem>(`/api/replies/${replyId}/reviewed`, { method: "POST" });
}

/** Prepare a response draft; it needs fresh approval and is never sent automatically. */
export interface PreparedResponse {
  readonly draft_id: number;
  /** An unapproved response to another reply was set aside (kept in the history). */
  readonly replaced_unapproved?: boolean;
}

export function prepareReplyResponse(replyId: number): Promise<PreparedResponse> {
  return request<PreparedResponse>(`/api/replies/${replyId}/response`, { method: "POST" });
}
