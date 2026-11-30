"""Phase 10b: safe MIME building and the CV PDF (ADR-028)."""

from __future__ import annotations

import socket
from datetime import UTC, datetime
from email import message_from_bytes
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.policy import default
from email.utils import getaddresses

import pymupdf
import pytest

from research_inter_bridge import cvpdf, mime
from research_inter_bridge.cv import CvSection
from research_inter_bridge.errors import SendError

DATE = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
PDF = cvpdf.render(
    (
        CvSection(kind="preamble", heading=None, bullets=("Asha Rao", "asha@example.edu")),
        CvSection(
            kind="education",
            heading="Education",
            bullets=("M.Sc. Computer Science, Example Institute (2027)",),
        ),
        CvSection(
            kind="experience",
            heading="Research experience",
            bullets=("Helped with deep learning experiments for proteins " * 3,),
        ),
    )
)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("building a message must not call out")

    monkeypatch.setattr(socket.socket, "connect", refuse)


def build(**overrides: object) -> bytes:
    values: dict[str, object] = {
        "from_name": "Asha Rao",
        "from_address": "asha.rao@gmail.com",
        "to_address": "jane.doe@cs.example.edu",
        "subject": "Research internship inquiry: Protein Folding",
        "body": "Dear Professor Doe,\n\nI read your paper.\n\nBest regards,\nAsha",
        "message_id": "<rib.0123abcd@gmail.com>",
        "date": DATE,
        "attachment": mime.Attachment(filename="Asha Rao CV.pdf", content=PDF),
    }
    values.update(overrides)
    return mime.build(**values)  # type: ignore[arg-type]


def parse(raw: bytes) -> EmailMessage:
    return message_from_bytes(raw, policy=default)  # type: ignore[return-value]


# --------------------------------------------------------------------------- #
# headers
# --------------------------------------------------------------------------- #

INJECTIONS = ["\r", "\n", "\r\n", "\x00", "\u2028", "\u2029", "\x85", "\x0b", "\t"]


@pytest.mark.parametrize("bad", INJECTIONS)
@pytest.mark.parametrize(
    "field", ["from_name", "from_address", "to_address", "subject", "message_id"]
)
def test_header_injection_is_refused(field: str, bad: str) -> None:
    base = {
        "from_name": "Asha Rao",
        "from_address": "asha.rao@gmail.com",
        "to_address": "jane.doe@cs.example.edu",
        "subject": "Hello",
        "message_id": "<rib.1@gmail.com>",
    }[field]
    value = f"{base}{bad}Bcc: victim@example.com"

    with pytest.raises(SendError) as excinfo:
        build(**{field: value})

    assert excinfo.value.code == "mime_invalid"


def test_the_message_has_exactly_the_expected_headers() -> None:
    raw = build()
    message = parse(raw)

    assert b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b"")
    assert message["To"] == "jane.doe@cs.example.edu"
    assert message["Message-ID"] == "<rib.0123abcd@gmail.com>"
    assert message["Bcc"] is None and message["Cc"] is None
    assert message["Date"] == "Sun, 29 Nov 2026 12:00:00 +0000"


@pytest.mark.parametrize(
    "name",
    ["Rao, Asha", 'Asha "AR" Rao', "Ásha Rāo", "Asha <admin@evil.com>", "a" * 100],
)
def test_display_names_are_quoted_or_encoded_and_round_trip(name: str) -> None:
    message = parse(build(from_name=name))

    ((parsed_name, parsed_address),) = getaddresses([message["From"]])
    assert parsed_address == "asha.rao@gmail.com"
    assert parsed_name == name


@pytest.mark.parametrize(
    "subject",
    ["Plain ASCII subject", "Thesis on Schrödinger équations — 量子", "x" * 200],
)
def test_the_subject_is_rfc_2047_encoded_and_round_trips(subject: str) -> None:
    raw = build(subject=subject)
    header_line = raw.split(b"\r\nSubject: ", 1)[1].split(b"\r\n", 1)[0]

    if not subject.isascii():
        assert b"=?utf-8?" in header_line
    assert str(make_header(decode_header(parse(raw)["Subject"]))) == subject
    assert all(len(line) <= 998 for line in raw.split(b"\r\n"))


@pytest.mark.parametrize("bad", ["not-an-address", "a@b", "a b@example.com", "ünï@example.com"])
def test_addresses_must_be_plain(bad: str) -> None:
    with pytest.raises(SendError):
        build(to_address=bad)


def test_an_empty_sender_name_is_refused() -> None:
    with pytest.raises(SendError):
        build(from_name="   ")


