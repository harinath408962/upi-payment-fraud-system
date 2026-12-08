from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from app.core.config import settings
from app.core.dashboard_auth import get_dashboard_session_username


router = APIRouter(tags=["Dashboard"])
_DASHBOARD_FILE = (
    Path(__file__).resolve().parents[2] / "static" / "dashboard.html"
)
_SIGNIN_FILE = (
    Path(__file__).resolve().parents[2] / "static" / "signin.html"
)
_LANDING_FILE = (
    Path(__file__).resolve().parents[2] / "static" / "landing.html"
)
_CHECKOUT_FILE = (
    Path(__file__).resolve().parents[2] / "static" / "checkout.html"
)


def landing_page():
    return FileResponse(_LANDING_FILE, media_type="text/html")


@router.get("/checkout", include_in_schema=False)
def get_demo_checkout_page():
    if not settings.DEBUG:
        raise HTTPException(
            status_code=404,
            detail="The local payment simulator is disabled",
        )
    return FileResponse(_CHECKOUT_FILE, media_type="text/html")


@router.get("/signin", include_in_schema=False)
def get_signin_page(request: Request):
    if not settings.DASHBOARD_AUTH_ENABLED:
        return RedirectResponse(url="/dashboard", status_code=303)
    if get_dashboard_session_username(request) is not None:
        return RedirectResponse(url="/dashboard", status_code=303)
    return FileResponse(_SIGNIN_FILE, media_type="text/html")


def dashboard_page():
    if settings.DASHBOARD_AUTH_ENABLED:
        return FileResponse(_DASHBOARD_FILE, media_type="text/html")

    page = _DASHBOARD_FILE.read_text(encoding="utf-8")
    page = page.replace(
        '<meta name="dashboard-auth-enabled" content="true">',
        '<meta name="dashboard-auth-enabled" content="false">',
        1,
    )
    return HTMLResponse(page)


@router.get("/dashboard", include_in_schema=False)
def get_dashboard(request: Request):
    if (
        settings.DASHBOARD_AUTH_ENABLED
        and get_dashboard_session_username(request) is None
    ):
        return RedirectResponse(
            url="/signin?next=%2Fdashboard",
            status_code=303,
        )
    return dashboard_page()
