"""Device key enrolment through the signed-in browser: GET and POST /enrol, and the key
status a device polls, GET /v1/keys/{key_id}/status.

`kb enrol` prints a link naming the device's public key, its label and the person it is to
be enrolled for. That person opens it signed in, sees the label and the first 12 of the key
id's 16 characters, types the last 4 their terminal printed, and confirms; the server enrols
the key for them. Nothing secret travels. The page never shows the 4 characters it asks for,
not even inside the link's label, so a link someone else sends names the sender's own key,
whose last 4 characters only the sender's terminal printed.

A bearer is not a sign-in: both /enrol routes read the session cookie alone, and refuse a
request carrying an Authorization header without reading the cookie. Each refusal they
answer (that 401, every 400 and 409, and the 413 for a form past MAX_BODY_BYTES) is first
audited `refused_enrol` with ids only, outside any batch.
"""

from __future__ import annotations

import html
import re
import unicodedata
from datetime import timedelta
from urllib.parse import parse_qs, urlencode

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from hivewise_core.errors import StoreError
from hivewise_core.ingest_context import audit
from hivewise_core.keys import KEY_ID_PATTERN, key_id_for, public_key_from_text
from hivewise_core.records import KeyRecord, Person
from hivewise_core.sanitize import one_line_safe
from hivewise_server.context import ServerContext
from hivewise_server.errors import BodyInvalid, BodyTooLarge
from hivewise_server.handlers import holds_nul, refuse_nul
from hivewise_server.principals import Unauthenticated, session_person
from hivewise_server.routes import RouteSpec, ctx_of, read_body
from hivewise_server.routes.auth import enrol_command
from hivewise_server.routes.keys import KEYS_API_TEXT
from hivewise_server.session import seal, unseal

# How long the enrol page's form may wait for its Confirm.
ENROL_TTL = timedelta(minutes=10)
# A device label is one safe line of at most this many characters, as a token label is.
LABEL_LIMIT = 64
# How much of the key id the page shows: never the last 4 characters it asks for.
SHOWN = 12
# The pages run nothing, load nothing, post only here and are never framed.
_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; form-action 'self'; frame-ancestors 'none'"
}
# The fields the link names, and those the form posts beside them.
_LINK_FIELDS = ("key", "label", "person_id")
_FORM_FIELDS = (*_LINK_FIELDS, "csrf", "confirm")
# Characters a label may use to pass for the hex digits a person would type for them, after
# NFKC has folded fullwidth, mathematical, superscript and circled forms: Cyrillic and Greek
# letters drawn alike, and the O and I or l read as 0 and 1.
_HEX_LOOKALIKES = str.maketrans(
    {
        "А": "a",  # Cyrillic A
        "а": "a",  # Cyrillic a
        "Α": "a",  # Greek Alpha
        "α": "a",  # Greek alpha
        "ɑ": "a",  # Latin alpha
        "В": "b",  # Cyrillic Ve
        "Β": "b",  # Greek Beta
        "Ь": "b",  # Cyrillic soft sign
        "ь": "b",
        "С": "c",  # Cyrillic Es
        "с": "c",
        "Ϲ": "c",  # Greek lunate sigma
        "ϲ": "c",
        "ԁ": "d",  # Cyrillic komi de
        "Е": "e",  # Cyrillic Ie
        "е": "e",
        "Ε": "e",  # Greek Epsilon
        "З": "3",  # Cyrillic Ze
        "з": "3",
        "О": "0",  # Cyrillic O
        "о": "0",
        "Ο": "0",  # Greek Omicron
        "ο": "0",
        "O": "0",
        "o": "0",
        "І": "1",  # Cyrillic I
        "і": "1",
        "I": "1",
        "i": "1",
        "l": "1",
    }
)

_ENROL_PAGE = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Enrol a device key</title></head>
<body>
<h1>Enrol a device key</h1>
<p>Signed in as {name}, person id {person_id}.</p>
<p>Device: {label}</p>
<p>Key id, its first 12 characters: {shown}</p>
<p>The line that makes this device's approvals and pushed items name you:</p>
<pre>{command}</pre>
<p>Compare the key id kb enrol printed in your terminal, and confirm only if your terminal \
printed a key starting {shown}.</p>
<form method="post" action="/enrol">
<input type="hidden" name="key" value="{key}">
<input type="hidden" name="label" value="{label}">
<input type="hidden" name="person_id" value="{person_id}">
<input type="hidden" name="csrf" value="{csrf}">
<p><label>The last 4 characters of the key id kb enrol printed:
<input type="text" name="confirm" autocomplete="off" required></label></p>
<p><button type="submit">Confirm</button></p>
</form>
</body>
</html>
"""

_ENROLLED_PAGE = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Device key enrolled</title></head>
<body>
<p>enrolled {key_id} for {name}; you can close this page</p>
</body>
</html>
"""


