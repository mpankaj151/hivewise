"""The email transport: one plain text email per message to verified addresses only, a
thread as one message to its members and its ruling as a reply, the two errors, no header
injection, never deleting, and a session that secures its channel before it logs in."""

from __future__ import annotations

import logging
import smtplib
import ssl
from email import policy
from email.message import EmailMessage
from email.utils import format_datetime
from typing import Any

import pytest

from hivewise_core.config import EmailConfig
from hivewise_core.errors import ConfigError, RecipientUnreachable, TransportError
from hivewise_core.ingest_context import recall_for_item
from hivewise_core.memory_store import MemoryStore
from hivewise_core.notifier import Delivery, Rendered, enqueue_notices, recall_due
from hivewise_core.records import Identities, MessageState, NoticeKind
from hivewise_core.schema import Author, Status, new_item_id
from hivewise_core.testing.factories import T0, FakeClock
from hivewise_core.testing.questions import make_question
from hivewise_core.testing.sources import addressed, notify, team_store
from hivewise_core.testing.transport import deliver
from hivewise_server.testing import FakeSmtp
from hivewise_server.transports.email import EmailTransport, smtp_session

KEY = new_item_id()
K2 = new_item_id()
NOTE = Rendered(title="A question for you", lines=["Question 01J: Which branch deploys?"])
CAROL = Author(person_id="p3", display_name="Carol", harvester_id="h3")
PASSWORD = "pw-synthetic"
# An RFC 2047 encoded word that the header parser decodes to CR LF and a Bcc.
ENCODED_WORD = "=?utf-8?q?x=0D=0ABcc=3A_m=40evil=2Etest?=@example.test"


def wire_headers(message: EmailMessage) -> list[bytes]:
    """The header lines of the message as smtplib sends it, each continuation line joined
    to the line it continues."""
    head = message.as_bytes(policy=policy.SMTP).split(b"\r\n\r\n", 1)[0]
    joined: list[bytes] = []
    for line in head.split(b"\r\n"):
        if line[:1] in (b" ", b"\t") and joined:
            joined[-1] += line
        else:
            joined.append(line)
    return joined


def unmapped(error: BaseException) -> bool:
    """Whether the error carries another exception with it, chained or as its context."""
    return error.__cause__ is not None or error.__context__ is not None


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def store(clock: FakeClock) -> MemoryStore:
    store = team_store(clock)
    addressed(store, "p1", email="alice@example.test")
    return store


@pytest.fixture
def smtp() -> FakeSmtp:
    return FakeSmtp()


@pytest.fixture
def config() -> EmailConfig:
    return EmailConfig(host="smtp.example.test", sender="kb@example.test", username="kb")


@pytest.fixture
def transport(
    config: EmailConfig, store: MemoryStore, smtp: FakeSmtp, clock: FakeClock
) -> EmailTransport:
    return EmailTransport(
        config, store, domain="kb.example.test", connect=smtp.connect, clock=clock
    )


def stored_directly(store: MemoryStore, person_id: str, identities: Identities) -> None:
    """The stored person with `identities`, written past sign-in."""
    person = store.get_person(person_id)
    assert person is not None
    store.put_person(person.replace(identities=identities), actor="seed")


def test_a_notice_is_one_plain_text_email(transport: EmailTransport, smtp: FakeSmtp) -> None:
    assert EmailTransport.name == "email"
    delivery = transport.send(["p1"], NOTE, key=KEY)

    [(sender, to, message)] = smtp.sent
    assert (sender, to) == ("kb@example.test", ["alice@example.test"])
    assert message["From"] == "kb@example.test"
    assert message["To"] == "alice@example.test"
    assert message["Subject"] == "A question for you"
    assert message["Message-ID"] == f"<{KEY}@kb.example.test>"
    assert message["Auto-Submitted"] == "auto-generated"
    assert message["Date"] == format_datetime(T0)
    assert message["In-Reply-To"] is None and message["References"] is None
    assert not message.is_multipart()
    assert message.get_content_type() == "text/plain"
    assert message.get_content() == "Question 01J: Which branch deploys?\n"
    assert delivery == Delivery(ref=f"<{KEY}@kb.example.test>", conversation=None)
    assert (smtp.sessions, smtp.quits) == (1, 1)


