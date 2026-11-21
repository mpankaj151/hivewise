"""The email transport: a notice as one plain text email, a dispute thread as one email to
all its members and its ruling as a reply in it (spec Architecture > Notifier).

`deliver_due` has already decided who may receive what and rendered it through the
recipient's reader. This transport reaches exactly those people, at `email_address`: the
address the issuer verified at sign-in, while no other stored person holds the same mailbox.
Every header value is one safe line, so no item text can add a header or a recipient, and
the body is plain text, which has no markup to escape.

A send is one SMTP session: connect, one `send_message`, and `quit` whatever happened.
`RecipientUnreachable` is raised only when nothing can have been sent: before connecting for
a missing address, or when the server refused every recipient or cannot carry their
addresses (no SMTPUTF8). Every other failure, a timeout, a dropped connection or a refused
login among them, may follow a message that arrived or is worth another try, so it is a
plain `TransportError` the outbox retries. No other exception leaves `send` (ruling T9-4):
any other is a `TransportError` naming its type alone, and every error is raised outside
the handler that caught its cause, so it carries no other exception, and with it no
password or text. An email cannot be taken back, so `delete` always answers False, for the
erasure report.

The password is read by whoever builds the transport, from the variable `password_env`
names; it is held only inside the default `connect`, and never reaches a log, an exception
or a repr. It is sent only after TLS: `security = "none"` never logs in. A username or
password that is not ASCII, which SMTP's login cannot send, is refused before connecting.
"""

from __future__ import annotations

import contextlib
import logging
import re
import smtplib
import ssl
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime
from typing import Any, Protocol

from hivewise_core.config import EmailConfig
from hivewise_core.errors import ConfigError, RecipientUnreachable, TransportError
from hivewise_core.identities import email_address, header_address
from hivewise_core.notifier import Delivery, Rendered
from hivewise_core.sanitize import one_line_safe
from hivewise_core.store import Store

logger = logging.getLogger(__name__)

# The longest Subject sent; a longer title is cut.
SUBJECT_LIMIT = 200
# One message id in angle brackets: one `@`, and no bracket, space or second `@` on either
# side. Used with `fullmatch`.
_MESSAGE_ID = r"<[^<>@\s]+@[^<>@\s]+>"
# A lone surrogate, which no encoding can write: replaced with U+FFFD (ruling T9-1).
_SURROGATE = re.compile("[\ud800-\udfff]")
# A host name: at most 253 characters, in labels of 1 to 63 ASCII letters, digits and
# hyphens, none starting or ending with a hyphen.
HOST_NAME_MAX = 253
LABEL_MAX = 63


class SmtpSession(Protocol):
    """The part of `smtplib.SMTP` the transport uses."""

    def send_message(
        self,
        msg: EmailMessage,
        from_addr: str | None = None,
        to_addrs: Sequence[str] | None = None,
    ) -> dict[str, tuple[int, bytes]]: ...

    def quit(self) -> object: ...


def smtp_session(
    config: EmailConfig,
    password: str | None,
    *,
    smtp: Callable[..., Any] = smtplib.SMTP,
    smtp_ssl: Callable[..., Any] = smtplib.SMTP_SSL,
) -> SmtpSession:
    """A session with `config`'s server, its channel encrypted as `security` says before any
    login: `tls` connects over TLS, `starttls` upgrades the plain connection first (smtplib
    refuses when the server does not offer it), and `none` stays plain and never logs in.
    Each TLS context verifies the server's certificate and host name. With a `username` it
    logs in with `password`. Before any connection: TransportError("smtp:no_password") when
    there is none, and "smtp:bad_username" or "smtp:bad_password" when either is not
    ASCII. A session whose upgrade or login fails is closed before the error is raised
    again."""
    if config.username is not None:
        if password is None:
            raise TransportError("smtp:no_password")
        if not config.username.isascii():
            raise TransportError("smtp:bad_username")
        if not password.isascii():
            raise TransportError("smtp:bad_password")
    if config.security == "tls":
        session = smtp_ssl(
            config.host,
            config.port,
            timeout=config.timeout_seconds,
            context=ssl.create_default_context(),
        )
    else:
        session = smtp(config.host, config.port, timeout=config.timeout_seconds)
    try:
        if config.security == "starttls":
            session.starttls(context=ssl.create_default_context())
        if config.username is not None:
            if config.security == "none":
                # The config refuses this; a config changed after its check still never
                # sends a password in the clear.
                raise TransportError("smtp:no_tls")
            session.login(config.username, password)
    except BaseException:
        with contextlib.suppress(Exception):
            session.close()
        raise
    return session  # type: ignore[no-any-return]


def _one_line(value: str) -> bool:
    """Whether `value` is a header value as it stands: not empty, and unchanged by being
    made one safe line, so it holds no line break, control or format character."""
    return bool(value) and one_line_safe(value) == value


def _message_id(value: str) -> bool:
    return _one_line(value) and re.fullmatch(_MESSAGE_ID, value) is not None


def _host_name(value: str) -> bool:
    """Whether `value` is one host name: labels of ASCII letters, digits and hyphens."""
    if not 1 <= len(value) <= HOST_NAME_MAX:
        return False
    return all(
        1 <= len(label) <= LABEL_MAX
        and label.isascii()
        and all(c.isalnum() or c == "-" for c in label)
        and not label.startswith("-")
        and not label.endswith("-")
        for label in value.split(".")
    )


