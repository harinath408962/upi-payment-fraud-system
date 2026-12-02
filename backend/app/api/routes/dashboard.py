from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse


router = APIRouter(tags=["Dashboard"])
_DASHBOARD_FILE = (
    Path(__file__).resolve().parents[2] / "static" / "dashboard.html"
)


@router.get("/dashboard", include_in_schema=False)
def get_dashboard():
    return FileResponse(_DASHBOARD_FILE, media_type="text/html")
