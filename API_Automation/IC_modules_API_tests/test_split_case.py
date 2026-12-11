"""Split Case API and persisted-state tests."""

import pytest

from ic_modules_api_support import (
    SPLIT_SCENARIOS,
    pytest,
    split_runner,
)

pytestmark = pytest.mark.usefixtures("capture_swagger_http")


@pytest.mark.parametrize("scenario_id", SPLIT_SCENARIOS)
def test_SPLIT_case(scenario_id, split_runner):
    """Compare PHP/C# split effects using fresh configured equivalent cases."""
    split_runner.run()
