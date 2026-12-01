import pytest

from app.services.provider_simulator import simulate_provider_response


@pytest.mark.parametrize(
    ("outcome", "has_provider_reference"),
    [
        ("SUCCESS", True),
        ("FAILED", True),
        ("PENDING", True),
        ("TIMEOUT", False),
    ],
)
def test_simulator_echoes_attempt_reference_for_every_outcome(
    outcome,
    has_provider_reference,
):
    attempt_reference = "ATT-0123456789ABCDEF0123456789ABCDEF"

    response = simulate_provider_response(outcome, attempt_reference)

    assert response["attempt_reference"] == attempt_reference
    assert response["outcome"] == outcome
    assert bool(response["provider_reference"]) is has_provider_reference
