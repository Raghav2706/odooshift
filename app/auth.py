"""Accounts, password hashing and session cookies.

Design notes, because auth is the one place where "it works" is not enough:

* Passwords are hashed with **argon2id** (``argon2-cffi`` defaults). The
  plaintext is never stored, logged, or returned by any endpoint.
* The session is a **signed, HttpOnly cookie** carrying only the user id --
  no roles, no email, nothing an attacker could tamper into a privilege. It is
  signed with ``itsdangerous`` and carries a max age, so a stolen cookie
  expires. There is no server-side session table to keep in sync.
* Login failures are deliberately indistinguishable between "no such user" and
  "wrong password", and a dummy hash is verified on the missing-user path so
  the two take comparable time.
* Every job read path filters by owner. Ownership is enforced in the repository
  layer, not only in route handlers, so a new route cannot forget it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.config import Settings

#: Name of the session cookie.
SESSION_COOKIE = "odooshift_session"

#: Namespace for the cookie signature, so a secret reused elsewhere can't
#: produce a token this app would accept.
_SESSION_SALT = "odooshift.session.v1"

_hasher = PasswordHasher()

#: Verified on the unknown-email path to keep login timing uniform.
_DUMMY_HASH = _hasher.hash("odooshift-timing-equalizer")

MIN_PASSWORD_LENGTH = 10
MAX_PASSWORD_LENGTH = 200

#: Deliberately permissive: real validation is done by ``email-validator``.
_EMAIL_SHAPE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class AuthError(ValueError):
    """Raised for any credential or registration problem worth showing a user."""


@dataclass(frozen=True)
class SessionUser:
    """The authenticated principal attached to a request."""

    id: str
    email: str
    display_name: str


# --- passwords ------------------------------------------------------------------


def hash_password(password: str) -> str:
    """Return an argon2id hash of ``password``."""
    validate_password(password)
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str | None) -> bool:
    """Check ``password`` against ``password_hash`` in constant-ish time.

    Passing ``None`` (no such user) still performs a verification against a
    dummy hash so the caller's timing does not reveal whether the account
    exists.
    """
    target = password_hash or _DUMMY_HASH
    try:
        _hasher.verify(target, password)
    except (VerifyMismatchError, InvalidHashError):
        return False
    except Exception:  # pragma: no cover - argon2 internal failure
        return False
    return password_hash is not None


def needs_rehash(password_hash: str) -> bool:
    """True when a stored hash uses outdated argon2 parameters."""
    try:
        return _hasher.check_needs_rehash(password_hash)
    except InvalidHashError:  # pragma: no cover - corrupt row
        return False


def validate_password(password: str) -> None:
    """Reject passwords that are too short, too long, or blank-ish.

    Length is the check that actually correlates with strength; composition
    rules mostly push users toward predictable substitutions, so they are not
    imposed here.
    """
    if password is None or not password.strip():
        raise AuthError("Password must not be empty.")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AuthError(
            f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
        )
    if len(password) > MAX_PASSWORD_LENGTH:
        raise AuthError(
            f"Password must be at most {MAX_PASSWORD_LENGTH} characters."
        )


# --- identifiers ----------------------------------------------------------------


def normalize_email(raw: str) -> str:
    """Lower-case and validate an email address.

    Uses ``email-validator`` when available (it catches far more than a regex
    can) and falls back to a shape check otherwise. DNS deliverability is not
    checked -- that would make signup depend on network conditions.
    """
    candidate = (raw or "").strip().lower()
    if not candidate:
        raise AuthError("Email address is required.")
    if len(candidate) > 320:
        raise AuthError("That email address is too long.")
    try:
        from email_validator import EmailNotValidError, validate_email

        try:
            return validate_email(candidate, check_deliverability=False).normalized.lower()
        except EmailNotValidError as exc:
            raise AuthError(f"That does not look like a valid email address: {exc}")
    except ImportError:  # pragma: no cover - dependency always present in prod
        if not _EMAIL_SHAPE.match(candidate):
            raise AuthError("That does not look like a valid email address.")
        return candidate


def normalize_display_name(raw: str, *, email: str) -> str:
    """Clean a display name, falling back to the email's local part."""
    candidate = " ".join((raw or "").split())
    if not candidate:
        candidate = email.split("@", 1)[0]
    if len(candidate) > 120:
        candidate = candidate[:120]
    return candidate


# --- session cookie -------------------------------------------------------------


def _serializer(settings: Settings) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.secret_key, salt=_SESSION_SALT)


def issue_session(user_id: str, settings: Settings) -> str:
    """Return a signed session token for ``user_id``."""
    return _serializer(settings).dumps({"uid": user_id})


def read_session(token: str | None, settings: Settings) -> str | None:
    """Return the user id in ``token``, or ``None`` if absent/invalid/expired."""
    if not token:
        return None
    try:
        payload = _serializer(settings).loads(
            token, max_age=settings.session_max_age_seconds
        )
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(payload, dict):
        return None
    user_id = payload.get("uid")
    return user_id if isinstance(user_id, str) and user_id else None


def cookie_kwargs(settings: Settings) -> dict[str, object]:
    """Cookie flags used for both setting and clearing the session.

    ``httponly`` keeps the token away from JavaScript (so XSS cannot exfiltrate
    it) and ``samesite=lax`` blocks cross-site form posts from riding the
    session while still allowing normal top-level navigation.
    """
    return {
        "httponly": True,
        "samesite": "lax",
        "secure": settings.cookie_secure,
        "path": "/",
    }


def utcnow() -> datetime:
    """Timezone-aware now, matching the model default."""
    return datetime.now(timezone.utc)
