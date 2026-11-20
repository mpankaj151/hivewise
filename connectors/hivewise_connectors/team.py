"""The team connectors, by the `connector` a `[[sources]]` table names: what `kb worker`
builds each team source from (spec Architecture: "`kb server` runs ingest, the team-source
harvester, auth, notifier, and serving")."""

from __future__ import annotations

from collections.abc import Callable

from hivewise_connectors.meetings import build_meetings
from hivewise_connectors.slack_channel import build_slack
from hivewise_core.config import SourceConfig
from hivewise_core.connectors import Connector

TEAM_CONNECTORS: dict[str, Callable[[SourceConfig], Connector]] = {
    "meetings": build_meetings,
    "slack": build_slack,
}
