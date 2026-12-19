"""SQLite access, schema migrations and the audit-event store.

The database layer is intentionally thin: explicit SQL, explicit migrations,
explicit errors. Every write that matters to the product must be recorded in
``audit_events`` so a student (or QA) can trace what happened.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .errors import MigrationError
from .logging import get_logger, redact_mapping

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class Migration:
    """A single forward-only schema migration."""

    version: int
    name: str
    statements: tuple[str, ...]


#: Ordered, contiguous, forward-only migrations. Never edit an applied migration;
#: add a new one instead.
MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        version=1,
        name="audit_events",
        statements=(
            """
            CREATE TABLE IF NOT EXISTS audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                occurred_at TEXT NOT NULL,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                target_type TEXT,
                target_id TEXT,
                outcome TEXT NOT NULL,
                metadata_json TEXT NOT NULL DEFAULT '{}'
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_audit_events_occurred_at ON audit_events (occurred_at)",
            "CREATE INDEX IF NOT EXISTS idx_audit_events_action ON audit_events (action)",
        ),
    ),
    Migration(
        version=2,
        name="users_profiles_facts",
        statements=(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS student_profiles (
                user_id INTEGER PRIMARY KEY REFERENCES users (id) ON DELETE CASCADE,
                full_name TEXT NOT NULL,
                preferred_name TEXT,
                contact_email TEXT NOT NULL,
                phone TEXT,
                institution TEXT,
                department TEXT,
                country TEXT,
                degree_type TEXT,
                current_year INTEGER,
                expected_graduation TEXT,
                gpa REAL,
                gpa_scale REAL,
                coursework_json TEXT NOT NULL DEFAULT '[]',
                skills_json TEXT NOT NULL DEFAULT '[]',
                research_keywords_json TEXT NOT NULL DEFAULT '[]',
                target_countries_json TEXT NOT NULL DEFAULT '[]',
                internship_start TEXT,
                internship_end TEXT,
                funding_required INTEGER,
                consent_given_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS profile_facts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                field TEXT NOT NULL,
                value TEXT NOT NULL,
                source TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('pending', 'confirmed', 'rejected')),
                confidence REAL,
                created_at TEXT NOT NULL,
                UNIQUE (user_id, field, value, source)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_profile_facts_user ON profile_facts (user_id, status)",
        ),
    ),
    Migration(
        version=3,
        name="student_documents",
        statements=(
            """
            CREATE TABLE IF NOT EXISTS student_documents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                kind TEXT NOT NULL CHECK (kind IN ('cv', 'transcript', 'other')),
                display_name TEXT NOT NULL,
                media_type TEXT NOT NULL,
                extension TEXT NOT NULL,
                size_bytes INTEGER NOT NULL CHECK (size_bytes > 0),
                sha256 TEXT NOT NULL,
                storage_path TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'stored'
                    CHECK (status IN ('stored', 'parsed', 'failed')),
                parse_error TEXT,
                uploaded_at TEXT NOT NULL,
                parsed_at TEXT,
                UNIQUE (user_id, sha256)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_student_documents_user "
            "ON student_documents (user_id, kind)",
            """
            CREATE VIEW IF NOT EXISTS confirmed_profile_facts AS
            SELECT id, user_id, field, value, source, confidence, created_at
            FROM profile_facts
            WHERE status = 'confirmed'
            """,
        ),
    ),
    Migration(
        version=4,
        name="accounts_sessions_consents",
        statements=(
            # Accounts are separate from `users` so anonymous/local rows created by
            # the Phase 2 CLI keep working; one user may have at most one account.
            """
            CREATE TABLE IF NOT EXISTS accounts (
                user_id INTEGER PRIMARY KEY REFERENCES users (id) ON DELETE CASCADE,
                email TEXT NOT NULL UNIQUE COLLATE NOCASE,
                password_hash TEXT NOT NULL,
                failed_attempts INTEGER NOT NULL DEFAULT 0,
                locked_until TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            # Only a SHA-256 of the session token is stored: a database leak must
            # not hand out live sessions.
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token_hash TEXT NOT NULL UNIQUE,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                revoked_at TEXT
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions (user_id, expires_at)",
            """
            CREATE TABLE IF NOT EXISTS consents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                kind TEXT NOT NULL,
                policy_version TEXT NOT NULL,
                granted_at TEXT NOT NULL,
                UNIQUE (user_id, kind, policy_version)
            )
            """,
        ),
    ),
    Migration(
        version=5,
        name="rate_limit_counters",
        statements=(
            # Fixed-window counters for unauthenticated endpoints. `subject` is a
            # SHA-256 of the peer address, never the address itself: this table is
            # not student data, but a database leak should not become a list of
            # who tried to sign in.
            """
            CREATE TABLE IF NOT EXISTS rate_limit_counters (
                bucket TEXT NOT NULL,
                subject TEXT NOT NULL,
                window_start INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                count INTEGER NOT NULL,
                PRIMARY KEY (bucket, subject, window_start)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_rate_limit_expiry ON rate_limit_counters (expires_at)",
        ),
    ),
    Migration(
        version=6,
        name="research_discovery_cache",
        statements=(
            # Public research data only (ADR-007): these tables have no user_id
            # and are safe to reuse across students. Private rows stay in their
            # own per-user tables.
            """
            CREATE TABLE IF NOT EXISTS institutions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                canonical_key TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                country TEXT,
                website_url TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_institutions_country ON institutions (country, name)",
            """
            CREATE TABLE IF NOT EXISTS departments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                institution_id INTEGER NOT NULL REFERENCES institutions (id) ON DELETE CASCADE,
                canonical_key TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                website_url TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_departments_institution "
            "ON departments (institution_id)",
            # Nullable dates and funding text are deliberate: NULL means "the
            # source did not state it", never "false" or an invented value.
            # `status = 'unverified'` marks a record whose page was not checked.
            """
            CREATE TABLE IF NOT EXISTS programs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                canonical_key TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                institution_id INTEGER REFERENCES institutions (id) ON DELETE SET NULL,
                department_id INTEGER REFERENCES departments (id) ON DELETE SET NULL,
                country TEXT,
                opportunity_type TEXT,
                degree_level TEXT,
                research_areas_json TEXT NOT NULL DEFAULT '[]',
                official_url TEXT NOT NULL,
                eligibility_json TEXT NOT NULL DEFAULT '[]',
                application_method TEXT,
                opening_date TEXT,
                closing_date TEXT,
                start_date TEXT,
                duration_text TEXT,
                stipend_text TEXT,
                tuition_text TEXT,
                accommodation_text TEXT,
                required_documents_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'unverified'
                    CHECK (status IN ('open', 'upcoming', 'closed', 'unverified')),
                confidence REAL,
                last_checked_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_programs_country_status ON programs (country, status)",
            """
            CREATE TABLE IF NOT EXISTS program_sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                program_id INTEGER NOT NULL REFERENCES programs (id) ON DELETE CASCADE,
                url TEXT NOT NULL,
                publisher TEXT,
                kind TEXT NOT NULL DEFAULT 'official_page',
                fetched_at TEXT NOT NULL,
                verified_at TEXT,
                UNIQUE (program_id, url)
            )
            """,
            # One row per cached entity. `canonical_key` is the shared identity;
            # (entity_type, entity_id) prevents two entries pointing at one row.
            # `raw_payload_path` must stay outside Git.
            """
            CREATE TABLE IF NOT EXISTS research_cache_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entity_type TEXT NOT NULL
                    CHECK (entity_type IN
                        ('institution', 'department', 'program', 'faculty', 'publication')),
                entity_id INTEGER NOT NULL,
                canonical_key TEXT NOT NULL UNIQUE,
                source_url TEXT NOT NULL,
                fetched_at TEXT NOT NULL,
                verified_at TEXT,
                ttl_seconds INTEGER NOT NULL CHECK (ttl_seconds > 0),
                content_hash TEXT NOT NULL,
                http_status INTEGER,
                adapter TEXT NOT NULL,
                parser_version TEXT NOT NULL,
                raw_payload_path TEXT,
                last_attempt_at TEXT NOT NULL,
                last_error TEXT,
                UNIQUE (entity_type, entity_id)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_cache_entries_type
                ON research_cache_entries (entity_type, verified_at)
            """,
            # A normalised query fingerprint resolves to the ids of the records
            # it produced, so an identical query never reaches the network while
            # its entries are fresh.
            """
            CREATE TABLE IF NOT EXISTS research_query_index (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fingerprint TEXT NOT NULL UNIQUE,
                entity_type TEXT NOT NULL,
                research_area TEXT,
                country TEXT,
                department TEXT,
                degree_level TEXT,
                entity_ids_json TEXT NOT NULL DEFAULT '[]',
                -- Only set for an empty result set: a "no programs" answer is
                -- cached briefly so a repeated query does not hammer the source.
                -- Non-empty freshness is governed by each record's TTL.
                expires_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
        ),
    ),
    Migration(
        version=7,
        name="faculty_publication_cache",
        statements=(
            # Public research data (ADR-007, ADR-018): no user_id anywhere.
            # Identity is the official profile URL, never the name, so two
            # people with the same name stay two rows (task.md §3.5).
            """
            CREATE TABLE IF NOT EXISTS faculty_members (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                canonical_key TEXT NOT NULL UNIQUE,
                full_name TEXT NOT NULL,
                institution_id INTEGER NOT NULL REFERENCES institutions (id) ON DELETE CASCADE,
                department_id INTEGER REFERENCES departments (id) ON DELETE SET NULL,
                country TEXT,
                title TEXT,
                lab_name TEXT,
                profile_url TEXT NOT NULL,
                research_interests_json TEXT NOT NULL DEFAULT '[]',
                recruitment_evidence_url TEXT,
                confidence REAL,
                last_checked_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_faculty_institution "
            "ON faculty_members (institution_id, department_id)",
            # A contact is only stored with the page that lists it. `verified`
            # means it was listed on the official profile host; anything else is
            # `unverified` and is never sendable.
            """
            CREATE TABLE IF NOT EXISTS faculty_contacts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                faculty_id INTEGER NOT NULL REFERENCES faculty_members (id) ON DELETE CASCADE,
                kind TEXT NOT NULL CHECK (kind IN ('email')),
                value TEXT NOT NULL,
                source_url TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('verified', 'unverified')),
                verified_at TEXT,
                UNIQUE (faculty_id, kind)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS faculty_sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                faculty_id INTEGER NOT NULL REFERENCES faculty_members (id) ON DELETE CASCADE,
                url TEXT NOT NULL,
                publisher TEXT,
                kind TEXT NOT NULL DEFAULT 'official_page',
                fetched_at TEXT NOT NULL,
                verified_at TEXT,
                UNIQUE (faculty_id, url)
            )
            """,
            # NULL year/abstract/venue mean "the source did not state it".
            """
            CREATE TABLE IF NOT EXISTS publications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                canonical_key TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                year INTEGER,
                doi TEXT UNIQUE,
                url TEXT NOT NULL,
                venue TEXT,
                abstract TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            # Author names exactly as the source lists them, in order. A name is
            # display text only: it is never used to link a person (§3.5).
            """
            CREATE TABLE IF NOT EXISTS publication_authors (
                publication_id INTEGER NOT NULL REFERENCES publications (id) ON DELETE CASCADE,
                position INTEGER NOT NULL CHECK (position >= 1),
                display_name TEXT NOT NULL,
                PRIMARY KEY (publication_id, position)
            )
            """,
            # The only link between a person and a paper: the source attributed
            # the paper to that profile. Never inferred from an author name.
            """
            CREATE TABLE IF NOT EXISTS faculty_publications (
                faculty_id INTEGER NOT NULL REFERENCES faculty_members (id) ON DELETE CASCADE,
                publication_id INTEGER NOT NULL REFERENCES publications (id) ON DELETE CASCADE,
                linked_at TEXT NOT NULL,
                PRIMARY KEY (faculty_id, publication_id)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_faculty_publications_publication "
            "ON faculty_publications (publication_id)",
        ),
    ),
    Migration(
        version=8,
        name="faculty_orcid",
        statements=(
            # An ORCID iD stated on the official page. It is the only key later
            # slices may use to fetch a person's papers from a scholarly index,
            # because a name search would merge people (task.md §3.5). NULL means
            # the page did not state one.
            "ALTER TABLE faculty_members ADD COLUMN orcid TEXT",
            "CREATE INDEX IF NOT EXISTS idx_faculty_orcid ON faculty_members (orcid)",
        ),
    ),
    Migration(
        version=9,
        name="faculty_department_index",
        statements=(
            # The department browse row counts faculty by department_id alone;
            # idx_faculty_institution leads with institution_id and cannot serve
            # that lookup (QA n2 on PR #29).
            "CREATE INDEX IF NOT EXISTS idx_faculty_department ON faculty_members (department_id)",
        ),
    ),
    Migration(
        version=10,
        name="shortlist_and_match_scores",
        statements=(
            # Per-user, never shared (task.md §13.4): one row per student and
            # cached target. UNIQUE is the deduplication rule; an excluded
            # target is remembered so browse screens can hide it.
            """
            CREATE TABLE IF NOT EXISTS shortlist_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                target_type TEXT NOT NULL CHECK (target_type IN ('faculty', 'program')),
                target_id INTEGER NOT NULL CHECK (target_id > 0),
                status TEXT NOT NULL CHECK (status IN ('shortlisted', 'excluded')),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (user_id, target_type, target_id)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_shortlist_user ON shortlist_items (user_id, status)",
            # A snapshot of the explained score at the moment it was shortlisted
            # or refreshed (ADR-022). The result JSON holds factors, gates and
            # gaps; factor `matched` terms and reasons can quote the student's own
            # keywords, skills and internship dates, so the table is per-user,
            # cascade-deleted and included in the account export.
            """
            CREATE TABLE IF NOT EXISTS match_scores (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                shortlist_item_id INTEGER NOT NULL
                    REFERENCES shortlist_items (id) ON DELETE CASCADE,
                score INTEGER NOT NULL CHECK (score BETWEEN 0 AND 100),
                eligibility TEXT NOT NULL
                    CHECK (eligibility IN ('eligible', 'ineligible', 'unknown', 'not_assessed')),
                scoring_version TEXT NOT NULL,
                inputs_fingerprint TEXT NOT NULL,
                evaluated_on TEXT NOT NULL,
                result_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_match_scores_item "
            "ON match_scores (shortlist_item_id, id)",
        ),
    ),
    Migration(
        version=11,
        name="result_set_reuse",
        statements=(
            # task.md §13.4 / ADR-023. One row per student: the bucket their
            # derived, non-identifying features fall in. Per-user, cascade on
            # account deletion; only counted, never read for another student.
            """
            CREATE TABLE IF NOT EXISTS profile_buckets (
                user_id INTEGER PRIMARY KEY REFERENCES users (id) ON DELETE CASCADE,
                bucket_id TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_profile_buckets_bucket ON profile_buckets (bucket_id)",
            # Shared and public: the candidate ids of public cache records for a
            # bucket and query. Built from bucket features only, never from one
            # student's profile, and holding no scores.
            """
            CREATE TABLE IF NOT EXISTS bucket_result_sets (
                bucket_id TEXT NOT NULL,
                target_type TEXT NOT NULL CHECK (target_type IN ('faculty', 'program')),
                query_fingerprint TEXT NOT NULL,
                candidate_ids_json TEXT NOT NULL,
                truncated INTEGER NOT NULL CHECK (truncated IN (0, 1)),
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                PRIMARY KEY (bucket_id, target_type, query_fingerprint)
            )
            """,
        ),
    ),
    Migration(
        version=12,
        name="cv_versions",
        statements=(
            # task.md §3.7 / ADR-024. Per-user, never shared. The original is the
            # CV as uploaded, split into sections; later versions are tailored to
            # one target and only exist after the student approves them.
            """
            CREATE TABLE IF NOT EXISTS cv_versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                document_id INTEGER NOT NULL
                    REFERENCES student_documents (id) ON DELETE CASCADE,
                kind TEXT NOT NULL CHECK (kind IN ('original', 'tailored')),
                parent_version_id INTEGER REFERENCES cv_versions (id) ON DELETE CASCADE,
                target_type TEXT CHECK (target_type IN ('faculty', 'program')),
                target_id INTEGER,
                sections_json TEXT NOT NULL,
                content_sha256 TEXT NOT NULL,
                created_at TEXT NOT NULL,
                approved_at TEXT,
                CHECK (
                    (kind = 'original' AND parent_version_id IS NULL AND target_type IS NULL
                        AND target_id IS NULL)
                    OR (kind = 'tailored' AND parent_version_id IS NOT NULL
                        AND target_type IS NOT NULL AND target_id IS NOT NULL
                        AND approved_at IS NOT NULL)
                )
            )
            """,
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_cv_versions_one_original "
            "ON cv_versions (document_id) WHERE kind = 'original'",
            "CREATE INDEX IF NOT EXISTS idx_cv_versions_user ON cv_versions (user_id, kind)",
            # The original is the student's source document: never silently
            # modified (§3.7). The database itself refuses an update.
            """
            CREATE TRIGGER IF NOT EXISTS cv_versions_original_is_immutable
            BEFORE UPDATE ON cv_versions
            WHEN OLD.kind = 'original'
            BEGIN
                SELECT RAISE(ABORT, 'the original CV version cannot be modified');
            END
            """,
        ),
    ),
    Migration(
        version=13,
        name="cv_suggestions",
        statements=(
            # task.md §3.7 / ADR-024. Per-user. A run is one rule pass of one CV
            # version against one target; each suggestion stays pending until
            # the student accepts, rejects or edits it (Phase 7c).
            """
            CREATE TABLE IF NOT EXISTS cv_analysis_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                version_id INTEGER NOT NULL REFERENCES cv_versions (id) ON DELETE CASCADE,
                target_type TEXT NOT NULL CHECK (target_type IN ('faculty', 'program')),
                target_id INTEGER NOT NULL CHECK (target_id > 0),
                rules_version TEXT NOT NULL,
                inputs_fingerprint TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            # One run per identical input set: a repeat or a race reuses it.
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_cv_runs_inputs ON cv_analysis_runs "
            "(user_id, version_id, target_type, target_id, inputs_fingerprint)",
            """
            CREATE TABLE IF NOT EXISTS cv_suggestions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL REFERENCES cv_analysis_runs (id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                position INTEGER NOT NULL,
                kind TEXT NOT NULL CHECK (
                    kind IN ('reorder_sections', 'reorder_bullets', 'surface_skill', 'flag_vague')
                ),
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'accepted', 'rejected', 'edited')),
                edited_text TEXT,
                updated_at TEXT NOT NULL,
                UNIQUE (run_id, position)
            )
            """,
        ),
    ),
    Migration(
        version=14,
        name="cv_tailored_unique",
        statements=(
            # One tailored version per parent, target and content: a repeated or
            # concurrent approval of the same choices reuses it (QA n2 on #46).
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_cv_versions_tailored_unique "
            "ON cv_versions (parent_version_id, target_type, target_id, content_sha256) "
            "WHERE kind = 'tailored'",
        ),
    ),
    Migration(
        version=15,
        name="llm_usage_and_cache",
        statements=(
            # ADR-025. Per-user token ledger for the cost caps, and a per-user
            # response cache keyed by the input fingerprint. Neither stores the
            # prompt; the cache stores only the vetted output.
            """
            CREATE TABLE IF NOT EXISTS llm_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                purpose TEXT NOT NULL,
                provider TEXT NOT NULL,
                prompt_tokens INTEGER NOT NULL CHECK (prompt_tokens >= 0),
                completion_tokens INTEGER NOT NULL CHECK (completion_tokens >= 0),
                created_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_llm_usage_time ON llm_usage (created_at)",
            "CREATE INDEX IF NOT EXISTS idx_llm_usage_user_time ON llm_usage (user_id, created_at)",
            """
            CREATE TABLE IF NOT EXISTS llm_cache (
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                fingerprint TEXT NOT NULL,
                purpose TEXT NOT NULL,
                output TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                PRIMARY KEY (user_id, fingerprint)
            )
            """,
        ),
    ),
    Migration(
        version=16,
        name="email_drafts",
        statements=(
            # task.md §3.8 / ADR-026. Per-user, never shared. One draft per
            # student and professor; every generation or edit is a new version.
            """
            CREATE TABLE IF NOT EXISTS email_drafts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                target_type TEXT NOT NULL CHECK (target_type IN ('faculty')),
                target_id INTEGER NOT NULL CHECK (target_id > 0),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (user_id, target_type, target_id)
            )
            """,
            # body_norm_sha256 is the per-user duplicate check (§14.2 "identical
            # bodies across recipients"), answered by an index, not a scan.
            # content_sha256 covers subject, body, recipient and attachment;
            # approval in 8c binds to it.
            """
            CREATE TABLE IF NOT EXISTS draft_versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                draft_id INTEGER NOT NULL REFERENCES email_drafts (id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                version_no INTEGER NOT NULL CHECK (version_no > 0),
                source TEXT NOT NULL CHECK (source IN ('generated', 'edited')),
                subject TEXT NOT NULL,
                body TEXT NOT NULL,
                recipient TEXT,
                cv_version_id INTEGER REFERENCES cv_versions (id) ON DELETE SET NULL,
                evidence_json TEXT NOT NULL,
                flags_json TEXT NOT NULL,
                body_norm_sha256 TEXT NOT NULL,
                content_sha256 TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE (draft_id, version_no)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_draft_versions_body "
            "ON draft_versions (user_id, body_norm_sha256)",
        ),
    ),
    Migration(
        version=17,
        name="email_approvals",
        statements=(
            # task.md §3.9 / ADR-026. At most one approval per draft, bound to
            # the exact content hash of the version the student approved.
            """
            CREATE TABLE IF NOT EXISTS email_approvals (
                draft_id INTEGER PRIMARY KEY REFERENCES email_drafts (id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                draft_version_id INTEGER NOT NULL
                    REFERENCES draft_versions (id) ON DELETE CASCADE,
                content_sha256 TEXT NOT NULL,
                approved_at TEXT NOT NULL
            )
            """,
            # The database itself clears an approval when the draft changes: a
            # new version, or a recipient or attachment change on any version
            # (an attachment becomes NULL when its CV version is deleted).
            """
            CREATE TRIGGER IF NOT EXISTS email_approvals_clear_on_new_version
            AFTER INSERT ON draft_versions
            BEGIN
                DELETE FROM email_approvals WHERE draft_id = NEW.draft_id;
            END
            """,
            """
            CREATE TRIGGER IF NOT EXISTS email_approvals_clear_on_change
            AFTER UPDATE OF subject, body, recipient, cv_version_id ON draft_versions
            BEGIN
                DELETE FROM email_approvals WHERE draft_id = NEW.draft_id;
            END
            """,
        ),
    ),
    Migration(
        version=18,
        name="connected_email_accounts",
        statements=(
            # task.md §7 / ADR-027. Per-user. Only the refresh token is stored,
            # and only encrypted (Fernet); access tokens are never persisted.
            """
            CREATE TABLE IF NOT EXISTS connected_email_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                provider TEXT NOT NULL CHECK (provider IN ('gmail')),
                google_sub TEXT NOT NULL,
                email TEXT NOT NULL,
                display_name TEXT,
                refresh_token_enc TEXT NOT NULL,
                scopes TEXT NOT NULL,
                token_expires_at TEXT,
                connected_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (user_id, google_sub)
            )
            """,
        ),
    ),
    Migration(
        version=19,
        name="oauth_states",
        statements=(
            # ADR-027. One row per started OAuth flow: single-use (deleted when
            # consumed), bound to the user and the session cookie, 10-minute
            # expiry. The state is stored only as a hash; the PKCE verifier is
            # encrypted with the token vault.
            """
            CREATE TABLE IF NOT EXISTS oauth_states (
                state_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                session_hash TEXT NOT NULL,
                verifier_enc TEXT NOT NULL,
                redirect_uri TEXT NOT NULL,
                expires_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_oauth_states_expiry ON oauth_states (expires_at)",
        ),
    ),
    Migration(
        version=20,
        name="draft_sender_account",
        statements=(
            # ADR-027. The Gmail account a draft is sent from. It is part of the
            # approved content: choosing another account, or disconnecting this
            # one (ON DELETE SET NULL), clears the approval through the trigger.
            "ALTER TABLE draft_versions ADD COLUMN sender_account_id INTEGER "
            "REFERENCES connected_email_accounts (id) ON DELETE SET NULL",
            "DROP TRIGGER IF EXISTS email_approvals_clear_on_change",
            """
            CREATE TRIGGER IF NOT EXISTS email_approvals_clear_on_change
            AFTER UPDATE OF subject, body, recipient, cv_version_id, sender_account_id
            ON draft_versions
            BEGIN
                DELETE FROM email_approvals WHERE draft_id = NEW.draft_id;
            END
            """,
        ),
    ),
    Migration(
        version=21,
        name="email_sends",
        statements=(
            # ADR-028. One Gmail account belongs to one student. If duplicates
            # exist (only possible from the Phase 9 Testing period), stop with a
            # named constraint instead of silently picking one: the operator
            # disconnects the extra rows (which revokes them) and re-runs.
            "CREATE TEMP TABLE migration_21_guard (duplicates INTEGER NOT NULL "
            "CONSTRAINT duplicate_google_accounts_disconnect_extra_rows_first "
            "CHECK (duplicates = 0))",
            "INSERT INTO migration_21_guard (duplicates) SELECT COUNT(*) FROM ("
            "SELECT google_sub FROM connected_email_accounts GROUP BY google_sub "
            "HAVING COUNT(*) > 1)",
            "DROP TABLE migration_21_guard",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_email_accounts_google_sub "
            "ON connected_email_accounts (google_sub)",
            # Set when Google refuses the refresh token; sends from the account
            # are refused until the student reconnects (which clears it).
            "ALTER TABLE connected_email_accounts ADD COLUMN needs_reauth INTEGER NOT NULL "
            "DEFAULT 0 CHECK (needs_reauth IN (0, 1))",
            # One row per send attempt of an approved version. Ids, hashes and
            # the Gmail message id only: the text stays in draft_versions.
            """
            CREATE TABLE IF NOT EXISTS email_sends (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                draft_id INTEGER NOT NULL REFERENCES email_drafts (id) ON DELETE CASCADE,
                version_no INTEGER NOT NULL,
                content_sha256 TEXT NOT NULL,
                sender_account_id INTEGER
                    REFERENCES connected_email_accounts (id) ON DELETE SET NULL,
                message_id TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL CHECK (status IN
                    ('queued', 'sending', 'sent', 'failed', 'cancelled', 'unknown')),
                send_after TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                gmail_message_id TEXT,
                error_code TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            # At most one live send per approved content (QA point 1): a
            # cancelled or failed send can be queued again, a queued, sending or
            # sent one cannot.
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_email_sends_live ON email_sends "
            "(draft_id, content_sha256) WHERE status IN ('queued', 'sending', 'sent')",
            # Per-user caps and the history list.
            "CREATE INDEX IF NOT EXISTS idx_email_sends_user_created "
            "ON email_sends (user_id, created_at)",
            # Global cap.
            "CREATE INDEX IF NOT EXISTS idx_email_sends_created ON email_sends (created_at)",
            # The worker's due-queue scan.
            "CREATE INDEX IF NOT EXISTS idx_email_sends_due ON email_sends (send_after) "
            "WHERE status = 'queued'",
        ),
    ),
    Migration(
        version=22,
        name="email_sends_stale_index",
        statements=(
            # ADR-028. The worker's crash-recovery sweep for rows stuck in
            # 'sending' reads only this small partial index.
            "CREATE INDEX IF NOT EXISTS idx_email_sends_sending ON email_sends (updated_at) "
            "WHERE status = 'sending'",
        ),
    ),
    Migration(
        version=23,
        name="user_plans",
        statements=(
            # ADR-029. Every plan is free. A missing row means 'free'.
            # 'owner' = granted by the operator; 'auto' = earned (Phase 11+).
            """
            CREATE TABLE IF NOT EXISTS user_plans (
                user_id INTEGER PRIMARY KEY REFERENCES users (id) ON DELETE CASCADE,
                plan TEXT NOT NULL CHECK (plan IN ('free', 'established')),
                source TEXT NOT NULL CHECK (source IN ('owner', 'auto')),
                since TEXT NOT NULL
            )
            """,
        ),
    ),
    Migration(
        version=24,
        name="email_sends_guardrails",
        statements=(
            # ADR-029 / QA point 3. Adding 'paused' to the status CHECK needs a
            # table rebuild in SQLite: copy, drop, rename, then recreate every
            # index. 'paused' joins the live index so paused content cannot be
            # queued twice. New columns: the canonical university (for the
            # 5-per-university cap), the claim time (caps count on the claim
            # day) and why a due send is being held.
            """
            CREATE TABLE email_sends_v24 (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                draft_id INTEGER NOT NULL REFERENCES email_drafts (id) ON DELETE CASCADE,
                version_no INTEGER NOT NULL,
                content_sha256 TEXT NOT NULL,
                sender_account_id INTEGER
                    REFERENCES connected_email_accounts (id) ON DELETE SET NULL,
                message_id TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL CHECK (status IN
                    ('queued', 'sending', 'sent', 'failed', 'cancelled', 'unknown', 'paused')),
                send_after TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                gmail_message_id TEXT,
                error_code TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                university_key TEXT,
                claimed_at TEXT,
                hold_reason TEXT
            )
            """,
            "INSERT INTO email_sends_v24 (id, user_id, draft_id, version_no, content_sha256, "
            "sender_account_id, message_id, status, send_after, attempts, gmail_message_id, "
            "error_code, created_at, updated_at) SELECT id, user_id, draft_id, version_no, "
            "content_sha256, sender_account_id, message_id, status, send_after, attempts, "
            "gmail_message_id, error_code, created_at, updated_at FROM email_sends",
            "DROP TABLE email_sends",
            "ALTER TABLE email_sends_v24 RENAME TO email_sends",
            "CREATE UNIQUE INDEX idx_email_sends_live ON email_sends (draft_id, content_sha256) "
            "WHERE status IN ('queued', 'sending', 'sent', 'paused')",
            "CREATE INDEX idx_email_sends_user_created ON email_sends (user_id, created_at)",
            "CREATE INDEX idx_email_sends_created ON email_sends (created_at)",
            "CREATE INDEX idx_email_sends_due ON email_sends (send_after) WHERE status = 'queued'",
            "CREATE INDEX idx_email_sends_sending ON email_sends (updated_at) "
            "WHERE status = 'sending'",
            # Caps by planned send day (per student and global).
            "CREATE INDEX idx_email_sends_user_send_after ON email_sends (user_id, send_after)",
            "CREATE INDEX idx_email_sends_send_after ON email_sends (send_after)",
            # Spacing and the per-account ceiling.
            "CREATE INDEX idx_email_sends_account_claimed ON email_sends "
            "(sender_account_id, claimed_at)",
            # The 5-per-university cap.
            "CREATE INDEX idx_email_sends_university ON email_sends "
            "(user_id, university_key, claimed_at)",
            # Plan and global daily caps re-checked at claim (QA n1 on #67).
            "CREATE INDEX idx_email_sends_user_claimed ON email_sends (user_id, claimed_at)",
            "CREATE INDEX idx_email_sends_claimed ON email_sends (claimed_at) "
            "WHERE claimed_at IS NOT NULL",
        ),
    ),
    Migration(
        version=25,
        name="university_timezones",
        statements=(
            # ADR-029. The student's one-time choice of zone for a university in
            # a multi-zone country. Per user; exported; cascades on deletion.
            """
            CREATE TABLE IF NOT EXISTS university_timezones (
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                university_key TEXT NOT NULL,
                zone TEXT NOT NULL,
                confirmed_at TEXT NOT NULL,
                PRIMARY KEY (user_id, university_key)
            )
            """,
            # The recipient's country, stored at queue time so the worker can
            # resolve the university's zone without re-reading the draft.
            "ALTER TABLE email_sends ADD COLUMN recipient_country TEXT",
        ),
    ),
    Migration(
        version=26,
        name="suppression_lists",
        statements=(
            # task.md §14.3, Phase 10i. Per-student entries (exported, cascade).
            """
            CREATE TABLE IF NOT EXISTS suppressed_addresses (
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                address TEXT NOT NULL CHECK (address = lower(trim(address))),
                reason TEXT NOT NULL CHECK (reason IN ('opt_out', 'rejection', 'not_interested')),
                created_at TEXT NOT NULL,
                PRIMARY KEY (user_id, address)
            )
            """,
            # Global entries hold no student id by design.
            """
            CREATE TABLE IF NOT EXISTS global_suppressions (
                address TEXT PRIMARY KEY CHECK (address = lower(trim(address))),
                reason TEXT NOT NULL CHECK (reason IN ('hard_bounce', 'complaint', 'stop')),
                created_at TEXT NOT NULL
            )
            """,
        ),
    ),
    Migration(
        version=27,
        name="reply_tracking",
        statements=(
            # ADR-031. Gmail's thread id for each sent email, so replies are
            # matched by thread (and by In-Reply-To/References), never by subject.
            "ALTER TABLE email_sends ADD COLUMN gmail_thread_id TEXT",
            "CREATE INDEX IF NOT EXISTS idx_email_sends_thread ON email_sends (gmail_thread_id) "
            "WHERE gmail_thread_id IS NOT NULL",
            # Opt-in reply tracking per account. The read scope is requested only
            # when the student turns it on; history_id is the Gmail history
            # cursor (set by the worker in 11b).
            "ALTER TABLE connected_email_accounts ADD COLUMN reply_tracking INTEGER NOT NULL "
            "DEFAULT 0 CHECK (reply_tracking IN (0, 1))",
            "ALTER TABLE connected_email_accounts ADD COLUMN history_id TEXT",
            "ALTER TABLE connected_email_accounts ADD COLUMN read_granted_at TEXT",
            # Which flow an OAuth state belongs to, and for 'read' the account it
            # must come back as (the same Google account).
            "ALTER TABLE oauth_states ADD COLUMN purpose TEXT NOT NULL DEFAULT 'send' "
            "CHECK (purpose IN ('send', 'read'))",
            "ALTER TABLE oauth_states ADD COLUMN account_id INTEGER",
            # One row per classified reply. No body, no attachment, no other
            # recipients: ids, the class, the rules that fired and their canonical
            # phrases only (QA answer 2 on #74). Kept 12 months (sweep in 11b).
            """
            CREATE TABLE IF NOT EXISTS email_replies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                send_id INTEGER REFERENCES email_sends (id) ON DELETE CASCADE,
                account_id INTEGER
                    REFERENCES connected_email_accounts (id) ON DELETE SET NULL,
                gmail_message_id TEXT NOT NULL UNIQUE,
                gmail_thread_id TEXT,
                class TEXT NOT NULL CHECK (class IN ('positive', 'meeting', 'documents',
                    'neutral', 'rejection', 'out_of_office', 'bounce', 'stop', 'needs_review')),
                confidence REAL NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
                rules_json TEXT NOT NULL DEFAULT '[]',
                evidence_json TEXT NOT NULL DEFAULT '[]',
                bounce_status TEXT,
                received_at TEXT NOT NULL,
                reviewed INTEGER NOT NULL DEFAULT 0 CHECK (reviewed IN (0, 1)),
                created_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_email_replies_user ON email_replies "
            "(user_id, received_at)",
            "CREATE INDEX IF NOT EXISTS idx_email_replies_send ON email_replies (send_id)",
        ),
    ),
    Migration(
        version=28,
        name="suppression_sources",
        statements=(
            # ADR-030/031 and QA B3 on #74. A per-student 'stop' reason, and the
            # source of every entry so that "Change class" removes exactly what
            # the classifier added. A CHECK change needs a table rebuild.
            """
            CREATE TABLE suppressed_addresses_v28 (
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                address TEXT NOT NULL CHECK (address = lower(trim(address))),
                reason TEXT NOT NULL
                    CHECK (reason IN ('opt_out', 'rejection', 'not_interested', 'stop')),
                created_at TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('manual', 'classifier')),
                reply_id INTEGER REFERENCES email_replies (id) ON DELETE SET NULL,
                PRIMARY KEY (user_id, address)
            )
            """,
            "INSERT INTO suppressed_addresses_v28 (user_id, address, reason, created_at) "
            "SELECT user_id, address, reason, created_at FROM suppressed_addresses",
            "DROP TABLE suppressed_addresses",
            "ALTER TABLE suppressed_addresses_v28 RENAME TO suppressed_addresses",
            "CREATE INDEX IF NOT EXISTS idx_suppressed_reply ON suppressed_addresses (reply_id) "
            "WHERE reply_id IS NOT NULL",
        ),
    ),
    Migration(
        version=29,
        name="reply_check_schedule",
        statements=(
            # ADR-031 / 11b. When the account was last checked (at most every 15
            # minutes, success or not) and an index for the retention sweep.
            "ALTER TABLE connected_email_accounts ADD COLUMN reply_checked_at TEXT",
            "CREATE INDEX IF NOT EXISTS idx_email_replies_received ON email_replies (received_at)",
        ),
    ),
    Migration(
        version=30,
        name="sent_rfc_message_id",
        statements=(
            # QA B1 on #76. The Message-ID Gmail actually sent, read back once,
            # because Gmail may rewrite the client one. Replies and bounces are
            # matched against both.
            "ALTER TABLE email_sends ADD COLUMN rfc_message_id TEXT",
            "CREATE INDEX IF NOT EXISTS idx_email_sends_rfc_message_id ON email_sends "
            "(rfc_message_id) WHERE rfc_message_id IS NOT NULL",
        ),
    ),
    Migration(
        version=31,
        name="follow_ups",
        statements=(
            # ADR-031 / 11d. A follow-up is a new version of the same draft, marked
            # with the send it follows up, so it reuses approval, lint, caps,
            # timing and the send path unchanged.
            "ALTER TABLE draft_versions ADD COLUMN follow_up_of_send_id INTEGER "
            "REFERENCES email_sends (id) ON DELETE SET NULL",
            # Exactly one follow-up per send: prepared, suppressed (with why) or
            # skipped. UNIQUE (send_id) enforces "one" in the database.
            """
            CREATE TABLE IF NOT EXISTS follow_ups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                send_id INTEGER NOT NULL UNIQUE REFERENCES email_sends (id) ON DELETE CASCADE,
                draft_id INTEGER NOT NULL REFERENCES email_drafts (id) ON DELETE CASCADE,
                version_no INTEGER,
                due_at TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('prepared', 'suppressed', 'skipped')),
                reason TEXT,
                created_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_follow_ups_user ON follow_ups (user_id, created_at)",
            # An out-of-office reply's parsed return date (a date only, never text).
            "ALTER TABLE email_replies ADD COLUMN return_date TEXT",
            # QA B1 on #78: a follow-up is prepared only when reply tracking has
            # covered the whole period since the email went out. tracking_since
            # is when the current history cursor started (earlier mail is never
            # read); reply_ok_at is the last check that read history fully.
            "ALTER TABLE connected_email_accounts ADD COLUMN tracking_since TEXT",
            "ALTER TABLE connected_email_accounts ADD COLUMN reply_ok_at TEXT",
            # QA R1 on #78: incomplete checks in a row (a fetch failed).
            "ALTER TABLE connected_email_accounts ADD COLUMN reply_fail_streak INTEGER "
            "NOT NULL DEFAULT 0",
            # QA m1 on #78: replies and sends looked up per draft.
            "CREATE INDEX IF NOT EXISTS idx_email_sends_draft ON email_sends (draft_id)",
            # QA B3 on #78: the send a queued follow-up belongs to, so "exactly
            # one" is enforced when queuing and claiming, not only when preparing.
            "ALTER TABLE email_sends ADD COLUMN follow_up_of_send_id INTEGER",
            "CREATE INDEX IF NOT EXISTS idx_email_sends_follow_up ON email_sends "
            "(follow_up_of_send_id) WHERE follow_up_of_send_id IS NOT NULL",
        ),
    ),
    Migration(
        version=32,
        name="reply_responses",
        statements=(
            # 11e. A response draft is a new version of the same draft that answers
            # one classified reply; it is sent in that thread after fresh approval.
            "ALTER TABLE draft_versions ADD COLUMN reply_to_reply_id INTEGER "
            "REFERENCES email_replies (id) ON DELETE SET NULL",
            # The professor's Message-ID (an identifier, not content), so a
            # response can set In-Reply-To correctly.
            "ALTER TABLE email_replies ADD COLUMN rfc_message_id TEXT",
        ),
    ),
    Migration(
        version=33,
        name="send_health_facts",
        statements=(
            # QA H2 on #80: what a send was, kept on the send itself, so editing
            # or pruning draft versions never changes the health count.
            "ALTER TABLE email_sends ADD COLUMN kind TEXT NOT NULL DEFAULT 'first' "
            "CHECK (kind IN ('first', 'follow_up', 'response'))",
            "UPDATE email_sends SET kind = 'follow_up' WHERE follow_up_of_send_id IS NOT NULL "
            "OR EXISTS (SELECT 1 FROM draft_versions AS v WHERE v.draft_id = email_sends.draft_id "
            "AND v.version_no = email_sends.version_no AND v.follow_up_of_send_id IS NOT NULL)",
            "UPDATE email_sends SET kind = 'response' WHERE EXISTS (SELECT 1 FROM draft_versions "
            "AS v WHERE v.draft_id = email_sends.draft_id "
            "AND v.version_no = email_sends.version_no AND v.reply_to_reply_id IS NOT NULL)",
            # QA H1 on #80: what the classifier first said. A student's correction
            # changes `class`, never this. Rows already corrected by hand have an
            # unknown original, recorded conservatively as needs_review.
            "ALTER TABLE email_replies ADD COLUMN original_class TEXT",
            "UPDATE email_replies SET original_class = CASE WHEN rules_json = '[\"manual\"]' "
            "THEN 'needs_review' ELSE class END",
        ),
    ),
    Migration(
        version=34,
        name="notifications",
        statements=(
            # Phase 12a (ADR-033): in-app notifications, kind and target only.
            # Keyed on the event, so a repeat event notifies again (QA B1 on #82).
            """
            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                kind TEXT NOT NULL CHECK (kind IN (
                    'reply_answerable', 'reply_needs_review', 'follow_up_ready',
                    'send_failed', 'send_bounced', 'send_unknown',
                    'account_needs_reauth', 'reply_tracking_lost', 'plan_changed'
                )),
                target_type TEXT NOT NULL,
                target_id INTEGER,
                event_key TEXT NOT NULL,
                created_at TEXT NOT NULL,
                read_at TEXT,
                UNIQUE (user_id, kind, event_key)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications "
            "(user_id, created_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_notifications_unread ON notifications (user_id) "
            "WHERE read_at IS NULL",
        ),
    ),
    Migration(
        version=35,
        name="activity_and_cancel_notices",
        statements=(
            # Phase 12c (ADR-033): which student an audit event is about, so
            # Activity can show their own. ON DELETE SET NULL: the row stays a
            # security record with pseudonymous ids once the account is gone.
            "ALTER TABLE audit_events ADD COLUMN subject_user_id INTEGER "
            "REFERENCES users (id) ON DELETE SET NULL",
            "CREATE INDEX IF NOT EXISTS idx_audit_events_subject ON audit_events "
            "(subject_user_id, id) WHERE subject_user_id IS NOT NULL",
            # Backfill (QA A1 on #82): the student actor, then the user id the
            # event carried, then a user target. Only users that still exist.
            "UPDATE audit_events SET subject_user_id = CAST(substr(actor, 6) AS INTEGER) "
            "WHERE actor LIKE 'user:%' "
            "AND CAST(substr(actor, 6) AS INTEGER) IN (SELECT id FROM users)",
            "UPDATE audit_events SET subject_user_id = CAST(substr(actor, 9) AS INTEGER) "
            "WHERE subject_user_id IS NULL AND actor LIKE 'student:%' "
            "AND CAST(substr(actor, 9) AS INTEGER) IN (SELECT id FROM users)",
            "UPDATE audit_events SET subject_user_id = "
            "CAST(json_extract(metadata_json, '$.user_id') AS INTEGER) "
            "WHERE subject_user_id IS NULL AND json_valid(metadata_json) "
            "AND CAST(json_extract(metadata_json, '$.user_id') AS INTEGER) "
            "IN (SELECT id FROM users)",
            "UPDATE audit_events SET subject_user_id = CAST(target_id AS INTEGER) "
            "WHERE subject_user_id IS NULL AND target_type = 'user' "
            "AND CAST(target_id AS INTEGER) IN (SELECT id FROM users)",
            # QA B1 on #85: system events about a student's account, draft,
            # send, reply, document, fact, CV or sign-in, from the target row.
            *(
                f"UPDATE audit_events SET subject_user_id = (SELECT t.user_id FROM {table} AS t "
                f"WHERE t.{key} = CAST(audit_events.target_id AS INTEGER)) "
                f"WHERE subject_user_id IS NULL AND target_type = '{target}' "
                f"AND EXISTS (SELECT 1 FROM {table} AS t "
                f"WHERE t.{key} = CAST(audit_events.target_id AS INTEGER))"
                for target, (table, key) in (
                    ("account", ("accounts", "user_id")),
                    ("student_profile", ("student_profiles", "user_id")),
                    ("email_account", ("connected_email_accounts", "id")),
                    ("email_draft", ("email_drafts", "id")),
                    ("email_send", ("email_sends", "id")),
                    ("email_reply", ("email_replies", "id")),
                    ("student_document", ("student_documents", "id")),
                    ("profile_fact", ("profile_facts", "id")),
                    ("cv_version", ("cv_versions", "id")),
                )
            ),
            # QA m1 on #83: a send the system cancelled is news. SQLite cannot
            # change a CHECK, so the table is rebuilt with the same rows.
            """
            CREATE TABLE notifications_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                kind TEXT NOT NULL CHECK (kind IN (
                    'reply_answerable', 'reply_needs_review', 'follow_up_ready',
                    'send_failed', 'send_bounced', 'send_unknown', 'send_cancelled',
                    'account_needs_reauth', 'reply_tracking_lost', 'plan_changed'
                )),
                target_type TEXT NOT NULL,
                target_id INTEGER,
                event_key TEXT NOT NULL,
                created_at TEXT NOT NULL,
                read_at TEXT,
                UNIQUE (user_id, kind, event_key)
            )
            """,
            "INSERT INTO notifications_new (id, user_id, kind, target_type, target_id, "
            "event_key, created_at, read_at) SELECT id, user_id, kind, target_type, target_id, "
            "event_key, created_at, read_at FROM notifications",
            "DROP TABLE notifications",
            "ALTER TABLE notifications_new RENAME TO notifications",
            "CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications "
            "(user_id, created_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_notifications_unread ON notifications (user_id) "
            "WHERE read_at IS NULL",
            # QA m3 on #83: the retention sweep reads by time.
            "CREATE INDEX IF NOT EXISTS idx_notifications_created ON notifications (created_at)",
            "CREATE INDEX IF NOT EXISTS idx_notifications_read ON notifications (read_at) "
            "WHERE read_at IS NOT NULL",
        ),
    ),
)


def utc_now() -> str:
    """Return the current UTC time as an ISO-8601 string with microseconds."""

    return datetime.now(UTC).isoformat(timespec="microseconds")


@contextmanager
def transaction(connection: sqlite3.Connection) -> Iterator[None]:
    """Run a block inside an explicit ``BEGIN IMMEDIATE`` transaction.

    Connections are opened in autocommit mode, so callers that must keep a state
    change and its audit row atomic use this context manager. It must not be used
    when the caller already holds a transaction.
    """

    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        connection.execute("ROLLBACK")
        raise
    else:
        connection.execute("COMMIT")


def validate_migrations(migrations: Sequence[Migration] = MIGRATIONS) -> None:
    """Ensure migration versions start at 1 and have no gaps or duplicates."""

    expected = 1
    seen: set[int] = set()
    for migration in migrations:
        if migration.version in seen:
            raise MigrationError(f"Duplicate migration version {migration.version}.")
        if migration.version != expected:
            raise MigrationError(
                f"Migration versions must be contiguous starting at 1; "
                f"expected {expected}, found {migration.version} ({migration.name})."
            )
        if not migration.statements:
            raise MigrationError(f"Migration {migration.version} ({migration.name}) is empty.")
        seen.add(migration.version)
        expected += 1


def connect(database_path: Path | str) -> sqlite3.Connection:
    """Open a SQLite connection with the pragmas this project relies on.

    ``check_same_thread=False`` lets the future worker/scheduler share the
    connection pool, and ``busy_timeout`` keeps concurrent writers from failing
    immediately (needed for the university daily-cap counters later).

    ``isolation_level=None`` disables :mod:`sqlite3`'s implicit transactions so
    this module controls transaction boundaries explicitly with ``BEGIN``.
    """

    path = Path(database_path).expanduser()
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(
        str(path),
        timeout=30.0,
        check_same_thread=False,
        isolation_level=None,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA busy_timeout = 30000")
    return connection


@contextmanager
def session(database_path: Path | str) -> Iterator[sqlite3.Connection]:
    """Context manager yielding a connection and closing it afterwards."""

    connection = connect(database_path)
    try:
        yield connection
    finally:
        connection.close()


def connect_readonly(database_path: Path | str) -> sqlite3.Connection:
    """Open an existing SQLite file read-only.

    Used by health probes: a readiness check must never create tables, touch the
    journal mode or otherwise write to the database (QA m3). A missing file is
    reported as an actionable :class:`FileNotFoundError` instead of being created.
    """

    path = Path(database_path).expanduser().resolve()
    if not path.exists():
        raise FileNotFoundError(
            f"database file {path} does not exist; "
            "run `python -m research_inter_bridge migrate` first."
        )
    connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=5.0)
    connection.row_factory = sqlite3.Row
    return connection


def schema_version(connection: sqlite3.Connection) -> int:
    """Return the applied migration version without modifying the schema.

    Unlike :func:`current_version` this never creates the bookkeeping table, so
    it is safe on read-only connections.
    """

    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
    ).fetchone()
    if exists is None:
        return 0
    row = connection.execute("SELECT COALESCE(MAX(version), 0) AS version FROM schema_migrations")
    return int(row.fetchone()["version"])


def current_version(connection: sqlite3.Connection) -> int:
    """Return the highest applied migration version, creating the ledger if absent."""

    connection.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "version INTEGER PRIMARY KEY, "
        "name TEXT NOT NULL, "
        "applied_at TEXT NOT NULL)"
    )
    return schema_version(connection)


def apply_migrations(
    connection: sqlite3.Connection,
    migrations: Sequence[Migration] = MIGRATIONS,
) -> int:
    """Apply pending migrations and return the resulting schema version.

    Each migration runs inside its own transaction so a failure leaves the
    database on the last known-good version instead of a partial schema.
    """

    validate_migrations(migrations)
    version = current_version(connection)
    for migration in migrations:
        if migration.version <= version:
            continue
        try:
            connection.execute("BEGIN IMMEDIATE")
            for statement in migration.statements:
                connection.execute(statement)
            connection.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                (migration.version, migration.name, utc_now()),
            )
            connection.commit()
        except sqlite3.Error as exc:
            connection.rollback()
            raise MigrationError(
                f"Migration {migration.version} ({migration.name}) failed: {exc}. "
                "The database was left at version "
                f"{version}; fix the migration before retrying."
            ) from exc
        version = migration.version
        logger.info("applied migration version=%s name=%s", migration.version, migration.name)
    return version


def latest_version(migrations: Sequence[Migration] = MIGRATIONS) -> int:
    """Return the newest migration version defined in code."""

    return max((migration.version for migration in migrations), default=0)


def record_audit_event(
    connection: sqlite3.Connection,
    *,
    actor: str,
    action: str,
    outcome: str,
    target_type: str | None = None,
    target_id: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    user_id: int | None = None,
) -> int:
    """Append an audit event and return its id.

    ``subject_user_id`` (the student the event is about, for Activity) is
    ``user_id`` when given, else derived: a ``user:N`` or ``student:N`` actor,
    then a ``user_id`` in the metadata, then a ``user`` target. Only an
    existing user is linked (Phase 12c).

    ``metadata`` is redacted before it is persisted: audit rows must never
    contain tokens or private document text.

    The caller owns the transaction. Connections are opened with
    ``isolation_level=None``, so outside an explicit ``BEGIN`` the insert
    autocommits; inside one it joins the caller's transaction and a rollback
    removes it too (state change + audit row stay atomic).
    """

    if not actor or not action or not outcome:
        raise ValueError("actor, action and outcome are required for an audit event.")
    safe_metadata = redact_mapping(metadata or {})
    values = (
        utc_now(),
        actor,
        action,
        target_type,
        target_id,
        outcome,
        json.dumps(safe_metadata, sort_keys=True, ensure_ascii=False),
    )
    try:
        subject = _audit_subject(connection, user_id, actor, metadata or {}, target_type, target_id)
        cursor = connection.execute(
            "INSERT INTO audit_events "
            "(occurred_at, actor, action, target_type, target_id, outcome, metadata_json, "
            "subject_user_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (*values, subject),
        )
    except sqlite3.OperationalError as exc:
        # A database not yet at migration 35 (an old file, or a migration test):
        # record the event without the subject link rather than lose it.
        if "subject_user_id" not in str(exc) and "no such table" not in str(exc):
            raise
        global _warned_missing_subject  # noqa: PLW0603 - warn once per process
        if not _warned_missing_subject:
            _warned_missing_subject = True
            logger.warning(
                "audit event recorded without a subject link (schema version %s)",
                _version_or_none(connection),
            )
        cursor = connection.execute(
            "INSERT INTO audit_events "
            "(occurred_at, actor, action, target_type, target_id, outcome, metadata_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            values,
        )
    return int(cursor.lastrowid or 0)


#: Target types whose row names its student: (table, key column) (QA B1 on #85).
AUDIT_TARGET_OWNERS: dict[str, tuple[str, str]] = {
    "account": ("accounts", "user_id"),
    "student_profile": ("student_profiles", "user_id"),
    "email_account": ("connected_email_accounts", "id"),
    "email_draft": ("email_drafts", "id"),
    "email_send": ("email_sends", "id"),
    "email_reply": ("email_replies", "id"),
    "student_document": ("student_documents", "id"),
    "profile_fact": ("profile_facts", "id"),
    "cv_version": ("cv_versions", "id"),
}
_warned_missing_subject = False


def _version_or_none(connection: sqlite3.Connection) -> int | None:
    try:
        return schema_version(connection)
    except sqlite3.Error:
        return None


def _audit_subject(
    connection: sqlite3.Connection,
    user_id: int | None,
    actor: str,
    metadata: Mapping[str, Any],
    target_type: str | None,
    target_id: str | None,
) -> int | None:
    candidates: list[object] = [user_id]
    for prefix in ("user:", "student:"):
        if actor.startswith(prefix):
            candidates.append(actor[len(prefix) :])
    candidates.append(metadata.get("user_id"))
    if target_type == "user":
        candidates.append(target_id)
    elif target_type in AUDIT_TARGET_OWNERS and target_id is not None:
        # A system event about the student's account, draft, send, ...: the
        # target row says whose it is (QA B1 on #85).
        table, key = AUDIT_TARGET_OWNERS[target_type]
        owner = connection.execute(
            f"SELECT user_id FROM {table} WHERE {key} = ?",  # noqa: S608 - fixed names
            (target_id,),
        ).fetchone()
        candidates.append(None if owner is None else owner[0])
    for value in candidates:
        try:
            found = int(str(value)) if value is not None else None
        except ValueError:
            continue
        if (
            found is not None
            and connection.execute("SELECT 1 FROM users WHERE id = ?", (found,)).fetchone()
        ):
            return found
    return None


@dataclass(frozen=True, slots=True)
class AuditEvent:
    """A persisted audit event, decoded for read-back and testing."""

    id: int
    occurred_at: str
    actor: str
    action: str
    outcome: str
    target_type: str | None
    target_id: str | None
    metadata: dict[str, Any]


def list_audit_events(connection: sqlite3.Connection, *, limit: int = 50) -> list[AuditEvent]:
    """Return the most recent audit events, newest first."""

    if limit <= 0:
        raise ValueError("limit must be positive.")
    rows = connection.execute(
        "SELECT id, occurred_at, actor, action, outcome, target_type, target_id, metadata_json "
        "FROM audit_events ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [
        AuditEvent(
            id=int(row["id"]),
            occurred_at=str(row["occurred_at"]),
            actor=str(row["actor"]),
            action=str(row["action"]),
            outcome=str(row["outcome"]),
            target_type=row["target_type"],
            target_id=row["target_id"],
            metadata=json.loads(row["metadata_json"]),
        )
        for row in rows
    ]
