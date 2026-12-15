"""Build the outgoing email safely (Phase 10b, ADR-028).

Rules enforced here:

* **No header injection.** Every header value (display name, addresses,
  subject, Message-ID) is refused if it contains CR, LF, NUL, any other control
  character, or a Unicode line or paragraph separator. Nothing is stripped
  silently: a refused value is a bug upstream, not something to repair.
* **Proper encoding by the standard library.** Addresses go through
  :class:`email.headerregistry.Address` (quoting of commas and quotes, RFC 2047
  for non-ASCII names), and the subject is RFC 2047-encoded by the SMTP policy.
  The body is ``text/plain; charset=utf-8``, with 7bit, quoted-printable or
  base64 chosen by the library.
* **Plain text plus at most one PDF.** No HTML part, no remote content, and one
  ``application/pdf`` attachment with a safe ASCII file name (no path).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from email.headerregistry import Address
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime

from .errors import SendError

MAX_SUBJECT = 200
MAX_BODY = 10_000
MAX_NAME = 100
#: Gmail's API accepts up to 35 MB raw; the CV PDF is capped far lower.
MAX_ATTACHMENT_BYTES = 2 * 1024 * 1024

_ADDRESS_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
_MESSAGE_ID_RE = re.compile(r"^<[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+>$")
_UNSAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True, slots=True)
class Attachment:
    filename: str
    content: bytes


def _refuse(field: str) -> SendError:
    return SendError(f"the {field} contains a character that is not allowed.", code="mime_invalid")


def _check_header(value: str, field: str, *, max_length: int) -> str:
    if not value or len(value) > max_length:
        raise SendError(f"the {field} is empty or too long.", code="mime_invalid")
    for char in value:
        # Cc: control characters (CR, LF, NUL, TAB ...). Zl/Zp: line and
        # paragraph separators (U+2028, U+2029). U+0085 (NEL) is Cc.
        if unicodedata.category(char) in {"Cc", "Zl", "Zp"}:
            raise _refuse(field)
    return value


def _check_address(value: str, field: str) -> str:
    _check_header(value, field, max_length=254)
    if not _ADDRESS_RE.match(value):
        raise SendError(f"the {field} is not a plain email address.", code="mime_invalid")
    return value


def safe_filename(name: str) -> str:
    """An ASCII ``.pdf`` file name with no path, e.g. ``Asha_Rao_CV.pdf``."""

    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    folded = unicodedata.normalize("NFKD", base).encode("ascii", "ignore").decode("ascii")
    stem = folded[:-4] if folded.lower().endswith(".pdf") else folded
    stem = _UNSAFE_FILENAME_RE.sub("_", stem).strip("._-")[:80]
    return f"{stem or 'CV'}.pdf"


def build(
    *,
    from_name: str,
    from_address: str,
    to_address: str,
    subject: str,
    body: str,
    message_id: str,
    date: datetime,
    attachment: Attachment | None = None,
    in_reply_to: str | None = None,
    references: tuple[str, ...] = (),
) -> bytes:
    """The RFC 5322 message as bytes (CRLF line endings), ready for Gmail."""

    name = _check_header(from_name.strip(), "sender name", max_length=MAX_NAME)
    sender = _check_address(from_address, "sender address")
    recipient = _check_address(to_address, "recipient address")
    title = _check_header(subject, "subject", max_length=MAX_SUBJECT)
    if not _MESSAGE_ID_RE.match(_check_header(message_id, "Message-ID", max_length=200)):
        raise SendError("the Message-ID is malformed.", code="mime_invalid")
    if not body.strip() or len(body) > MAX_BODY or "\x00" in body:
        raise SendError("the message body is empty, too long or invalid.", code="mime_invalid")

    local, _, domain = sender.partition("@")
    to_local, _, to_domain = recipient.partition("@")
    message = EmailMessage(policy=SMTP)
    message["From"] = Address(display_name=name, username=local, domain=domain)
    message["To"] = Address(username=to_local, domain=to_domain)
    message["Subject"] = title
    message["Date"] = format_datetime(date)
    message["Message-ID"] = message_id
    if in_reply_to is not None:
        # A follow-up joins the original thread (Phase 11d).
        if not _MESSAGE_ID_RE.match(_check_header(in_reply_to, "In-Reply-To", max_length=200)):
            raise SendError("the In-Reply-To id is malformed.", code="mime_invalid")
        message["In-Reply-To"] = in_reply_to
        chain = tuple(dict.fromkeys((*references, in_reply_to)))
        for item in chain:
            if not _MESSAGE_ID_RE.match(_check_header(item, "References", max_length=200)):
                raise SendError("a References id is malformed.", code="mime_invalid")
        message["References"] = " ".join(chain)
    # Normalise line endings; the SMTP policy writes CRLF.
    message.set_content(body.replace("\r\n", "\n").replace("\r", "\n"), charset="utf-8")
    if attachment is not None:
        if not attachment.content.startswith(b"%PDF-"):
            raise SendError("the attachment is not a PDF.", code="mime_invalid")
        if len(attachment.content) > MAX_ATTACHMENT_BYTES:
            raise SendError("the attachment is larger than 2 MB.", code="mime_invalid")
        message.add_attachment(
            attachment.content,
            maintype="application",
            subtype="pdf",
            filename=safe_filename(attachment.filename),
        )
    return message.as_bytes()
