"""Shared pytest fixtures.

Every test runs against an isolated data directory and a fresh SQLite file, so
tests never touch a developer's real ``./data``.
"""

from __future__ import annotations

import io
import sys
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest

# Make ``app`` importable when pytest is invoked from the project root.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
DEMO_MODULE_DIR = FIXTURES_DIR / "demo_module"
DEMO_MODULE_NAME = "sale_discount_approval"


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Redirect all storage to ``tmp_path`` and reset cached singletons."""
    from app import config, db

    data_dir = tmp_path / "data"
    monkeypatch.setenv("ODOOSHIFT_DATA_DIR", str(data_dir))
    monkeypatch.setenv(
        "ODOOSHIFT_DB_URL",
        f"sqlite+pysqlite:///{(data_dir / 'odooshift.sqlite').as_posix()}",
    )
    monkeypatch.setenv("ODOOSHIFT_DOCKER_ENABLED", "false")
    # Uploads do not auto-start the pipeline under test: a background run would
    # race assertions about a job's QUEUED state and rewrite its workspace
    # mid-test. Tests that want the pipeline drive it explicitly.
    monkeypatch.setenv("ODOOSHIFT_AUTORUN_PIPELINE", "false")

    # No test may reach a real model. Scrubbing every credential and the base
    # URL leaves `auto` resolving to "none", so a component that builds its own
    # AiTransformer -- the Orchestrator does, whenever a test does not inject
    # one -- gets the NullProvider instead of a live client.
    #
    # This is not hypothetical tidiness. Only ANTHROPIC_API_KEY used to be
    # removed, so once a real NVIDIA key was put in .env the suite silently
    # started making billed 49B calls: slow, non-deterministic, and dependent on
    # someone else's uptime. Tests that *want* a provider set these themselves.
    for name in (
        "ANTHROPIC_API_KEY",
        "NVIDIA_API_KEY",
        "ODOOSHIFT_NEMOTRON_API_KEY",
        "ODOOSHIFT_NEMOTRON_BASE_URL",
        "ODOOSHIFT_AI_PROVIDER",
    ):
        monkeypatch.delenv(name, raising=False)

    data_dir.mkdir(parents=True, exist_ok=True)
    config.reset_settings_cache()
    db.reset_engine_cache()
    try:
        yield
    finally:
        db.reset_engine_cache()
        config.reset_settings_cache()


@pytest.fixture
def settings():
    """The isolated :class:`~app.config.Settings` for this test."""
    from app.config import get_settings

    return get_settings()


def _zip_tree(source_dir: Path) -> bytes:
    """Zip every file under ``source_dir``, preserving relative paths."""
    buffer = io.BytesIO()
    files = sorted(p for p in source_dir.rglob("*") if p.is_file())
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            archive.writestr(
                path.relative_to(source_dir).as_posix(), path.read_bytes()
            )
    return buffer.getvalue()


@pytest.fixture(scope="session")
def demo_module_dir() -> Path:
    """Path to the on-disk v18 demo module (the module directory itself)."""
    module_dir = DEMO_MODULE_DIR / DEMO_MODULE_NAME
    assert (module_dir / "__manifest__.py").is_file(), (
        f"demo fixture missing at {module_dir}"
    )
    return module_dir


@pytest.fixture(scope="session")
def demo_module_zip(demo_module_dir: Path) -> bytes:
    """The demo module zipped the way a user would upload it.

    The archive contains a single top-level ``sale_discount_approval/``
    directory, which is the standard Odoo module layout.
    """
    return _zip_tree(demo_module_dir.parent)


#: Credentials used by the authenticated fixtures.
TEST_EMAIL = "dev@example.com"
TEST_PASSWORD = "correct-horse-battery"
OTHER_EMAIL = "other@example.com"


@pytest.fixture
def client() -> Iterator[object]:
    """An unauthenticated FastAPI ``TestClient``.

    ``follow_redirects`` is off so page-level auth redirects can be asserted.
    """
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app, follow_redirects=False) as test_client:
        yield test_client


def signup(test_client, email: str = TEST_EMAIL, password: str = TEST_PASSWORD):
    """Register an account on ``test_client``; its cookie jar keeps the session."""
    response = test_client.post(
        "/api/auth/signup",
        json={"email": email, "password": password, "display_name": "Dev"},
    )
    assert response.status_code == 201, response.text
    return response.json()


@pytest.fixture
def auth_client(client) -> Iterator[object]:
    """A ``TestClient`` with a signed-in account, for job/artifact routes."""
    signup(client)
    yield client


@pytest.fixture
def other_client() -> Iterator[object]:
    """A second signed-in account, for cross-account isolation tests."""
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app, follow_redirects=False) as test_client:
        signup(test_client, email=OTHER_EMAIL)
        yield test_client


def make_zip(entries: dict[str, str | bytes]) -> bytes:
    """Build an in-memory zip from ``{archive_path: contents}``.

    Helper for tests that need a hand-crafted (often malformed) archive.
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            data = content.encode("utf-8") if isinstance(content, str) else content
            archive.writestr(name, data)
    return buffer.getvalue()