def test_a_recipient_without_a_verified_address_is_unreachable_before_connecting(
    transport: EmailTransport, store: MemoryStore, smtp: FakeSmtp
) -> None:
    # Review Focus 4: p3 holds no notice address, and "nobody" is no stored person.
    for recipients in (["p3"], ["p1", "p3"], ["nobody"], []):
        with pytest.raises(RecipientUnreachable):
            transport.send(recipients, NOTE, key=KEY)
    # One mailbox held by two people, in any letter case, is neither's address.
    addressed(store, "p2", email="Alice@Example.test")
    with pytest.raises(RecipientUnreachable):
        transport.send(["p1"], NOTE, key=KEY)
    # A stored value that is no one plain address never reaches a header.
    for held in (
        "carol@example.test\r\nBcc: mallory@example.test",
        "Carol <carol@example.test>",
        ENCODED_WORD,
        "=?x?=@example.test",  # the parser keeps it; only the `=?` rule refuses it
        ".carol@example.test",
    ):
        stored_directly(store, "p3", Identities(notify_email=held))
        with pytest.raises(RecipientUnreachable):
            transport.send(["p3"], NOTE, key=KEY)
    assert (smtp.sessions, smtp.sent) == (0, [])


def test_a_thread_is_one_message_to_its_members_and_its_ruling_a_reply(
    transport: EmailTransport, store: MemoryStore, smtp: FakeSmtp
) -> None:
    addressed(store, "p3", email="carol@example.test")
    opened = transport.send(["p1", "p3"], NOTE, key=KEY)

    assert smtp.sent[0][1] == ["alice@example.test", "carol@example.test"]
    assert smtp.sent[0][2]["To"] == "alice@example.test, carol@example.test"
    assert opened.ref == f"<{KEY}@kb.example.test>"
    assert opened.conversation == opened.ref

    closed = transport.send(["p1", "p3"], NOTE, key=K2, conversation=opened.conversation)
    reply = smtp.sent[1][2]
    assert reply["In-Reply-To"] == opened.ref == reply["References"]
    assert closed.ref == f"<{K2}@kb.example.test>"
    assert closed.conversation == opened.conversation
    assert (smtp.sessions, smtp.quits) == (2, 2)


def test_smtp_refusals_map_to_the_two_errors(
    transport: EmailTransport, store: MemoryStore, smtp: FakeSmtp, caplog: pytest.LogCaptureFixture
) -> None:
    # Review Focus 5: unreachable only when the server refused every recipient.
    caplog.set_level(logging.DEBUG)
    smtp.failures = [smtplib.SMTPRecipientsRefused({"alice@example.test": (550, b"no such user")})]
    with pytest.raises(RecipientUnreachable) as unreachable:
        transport.send(["p1"], NOTE, key=KEY)
    assert not unmapped(unreachable.value)
    # A server without SMTPUTF8 for an address that needs it: nothing was sent.
    smtp.failures = [smtplib.SMTPNotSupportedError("secret-detail")]
    with pytest.raises(RecipientUnreachable) as unreachable:
        transport.send(["p1"], NOTE, key=KEY)
    assert str(unreachable.value) == "smtp:SMTPNotSupportedError"
    assert not unmapped(unreachable.value)

    errors: list[TransportError] = []
    send_failures: list[Exception] = [
        smtplib.SMTPServerDisconnected("secret-detail"),
        smtplib.SMTPDataError(451, b"secret-detail"),
        TimeoutError(),
    ]
    connect_failures: list[Exception] = [
        smtplib.SMTPAuthenticationError(535, b"secret-detail"),
        ConnectionRefusedError(),
    ]
    for failure in send_failures + connect_failures:
        if failure in send_failures:
            smtp.failures = [failure]
        else:
            smtp.connect_failures = [failure]
        with pytest.raises(TransportError) as raised:
            transport.send(["p1"], NOTE, key=KEY)
        assert type(raised.value) is not RecipientUnreachable
        assert not unmapped(raised.value)
        assert str(raised.value) == f"smtp:{type(failure).__name__}"
        errors.append(raised.value)
    assert smtp.sessions == smtp.quits == 5
    assert smtp.sent == []

    # A send the server accepted for some recipients reached them: a delivery.
    addressed(store, "p3", email="carol@example.test")
    smtp.refused = {"carol@example.test": (550, b"secret-detail")}
    delivery = transport.send(["p1", "p3"], NOTE, key=KEY)
    assert delivery.ref == f"<{KEY}@kb.example.test>"
    levels = [r.levelno for r in caplog.records if r.getMessage().startswith("email: ")]
    assert levels == [logging.WARNING]
    assert "email: 1 of 2 recipients refused" in caplog.messages

    told = (
        "secret-detail" in caplog.text
        or "carol@example.test" in caplog.text
        or any("secret-detail" in str(e) for e in errors)
    )
    assert not told


