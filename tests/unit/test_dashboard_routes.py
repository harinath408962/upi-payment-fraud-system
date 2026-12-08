import asyncio
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.core.config import settings
from app.core.dashboard_auth import (
    DASHBOARD_SESSION_COOKIE,
    create_dashboard_session_token,
)
from app.api.routes import analytics as analytics_routes
from app.db.session import get_db
from app.main import app


_STATIC_DIRECTORY = Path(__file__).resolve().parents[2] / "backend" / "app" / "static"


@pytest.fixture(autouse=True)
def dashboard_auth_enabled_by_default(monkeypatch):
    monkeypatch.setattr(settings, "DASHBOARD_AUTH_ENABLED", True)


def _get(path, headers=()):
    messages = []
    request_sent = False
    response_finished = asyncio.Event()

    async def receive():
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {
                "type": "http.request",
                "body": b"",
                "more_body": False,
            }
        await response_finished.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        messages.append(message)
        if (
            message["type"] == "http.response.body"
            and not message.get("more_body", False)
        ):
            response_finished.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": list(headers),
        "extensions": {},
        "server": ("testserver", 80),
        "client": ("testclient", 123),
        "root_path": "",
    }
    asyncio.run(app(scope, receive, send))
    response_start = next(
        message for message in messages
        if message["type"] == "http.response.start"
    )
    response_body = b"".join(
        message.get("body", b"")
        for message in messages
        if message["type"] == "http.response.body"
    )
    return response_start, response_body


@pytest.fixture
def authenticated_dashboard_headers(monkeypatch):
    username = "dashboard-operator"
    secret = "test-dashboard-session-secret-32-bytes"
    monkeypatch.setattr(settings, "DASHBOARD_USERNAME", username)
    monkeypatch.setattr(settings, "DASHBOARD_SESSION_SECRET", secret)
    token = create_dashboard_session_token(username, secret)
    return [
        (
            b"cookie",
            f"{DASHBOARD_SESSION_COOKIE}={token}".encode("ascii"),
        )
    ]


def test_dashboard_auth_configuration_defaults_to_enabled():
    from app.core.config import Settings

    assert Settings.model_fields["DASHBOARD_AUTH_ENABLED"].default is True


def test_signin_route_is_available_without_a_session():
    response, body = _get("/signin")

    assert response["status"] == 200
    assert b"Welcome back" in body
    assert b'id="signin-username"' in body
    assert b'id="signin-password"' in body
    assert b'id="toggle-password"' in body
    assert b'id="signin-button"' in body
    assert b'href="/static/dashboard.css?v=3"' in body
    assert b'src="/static/signin.js?v=2"' in body


def test_browser_root_serves_landing_page_while_api_root_remains_json():
    browser_response, browser_body = _get(
        "/",
        headers=[(b"accept", b"text/html")],
    )
    api_response, api_body = _get("/")

    assert browser_response["status"] == 200
    assert b"Every payment." in browser_body
    assert b'href="/signin"' in browser_body
    assert api_response["status"] == 200
    assert b'"status":"running"' in api_body


def test_landing_page_is_available_from_root_in_demo_mode(monkeypatch):
    monkeypatch.setattr(settings, "DASHBOARD_AUTH_ENABLED", False)

    response, body = _get("/", headers=[(b"accept", b"text/html")])

    assert response["status"] == 200
    assert b"Payment control room" in body
    assert b"synthetic data" in body.lower()


def test_checkout_page_is_available_only_in_debug_mode(monkeypatch):
    monkeypatch.setattr(settings, "DEBUG", True)

    response, body = _get("/checkout")

    assert response["status"] == 200
    assert b"NO MONEY MOVES" in body
    assert b'id="checkout-form"' in body
    assert b'src="/static/checkout.js?v=1"' in body
    assert b"Do not enter real payment credentials" in body

    monkeypatch.setattr(settings, "DEBUG", False)
    disabled_response, _disabled_body = _get("/checkout")
    assert disabled_response["status"] == 404


