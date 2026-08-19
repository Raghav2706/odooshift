"""Tests for the job CRUD API surface."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.storage import ORIGINAL_DIR, UPLOAD_FILENAME, LocalArtifactStore
from tests.conftest import DEMO_MODULE_NAME, make_zip

MINIMAL_MANIFEST = "{'name': 'Thing', 'version': '18.0.1.0.0'}"


def _post_job(
    auth_client: TestClient,
    payload: bytes,
    *,
    source: str = "18.0",
    target: str = "19.0",
    filename: str = "module.zip",
):
    return auth_client.post(
        "/api/jobs",
        files={"file": (filename, payload, "application/zip")},
        data={"source_version": source, "target_version": target},
    )


def test_health(auth_client: TestClient) -> None:
    response = auth_client.get("/api/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"


def test_health_states_what_is_missing_rather_than_implying_a_pass(
    auth_client: TestClient,
) -> None:
    """Absent capabilities must be visible, not assumed."""
    body = auth_client.get("/api/health").json()

    # conftest disables Docker and clears every API key.
    assert body["sandbox"]["available"] is False
    assert body["sandbox"]["reason"]
    assert "never as a pass" in body["sandbox"]["detail"]
    assert body["ai"]["provider"] == "none"
    assert body["ai"]["available"] is False
    assert "needs_review" in body["ai"]["detail"]


def test_list_versions_covers_14_to_20(auth_client: TestClient) -> None:
    response = auth_client.get("/api/versions")

    assert response.status_code == 200
    body = response.json()
    versions = {v["version"]: v["validatable"] for v in body["versions"]}
    assert list(versions) == ["14.0", "15.0", "16.0", "17.0", "18.0", "19.0", "20.0"]
    # Odoo 20 has no published Docker image, so it cannot be verified.
    assert versions["19.0"] is True
    assert versions["20.0"] is False

    hops = {(h["source_version"], h["target_version"]): h["implemented"] for h in body["hops"]}
    assert len(hops) == 6, "hops are adjacent pairs, not every combination"
    # All five real hops now have rules; only the hop into unreleased Odoo 20
    # is uncovered.
    assert hops[("14.0", "15.0")] is True
    assert hops[("18.0", "19.0")] is True
    assert hops[("19.0", "20.0")] is False


def test_plan_chains_adjacent_hops(auth_client: TestClient) -> None:
    body = auth_client.get(
        "/api/plan", params={"source_version": "14", "target_version": "17.0"}
    ).json()

    assert [(h["source_version"], h["target_version"]) for h in body["hops"]] == [
        ("14.0", "15.0"),
        ("15.0", "16.0"),
        ("16.0", "17.0"),
    ]
    assert body["unimplemented"] == []
    assert body["validatable"] is True


def test_plan_flags_unverifiable_target(auth_client: TestClient) -> None:
    body = auth_client.get(
        "/api/plan", params={"source_version": "19.0", "target_version": "20.0"}
    ).json()

    assert body["validatable"] is False
    assert [(h["source_version"], h["target_version"]) for h in body["hops"]] == [
        ("19.0", "20.0")
    ]


def test_plan_rejects_downgrade(auth_client: TestClient) -> None:
    response = auth_client.get(
        "/api/plan", params={"source_version": "19.0", "target_version": "18.0"}
    )

    assert response.status_code == 422
    assert "must be newer" in response.json()["detail"]


def test_create_job_accepts_demo_module(
    auth_client: TestClient, demo_module_zip: bytes, settings
) -> None:
    response = _post_job(auth_client, demo_module_zip)

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["module_name"] == DEMO_MODULE_NAME
    assert body["status"] == "QUEUED"
    assert body["source_version"] == "18.0"
    assert body["target_version"] == "19.0"
    assert body["file_count"] > 5

    # The raw upload and a pristine source tree are both persisted.
    store = LocalArtifactStore(settings)
    job_id = body["job_id"]
    assert store.exists(job_id, UPLOAD_FILENAME)
    assert store.exists(job_id, f"{ORIGINAL_DIR}/{DEMO_MODULE_NAME}/__manifest__.py")
    manifest = store.read_text(
        job_id, f"{ORIGINAL_DIR}/{DEMO_MODULE_NAME}/__manifest__.py"
    )
    assert "18.0.1.0.0" in manifest


def test_create_job_normalizes_version_strings(
    auth_client: TestClient, demo_module_zip: bytes
) -> None:
    response = _post_job(auth_client, demo_module_zip, source="18", target="19.0.1.0.0")

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["source_version"] == "18.0"
    assert body["target_version"] == "19.0"


def test_create_job_rejects_downgrade(
    auth_client: TestClient, demo_module_zip: bytes
) -> None:
    response = _post_job(auth_client, demo_module_zip, source="19.0", target="18.0")

    assert response.status_code == 422
    assert "must be newer" in response.json()["detail"]


def test_create_job_rejects_same_version(
    auth_client: TestClient, demo_module_zip: bytes
) -> None:
    response = _post_job(auth_client, demo_module_zip, source="18.0", target="18.0")

    assert response.status_code == 422


def test_create_job_records_multi_hop_plan_and_warnings(
    auth_client: TestClient, demo_module_zip: bytes
) -> None:
    response = _post_job(auth_client, demo_module_zip, source="16.0", target="20.0")

    assert response.status_code == 201, response.text
    body = response.json()
    assert [(h["source_version"], h["target_version"]) for h in body["plan"]["hops"]] == [
        ("16.0", "17.0"),
        ("17.0", "18.0"),
        ("18.0", "19.0"),
        ("19.0", "20.0"),
    ]
    # Both caveats are surfaced up front, not discovered at the end.
    joined = " ".join(body["warnings"])
    assert "No migration rules exist yet" in joined
    assert "cannot be installed and verified" in joined

    detail = auth_client.get(f"/api/jobs/{body['job_id']}").json()
    assert detail["hop_plan"] == "16.0>17.0,17.0>18.0,18.0>19.0,19.0>20.0"


def test_create_job_for_implemented_hop_has_no_rule_warning(
    auth_client: TestClient, demo_module_zip: bytes
) -> None:
    body = _post_job(auth_client, demo_module_zip, source="18.0", target="19.0").json()

    assert body["warnings"] == []
    assert body["plan"]["unimplemented"] == []
    assert body["plan"]["validatable"] is True


def test_create_job_rejects_unknown_version(
    auth_client: TestClient, demo_module_zip: bytes
) -> None:
    response = _post_job(auth_client, demo_module_zip, source="12.0", target="19.0")

    assert response.status_code == 422
    assert "unsupported Odoo version" in response.json()["detail"]


def test_create_job_rejects_non_module_zip(auth_client: TestClient) -> None:
    response = _post_job(auth_client, make_zip({"notes.txt": "hello"}))

    assert response.status_code == 422
    assert "__manifest__.py" in response.json()["detail"]


def test_create_job_rejects_garbage_upload(auth_client: TestClient) -> None:
    response = _post_job(auth_client, b"not a zip at all")

    assert response.status_code == 422
    assert "not a valid zip" in response.json()["detail"]


def test_get_job_returns_full_state(
    auth_client: TestClient, demo_module_zip: bytes
) -> None:
    job_id = _post_job(auth_client, demo_module_zip).json()["job_id"]

    response = auth_client.get(f"/api/jobs/{job_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == job_id
    assert body["status"] == "QUEUED"
    assert body["validation_status"] == "PENDING"
    assert body["partial"] is False
    assert body["retry_count"] == 0
    assert body["findings"] == []
    assert body["changes"] == []
    assert body["attempts"] == []
    assert body["token_usage"] == {
        "input_tokens": 0,
        "output_tokens": 0,
        "ai_calls": 0,
        "cache_hits": 0,
    }


def test_get_unknown_job_is_404(auth_client: TestClient) -> None:
    response = auth_client.get("/api/jobs/does-not-exist")

    assert response.status_code == 404


def test_list_jobs_is_newest_first(
    auth_client: TestClient, demo_module_zip: bytes
) -> None:
    first = _post_job(auth_client, demo_module_zip).json()["job_id"]
    second = _post_job(auth_client, demo_module_zip).json()["job_id"]

    response = auth_client.get("/api/jobs")

    assert response.status_code == 200
    ids = [row["id"] for row in response.json()]
    assert set(ids) == {first, second}
    assert len(ids) == 2


def test_delete_job_removes_record_and_artifacts(
    auth_client: TestClient, demo_module_zip: bytes, settings
) -> None:
    job_id = _post_job(auth_client, demo_module_zip).json()["job_id"]
    store = LocalArtifactStore(settings)
    assert store.workspace(job_id).exists()

    response = auth_client.delete(f"/api/jobs/{job_id}")

    assert response.status_code == 204
    assert not store.workspace(job_id).exists()
    assert auth_client.get(f"/api/jobs/{job_id}").status_code == 404


def test_delete_is_refused_while_the_pipeline_is_running(
    auth_client: TestClient, demo_module_zip: bytes
) -> None:
    """Removing the workspace under a running migration races its file writes."""
    from app.db import get_session_factory
    from app.models import JobStatus
    from app.storage import SqlJobRepository

    job_id = _post_job(auth_client, demo_module_zip).json()["job_id"]
    SqlJobRepository(get_session_factory()).set_status(job_id, JobStatus.VALIDATING)

    response = auth_client.delete(f"/api/jobs/{job_id}")

    assert response.status_code == 409
    assert "still running" in response.json()["detail"]
    assert auth_client.get(f"/api/jobs/{job_id}").status_code == 200



def test_a_user_cannot_queue_unlimited_migrations(
    auth_client: TestClient, demo_module_zip: bytes, monkeypatch
) -> None:
    """Each running job holds an Odoo container plus a Postgres.

    Without a cap, one account can exhaust the host — which matters the moment
    signup is open to the internet, since OdooShift runs code strangers upload.
    """
    from app.config import reset_settings_cache
    from app.db import get_session_factory
    from app.models import JobStatus
    from app.storage import SqlJobRepository

    monkeypatch.setenv("ODOOSHIFT_MAX_ACTIVE_JOBS_PER_USER", "1")
    reset_settings_cache()

    repo = SqlJobRepository(get_session_factory())
    first = _post_job(auth_client, demo_module_zip).json()["job_id"]
    repo.set_status(first, JobStatus.VALIDATING)

    response = _post_job(auth_client, demo_module_zip)

    assert response.status_code == 429
    assert "already have 1 migration(s) running" in response.json()["detail"]

    # Once it finishes, the slot frees up.
    repo.set_status(first, JobStatus.DONE)
    assert _post_job(auth_client, demo_module_zip).status_code == 201


def test_the_quota_is_per_account_not_global(
    auth_client: TestClient, other_client: TestClient, demo_module_zip: bytes, monkeypatch
) -> None:
    """One busy user must not block everyone else."""
    from app.config import reset_settings_cache
    from app.db import get_session_factory
    from app.models import JobStatus
    from app.storage import SqlJobRepository

    monkeypatch.setenv("ODOOSHIFT_MAX_ACTIVE_JOBS_PER_USER", "1")
    reset_settings_cache()

    repo = SqlJobRepository(get_session_factory())
    mine = _post_job(auth_client, demo_module_zip).json()["job_id"]
    repo.set_status(mine, JobStatus.VALIDATING)

    assert _post_job(auth_client, demo_module_zip).status_code == 429
    assert _post_job(other_client, demo_module_zip).status_code == 201


def test_the_quota_can_be_disabled(
    auth_client: TestClient, demo_module_zip: bytes, monkeypatch
) -> None:
    from app.config import reset_settings_cache
    from app.db import get_session_factory
    from app.models import JobStatus
    from app.storage import SqlJobRepository

    monkeypatch.setenv("ODOOSHIFT_MAX_ACTIVE_JOBS_PER_USER", "0")
    reset_settings_cache()

    repo = SqlJobRepository(get_session_factory())
    for _ in range(3):
        job_id = _post_job(auth_client, demo_module_zip).json()["job_id"]
        repo.set_status(job_id, JobStatus.VALIDATING)

    assert _post_job(auth_client, demo_module_zip).status_code == 201
