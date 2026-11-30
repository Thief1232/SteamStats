"""The API against the committed snapshot and against what the frontend reads.

The logic lives in contracts/openapi_contract.py, shared by both services.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "contracts"))
import openapi_contract as contract  # noqa: E402

from src.main import app  # noqa: E402

SERVICE = "games-service"


@pytest.fixture(scope="module")
def spec():
    return app.openapi()


def test_openapi_snapshot_is_current(spec):
    message = contract.check_snapshot(SERVICE, spec)
    assert message is None, message


def test_frontend_reads_only_what_the_api_returns(spec):
    problems = contract.check_service(SERVICE, spec)
    assert not problems, "the frontend reads something the API does not provide:\n  - " + "\n  - ".join(problems)