def test_demo_checkout_options_return_active_merchants_and_methods(monkeypatch):
    monkeypatch.setattr(settings, "DEBUG", True)
    merchant = SimpleNamespace(merchant_id=7, merchant_name="Demo Store")
    customer = SimpleNamespace(customer_id=8, customer_name="Demo Payer")
    payment_method = SimpleNamespace(
        payment_method_id=9,
        method_type="UPI",
        display_identifier="demo@upi",
    )
    merchant_result = Mock()
    merchant_result.scalars.return_value.all.return_value = [merchant]
    customer_method_result = Mock()
    customer_method_result.all.return_value = [(customer, payment_method)]
    db = Mock()
    db.execute.side_effect = [merchant_result, customer_method_result]
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)

    response, body = _get("/payments/demo/options")

    assert response["status"] == 200
    assert b'"merchant_id":7' in body
    assert b'"customer_id":8' in body
    assert b'"payment_method_id":9' in body
    assert b'"display_identifier":"demo@upi"' in body


def test_demo_checkout_options_are_disabled_outside_debug_mode(monkeypatch):
    monkeypatch.setattr(settings, "DEBUG", False)

    response, body = _get("/payments/demo/options")

    assert response["status"] == 404
    assert b"local payment simulator is disabled" in body


def test_dashboard_route_redirects_without_a_session():
    response, _body = _get("/dashboard")

    assert response["status"] == 303
    assert dict(response["headers"])[b"location"] == b"/signin?next=%2Fdashboard"


def test_demo_mode_serves_dashboard_directly_from_dashboard(monkeypatch):
    monkeypatch.setattr(settings, "DASHBOARD_AUTH_ENABLED", False)

    dashboard_response, dashboard_body = _get("/dashboard")

    assert dashboard_response["status"] == 200
    assert b'<meta name="dashboard-auth-enabled" content="false">' in dashboard_body
    assert b'title>Payment analytics' in dashboard_body


def test_demo_mode_signin_route_sends_operator_to_dashboard(monkeypatch):
    monkeypatch.setattr(settings, "DASHBOARD_AUTH_ENABLED", False)

    response, _body = _get("/signin")

    assert response["status"] == 303
    assert dict(response["headers"])[b"location"] == b"/dashboard"


def test_analytics_api_rejects_requests_without_a_dashboard_session():
    response, body = _get("/analytics/overview")

    assert response["status"] == 401
    assert b"Sign in to access payment analytics" in body


def test_demo_mode_analytics_api_returns_real_service_data_without_session(
    monkeypatch,
):
    monkeypatch.setattr(settings, "DASHBOARD_AUTH_ENABLED", False)
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: Mock())
    monkeypatch.setattr(
        analytics_routes,
        "get_role3_analytics",
        lambda _db, **_kwargs: {
            "payments": {
                "total_count": 7,
                "total_amount_by_currency": {"INR": Decimal("125.00")},
                "counts_by_status": {"SUCCESS": 7},
                "success_rate": Decimal("100.00"),
            }
        },
    )

    response, body = _get("/analytics/payments")

    assert response["status"] == 200
    assert b'"total_count":7' in body
    assert b'"INR":"125.00"' in body


def test_analytics_api_accepts_a_valid_dashboard_session(
    authenticated_dashboard_headers,
    monkeypatch,
):
    empty_metrics = {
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
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: Mock())
    monkeypatch.setattr(
        analytics_routes,
        "get_role3_analytics",
        lambda _db, **_kwargs: empty_metrics,
    )

    response, body = _get(
        "/analytics/overview",
        authenticated_dashboard_headers,
    )

    assert response["status"] == 200
    assert b'"total_count":0' in body


def test_signin_route_redirects_an_authenticated_operator(
    authenticated_dashboard_headers,
):
    response, _body = _get("/signin", authenticated_dashboard_headers)

    assert response["status"] == 303
    assert dict(response["headers"])[b"location"] == b"/dashboard"


def test_dashboard_route_is_available_and_references_assets(
    authenticated_dashboard_headers,
):
    response, body = _get("/dashboard", authenticated_dashboard_headers)

    assert response["status"] == 200
    assert b'title>Payment analytics' in body
    assert b'href="/static/dashboard.css?v=3"' in body
    assert b'src="/static/dashboard.js?v=2"' in body
    assert b'id="sign-out-button"' in body


