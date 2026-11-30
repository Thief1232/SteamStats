"""The API against the committed snapshot contracts/steam-service.openapi.json.

backend and games-service call this service; the snapshot is its API documentation, and
this test fails when the API changes without it. The logic lives in
contracts/openapi_contract.py, shared by every service. The frontend never calls this
service, so there is no frontend-fields check here.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "contracts"))
import openapi_contract as contract  # noqa: E402

from src.main import app  # noqa: E402

SERVICE = "steam-service"


@pytest.fixture(scope="module")
def spec():
    return app.openapi()


def test_openapi_snapshot_is_current(spec):
    message = contract.check_snapshot(SERVICE, spec)
    assert message is None, message