def _writable(text: str) -> str:
    """`text` with each lone surrogate replaced by U+FFFD, so it can be encoded."""
    return _SURROGATE.sub("�", text)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class EmailTransport:
    """Sends through one mail server to the verified notice addresses of stored persons.

    `domain` is the right side of every `Message-ID`: one host name, so ConfigError("email
    domain is not a host name") for anything else, a port, user info or a space among them.
    `connect` opens one session per send; by default `smtp_session(config, password)`.
    ConfigError("smtp:bad_password") for a password that is not ASCII.
    """

    name = "email"

    def __init__(
        self,
        config: EmailConfig,
        store: Store,
        *,
        domain: str,
        password: str | None = None,
        connect: Callable[[], SmtpSession] | None = None,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if not _host_name(domain):
            raise ConfigError("email domain is not a host name")
        if password is not None and not password.isascii():
            raise ConfigError("smtp:bad_password")
        self.config = config
        self.store = store
        self.domain = domain
        self.clock = clock
        if connect is None:
            # A closure, never a partial: a partial's repr would show the password.
            def connect() -> SmtpSession:
                return smtp_session(config, password)

        self.connect = connect

    def _addresses(self, recipients: Sequence[str]) -> list[str]:
        """Each recipient's notice address as stored now, in order, from one read of the
        stored persons; RecipientUnreachable when there are none, or any has none or holds
        a value a header would not carry as it is (`header_address`)."""
        if not recipients:
            raise RecipientUnreachable("email:recipients")
        persons = self.store.list_persons()
        addresses: list[str] = []
        for person_id in recipients:
            person = self.store.get_person(person_id)
            address = None if person is None else email_address(person, persons)
            if address is None or not header_address(address):
                raise RecipientUnreachable("email:no_address")
            addresses.append(address)
        return addresses

    def _message(
        self,
        addresses: Sequence[str],
        rendered: Rendered,
        *,
        message_id: str,
        conversation: str | None,
    ) -> EmailMessage:
        message = EmailMessage()
        message["From"] = self.config.sender
        message["To"] = ", ".join(addresses)
        message["Subject"] = one_line_safe(_writable(rendered.title), limit=SUBJECT_LIMIT)
        message["Date"] = format_datetime(self.clock())
        message["Message-ID"] = message_id
        message["Auto-Submitted"] = "auto-generated"
        if conversation is not None:
            message["In-Reply-To"] = conversation
            message["References"] = conversation
        message.set_content(_writable("\n".join(rendered.lines) + "\n"))
        return message

    def _open(self) -> SmtpSession:
        """A session from `connect`; any OSError is TransportError("smtp:<Type>")."""
        failed = ""
        try:
            return self.connect()
        except OSError as exc:
            failed = type(exc).__name__
        raise TransportError(f"smtp:{failed}")

    def _deliver(
        self, session: SmtpSession, message: EmailMessage, addresses: list[str]
    ) -> dict[str, tuple[int, bytes]]:
        """`send_message` on the session, then `quit` whatever happened, its failure
        ignored; the recipients refused. Every recipient refused, or an address the server
        cannot carry (no SMTPUTF8), is RecipientUnreachable: nothing was sent. Any other
        OSError is TransportError("smtp:<Type>")."""
        failed, unreachable = "", False
        try:
            return session.send_message(message, from_addr=self.config.sender, to_addrs=addresses)
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPNotSupportedError) as exc:
            failed, unreachable = type(exc).__name__, True
        except OSError as exc:
            failed = type(exc).__name__
        finally:
            # The send is settled either way: a failing quit changes nothing.
            with contextlib.suppress(Exception):
                session.quit()
        # Raised outside the handler, so it carries no other exception (ruling T9-4).
        if unreachable:
            raise RecipientUnreachable(f"smtp:{failed}")
        raise TransportError(f"smtp:{failed}")

    def send(
        self,
        recipients: Sequence[str],
        rendered: Rendered,
        *,
        key: str,
        conversation: str | None = None,
    ) -> Delivery:
        """One email to the recipients' addresses, its ref its `Message-ID`, `<key@domain>`.
        A recipient id given twice is one recipient. A message to more than one recipient
        opens a thread, its conversation that id; with a `conversation`, the email is a
        reply in that thread. A key or conversation that is not one plain message id is a
        TransportError("email:bad_header"), before any connection. Any other exception than
        these two is TransportError("email:<Type>"), carrying no other exception."""
        failed = ""
        try:
            return self._send(recipients, rendered, key=key, conversation=conversation)
        except TransportError:
            raise
        except Exception as exc:
            failed = type(exc).__name__
        # Raised outside the handler, so it carries no other exception (ruling T9-4).
        raise TransportError(f"email:{failed}")

    def _send(
        self,
        recipients: Sequence[str],
        rendered: Rendered,
        *,
        key: str,
        conversation: str | None,
    ) -> Delivery:
        unique = list(dict.fromkeys(recipients))
        addresses = self._addresses(unique)
        message_id = f"<{key}@{self.domain}>"
        if not _message_id(message_id) or (
            conversation is not None and not _message_id(conversation)
        ):
            raise TransportError("email:bad_header")
        message = self._message(
            addresses, rendered, message_id=message_id, conversation=conversation
        )
        refused = self._deliver(self._open(), message, addresses)
        if refused:
            # The others were reached, so this is a delivery. No address is logged.
            logger.warning("email: %d of %d recipients refused", len(refused), len(addresses))
        if conversation is None and len(unique) > 1:
            conversation = message_id
        return Delivery(ref=message_id, conversation=conversation)

    def delete(self, ref: str) -> bool:
        """False, always, with no connection: an email cannot be taken back once sent."""
        return False