# --------------------------------------------------------------------------- #
# body and attachment
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("body", "encodings"),
    [
        ("Plain ASCII body.\n", {"7bit"}),
        ("Café, naïve — Grüße\n", {"quoted-printable", "base64", "8bit"}),
        ("量子力学の研究に興味があります。\n" * 3, {"base64", "quoted-printable", "8bit"}),
    ],
)
def test_the_body_is_utf8_plain_text_and_round_trips(body: str, encodings: set[str]) -> None:
    message = parse(build(body=body))
    (text,) = [part for part in message.walk() if part.get_content_type() == "text/plain"]

    assert text.get_content_charset() == "utf-8"
    assert text["Content-Transfer-Encoding"] in encodings
    assert text.get_content().replace("\r\n", "\n") == body
    assert not [part for part in message.walk() if part.get_content_type() == "text/html"]


def test_exactly_one_pdf_with_a_safe_ascii_name() -> None:
    message = parse(
        build(attachment=mime.Attachment(filename="../../etc/Ásha Rāo.pdf", content=PDF))
    )
    attachments = list(message.iter_attachments())

    assert len(attachments) == 1
    assert attachments[0].get_content_type() == "application/pdf"
    assert attachments[0].get_filename() == "Asha_Rao.pdf"
    assert attachments[0].get_content() == PDF


@pytest.mark.parametrize(
    ("name", "safe"),
    [
        ("C:\\Users\\asha\\cv.PDF", "cv.pdf"),
        ("", "CV.pdf"),
        ("量子", "CV.pdf"),
        ("a" * 200, "a" * 80 + ".pdf"),
    ],
)
def test_safe_filename(name: str, safe: str) -> None:
    assert mime.safe_filename(name) == safe


def test_non_pdf_or_oversized_attachments_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SendError):
        build(attachment=mime.Attachment(filename="cv.pdf", content=b"<html>"))
    monkeypatch.setattr(mime, "MAX_ATTACHMENT_BYTES", 10)
    with pytest.raises(SendError):
        build()


def test_no_attachment_is_allowed() -> None:
    message = parse(build(attachment=None))

    assert message.get_content_type() == "text/plain"


# --------------------------------------------------------------------------- #
# CV PDF
# --------------------------------------------------------------------------- #


def test_the_pdf_is_deterministic_small_and_from_the_sections_only() -> None:
    sections = (CvSection(kind="skills", heading="Skills", bullets=("Python", "PyTorch")),)
    first = cvpdf.render(sections)
    second = cvpdf.render(sections)

    assert first == second
    assert first.startswith(b"%PDF-") and len(first) < cvpdf.MAX_BYTES
    text = pymupdf.open(stream=first)[0].get_text()
    assert "Skills" in text and "Python" in text and "PyTorch" in text


def test_the_pdf_has_no_metadata_beyond_a_title() -> None:
    document = pymupdf.open(stream=PDF)
    metadata = {
        key: value
        for key, value in document.metadata.items()
        if key not in {"format", "encryption"}
    }

    assert metadata.pop("title") == "Curriculum vitae"
    assert all(value in ("", None) for value in metadata.values())
    assert document.get_xml_metadata() == ""
    assert b"/ID" not in PDF or PDF.count(b"/ID") == 1
    # Only MuPDF's own producer tag remains (it names the library, not the user).
    for leak in (b"shash", b"Users", b"C:\\", b"/home/", b"Author", b"Creator(", b"CreationDate"):
        assert leak not in PDF


def test_unicode_text_and_long_cvs_render_across_pages() -> None:
    sections = tuple(
        CvSection(
            kind="experience", heading=f"Section {index} — Ŝ", bullets=("Résumé line " * 20,) * 6
        )
        for index in range(12)
    )
    data = cvpdf.render(sections)
    document = pymupdf.open(stream=data)

    assert document.page_count > 1
    assert "Section 0 — Ŝ" in document[0].get_text()


def test_empty_or_huge_cvs_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SendError) as excinfo:
        cvpdf.render(())
    assert excinfo.value.code == "cv_pdf_empty"

    monkeypatch.setattr(cvpdf, "MAX_PAGES", 1)
    sections = (CvSection(kind="x", heading="Long", bullets=("line",) * 200),)
    with pytest.raises(SendError) as excinfo:
        cvpdf.render(sections)
    assert excinfo.value.code == "cv_pdf_too_large"


@pytest.mark.parametrize("line", ["量子力学の研究に興味があります", "हिन्दी में शोध अनुभव"])
def test_fallback_fonts_are_subset_so_other_scripts_stay_small(line: str) -> None:
    sections = (CvSection(kind="experience", heading="Research", bullets=(line,)),)
    first = cvpdf.render(sections)

    assert len(first) < 200_000  # whole fallback fonts would be ~1.7 MB (QA on #61)
    assert first == cvpdf.render(sections)
    assert line in pymupdf.open(stream=first)[0].get_text().replace("\n", "")
