import asyncio
from pathlib import Path

from app.main import app


_STATIC_DIRECTORY = Path(__file__).resolve().parents[2] / "backend" / "app" / "static"


def _get(path):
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
        "headers": [],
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


def test_dashboard_route_is_available_and_references_assets():
    response, body = _get("/dashboard")

    assert response["status"] == 200
    assert b'title>Payment analytics' in body
    assert b'href="/static/dashboard.css"' in body
    assert b'src="/static/dashboard.js"' in body


def test_static_mount_serves_dashboard_assets():
    for path, media_type, expected_content in (
        ("/static/dashboard.css", b"text/css", b".dashboard-grid"),
        ("/static/dashboard.js", b"text/javascript", b"/analytics/overview"),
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
