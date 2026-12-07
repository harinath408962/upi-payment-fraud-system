import json

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.api.routes import auth as auth_routes
from app.core.config import settings
from app.core.dashboard_auth import (
    DASHBOARD_SESSION_COOKIE,
    DASHBOARD_SESSION_TTL_SECONDS,
    create_dashboard_session_token,
    get_dashboard_session_username,
    hash_dashboard_password,
    read_dashboard_session_token,
    require_dashboard_session,
    verify_dashboard_password,
)
from app.schemas.auth import DashboardLoginRequest


TEST_USERNAME = "operator@example.test"
TEST_PASSWORD = "correct-horse-battery-staple"
TEST_SECRET = "local-dashboard-test-secret-with-entropy"


@pytest.fixture(scope="module")
def password_hash():
    return hash_dashboard_password(TEST_PASSWORD)


@pytest.fixture
def configured_dashboard_auth(monkeypatch, password_hash):
    monkeypatch.setattr(settings, "DASHBOARD_USERNAME", TEST_USERNAME)
    monkeypatch.setattr(settings, "DASHBOARD_PASSWORD_HASH", password_hash)
    monkeypatch.setattr(settings, "DASHBOARD_SESSION_SECRET", TEST_SECRET)
    monkeypatch.setattr(settings, "DASHBOARD_COOKIE_SECURE", False)


def _request(*, cookie=None, origin=None, path="/auth/login"):
    headers = [(b"host", b"testserver")]
    if cookie is not None:
        headers.append((b"cookie", cookie.encode("ascii")))
    if origin is not None:
        headers.append((b"origin", origin.encode("ascii")))
    return Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": headers,
            "server": ("testserver", 80),
            "client": ("testclient", 123),
        }
    )


def test_password_hash_is_salted_and_verifies_without_storing_plaintext(
    password_hash,
):
    second_hash = hash_dashboard_password(TEST_PASSWORD)

    assert password_hash != second_hash
    assert TEST_PASSWORD not in password_hash
    assert verify_dashboard_password(TEST_PASSWORD, password_hash)
    assert not verify_dashboard_password("incorrect password", password_hash)
    assert not verify_dashboard_password(TEST_PASSWORD, "invalid-hash")


def test_dashboard_session_token_is_signed_and_expires():
    token = create_dashboard_session_token(TEST_USERNAME, TEST_SECRET, now=1000)

    assert read_dashboard_session_token(
        token,
        TEST_SECRET,
        TEST_USERNAME,
        now=1001,
    ) == TEST_USERNAME
    assert read_dashboard_session_token(
        token,
        TEST_SECRET,
        TEST_USERNAME,
        now=1000 + DASHBOARD_SESSION_TTL_SECONDS,
    ) is None
    assert read_dashboard_session_token(
        f"{token}tampered",
        TEST_SECRET,
        TEST_USERNAME,
        now=1001,
    ) is None
    assert read_dashboard_session_token(
        token,
        "a-different-secret-with-enough-length",
        TEST_USERNAME,
        now=1001,
    ) is None


def test_sign_in_sets_an_http_only_strict_session_cookie(
    configured_dashboard_auth,
):
    response = auth_routes.sign_in(
        DashboardLoginRequest(username=TEST_USERNAME, password=TEST_PASSWORD),
        _request(origin="http://testserver"),
    )
    cookie = response.headers["set-cookie"]

    assert response.status_code == 200
    assert json.loads(response.body) == {
        "authenticated": True,
        "username": TEST_USERNAME,
    }
    assert f"{DASHBOARD_SESSION_COOKIE}=" in cookie
    assert "httponly" in cookie.lower()
    assert "samesite=strict" in cookie.lower()
    assert f"max-age={DASHBOARD_SESSION_TTL_SECONDS}" in cookie.lower()
    assert "correct-horse" not in cookie


def test_authenticated_session_is_available_and_logout_clears_cookie(
    configured_dashboard_auth,
):
    login_response = auth_routes.sign_in(
        DashboardLoginRequest(username=TEST_USERNAME, password=TEST_PASSWORD),
        _request(origin="http://testserver"),
    )
    cookie = login_response.headers["set-cookie"].split(";", maxsplit=1)[0]
    session_request = _request(cookie=cookie, path="/auth/session")

    assert get_dashboard_session_username(session_request) == TEST_USERNAME
    assert require_dashboard_session(session_request) == TEST_USERNAME
    assert json.loads(auth_routes.get_session(session_request).body) == {
        "authenticated": True,
        "username": TEST_USERNAME,
    }

    logout_response = auth_routes.sign_out()
    assert json.loads(logout_response.body) == {"authenticated": False}
    assert f"{DASHBOARD_SESSION_COOKIE}=\"\"" in logout_response.headers[
        "set-cookie"
    ]


def test_dashboard_session_dependency_rejects_missing_or_invalid_cookie(
    configured_dashboard_auth,
):
    for request in (
        _request(path="/dashboard"),
        _request(cookie=f"{DASHBOARD_SESSION_COOKIE}=invalid", path="/dashboard"),
    ):
        with pytest.raises(HTTPException) as error:
            require_dashboard_session(request)
        assert error.value.status_code == 401


def test_sign_in_rejects_invalid_credentials(configured_dashboard_auth):
    with pytest.raises(HTTPException) as error:
        auth_routes.sign_in(
            DashboardLoginRequest(
                username=TEST_USERNAME,
                password="not-the-password",
            ),
            _request(origin="http://testserver"),
        )

    assert error.value.status_code == 401
    assert error.value.detail == "Invalid username or password"


def test_sign_in_rejects_a_cross_origin_post(configured_dashboard_auth):
    with pytest.raises(HTTPException) as error:
        auth_routes.sign_in(
            DashboardLoginRequest(username=TEST_USERNAME, password=TEST_PASSWORD),
            _request(origin="https://attacker.example"),
        )

    assert error.value.status_code == 403


def test_sign_in_reports_missing_operator_configuration(monkeypatch):
    monkeypatch.setattr(settings, "DASHBOARD_USERNAME", None)
    monkeypatch.setattr(settings, "DASHBOARD_PASSWORD_HASH", None)
    monkeypatch.setattr(settings, "DASHBOARD_SESSION_SECRET", None)

    with pytest.raises(HTTPException) as error:
        auth_routes.sign_in(
            DashboardLoginRequest(username=TEST_USERNAME, password=TEST_PASSWORD),
            _request(),
        )

    assert error.value.status_code == 503