def test_a_failing_quit_is_ignored(transport: EmailTransport, smtp: FakeSmtp) -> None:
    def broken_quit() -> object:
        smtp.quits += 1
        raise smtplib.SMTPServerDisconnected("gone")

    smtp.quit = broken_quit  # type: ignore[method-assign]
    delivery = transport.send(["p1"], NOTE, key=KEY)
    assert delivery.ref == f"<{KEY}@kb.example.test>" and smtp.quits == 1


def test_a_header_cannot_be_injected(transport: EmailTransport, smtp: FakeSmtp) -> None:
    rendered = Rendered(
        title="Dispute 01J is ruled\r\nBcc: mallory@example.test", lines=["Ruling 01K"]
    )
    transport.send(["p1"], rendered, key=KEY)
    message = smtp.sent[0][2]
    assert message["Bcc"] is None
    assert "\n" not in message["Subject"] and "\r" not in message["Subject"]
    assert "mallory" not in message["To"]

    transport.send(["p1"], Rendered(title="x" * 500, lines=[]), key=K2)
    assert len(smtp.sent[1][2]["Subject"]) == 200

    # On the wire too: one To and one Subject line each, no Bcc, no break inside a value.
    for _, _, sent in smtp.sent:
        lines = wire_headers(sent)
        names = [line.split(b":", 1)[0].lower() for line in lines]
        assert names.count(b"to") == 1 and names.count(b"subject") == 1
        assert b"bcc" not in names
        broken = any(b"\r" in line or b"\n" in line for line in lines)
        assert not broken

    # A conversation or key that is no plain message id is refused before connecting.
    sessions = smtp.sessions
    for conversation in ("<a@b.test>\r\nBcc: mallory@example.test", "<a@b.test>\x00", "a@b.test"):
        with pytest.raises(TransportError):
            transport.send(["p1"], NOTE, key=KEY, conversation=conversation)
    for key in (f"{KEY}\r\nBcc: mallory@example.test", f"{KEY}@evil.test", f"{KEY}>"):
        with pytest.raises(TransportError):
            transport.send(["p1"], NOTE, key=key)
    assert smtp.sessions == sessions


def test_the_domain_is_one_host_name(config: EmailConfig, store: MemoryStore) -> None:
    for domain in (
        "",
        "localhost:8787",
        "user@kb.example.test",
        "kb example",
        "kb\r\n.test",
        "::1",
        "kb,example.test",
        'kb"example.test',
        "kb(x).test",
        "kb/x.test",
        "kb=?x.test",
        "-kb.example.test",
        "kb-.example.test",
        "kb..example.test",
        "kb.example.test.",
        "a" * 64 + ".test",
        ".".join(["a" * 63] * 4),
        "kb.exämple.test",
    ):
        with pytest.raises(ConfigError) as raised:
            EmailTransport(config, store, domain=domain)
        told = bool(domain) and domain in str(raised.value)
        assert not told
    for domain in ("localhost", "127.0.0.1", "kb-1.Example.test", ".".join(["a" * 63] * 3)):
        assert EmailTransport(config, store, domain=domain).domain == domain


