"""The review page: one HTML renderer for the server's page for source owners (`/review`) and
a member's local page. It does no I/O; each caller serves what it draws.

The page holds no script, no style and no external resource. Every value from an item, a
document or an argument is passed through `one_line_safe` and then escaped, so a claim that
plants markup or a line break shows as text on one line. A flagged item is marked before its
claim. Each form is a POST (a form without a method is a GET, which would put the csrf value
in the URL and reach no POST route), opens exactly as `<form method="post" action="...">`,
and is never inside another: a document's accept form closes before its items' reject forms
open. Every hidden field is written as `/enrol`'s page writes them, so one pattern reads
them. A `done` code shows only its text in `DONE_MESSAGES`; any other code shows nothing.
`accepted_code` names the code an accept's report answers, for every page that accepts.
`PAGE_CSP` is the policy every page it draws is served under.
"""

from __future__ import annotations

import html
from collections.abc import Sequence

from hivewise_core.ingest_context import WriteOutcome
from hivewise_core.privacy.pipeline import INJECTION_SUSPECT
from hivewise_core.review import AcceptReport, QueueDocument
from hivewise_core.sanitize import one_line_safe
from hivewise_core.schema import Item

# The Content-Security-Policy of every page this renderer draws, and of the server's other
# cookie-only pages (/enrol, /cli): they run nothing, load nothing, post only to their own
# origin and are never framed. Each front end builds its page headers from it.
PAGE_CSP = "default-src 'none'; form-action 'self'; frame-ancestors 'none'"

# The only text a `done` code can put on a page.
DONE_MESSAGES: dict[str, str] = {
    "accepted": "Accepted.",
    "rejected": "Rejected.",
    "refused": "The knowledge base refused these candidates and removed them from the queue.",
    "refused_tombstone": "A forgotten claim cannot be added again.",
    "skipped_flagged": (
        "Flagged candidates were skipped. Tick the box to accept them deliberately."
    ),
    "not_current": (
        "Opt-in no longer current. The source's owner must opt in again before its "
        "candidates are accepted."
    ),
    "not_found": "Nothing in your queue matched.",
    "stopped": "Writing stopped. Accept again later.",
    "opted_in": "The source is opted in.",
    "opted_out": "The source is opted out, and its candidates not yet written were discarded.",
    "changed": "The source changed. Read it again.",
    "dismissed": "Dismissed.",
}

EMPTY_QUEUE = "Nothing waits for your review."

_ACCEPTED = frozenset(
    {WriteOutcome.WRITTEN, WriteOutcome.MERGED, WriteOutcome.NOOP, WriteOutcome.QUEUED}
)
_REFUSED_OUTCOMES = frozenset({WriteOutcome.REJECTED, WriteOutcome.BLOCKED})


def accepted_code(report: AcceptReport) -> str:
    """The `done` code of an accept: `accepted` when anything was written or merged, else
    why not, the first that applies."""
    outcomes = [result.outcome for result in report.written]
    if any(outcome in _ACCEPTED for outcome in outcomes):
        return "accepted"
    refused = [result for result in report.written if result.outcome in _REFUSED_OUTCOMES]
    if refused:
        if all(result.reason == "tombstone" for result in refused):
            return "refused_tombstone"
        return "refused"
    if report.skipped_flagged:
        return "skipped_flagged"
    if report.not_current:
        return "not_current"
    if report.stopped is not None:
        return "stopped"
    return "not_found"


def safe(value: str) -> str:
    """`value` as one safe line, escaped for HTML text or a quoted attribute."""
    return html.escape(one_line_safe(value), quote=True)


def hidden_field(name: str, value: str) -> str:
    """A hidden form field, written exactly as `/enrol`'s page writes one; `name` is the
    caller's own fixed word."""
    return f'<input type="hidden" name="{name}" value="{safe(value)}">'


def form_open(action: str) -> str:
    """A form's opening tag: always a POST."""
    return f'<form method="post" action="{safe(action)}">'


def _item(item: Item, *, csrf: str, base: str) -> str:
    core = item.core
    suspect = "injection suspect: " if INJECTION_SUSPECT in item.flags else ""
    flags = ", ".join(item.flags) or "none"
    excerpts = [
        f"<p>excerpt: {safe(source.excerpt) if source.excerpt else 'none'}</p>"
        for source in core.sources
    ]
    topics = ", ".join(core.topics) or "none"
    return "\n".join(
        [
            "<li>",
            f"<p>{safe(core.id)} ({safe(core.kind.value)}): {suspect}{safe(core.claim)}</p>",
            f"<p>flags: {safe(flags)}</p>",
            f"<p>said by {safe(core.author.display_name)}</p>",
            *excerpts,
            f"<p>topics: {safe(topics)}</p>",
            f"<p>valid from: {safe(core.valid_from.date().isoformat())}</p>",
            form_open(f"{base}/reject"),
            hidden_field("item", core.id),
            hidden_field("csrf", csrf),
            '<p><button type="submit">Reject</button></p>',
            "</form>",
            "</li>",
        ]
    )


def _document(document: QueueDocument, *, csrf: str, base: str) -> str:
    counts = f"{len(document.items)} candidates, {len(document.flagged)} flagged"
    return "\n".join(
        [
            "<section>",
            f"<h2>{safe(document.source_type)} document {safe(document.key)}</h2>",
            f"<p>{safe(counts)}</p>",
            form_open(f"{base}/accept"),
            hidden_field("document", document.key),
            hidden_field("csrf", csrf),
            '<p><label><input type="checkbox" name="include_flagged"> '
            "Also accept injection-suspect candidates</label></p>",
            '<p><button type="submit">Accept document</button></p>',
            "</form>",
            "<ul>",
            *(_item(item, csrf=csrf, base=base) for item in document.items),
            "</ul>",
            "</section>",
        ]
    )


def render_review_page(
    documents: Sequence[QueueDocument],
    *,
    csrf: str,
    base: str,
    heading: str,
    done: str | None = None,
    sections: Sequence[str] = (),
) -> str:
    """One HTML document: `heading`, the text of a known `done` code, the queue (each
    document's accept form, then each item's reject form, posting to `base`), then
    `sections`, which are HTML their caller has already escaped."""
    title = safe(heading)
    parts = [
        "<!doctype html>",
        '<html lang="en">',
        f'<head><meta charset="utf-8"><title>{title}</title></head>',
        "<body>",
        f"<h1>{title}</h1>",
    ]
    message = DONE_MESSAGES.get(done) if done is not None else None
    if message is not None:
        parts.append(f"<p>{safe(message)}</p>")
    if not documents:
        parts.append(f"<p>{EMPTY_QUEUE}</p>")
    parts.extend(_document(document, csrf=csrf, base=base) for document in documents)
    parts.extend(sections)
    parts += ["</body>", "</html>", ""]
    return "\n".join(parts)
