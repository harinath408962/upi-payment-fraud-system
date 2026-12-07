
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.db.mongo import initialize_mongodb
from app.api.routes.analytics import router as analytics_router
from app.api.routes.auth import router as auth_router
from app.api.routes.dashboard import dashboard_page, router as dashboard_router
from app.api.routes.refunds import router as refunds_router
from app.core.config import settings
from app.api.routes.health import router as health_router
from app.api.routes.payments import router as payments_router
from app.api.routes.provider_webhooks import router as provider_webhooks_router
from app.api.routes.settlements import router as settlements_router


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    resources = initialize_mongodb(settings)
    app.state.mongo_resources = resources
    app.state.mongo_client = resources.client
    app.state.mongo_database = resources.database
    app.state.provider_webhook_events_collection = (
        resources.provider_webhook_events
    )

    try:
        yield
    finally:
        resources.close()


app = FastAPI(
    title=settings.APP_NAME,
    description="Simulated UPI Payment Gateway and Fraud Detection System",
    version="1.0.0",
    lifespan=lifespan,
)

app.include_router(health_router)
app.include_router(auth_router)
app.include_router(analytics_router)
app.include_router(dashboard_router)
app.include_router(payments_router)
app.include_router(provider_webhooks_router)
app.include_router(settlements_router)
app.include_router(refunds_router)
app.mount(
    "/static",
    StaticFiles(directory=Path(__file__).resolve().parent / "static"),
    name="static",
)

@app.get("/")
def root(request: Request):
    if "text/html" in request.headers.get("accept", ""):
        if not settings.DASHBOARD_AUTH_ENABLED:
            return dashboard_page()
        return RedirectResponse(url="/signin", status_code=303)
    return {
        "message": "UPI Payment and Fraud Detection API",
        "status": "running",
    }