def test_an_email_is_never_deleted(
    transport: EmailTransport, store: MemoryStore, smtp: FakeSmtp
) -> None:
    assert transport.delete("<x@kb.example.test>") is False
    assert smtp.sessions == 0

    question = make_question("Which branch deploys on Fridays?", asker=CAROL, status=Status.ACTIVE)
    store.insert([question], actor="seed")
    notice = notify(store, question, NoticeKind.QUESTION_ASSIGNED, "p1")
    enqueue_notices(store, now=T0, actor="t")
    report = deliver(store, transport, T0)
    [message] = store.list_messages(notice_id=notice.id)
    assert report.sent == [message.id]
    assert message.transport_ref == f"<{message.id}@kb.example.test>"
    assert "Which branch deploys on Fridays?" in smtp.sent[0][2].get_content()

    with store.batch():
        recall_for_item(store, question.core.id, now=T0, actor="t")
    recall_due(store, transport, now=T0, actor="t")

    recalled = store.get_message(message.id)
    assert recalled is not None
    assert recalled.state is MessageState.UNDELETABLE
    assert smtp.sessions == 1


def test_the_transports_repr_holds_no_password(config: EmailConfig, store: MemoryStore) -> None:
    transport = EmailTransport(config, store, domain="kb.example.test", password=PASSWORD)
    shown = PASSWORD in repr(transport) or PASSWORD in repr(vars(transport))
    assert not shown


class _Recorder:
    """Stands in for smtplib.SMTP or SMTP_SSL, appending each call to `calls`."""

    def __init__(self, kind: str, calls: list[Any], contexts: list[ssl.SSLContext]) -> None:
        self.kind, self.calls, self.contexts = kind, calls, contexts
        self.login_failure: Exception | None = None

    def open(
        self, host: str, port: int, *, timeout: int, context: ssl.SSLContext | None = None
    ) -> _Recorder:
        self.calls.append((self.kind, host, port, timeout))
        if context is not None:
            self.contexts.append(context)
        return self

    def starttls(self, *, context: ssl.SSLContext) -> object:
        self.calls.append("starttls")
        self.contexts.append(context)
        return (220, b"ready")

    def login(self, user: str, password: str) -> object:
        self.calls.append(("login", user, password))
        if self.login_failure is not None:
            raise self.login_failure
        return (235, b"ok")

    def close(self) -> None:
        self.calls.append("close")


def _session(config: EmailConfig, password: str | None) -> tuple[list[Any], list[ssl.SSLContext]]:
    calls: list[Any] = []
    contexts: list[ssl.SSLContext] = []
    smtp_session(
        config,
        password,
        smtp=_Recorder("SMTP", calls, contexts).open,
        smtp_ssl=_Recorder("SMTP_SSL", calls, contexts).open,
    )
    return calls, contexts


def _verified(contexts: list[ssl.SSLContext]) -> bool:
    return bool(contexts) and all(
        c.verify_mode is ssl.CERT_REQUIRED and c.check_hostname for c in contexts
    )


def test_smtp_session_secures_the_channel_before_it_logs_in(config: EmailConfig) -> None:
    calls, contexts = _session(config, PASSWORD)
    assert calls[:2] == [("SMTP", "smtp.example.test", 587, 10), "starttls"]
    logged_in = calls[2:] == [("login", "kb", PASSWORD)]
    assert logged_in
    assert _verified(contexts)

    tls = config.model_copy(update={"security": "tls", "port": 465})
    calls, contexts = _session(tls, PASSWORD)
    assert calls[:1] == [("SMTP_SSL", "smtp.example.test", 465, 10)]
    logged_in = calls[1:] == [("login", "kb", PASSWORD)]
    assert logged_in
    assert _verified(contexts)

    local = EmailConfig(host="localhost", port=25, security="none", sender="kb@example.test")
    assert _session(local, None) == ([("SMTP", "localhost", 25, 10)], [])

    anonymous = config.model_copy(update={"username": None})
    calls, _ = _session(anonymous, None)
    assert calls == [("SMTP", "smtp.example.test", 587, 10), "starttls"]


