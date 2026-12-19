# ruff: noqa: E501 - data lines are kept whole for readability
"""SYNTHETIC reply samples for the 11c classifier evaluation.

Every message here was written for testing. None is a real professor's email
(task.md §15). Each is (expected class, headers, text, delivery report).
"""

from __future__ import annotations

Q = "\n\nOn Mon, 4 Jan 2027 at 10:00, Asha Rao <asha.rao@gmail.com> wrote:\n> Dear Professor,\n> I would love to discuss a research internship. Please remove me if not.\n"

SAMPLES: list[tuple[str, dict[str, str], str, str]] = [
    # positive
    ("positive", {}, "Dear Asha,\n\nThank you. I would be happy to discuss this further." + Q, ""),
    (
        "positive",
        {},
        "Hi Asha, this sounds interesting and I'm interested in your background. Let's discuss next week."
        + Q,
        "",
    ),
    (
        "positive",
        {},
        "Dear Ms Rao,\nYou would be very welcome in our group this summer.\nBest, J." + Q,
        "",
    ),
    ("positive", {}, "We are interested. I'd be glad to host you if funding allows.", ""),
    (
        "positive",
        {},
        "Happy to talk more about the project.\n-- \nProf. Jane Doe\nUnsubscribe from our newsletter",
        "",
    ),
    ("positive", {}, "Your background looks promising, let us talk soon.", ""),
    # meeting
    ("meeting", {}, "Could we schedule a call? Are you available on Thursday at 3 pm?" + Q, ""),
    (
        "meeting",
        {},
        "Please pick a time here: https://calendly.com/jdoe/30min so we can set up a meeting.",
        "",
    ),
    ("meeting", {}, "I'd like to arrange a video call. Would you be free on Monday 10:30?", ""),
    (
        "meeting",
        {},
        "Let's have a zoom chat: https://zoom.us/j/123456. Are you available Friday?",
        "",
    ),
    (
        "meeting",
        {},
        "We would like to invite you to an interview. Are you available next Tuesday at 2 pm?",
        "",
    ),
    # documents
    ("documents", {}, "Please send me your CV and a transcript." + Q, ""),
    ("documents", {}, "Could you share an updated CV and two recommendation letters?", ""),
    ("documents", {}, "Before deciding I need your research statement and transcripts.", ""),
    ("documents", {}, "Kindly forward your resume and a letter of recommendation.", ""),
    ("documents", {}, "Please send your transcript.", ""),
    # neutral
    ("neutral", {}, "Thank you for your email. I will get back to you after the deadline." + Q, ""),
    ("neutral", {}, "Thanks for your message, I have received your email and will review it.", ""),
    ("neutral", {}, "Thank you for your interest. I have forwarded your email to a colleague.", ""),
    ("neutral", {}, "Got your message, I'll take a look next week.", ""),
    # rejection
    (
        "rejection",
        {},
        "Unfortunately there are no positions available in my lab this year." + Q,
        "",
    ),
    ("rejection", {}, "I'm sorry, but we are not taking interns at the moment.", ""),
    (
        "rejection",
        {},
        "Thank you, but I am unable to offer an internship. Best of luck with your search.",
        "",
    ),
    ("rejection", {}, "My group is full for 2027.", ""),
    ("rejection", {}, "We are not accepting new students; unfortunately it is not possible.", ""),
    # stop
    ("stop", {}, "Please do not contact me again." + Q, ""),
    ("stop", {}, "Stop emailing me. Remove me from your list.", ""),
    ("stop", {}, "Unsubscribe.", ""),
    ("stop", {}, "I asked before: don't email me. No further emails please.", ""),
    # out of office
    (
        "out_of_office",
        {"auto-submitted": "auto-replied"},
        "I am travelling and will reply later.",
        "",
    ),
    ("out_of_office", {"x-autoreply": "yes"}, "Automatic reply.", ""),
    (
        "out_of_office",
        {},
        "I am out of the office until 15 January with limited access to email.",
        "",
    ),
    ("out_of_office", {}, "I'm on sabbatical leave and away until March.", ""),
    # bounce
    (
        "bounce",
        {
            "from": "Mail Delivery Subsystem <mailer-daemon@googlemail.com>",
            "content-type": "multipart/report; report-type=delivery-status",
        },
        "Address not found.",
        "Status: 5.1.1",
    ),
    ("bounce", {"from": "postmaster@uni.example.edu"}, "Delivery has failed.", "Status: 5.7.1"),
    ("bounce", {"from": "MAILER-DAEMON@mx.example.org"}, "Mailbox full. Status: 5.2.2", ""),
    (
        "bounce",
        {"from": "mailer-daemon@googlemail.com"},
        "Temporary problem, will retry.",
        "Status: 4.4.1",
    ),
    # needs review: ambiguous or unsupported, by design
    ("needs_review", {}, "Ok.", ""),
    (
        "needs_review",
        {},
        "Vielen Dank für Ihre E-Mail. Leider haben wir keine Stellen.",
        "",
    ),  # German
    ("needs_review", {}, "Gracias por su correo, lo revisaré pronto.", ""),  # Spanish
    (
        "needs_review",
        {},
        "Unfortunately I'm away, but happy to discuss later.",
        "",
    ),  # mixed signals
]