def _escape(text: str) -> str:
    return html.escape(text, quote=True)


def _shows_last_four(label: str, key_id: str) -> bool:
    """Whether the label could show the key id's last 4 characters, which the page asks for
    and must never show: the link's label is anyone's text, so "code 3F9A" in it would let
    the signed-in person confirm a key without its terminal. Its letters and digits, folded
    as a person reads them and lower-cased, with every other character dropped (so "3-F-9-A"
    counts too), must not hold them."""
    folded = unicodedata.normalize("NFKC", label).translate(_HEX_LOOKALIKES).lower()
    letters = "".join(char for char in folded if char.isalnum())
    return key_id[-4:].lower() in letters


def _key_id(key: str) -> str | None:
    """The key id of an Ed25519 public key's text, parsed once; None for any other text."""
    try:
        public_key_from_text(key)
    except ValueError:
        return None
    return key_id_for(key)


def _refused(
    ctx: ServerContext, actor: str, key_id: str | None, error: str, *, status: int = 400
) -> JSONResponse:
    """Audit `refused_enrol` on the key id, outside any batch, then answer `{"error":
    error}`."""
    audit(
        ctx.store,
        action="refused_enrol",
        item_id=None,
        related_id=key_id,
        actor=actor,
        now=ctx.clock(),
    )
    return JSONResponse({"error": error}, status_code=status)


def _bearer_refused(ctx: ServerContext, request: Request, key_id: str | None) -> Response | None:
    """The 401 for a request carrying an Authorization header, which never falls back to the
    cookie; None for any other request."""
    if "authorization" not in request.headers:
        return None
    return _refused(ctx, "anonymous", key_id, "unauthenticated", status=401)


async def _form(request: Request) -> dict[str, str]:
    """The posted form's fields, "" for one not posted and the last value of one posted twice
    (as the query's are read): the browser posts the form URL-encoded, and a body that is not
    UTF-8 posts nothing. A body past MAX_BODY_BYTES is BodyTooLarge, unread (`read_body`)."""
    try:
        text = (await read_body(request)).decode("utf-8")
    except UnicodeDecodeError:
        text = ""
    posted = parse_qs(text, keep_blank_values=True)
    return {name: posted.get(name, [""])[-1] for name in _FORM_FIELDS}


def _page(ctx: ServerContext, person: Person, key: str, key_id: str, label: str) -> str:
    """The enrol page for the signed-in person, every value escaped."""
    csrf = seal(
        {"person_id": person.person_id, "key": key},
        secret=ctx.session_secret,
        now=ctx.clock(),
        ttl=ENROL_TTL,
        purpose="enrol",
    )
    values = {
        "name": person.display_name,
        "person_id": person.person_id,
        "label": one_line_safe(label, limit=LABEL_LIMIT),
        "shown": key_id[:SHOWN],
        "command": enrol_command(ctx, person),
        "key": key,
        "csrf": csrf,
    }
    return _ENROL_PAGE.format(**{name: _escape(value) for name, value in values.items()})


async def enrol_page(request: Request) -> Response:
    """GET /enrol?key=&label=&person_id=: the page on which the signed-in person confirms the
    key, once they are signed in.

    Without a session it sends the browser to sign in and come back. A session of a person
    other than the link names (an absent one included) is `person_mismatch`, with no form:
    the key is never enrolled for whoever else opens the link. A key that is not an Ed25519
    public key, and text holding U+0000, are `ValueError`; a label that could show the key
    id's last 4 characters is `label_shows_key_id`.
    """
    ctx = ctx_of(request)
    key, label, person_id = (request.query_params.get(name, "") for name in _LINK_FIELDS)
    key_id = _key_id(key)
    refused = _bearer_refused(ctx, request, key_id)
    if refused is not None:
        return refused
    person = session_person(request, ctx)
    if person is None:
        here = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse("/auth/login?" + urlencode({"next": here}), status_code=302)
    actor = person.person_id
    if holds_nul((key, label, person_id)):
        return _refused(ctx, actor, key_id, "ValueError")
    if person_id != person.person_id:
        return _refused(ctx, actor, key_id, "person_mismatch")
    if key_id is None:
        return _refused(ctx, actor, None, "ValueError")
    if _shows_last_four(label, key_id):
        return _refused(ctx, actor, key_id, "label_shows_key_id")
    return HTMLResponse(_page(ctx, person, key, key_id, label), headers=_HEADERS)