def test_smtp_session_refuses_a_login_it_cannot_secure_or_complete(config: EmailConfig) -> None:
    # A login with no password is refused before any connection.
    with pytest.raises(TransportError, match="^smtp:no_password$"):
        _session(config, None)

    # A config changed after it was checked still never logs in without TLS.
    plain = EmailConfig(host="localhost", port=25, security="none", sender="kb@example.test")
    plain.username = "kb"
    calls: list[Any] = []
    with pytest.raises(TransportError, match="^smtp:no_tls$"):
        smtp_session(plain, PASSWORD, smtp=_Recorder("SMTP", calls, []).open)
    assert calls == [("SMTP", "localhost", 25, 10), "close"]

    # A failed login closes the session it opened.
    recorder = _Recorder("SMTP", [], [])
    recorder.login_failure = smtplib.SMTPAuthenticationError(535, b"secret-detail")
    with pytest.raises(smtplib.SMTPAuthenticationError):
        smtp_session(config, PASSWORD, smtp=recorder.open)
    assert recorder.calls[-1] == "close"


def test_a_lone_surrogate_is_replaced_not_raised(transport: EmailTransport, smtp: FakeSmtp) -> None:
    # Ruling T9-1.
    rendered = Rendered(title="Dispute \ud800 ruled", lines=["Ruling \udfff 01K"])
    transport.send(["p1"], rendered, key=KEY)
    message = smtp.sent[0][2]
    assert message["Subject"] == "Dispute \ufffd ruled"
    assert message.get_content() == "Ruling \ufffd 01K\n"
    assert wire_headers(message)


def test_no_other_exception_leaves_send(
    transport: EmailTransport, smtp: FakeSmtp, caplog: pytest.LogCaptureFixture
) -> None:
    # Ruling T9-4: only RecipientUnreachable and TransportError leave the transport, each
    # carrying no other exception, so no password or text travels with it.
    caplog.set_level(logging.DEBUG)
    failures: list[tuple[str, Exception]] = [
        ("send", RuntimeError("secret-detail")),
        ("send", UnicodeEncodeError("ascii", "secret-detail", 0, 1, "secret-detail")),
        ("connect", RuntimeError("secret-detail")),
        ("connect", UnicodeEncodeError("ascii", "secret-detail", 0, 1, "secret-detail")),
    ]
    errors: list[TransportError] = []
    for where, failure in failures:
        if where == "send":
            smtp.failures = [failure]
        else:
            smtp.connect_failures = [failure]
        with pytest.raises(TransportError) as raised:
            transport.send(["p1"], NOTE, key=KEY)
        assert type(raised.value) is TransportError
        assert not unmapped(raised.value)
        assert str(raised.value) == f"email:{type(failure).__name__}"
        errors.append(raised.value)
    told = "secret-detail" in caplog.text or any("secret-detail" in f"{e!s} {e!r}" for e in errors)
    assert not told
    assert smtp.sessions == smtp.quits == 2


def test_a_recipient_id_given_twice_is_one_recipient(
    transport: EmailTransport, smtp: FakeSmtp
) -> None:
    delivery = transport.send(["p1", "p1"], NOTE, key=KEY)
    assert smtp.sent[0][1] == ["alice@example.test"]
    assert smtp.sent[0][2]["To"] == "alice@example.test"
    assert delivery.conversation is None


def test_a_password_that_is_not_ascii_is_refused_before_connecting(
    config: EmailConfig, store: MemoryStore, caplog: pytest.LogCaptureFixture
) -> None:
    # Review Important 2: smtplib would raise an error holding the password.
    caplog.set_level(logging.DEBUG)
    secret = "pw-synthétic"
    with pytest.raises(ConfigError) as built:
        EmailTransport(config, store, domain="kb.example.test", password=secret)
    calls: list[Any] = []
    with pytest.raises(TransportError) as started:
        smtp_session(config, secret, smtp=_Recorder("SMTP", calls, []).open)
    errors = [built.value, started.value]
    told = secret in caplog.text or any(
        secret in f"{e!s} {e!r} {e.__context__!r} {e.__cause__!r}" for e in errors
    )
    assert not told
    assert calls == []
    assert str(started.value) == "smtp:bad_password"
    assert not unmapped(started.value) and not unmapped(built.value)
