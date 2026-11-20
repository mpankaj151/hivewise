"""Bounds on the work one team document may cost (controller ruling RF3-1).

M4b masks names with one alternation of every name term, applied to every segment and every
speaker label, so a document's masking grows with its terms times its segments. A file or a
Slack day that names thousands of speakers would hold a worker tick for minutes, so a team
document past any bound here is refused whole: the parsers stop at the first segment or speaker
past one, and `run_team_document` refuses what reaches it past any.

Every reader reads a bound as `bounds.MAX_...` at call time, never `from ... import MAX_...`,
so a test's `monkeypatch.setattr(bounds, ...)` reaches it.
"""

from __future__ import annotations

from hivewise_core.errors import HivewiseError

MAX_SPEAKERS = 300
MAX_SEGMENTS = 5_000
MAX_NAME_TERMS = 1_000


class DocumentTooLarge(HivewiseError):
    """A team document past a bound. The message is a fixed reason, never a name or text:
    `"too many speakers"`, `"too many segments"` or `"too many name terms"` (the parsers and
    `run_team_document`), or `"too many threads"`, `"too many users"` or `"too many messages"`
    (the Slack day builder)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
