from urllib.parse import urlsplit
import hmac

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from app.core.config import settings
from app.core.dashboard_auth import (
    DASHBOARD_SESSION_COOKIE,
    DASHBOARD_SESSION_TTL_SECONDS,
    create_dashboard_session_token,
    get_dashboard_session_username,
    verify_dashboard_password,
)
from app.schemas.auth import DashboardLoginRequest


router = APIRouter(prefix="/auth", tags=["Dashboard Authentication"])


@router.post("/login")
def sign_in(payload: DashboardLoginRequest, request: Request):
    username = settings.DASHBOARD_USERNAME
    password_hash = settings.DASHBOARD_PASSWORD_HASH
    session_secret = settings.DASHBOARD_SESSION_SECRET
    if not username or not password_hash or not session_secret:
        raise HTTPException(
            status_code=503,
            detail="Dashboard sign-in is not configured",
        )

    origin = request.headers.get("origin")
    if origin is not None:
        parsed_origin = urlsplit(origin)
        request_host = request.headers.get("host", "")
        if (
            parsed_origin.scheme != request.url.scheme
            or parsed_origin.netloc.casefold() != request_host.casefold()
            or parsed_origin.path not in {"", "/"}
            or parsed_origin.query
            or parsed_origin.fragment
        ):
            raise HTTPException(status_code=403, detail="Invalid request origin")

    username_matches = hmac.compare_digest(
        payload.username.encode("utf-8"),
        username.encode("utf-8"),
    )
    password_matches = verify_dashboard_password(
        payload.password,
        password_hash,
    )
    if not username_matches or not password_matches:
        raise HTTPException(
            status_code=401,
            detail="Invalid username or password",
        )

    token = create_dashboard_session_token(username, session_secret)
    response = JSONResponse(
        {"authenticated": True, "username": username},
        headers={"Cache-Control": "no-store"},
    )
    response.set_cookie(
        key=DASHBOARD_SESSION_COOKIE,
        value=token,
        max_age=DASHBOARD_SESSION_TTL_SECONDS,
        httponly=True,
        secure=settings.DASHBOARD_COOKIE_SECURE,
        samesite="strict",
        path="/",
    )
    return response


@router.get("/session")
def get_session(request: Request):
    username = get_dashboard_session_username(request)
    if username is None:
        raise HTTPException(status_code=401, detail="Sign-in required")
    return JSONResponse(
        {"authenticated": True, "username": username},
        headers={"Cache-Control": "no-store"},
    )


@router.post("/logout")
def sign_out():
    response = JSONResponse(
        {"authenticated": False},
        headers={"Cache-Control": "no-store"},
    )
    response.delete_cookie(
        key=DASHBOARD_SESSION_COOKIE,
        httponly=True,
        secure=settings.DASHBOARD_COOKIE_SECURE,
        samesite="strict",
        path="/",
    )
    return response
