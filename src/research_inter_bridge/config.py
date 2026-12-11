"""Application settings loaded from environment variables.

Design rules:

* No secret ever lives in source code; values come from the environment.
* Unknown or invalid values fail loudly with an actionable :class:`ConfigError`
  instead of silently falling back to a default.
* ``.env`` files are parsed by this module (no third-party dependency) and never
  override variables that are already present in the real environment.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit

from .errors import ConfigError

ENV_PREFIX = "RIB_"

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

DEFAULT_DATABASE_PATH = Path("data") / "research_inter_bridge.db"
DEFAULT_LOG_LEVEL = "INFO"
DEFAULT_SESSION_COOKIE_NAME = "rib_session"

#: Cookie names are restricted to RFC 6265 token characters.
_COOKIE_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")

#: A deliberately small email check: the value is printed in a User-Agent and
#: sent in a `From` header, so it must be one address, never a display name or a
#: list. Real delivery is not attempted, so no MX lookup belongs here.
_CONTACT_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


#: Implemented LLM providers. ``off`` is the default and makes no call at all.
#: The documented per-student daily hard limit (ADR-029, task.md §14.3).
PLAN_HARD_DAILY_MAX = 50
LLM_PROVIDERS = frozenset({"off", "mock"})


def _validate_token_keys(key: str | None, old_keys: tuple[str, ...]) -> None:
    """Every key must be a valid Fernet key; the messages never echo a key."""

    from cryptography.fernet import Fernet  # imported here: only Gmail needs it

    if not key:
        raise ConfigError(
            f"{_setting_name('gmail_enabled')} is true but {_setting_name('token_key')} is "
            'not set. Generate one with: python -c "from cryptography.fernet import Fernet; '
            'print(Fernet.generate_key().decode())"'
        )
    for name, value in [("token_key", key), *(("token_old_keys", old) for old in old_keys)]:
        try:
            Fernet(value.encode("ascii"))
        except (ValueError, TypeError, UnicodeEncodeError) as exc:
            raise ConfigError(
                f"{_setting_name(name)} is not a valid key (expected 32 url-safe base64 bytes)."
            ) from exc


def _setting_name(key: str) -> str:
    return f"{ENV_PREFIX}{key.upper()}"


@dataclass(frozen=True, slots=True)
class Settings:
    """Validated runtime settings.

    Attributes:
        database_path: SQLite file used for all persistent state.
        log_level: One of :data:`LOG_LEVELS`.
        redact_logs: Always ``True``. Redaction is a safety invariant, not an
            option: there is deliberately no environment variable for it.
        request_timeout_seconds: Default timeout for outbound HTTP adapters.
        data_directory: Directory that must stay outside version control.
        cors_origins: Exact browser origins allowed to call the JSON API. Empty
            (the default) means no cross-origin caller is trusted, which is the
            safe state for a self-hosted instance.
        cookie_secure: Send the session cookie with the ``Secure`` flag. Must be
            enabled whenever the API is served over HTTPS.
        session_cookie_name: Name of the HttpOnly session cookie.
        research_contact_email: Contact address included in the User-Agent and
            ``From`` header when a live research source is fetched. ``None``
            means live source access is unavailable; parsing and offline
            browsing still work.
        llm_provider: ``off`` (the default) or ``mock``. Real providers are
            added only after the Owner picks one (ADR-025); until then nothing
            can call out.
        llm_model: Model name for the provider, when one is enabled.
        llm_api_key: Secret read only from the environment. Excluded from
            ``repr`` so it can never reach a log line or an error message.
        llm_timeout_seconds: Per-call timeout.
        llm_daily_tokens_per_user / llm_daily_tokens_total: Cost caps over
            a rolling 24 hours.
    """

    database_path: Path = DEFAULT_DATABASE_PATH
    log_level: str = DEFAULT_LOG_LEVEL
    redact_logs: bool = field(default=True, init=False)
    request_timeout_seconds: float = 15.0
    data_directory: Path = Path("data")
    cors_origins: tuple[str, ...] = ()
    cookie_secure: bool = False
    session_cookie_name: str = DEFAULT_SESSION_COOKIE_NAME
    research_contact_email: str | None = None
    llm_provider: str = "off"
    llm_model: str | None = None
    llm_api_key: str | None = field(default=None, repr=False)
    llm_timeout_seconds: float = 20.0
    llm_daily_tokens_per_user: int = 20_000
    llm_daily_tokens_total: int = 200_000
    gmail_enabled: bool = False
    #: Run the in-process send worker (ADR-028). Off only for tests or a
    #: dedicated web-only process.
    send_worker: bool = True
    #: Daily send caps per plan and for the whole server (ADR-029). Every plan
    #: is free; no value may exceed ``PLAN_HARD_DAILY_MAX``.
    plan_free_daily: int = 20
    plan_established_daily: int = 50
    send_global_daily: int = 500
    #: Automatic promotion to Established. Off until bounce, complaint and stop
    #: detection exist (Phase 11); until then Established is granted by the Owner.
    plan_auto_promotion: bool = False
    #: Owner-maintained JSON of university or country closures (advice only).
    closures_file: Path | None = None
    token_key: str | None = field(default=None, repr=False)
    token_old_keys: tuple[str, ...] = field(default=(), repr=False)
    google_client_id: str | None = None
    google_client_secret: str | None = field(default=None, repr=False)
    #: Exact callback URLs registered with Google; nothing else is accepted.
    google_redirect_uris: tuple[str, ...] = ()
    #: Where the browser lands after the callback (the web settings page).
    gmail_return_url: str = "http://localhost:3000/accounts"

    def __post_init__(self) -> None:
        if self.log_level not in LOG_LEVELS:
            raise ConfigError(
                f"{_setting_name('log_level')} must be one of {', '.join(LOG_LEVELS)}; "
                f"got {self.log_level!r}."
            )
        if self.request_timeout_seconds <= 0:
            raise ConfigError(
                f"{_setting_name('request_timeout_seconds')} must be greater than 0; "
                f"got {self.request_timeout_seconds!r}."
            )
        for origin in self.cors_origins:
            _validate_origin(origin)
        if not _COOKIE_NAME_RE.match(self.session_cookie_name):
            raise ConfigError(
                f"{_setting_name('session_cookie_name')} must be a cookie token "
                f"(letters, digits and !#$%&'*+-.^_`|~); got {self.session_cookie_name!r}."
            )
        contact = (self.research_contact_email or "").strip() or None
        if contact is not None and not _CONTACT_EMAIL_RE.match(contact):
            raise ConfigError(
                f"{_setting_name('research_contact_email')} must be one email address "
                f"(for example research@example.org), got {contact!r}."
            )
        object.__setattr__(self, "research_contact_email", contact)
        if self.llm_provider not in LLM_PROVIDERS:
            allowed = ", ".join(sorted(LLM_PROVIDERS))
            raise ConfigError(
                f"{_setting_name('llm_provider')} must be one of {allowed}; got "
                f"{self.llm_provider!r}. Real providers are added after the Owner picks one."
            )
        if self.llm_timeout_seconds <= 0:
            raise ConfigError(f"{_setting_name('llm_timeout_seconds')} must be greater than 0.")
        for name in ("plan_free_daily", "plan_established_daily"):
            value = getattr(self, name)
            if not 1 <= value <= PLAN_HARD_DAILY_MAX:
                raise ConfigError(
                    f"{_setting_name(name)} must be between 1 and {PLAN_HARD_DAILY_MAX} "
                    f"(the documented per-student hard limit); got {value}."
                )
        if self.plan_free_daily > self.plan_established_daily:
            raise ConfigError(
                f"{_setting_name('plan_free_daily')} must not exceed "
                f"{_setting_name('plan_established_daily')}."
            )
        if self.closures_file is not None:
            from .schedule import validate_closures  # noqa: PLC0415 - avoids an import cycle

            try:
                validate_closures(self.closures_file)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise ConfigError(
                    f"{_setting_name('closures_file')} is not a valid closures file: {exc}. "
                    'Expected a JSON list like [{"start": "2027-08-01", "end": "2027-08-31", '
                    '"label": "Summer break", "country": "DE"}].'
                ) from exc
        if self.send_global_daily < 1:
            raise ConfigError(f"{_setting_name('send_global_daily')} must be at least 1.")
        if self.gmail_enabled:
            # Refuse to start rather than store a token we could not protect.
            _validate_token_keys(self.token_key, self.token_old_keys)
            if not self.google_client_id or not self.google_client_secret:
                raise ConfigError(
                    f"{_setting_name('gmail_enabled')} is true but "
                    f"{_setting_name('google_client_id')} or "
                    f"{_setting_name('google_client_secret')} is not set."
                )
            if not self.google_redirect_uris:
                raise ConfigError(
                    f"{_setting_name('google_redirect_uris')} must list the exact callback "
                    "URL(s) registered with Google."
                )
            for uri in self.google_redirect_uris:
                _validate_url("google_redirect_uris", uri)
            _validate_url("gmail_return_url", self.gmail_return_url)
        for name in ("llm_daily_tokens_per_user", "llm_daily_tokens_total"):
            if getattr(self, name) < 0:
                raise ConfigError(f"{_setting_name(name)} must be zero or more.")
        # Scheme and host are case-insensitive (RFC 3986 §3.2.2, RFC 7230 §2.7),
        # but a browser sends the origin in lowercase. Normalising here means the
        # guard compares like with like instead of rejecting a valid request just
        # because the operator typed `HTTPS://App.Example.EDU`.
        object.__setattr__(
            self,
            "cors_origins",
            tuple(dict.fromkeys(origin.lower() for origin in self.cors_origins)),
        )

    @property
    def resolved_database_path(self) -> Path:
        """Absolute database path, resolved against the current directory."""

        return Path(self.database_path).expanduser().resolve()

    def with_overrides(self, **overrides: object) -> Settings:
        """Return a copy with the given fields replaced (validated on creation)."""

        return replace(self, **overrides)  # type: ignore[arg-type]

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        """Build settings from a mapping, defaulting to ``os.environ``."""

        source = os.environ if env is None else env
        return cls(
            database_path=Path(_read_text(source, "DATABASE_PATH", str(DEFAULT_DATABASE_PATH))),
            log_level=_read_text(source, "LOG_LEVEL", DEFAULT_LOG_LEVEL).upper(),
            request_timeout_seconds=_read_float(source, "REQUEST_TIMEOUT_SECONDS", 15.0),
            data_directory=Path(_read_text(source, "DATA_DIRECTORY", "data")),
            cors_origins=_read_list(source, "CORS_ORIGINS"),
            cookie_secure=_read_bool(source, "COOKIE_SECURE", False),
            session_cookie_name=_read_text(
                source, "SESSION_COOKIE_NAME", DEFAULT_SESSION_COOKIE_NAME
            ),
            research_contact_email=_read_raw(source, "RESEARCH_CONTACT_EMAIL"),
            llm_provider=_read_text(source, "LLM_PROVIDER", "off").lower(),
            llm_model=_read_raw(source, "LLM_MODEL"),
            llm_api_key=_read_raw(source, "LLM_API_KEY"),
            llm_timeout_seconds=_read_float(source, "LLM_TIMEOUT_SECONDS", 20.0),
            llm_daily_tokens_per_user=int(_read_float(source, "LLM_DAILY_TOKENS_PER_USER", 20_000)),
            llm_daily_tokens_total=int(_read_float(source, "LLM_DAILY_TOKENS_TOTAL", 200_000)),
            gmail_enabled=_read_bool(source, "GMAIL_ENABLED", False),
            send_worker=_read_bool(source, "SEND_WORKER", True),
            plan_free_daily=int(_read_float(source, "PLAN_FREE_DAILY", 20)),
            plan_established_daily=int(_read_float(source, "PLAN_ESTABLISHED_DAILY", 50)),
            send_global_daily=int(_read_float(source, "SEND_GLOBAL_DAILY", 500)),
            plan_auto_promotion=_read_bool(source, "PLAN_AUTO_PROMOTION", False),
            closures_file=(
                Path(_read_raw(source, "CLOSURES_FILE") or "")
                if _read_raw(source, "CLOSURES_FILE")
                else None
            ),
            token_key=_read_raw(source, "TOKEN_KEY"),
            token_old_keys=_read_list(source, "TOKEN_OLD_KEYS"),
            google_client_id=_read_raw(source, "GOOGLE_CLIENT_ID"),
            google_client_secret=_read_raw(source, "GOOGLE_CLIENT_SECRET"),
            google_redirect_uris=_read_list(source, "GOOGLE_REDIRECT_URIS"),
            gmail_return_url=_read_text(
                source, "GMAIL_RETURN_URL", "http://localhost:3000/accounts"
            ),
        )


def _read_raw(env: Mapping[str, str], key: str) -> str | None:
    value = env.get(_setting_name(key))
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _read_text(env: Mapping[str, str], key: str, default: str) -> str:
    value = _read_raw(env, key)
    return default if value is None else value


def _read_float(env: Mapping[str, str], key: str, default: float) -> float:
    value = _read_raw(env, key)
    if value is None:
        return default
    try:
        return float(value)
    except ValueError as exc:
        raise ConfigError(f"{_setting_name(key)} must be a number; got {value!r}.") from exc


def _read_bool(env: Mapping[str, str], key: str, default: bool) -> bool:
    value = _read_raw(env, key)
    if value is None:
        return default
    normalised = value.lower()
    if normalised in {"1", "true", "yes", "on"}:
        return True
    if normalised in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(
        f"{_setting_name(key)} must be one of true/false, 1/0, yes/no, on/off; got {value!r}."
    )


def _read_list(env: Mapping[str, str], key: str) -> tuple[str, ...]:
    """Read a comma-separated list, dropping blanks and duplicates."""

    value = _read_raw(env, key)
    if value is None:
        return ()
    seen: dict[str, None] = {}
    for item in value.split(","):
        stripped = item.strip().rstrip("/")
        if stripped:
            seen.setdefault(stripped, None)
    return tuple(seen)


def _validate_url(name: str, value: str) -> None:
    """An absolute http(s) URL with a host, no wildcard and no fragment."""

    parts = urlsplit(value)
    if "*" in value or parts.scheme not in {"http", "https"} or not parts.netloc or parts.fragment:
        raise ConfigError(
            f"{_setting_name(name)} entries must be exact URLs like "
            f"https://app.example.edu/path (got {value!r})."
        )


def _validate_origin(origin: str) -> None:
    """Reject origins a browser would never send and wildcards we never mean."""

    if origin == "*" or "*" in origin:
        raise ConfigError(
            f"{_setting_name('cors_origins')} must list exact origins; "
            f"wildcards are not allowed (got {origin!r})."
        )
    parts = urlsplit(origin)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ConfigError(
            f"{_setting_name('cors_origins')} entries must look like "
            f"https://app.example.edu (got {origin!r})."
        )
    if parts.path or parts.query or parts.fragment or parts.username or parts.password:
        raise ConfigError(
            f"{_setting_name('cors_origins')} entries must be scheme + host + optional "
            f"port only, with no path, credentials or query (got {origin!r})."
        )


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a ``.env`` file into a mapping.

    Supports ``KEY=VALUE`` lines, ``#`` comments, blank lines, optional
    ``export`` prefixes and optional single/double quotes around the value.
    Malformed lines raise :class:`ConfigError` naming the offending line number.
    """

    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ConfigError(
            f"Environment file {path} does not exist. Create it from .env.example."
        ) from exc
    except OSError as exc:
        raise ConfigError(f"Environment file {path} could not be read: {exc}") from exc

    values: dict[str, str] = {}
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            raise ConfigError(f"{path}:{lineno} is not a KEY=VALUE line: {raw_line!r}.")
        key, _, value = line.partition("=")
        key = key.strip()
        if not key:
            raise ConfigError(f"{path}:{lineno} has an empty key.")
        values[key] = _unquote(value.strip())
    return values


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def load_settings(env: Mapping[str, str] | None = None, env_file: Path | None = None) -> Settings:
    """Load settings from the environment, optionally seeded by a ``.env`` file.

    Real environment variables always win over the file so that CI and shells
    can override a developer's local ``.env`` without editing it.
    """

    merged: dict[str, str] = {}
    if env_file is not None and Path(env_file).exists():
        merged.update(parse_env_file(Path(env_file)))
    merged.update(os.environ if env is None else env)
    return Settings.from_env(merged)
