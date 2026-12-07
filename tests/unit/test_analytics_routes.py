from datetime import date, datetime
from decimal import Decimal
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from app.api.routes import analytics as analytics_routes
from app.main import app
from app.api.routes.analytics import (
    PaymentAnalyticsResponse,
    ReconciliationAnalyticsResponse,
    RefundAnalyticsResponse,
    Role3AnalyticsResponse,
    SettlementAnalyticsResponse,
)
from app.services.analytics_service import AnalyticsCurrencyError


def _empty_analytics():
    return {
        "payments": {
            "total_count": 0,
            "total_amount_by_currency": {},
            "counts_by_status": {
                "CREATED": 0,
                "PENDING": 0,
                "SUCCESS": 0,
                "FAILED": 0,
                "CANCELLED": 0,
            },
            "success_rate": Decimal("0.00"),
        },
        "refunds": {
            "total_count": 0,
            "total_amount_by_currency": {},
            "counts_by_status": {
                "REQUESTED": 0,
                "PROCESSING": 0,
                "SUCCESS": 0,
                "FAILED": 0,
            },
        },
        "settlements": {
            "total_count": 0,
            "gross_amount_by_currency": {},
            "net_amount_by_currency": {},
            "counts_by_status": {
                "CREATED": 0,
                "PROCESSING": 0,
                "SETTLED": 0,
                "FAILED": 0,
            },
        },
        "reconciliation": {
            "matched_runs": 0,
            "mismatched_runs": 0,
            "open_exceptions": 0,
        },
        "ledger": {},
    }


def test_analytics_get_routes_are_registered_with_date_parameters():
    paths = app.openapi()["paths"]
    expected_paths = {
        "/analytics/overview",
        "/analytics/payments",
        "/analytics/refunds",
        "/analytics/settlements",
        "/analytics/reconciliation",
        "/analytics/ledger",
    }

    assert expected_paths <= set(paths)
    for path in expected_paths:
        operation = paths[path]["get"]
        assert "post" not in paths[path]
        parameters = {
            parameter["name"]: parameter
            for parameter in operation["parameters"]
        }
        assert parameters["start_date"]["in"] == "query"
        assert parameters["end_date"]["in"] == "query"
        for name in ("start_date", "end_date"):
            schema = parameters[name]["schema"]
            date_schemas = schema.get("anyOf", [schema])
            assert any(item.get("format") == "date" for item in date_schemas)


def test_analytics_date_range_is_inclusive_and_converted_to_half_open():
    start_at, end_at = analytics_routes._get_date_range(
        start_date=date(2026, 1, 1),
        end_date=date(2026, 1, 31),
    )

    assert start_at == datetime(2026, 1, 1)
    assert end_at == datetime(2026, 2, 1)


def test_analytics_rejects_reversed_dates():
    with pytest.raises(HTTPException) as error:
        analytics_routes._get_date_range(
            start_date=date(2026, 2, 1),
            end_date=date(2026, 1, 31),
        )

    assert error.value.status_code == 422
    assert error.value.detail == "start_date must be on or before end_date"


def test_analytics_rejects_end_date_outside_datetime_range():
    with pytest.raises(HTTPException) as error:
        analytics_routes._get_date_range(
            start_date=None,
            end_date=date.max,
        )

    assert error.value.status_code == 422


def test_overview_returns_structured_empty_metrics(monkeypatch):
    db = Mock()
    service = Mock(return_value=_empty_analytics())
    monkeypatch.setattr(analytics_routes, "get_role3_analytics", service)

    response = analytics_routes.get_analytics_overview(
        db=db,
        date_range=(None, None),
    )

    assert Role3AnalyticsResponse.model_validate(response)
    assert response["payments"]["total_count"] == 0
    assert response["reconciliation"]["open_exceptions"] == 0
    service.assert_called_once_with(db, start_at=None, end_at=None)
    db.commit.assert_not_called()
    db.add.assert_not_called()


@pytest.mark.parametrize(
    ("endpoint", "section"),
    [
        (analytics_routes.get_payment_analytics, "payments"),
        (analytics_routes.get_refund_analytics, "refunds"),
        (analytics_routes.get_settlement_analytics, "settlements"),
        (analytics_routes.get_reconciliation_analytics, "reconciliation"),
        (analytics_routes.get_ledger_analytics, "ledger"),
    ],
)
def test_section_endpoints_reuse_analytics_service(
    monkeypatch,
    endpoint,
    section,
):
    db = Mock()
    analytics = _empty_analytics()
    service = Mock(return_value=analytics)
    monkeypatch.setattr(analytics_routes, "get_role3_analytics", service)
    date_range = (
        datetime(2026, 1, 1),
        datetime(2026, 2, 1),
    )

    response = endpoint(db=db, date_range=date_range)

    assert response == analytics[section]
    if section == "payments":
        assert PaymentAnalyticsResponse.model_validate(response)
    elif section == "refunds":
        assert RefundAnalyticsResponse.model_validate(response)
    elif section == "settlements":
        assert SettlementAnalyticsResponse.model_validate(response)
    elif section == "reconciliation":
        assert ReconciliationAnalyticsResponse.model_validate(response)
    service.assert_called_once_with(
        db,
        start_at=date_range[0],
        end_at=date_range[1],
    )
    db.commit.assert_not_called()
    db.add.assert_not_called()


def test_currency_error_maps_to_conflict(monkeypatch):
    db = Mock()
    service = Mock(side_effect=AnalyticsCurrencyError("currency mismatch"))
    monkeypatch.setattr(analytics_routes, "get_role3_analytics", service)

    with pytest.raises(HTTPException) as error:
        analytics_routes.get_analytics_overview(
            db=db,
            date_range=(None, None),
        )

    assert error.value.status_code == 409
    assert error.value.detail == "currency mismatch"
    db.commit.assert_not_called()
    db.add.assert_not_called()
