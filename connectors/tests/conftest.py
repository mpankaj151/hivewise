from pathlib import Path

import pytest


@pytest.fixture
def fixtures() -> Path:
    """The synthetic files under ``connectors/tests/fixtures``."""
    return Path(__file__).parent / "fixtures"