async def enrol_key(request: Request) -> Response:
    """POST /enrol, the page's form: enrol the key for the signed-in person.

    The session is read through `session_person`, so a post from another origin is refused
    `csrf` (403) as any cookie write is. Then, in order: text holding U+0000 is `ValueError`;
    a `csrf` field that is not an unexpired enrol value sealed for this person and this key
    is `csrf`; a `person_id` field naming anyone else is `person_mismatch`; a key that is not
    an Ed25519 public key is `ValueError`; a label that could show the key id's last 4
    characters is `label_shows_key_id`; and a `confirm` that is not those characters
    (stripped, any case) is `key_id_mismatch`. Each writes nothing but its audit
    row. A key id enrolled for another person is 409 `StoreError`; the same person posting
    again is an upsert that changes nothing they confirmed.
    """
    ctx = ctx_of(request)
    bearer = "authorization" in request.headers
    # Before the body's await: session_person's own refusal audit runs here.
    person = None if bearer else session_person(request, ctx)
    try:
        form = await _form(request)
    except BodyTooLarge:
        actor = "anonymous" if person is None else person.person_id
        return _refused(ctx, actor, None, "body_too_large", status=413)
    key, key_id = form["key"], _key_id(form["key"])
    refused = _bearer_refused(ctx, request, key_id)
    if refused is not None:
        return refused
    if person is None:
        raise Unauthenticated()
    actor = person.person_id
    if holds_nul(form.values()):
        return _refused(ctx, actor, key_id, "ValueError")
    sealed = unseal(form["csrf"], secret=ctx.session_secret, now=ctx.clock(), purpose="enrol")
    if sealed is None or (sealed.get("person_id"), sealed.get("key")) != (actor, key):
        return _refused(ctx, actor, key_id, "csrf")
    if form["person_id"] != actor:
        return _refused(ctx, actor, key_id, "person_mismatch")
    if key_id is None:
        return _refused(ctx, actor, None, "ValueError")
    if _shows_last_four(form["label"], key_id):
        return _refused(ctx, actor, key_id, "label_shows_key_id")
    if form["confirm"].strip().upper() != key_id[-4:].upper():
        return _refused(ctx, actor, key_id, "key_id_mismatch")
    record = KeyRecord(
        key_id=key_id,
        person_id=actor,
        device_label=one_line_safe(form["label"], limit=LABEL_LIMIT),
        public_key=key,
        enrolled_at=ctx.clock(),
    )
    try:
        ctx.store.put_key(record, actor=actor)  # audited by put_key itself
    except StoreError:  # the key id is enrolled for another person
        return _refused(ctx, actor, key_id, "StoreError", status=409)
    page = _ENROLLED_PAGE.format(key_id=_escape(key_id), name=_escape(person.display_name))
    return HTMLResponse(page, headers=_HEADERS)


async def key_status(request: Request) -> Response:
    """GET /v1/keys/{key_id}/status?person_id=P: `{"enrolled": bool, "revoked": bool}`.

    `enrolled` only when the key is stored for P, and `revoked` only when it is enrolled and
    revoked, so nothing is confirmed for a pair the caller cannot name. No authentication: a
    key id is a hash of a public key the device itself published. A missing `person_id` is
    400 `ValidationError`.
    """
    ctx = ctx_of(request)
    key_id = request.path_params["key_id"]
    person_id = request.query_params.get("person_id")
    if person_id is None:
        raise BodyInvalid()
    refuse_nul(KEYS_API_TEXT, (key_id, person_id))
    # An id of another shape is no key's, and its text never reaches the store.
    record = ctx.store.get_key(key_id) if re.fullmatch(KEY_ID_PATTERN, key_id) else None
    if record is None or record.person_id != person_id:
        return JSONResponse({"enrolled": False, "revoked": False})
    return JSONResponse({"enrolled": True, "revoked": record.revoked_at is not None})


ROUTES: list[RouteSpec] = [
    ("/enrol", ["GET"], enrol_page),
    ("/enrol", ["POST"], enrol_key),
    ("/v1/keys/{key_id}/status", ["GET"], key_status),
]