def test_dashboard_has_navigation_for_all_analytics_sections(
    authenticated_dashboard_headers,
):
    response, body = _get("/dashboard", authenticated_dashboard_headers)

    assert response["status"] == 200
    assert b'aria-label="Dashboard navigation"' in body
    for chart_id in (
        b"payment-status-chart",
        b"refund-status-chart",
        b"settlement-status-chart",
    ):
        assert b'id="' + chart_id + b'"' in body
    for section_id in (
        b"overview",
        b"monthly-activity",
        b"payments-panel",
        b"refunds-panel",
        b"settlements-panel",
        b"reconciliation-panel",
        b"ledger-panel",
        b"fraud-insights-section",
    ):
        assert b'href="#' + section_id + b'"' in body


def test_static_mount_serves_dashboard_assets():
    for path, media_type, expected_content in (
        ("/static/dashboard.css", b"text/css", b".dashboard-grid"),
        ("/static/dashboard.js", b"text/javascript", b"/analytics/overview"),
        ("/static/signin.js", b"text/javascript", b"/auth/login"),
        ("/static/landing.html", b"text/html", b"Every payment."),
        ("/static/checkout.html", b"text/html", b"NO MONEY MOVES"),
        ("/static/checkout.js", b"text/javascript", b"Idempotency-Key"),
    ):
        response, body = _get(path)
        headers = dict(response["headers"])
        assert response["status"] == 200
        assert media_type in headers[b"content-type"]
        assert expected_content in body


def test_dashboard_assets_exist_under_static_directory():
    assert (_STATIC_DIRECTORY / "dashboard.html").is_file()
    assert (_STATIC_DIRECTORY / "dashboard.css").is_file()
    assert (_STATIC_DIRECTORY / "dashboard.js").is_file()
    assert (_STATIC_DIRECTORY / "signin.html").is_file()
    assert (_STATIC_DIRECTORY / "signin.js").is_file()
    assert (_STATIC_DIRECTORY / "landing.html").is_file()
    assert (_STATIC_DIRECTORY / "checkout.html").is_file()
    assert (_STATIC_DIRECTORY / "checkout.js").is_file()


def test_dashboard_includes_ml_fraud_insights_section_and_disclaimer(
    authenticated_dashboard_headers,
):
    response, body = _get("/dashboard", authenticated_dashboard_headers)

    assert response["status"] == 200
    assert b'id="fraud-insights-section"' in body
    assert b'id="fraud-transaction-id"' in body
    assert b'id="fraud-model-version"' in body
    assert b'id="fraud-predict-button"' in body
    assert b'id="fraud-probability"' in body
    assert b'id="fraud-predicted-class"' in body
    assert b'id="fraud-risk-category"' in body
    assert b'id="fraud-result-model-version"' in body
    assert b'id="fraud-result-model-name"' in body
    assert b'id="fraud-result-disclaimer"' in body
    assert b'id="fraud-prediction-timestamp"' in body
    assert b'id="fraud-result"' in body
    assert b'aria-live="polite"' in body
    assert (
        b"predictions are based on synthetic training labels and are not calibrated real-world fraud probabilities"
        in b" ".join(body.split())
    )


def test_dashboard_js_uses_fraud_prediction_endpoint_without_inner_html():
    response, body = _get("/static/dashboard.js")

    assert response["status"] == 200
    assert b"/analytics/fraud/predictions/" in body
    assert b'detail === "Payment transaction not found"' in body
    assert b"Number.isSafeInteger(transactionId)" in body
    assert b"typeof payload?.fraud_probability !== \"number\"" in body
    assert b"payload.fraud_probability > 1" in body
    assert b"payload.is_synthetic_demonstration !== true" in body
    assert b"semantic model version such as 1.0.0" in body
    assert b"innerHTML" not in body


def test_dashboard_js_skips_session_redirect_in_demo_mode():
    response, body = _get("/static/dashboard.js")

    assert response["status"] == 200
    assert b'meta[name="dashboard-auth-enabled"]' in body
    assert b'if (!dashboardAuthEnabled)' in body
    assert b'loadAnalytics();' in body


def test_dashboard_exposes_range_presets_monthly_chart_and_csv_export(
    authenticated_dashboard_headers,
):
    response, body = _get("/dashboard", authenticated_dashboard_headers)

    assert response["status"] == 200
    assert b'data-range-days="7"' in body
    assert b'data-range-days="30"' in body
    assert b'data-range-months="6"' in body
    assert b'id="monthly-volume-chart"' in body
    assert b'id="export-report"' in body
