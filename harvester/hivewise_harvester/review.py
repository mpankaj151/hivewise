"""The review queue, under its old name: at run time this module is `hivewise_core.review`
itself, so a test that patches a name here patches the one core's functions read.

The queue moved into core so the team server need not depend on the harvester. Package code
imports `hivewise_core.review` directly: mypy cannot see through the swap below.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hivewise_core.review import *  # noqa: F403
else:
    import sys

    from hivewise_core import review as _core

    sys.modules[__name__] = _core
