from datetime import datetime

import pytest

from app.services.synthetic_payment_history import (
    generate_synthetic_payment_history,
    _target_months,
)


def test_target_months_include_current_month_across_year_boundary():
    assert _target_months(3, datetime(2026, 1, 8)) == [
        (2025, 11),
        (2025, 12),
        (2026, 1),
    ]


@pytest.mark.parametrize(
    ("months", "payments_per_month", "message"),
    [
        (0, 24, "months must"),
        (25, 24, "months must"),
        (6, 0, "payments_per_month must"),
        (6, 501, "payments_per_month must"),
    ],
)
def test_history_rejects_out_of_range_volume_before_database_access(
    months,
    payments_per_month,
    message,
):
    with pytest.raises(ValueError, match=message):
        generate_synthetic_payment_history(
            None,
            months=months,
            payments_per_month=payments_per_month,
        )
