"""Tests for accounts, sessions and per-account isolation.

The isolation tests are the important ones: a user must not be able to see,
download, stream or delete another user's migration by guessing its id.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import auth
from app.config import get_settings
from tests.conftest import OTHER_EMAIL, TEST_EMAIL, TEST_PASSWORD, signup


def _post_job(test_client: TestClient, payload: bytes) -> str:
    response = test_client.post(
        "/api/jobs",
        files={"file": ("demo.zip", payload, "application/zip")},
        data={"source_version": "18.0", "target_version": "19.0"},
    )
    assert response.status_code == 201, response.text
    return response.json()["job_id"]


# --- password hashing -----------------------------------------------------------


def test_password_hash_is_argon2id_and_verifies() -> None:
    hashed = auth.hash_password("a-long-enough-password")

    assert hashed.startswith("$argon2id$")
    assert "a-long-enough-password" not in hashed
    assert auth.verify_password("a-long-enough-password", hashed) is True
    assert auth.verify_password("wrong-password-entirely", hashed) is False


def test_password_hash_is_salted() -> None:
    """Two accounts with the same password must not share a hash."""
    assert auth.hash_password("same-password-here") != auth.hash_password(
        "same-password-here"
    )


def test_verify_against_missing_hash_is_false_not_an_error() -> None:
    """The unknown-user path still runs a verification, for uniform timing."""
    assert auth.verify_password("anything-at-all", None) is False


@pytest.mark.parametrize("bad", ["", "   ", "short", "a" * 9])
def test_short_passwords_are_rejected(bad: str) -> None:
    with pytest.raises(auth.AuthError):
        auth.hash_password(bad)


def test_absurdly_long_passwords_are_rejected() -> None:
    with pytest.raises(auth.AuthError):
        auth.hash_password("x" * 5000)


# --- email normalisation --------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [("Dev@Example.COM", "dev@example.com"), ("  a@b.co  ", "a@b.co")],
)
def test_email_is_normalised(raw: str, expected: str) -> None:
    assert auth.normalize_email(raw) == expected


@pytest.mark.parametrize("raw", ["", "not-an-email", "@example.com", "a@b"])
def test_invalid_emails_are_rejected(raw: str) -> None:
    with pytest.raises(auth.AuthError):
        auth.normalize_email(raw)


def test_display_name_falls_back_to_email_local_part() -> None:
    assert auth.normalize_display_name("", email="ragav@zafco.com") == "ragav"
    assert auth.normalize_display_name("  Ragav   Gupta ", email="x@y.z") == "Ragav Gupta"


# --- session tokens -------------------------------------------------------------


def test_session_token_roundtrip() -> None:
    settings = get_settings()
    token = auth.issue_session("user-123", settings)

    assert auth.read_session(token, settings) == "user-123"


def test_tampered_session_token_is_rejected() -> None:
    settings = get_settings()
    token = auth.issue_session("user-123", settings)

    assert auth.read_session(token[:-2] + "xy", settings) is None
    assert auth.read_session("garbage", settings) is None
    assert auth.read_session(None, settings) is None


def test_session_cookie_is_httponly_and_samesite(client: TestClient) -> None:
    response = client.post(
        "/api/auth/signup",
        json={"email": "flags@example.com", "password": TEST_PASSWORD},
    )

    assert response.status_code == 201
    header = response.headers["set-cookie"]
    assert auth.SESSION_COOKIE in header
    assert "HttpOnly" in header
    assert "samesite=lax" in header.lower()


# --- signup / login -------------------------------------------------------------


def test_signup_then_me(client: TestClient) -> None:
    body = signup(client)

    assert body["email"] == TEST_EMAIL
    assert body["display_name"] == "Dev"
    assert "password" not in body and "password_hash" not in body

    me = client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["email"] == TEST_EMAIL


def test_signup_rejects_duplicate_email(client: TestClient) -> None:
    signup(client)

    response = client.post(
        "/api/auth/signup",
        json={"email": TEST_EMAIL.upper(), "password": TEST_PASSWORD},
    )

    assert response.status_code == 409
    assert "already exists" in response.json()["detail"]


def test_signup_rejects_weak_password(client: TestClient) -> None:
    response = client.post(
        "/api/auth/signup", json={"email": "weak@example.com", "password": "short"}
    )

    assert response.status_code == 422
    assert "at least" in response.json()["detail"]


def test_login_succeeds_and_is_case_insensitive(client: TestClient) -> None:
    signup(client)
    client.post("/api/auth/logout")

    response = client.post(
        "/api/auth/login",
        json={"email": TEST_EMAIL.upper(), "password": TEST_PASSWORD},
    )

    assert response.status_code == 200
    assert response.json()["email"] == TEST_EMAIL


@pytest.mark.parametrize(
    "email,password",
    [
        (TEST_EMAIL, "definitely-the-wrong-one"),
        ("nobody@example.com", TEST_PASSWORD),
    ],
)
def test_login_failure_message_does_not_reveal_account_existence(
    client: TestClient, email: str, password: str
) -> None:
    signup(client)
    client.post("/api/auth/logout")

    response = client.post(
        "/api/auth/login", json={"email": email, "password": password}
    )

    assert response.status_code == 401
    assert response.json()["detail"] == "Incorrect email or password."


def test_logout_clears_the_session(client: TestClient) -> None:
    signup(client)

    assert client.post("/api/auth/logout").status_code == 204

    assert client.get("/api/auth/me").status_code == 401


def test_login_is_throttled_after_repeated_failures(client: TestClient) -> None:
    from app.main import LOGIN_MAX_FAILURES, _login_failures

    _login_failures.clear()
    signup(client, email="throttle@example.com")
    client.post("/api/auth/logout")

    statuses = [
        client.post(
            "/api/auth/login",
            json={"email": "throttle@example.com", "password": "wrong-password-x"},
        ).status_code
        for _ in range(LOGIN_MAX_FAILURES + 1)
    ]

    assert statuses[:LOGIN_MAX_FAILURES] == [401] * LOGIN_MAX_FAILURES
    assert statuses[-1] == 429
    _login_failures.clear()


# --- route protection -----------------------------------------------------------


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/api/jobs"),
        ("get", "/api/jobs/whatever"),
        ("get", "/api/jobs/whatever/files"),
        ("get", "/api/jobs/whatever/report"),
        ("get", "/api/jobs/whatever/download"),
        ("get", "/api/jobs/whatever/diff/a.py"),
        ("get", "/api/auth/me"),
        ("delete", "/api/jobs/whatever"),
    ],
)
def test_job_routes_require_authentication(
    client: TestClient, method: str, path: str
) -> None:
    response = getattr(client, method)(path)

    assert response.status_code == 401


def test_upload_requires_authentication(
    client: TestClient, demo_module_zip: bytes
) -> None:
    response = client.post(
        "/api/jobs",
        files={"file": ("demo.zip", demo_module_zip, "application/zip")},
        data={"source_version": "18.0", "target_version": "19.0"},
    )

    assert response.status_code == 401


def test_public_routes_do_not_require_authentication(client: TestClient) -> None:
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/versions").status_code == 200
    assert client.get("/").status_code == 200


def test_landing_is_public_and_app_redirects_when_anonymous(
    client: TestClient,
) -> None:
    landing = client.get("/")
    assert landing.status_code == 200
    assert "OdooShift" in landing.text

    gated = client.get("/app")
    assert gated.status_code == 303
    assert gated.headers["location"] == "/?auth=login"


def test_signed_in_visitors_are_sent_from_landing_to_the_app(
    client: TestClient,
) -> None:
    signup(client)

    response = client.get("/")

    assert response.status_code == 303
    assert response.headers["location"] == "/app"
    assert client.get("/app").status_code == 200


# --- per-account isolation ------------------------------------------------------


def test_jobs_are_scoped_to_their_owner(
    auth_client: TestClient, other_client: TestClient, demo_module_zip: bytes
) -> None:
    mine = _post_job(auth_client, demo_module_zip)
    theirs = _post_job(other_client, demo_module_zip)
    assert mine != theirs

    assert [j["id"] for j in auth_client.get("/api/jobs").json()] == [mine]
    assert [j["id"] for j in other_client.get("/api/jobs").json()] == [theirs]


@pytest.mark.parametrize(
    "suffix", ["", "/files", "/report", "/download", "/diff/__manifest__.py", "/events"]
)
def test_another_users_job_looks_missing_not_forbidden(
    auth_client: TestClient,
    other_client: TestClient,
    demo_module_zip: bytes,
    suffix: str,
) -> None:
    """404 rather than 403, so the API never confirms which job ids exist."""
    theirs = _post_job(other_client, demo_module_zip)

    response = auth_client.get(f"/api/jobs/{theirs}{suffix}")

    assert response.status_code == 404


def test_cannot_delete_another_users_job(
    auth_client: TestClient, other_client: TestClient, demo_module_zip: bytes
) -> None:
    theirs = _post_job(other_client, demo_module_zip)

    assert auth_client.delete(f"/api/jobs/{theirs}").status_code == 404
    # Still there for its actual owner.
    assert other_client.get(f"/api/jobs/{theirs}").status_code == 200


def test_job_count_is_per_account(
    auth_client: TestClient, other_client: TestClient, demo_module_zip: bytes
) -> None:
    _post_job(auth_client, demo_module_zip)
    _post_job(auth_client, demo_module_zip)
    _post_job(other_client, demo_module_zip)

    assert auth_client.get("/api/auth/me").json()["job_count"] == 2
    assert other_client.get("/api/auth/me").json()["job_count"] == 1
    assert other_client.get("/api/auth/me").json()["email"] == OTHER_EMAIL
