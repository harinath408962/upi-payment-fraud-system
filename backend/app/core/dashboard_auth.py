"""Password hashing and signed dashboard sessions without a user table."""

import base64
import getpass
import hashlib
import hmac
import json
import secrets
import time

from fastapi import HTTPException, Request

from app.core.config import Settings, settings


PASSWORD_HASH_ALGORITHM = "pbkdf2_sha256"
PASSWORD_HASH_ITERATIONS = 600_000
MIN_ACCEPTED_ITERATIONS = 100_000
MAX_ACCEPTED_ITERATIONS = 1_000_000
DASHBOARD_SESSION_TTL_SECONDS = 8 * 60 * 60
DASHBOARD_SESSION_COOKIE = "upi_dashboard_session"


def _encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def hash_dashboard_password(password: str) -> str:
    if not isinstance(password, str) or len(password) < 12:
        raise ValueError("Dashboard password must contain at least 12 characters")

    salt = secrets.token_bytes(18)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        PASSWORD_HASH_ITERATIONS,
    )
    return "$".join(
        (
            PASSWORD_HASH_ALGORITHM,
            str(PASSWORD_HASH_ITERATIONS),
            _encode(salt),
            _encode(digest),
        )
    )


def verify_dashboard_password(password: str, encoded_hash: str) -> bool:
    if not isinstance(password, str) or not isinstance(encoded_hash, str):
        return False

    try:
        algorithm, iteration_text, salt_text, expected_text = encoded_hash.split("$")
        iterations = int(iteration_text)
        if (
            algorithm != PASSWORD_HASH_ALGORITHM
            or not MIN_ACCEPTED_ITERATIONS <= iterations <= MAX_ACCEPTED_ITERATIONS
        ):
            return False
        salt = _decode(salt_text)
        expected = _decode(expected_text)
        if len(salt) < 16 or len(expected) != hashlib.sha256().digest_size:
            return False
        actual = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt,
            iterations,
        )
    except (ValueError, TypeError, UnicodeError):
        return False

    return hmac.compare_digest(actual, expected)


def create_dashboard_session_token(
    username: str,
    session_secret: str,
    *,
    now: int | None = None,
) -> str:
    issued_at = int(time.time()) if now is None else int(now)
    payload = _encode(
        json.dumps(
            {"username": username, "expires_at": issued_at + DASHBOARD_SESSION_TTL_SECONDS},
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signature = hmac.new(
        session_secret.encode("utf-8"),
        payload.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{payload}.{_encode(signature)}"


def read_dashboard_session_token(
    token: str,
    session_secret: str,
    expected_username: str,
    *,
    now: int | None = None,
) -> str | None:
    if not isinstance(token, str) or not isinstance(session_secret, str):
        return None
    try:
        payload, signature_text = token.split(".", maxsplit=1)
        received_signature = _decode(signature_text)
        expected_signature = hmac.new(
            session_secret.encode("utf-8"),
            payload.encode("ascii"),
            hashlib.sha256,
        ).digest()
        if not hmac.compare_digest(received_signature, expected_signature):
            return None
        data = json.loads(_decode(payload))
        expires_at = data.get("expires_at")
        current_time = int(time.time()) if now is None else int(now)
        if (
            data.get("username") != expected_username
            or isinstance(expires_at, bool)
            or not isinstance(expires_at, int)
            or expires_at <= current_time
        ):
            return None
    except (ValueError, TypeError, UnicodeError, json.JSONDecodeError):
        return None
    return expected_username


def get_dashboard_session_username(
    request: Request,
    configuration: Settings = settings,
) -> str | None:
    if not (
        configuration.DASHBOARD_USERNAME
        and configuration.DASHBOARD_SESSION_SECRET
    ):
        return None
    token = request.cookies.get(DASHBOARD_SESSION_COOKIE)
    if token is None:
        return None
    return read_dashboard_session_token(
        token,
        configuration.DASHBOARD_SESSION_SECRET,
        configuration.DASHBOARD_USERNAME,
    )


def require_dashboard_session(request: Request) -> str:
    username = get_dashboard_session_username(request)
    if username is None:
        raise HTTPException(
            status_code=401,
            detail="Sign in to access payment analytics",
        )
    return username


def main() -> int:
    first = getpass.getpass("Dashboard password (12+ characters): ")
    second = getpass.getpass("Confirm dashboard password: ")
    if first != second:
        raise SystemExit("Passwords did not match.")
    try:
        print(hash_dashboard_password(first))
    except ValueError as error:
        raise SystemExit(str(error)) from error
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
