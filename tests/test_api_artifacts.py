"""Tests for the artifact endpoints the frontend depends on.

The pipeline stages that populate ``migrated/``, ``report.md`` and
``migrated.zip`` land in later phases, so these tests write those artifacts
directly to assert the HTTP contract the UI is coded against.
"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from app.db import get_session_factory
from app.models import (
    Attempt,
    AttemptStage,
    Change,
    ChangeSource,
    Confidence,
    Detector,
    Finding,
    FindingStatus,
    ValidationStatus,
)
from app.storage import (
    MIGRATED_DIR,
    MIGRATED_ZIP_FILENAME,
    REPORT_FILENAME,
    LocalArtifactStore,
    SqlJobRepository,
)
from tests.conftest import DEMO_MODULE_NAME


def _create_job(auth_client: TestClient, demo_module_zip: bytes) -> str:
    response = auth_client.post(
        "/api/jobs",
        files={"file": ("demo.zip", demo_module_zip, "application/zip")},
        data={"source_version": "18.0", "target_version": "19.0"},
    )
    assert response.status_code == 201, response.text
    return response.json()["job_id"]


def _repo() -> SqlJobRepository:
    return SqlJobRepository(get_session_factory())


def test_files_endpoint_before_migration_is_all_unchanged(
    auth_client: TestClient, demo_module_zip: bytes
) -> None:
    job_id = _create_job(auth_client, demo_module_zip)

    response = auth_client.get(f"/api/jobs/{job_id}/files")

    assert response.status_code == 200
    entries = response.json()
    assert entries, "expected the original tree to be listed"
    paths = {e["file_path"] for e in entries}
    assert "models/sale_order.py" in paths
    assert all(e["disposition"] == "unchanged" for e in entries)
    assert all(e["in_original"] and not e["in_migrated"] for e in entries)


def test_files_endpoint_reflects_changes_and_reviews(
    auth_client: TestClient, demo_module_zip: bytes, settings
) -> None:
    job_id = _create_job(auth_client, demo_module_zip)
    repo = _repo()
    store = LocalArtifactStore(settings)

    store.write_text(
        job_id,
        f"{MIGRATED_DIR}/{DEMO_MODULE_NAME}/models/sale_order.py",
        "# migrated\n",
    )
    store.write_text(
        job_id,
        f"{MIGRATED_DIR}/{DEMO_MODULE_NAME}/static/src/js/discount_widget.js",
        "// migrated\n",
    )

    finding_ids = repo.add_findings(
        job_id,
        [
            Finding(
                file_path="models/sale_order.py",
                category="orm_decorator",
                detector=Detector.AST,
                confidence=Confidence.HIGH,
                kb_rule_id="py.api_multi_removal",
                message="@api.multi is a no-op",
                status=FindingStatus.AUTO_FIXED,
            ),
            Finding(
                file_path="static/src/js/discount_widget.js",
                category="legacy_js",
                detector=Detector.JS,
                confidence=Confidence.REVIEW,
                kb_rule_id="js.odoo_define",
                message="odoo.define() is legacy",
                status=FindingStatus.NEEDS_REVIEW,
                review_reason="JS correctness is not provable by install",
            ),
        ],
    )
    repo.add_change(
        job_id,
        Change(
            finding_id=finding_ids[0],
            file_path="models/sale_order.py",
            old_hash="a" * 64,
            new_hash="b" * 64,
            source=ChangeSource.RULE,
            kb_rule_id="py.api_multi_removal",
            rationale="Removed the redundant @api.multi decorator.",
        ),
    )

    entries = {e["file_path"]: e for e in auth_client.get(f"/api/jobs/{job_id}/files").json()}

    assert entries["models/sale_order.py"]["disposition"] == "auto_fixed"
    assert entries["models/sale_order.py"]["change_count"] == 1
    assert entries["models/sale_order.py"]["in_migrated"] is True
    # needs_review outranks auto_fixed, so a reviewer can't miss it.
    assert entries["static/src/js/discount_widget.js"]["disposition"] == "needs_review"
    assert entries["views/sale_order_views.xml"]["disposition"] == "unchanged"


def test_diff_endpoint_returns_both_sides(
    auth_client: TestClient, demo_module_zip: bytes, settings
) -> None:
    job_id = _create_job(auth_client, demo_module_zip)
    store = LocalArtifactStore(settings)
    store.write_text(
        job_id,
        f"{MIGRATED_DIR}/{DEMO_MODULE_NAME}/models/sale_order.py",
        "# migrated to 19.0\n",
    )

    response = auth_client.get(f"/api/jobs/{job_id}/diff/models/sale_order.py")

    assert response.status_code == 200
    body = response.json()
    assert body["file_path"] == "models/sale_order.py"
    assert "@api.multi" in body["old_content"]
    assert body["new_content"] == "# migrated to 19.0\n"
    assert body["changed"] is True


def test_diff_endpoint_marks_unmigrated_file_unchanged(
    auth_client: TestClient, demo_module_zip: bytes
) -> None:
    job_id = _create_job(auth_client, demo_module_zip)

    body = auth_client.get(f"/api/jobs/{job_id}/diff/models/sale_order.py").json()

    assert body["old_content"] is not None
    assert body["new_content"] is None
    assert body["changed"] is True


def test_diff_endpoint_includes_audit_rows(
    auth_client: TestClient, demo_module_zip: bytes
) -> None:
    job_id = _create_job(auth_client, demo_module_zip)
    repo = _repo()
    repo.add_change(
        job_id,
        Change(
            file_path="views/sale_order_views.xml",
            old_hash="c" * 64,
            new_hash="d" * 64,
            source=ChangeSource.AI,
            kb_rule_id="xml.attrs_to_python",
            rationale="Translated the attrs domain to a Python expression.",
        ),
    )

    body = auth_client.get(f"/api/jobs/{job_id}/diff/views/sale_order_views.xml").json()

    assert len(body["changes"]) == 1
    assert body["changes"][0]["source"] == "ai"
    assert body["changes"][0]["rationale"].startswith("Translated")


def test_diff_endpoint_404s_for_unknown_file(
    auth_client: TestClient, demo_module_zip: bytes
) -> None:
    job_id = _create_job(auth_client, demo_module_zip)

    response = auth_client.get(f"/api/jobs/{job_id}/diff/models/nope.py")

    assert response.status_code == 404


def test_diff_endpoint_rejects_traversal(
    auth_client: TestClient, demo_module_zip: bytes
) -> None:
    job_id = _create_job(auth_client, demo_module_zip)

    response = auth_client.get(f"/api/jobs/{job_id}/diff/..%2F..%2Fupload.zip")

    assert response.status_code in (400, 404)


def test_report_endpoint_409s_until_written(
    auth_client: TestClient, demo_module_zip: bytes
) -> None:
    job_id = _create_job(auth_client, demo_module_zip)

    response = auth_client.get(f"/api/jobs/{job_id}/report")

    assert response.status_code == 409
    assert "not available yet" in response.json()["detail"]


def test_job_detail_reports_artifact_availability(
    auth_client: TestClient, demo_module_zip: bytes, settings
) -> None:
    """The UI enables its download buttons from this, not from HEAD probes."""
    job_id = _create_job(auth_client, demo_module_zip)

    assert auth_client.get(f"/api/jobs/{job_id}").json()["artifacts"] == {
        "report": False,
        "zip": False,
    }

    store = LocalArtifactStore(settings)
    store.write_text(job_id, REPORT_FILENAME, "# report\n")
    store.write_bytes(job_id, MIGRATED_ZIP_FILENAME, demo_module_zip)

    assert auth_client.get(f"/api/jobs/{job_id}").json()["artifacts"] == {
        "report": True,
        "zip": True,
    }


def test_report_endpoint_serves_markdown(
    auth_client: TestClient, demo_module_zip: bytes, settings
) -> None:
    job_id = _create_job(auth_client, demo_module_zip)
    LocalArtifactStore(settings).write_text(
        job_id, REPORT_FILENAME, "# Migration report\n\nAll good.\n"
    )

    response = auth_client.get(f"/api/jobs/{job_id}/report")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/markdown")
    assert "# Migration report" in response.text


def test_download_endpoint_409s_until_packaged(
    auth_client: TestClient, demo_module_zip: bytes
) -> None:
    job_id = _create_job(auth_client, demo_module_zip)

    response = auth_client.get(f"/api/jobs/{job_id}/download")

    assert response.status_code == 409


def test_download_endpoint_serves_zip(
    auth_client: TestClient, demo_module_zip: bytes, settings
) -> None:
    job_id = _create_job(auth_client, demo_module_zip)
    LocalArtifactStore(settings).write_bytes(
        job_id, MIGRATED_ZIP_FILENAME, demo_module_zip
    )

    response = auth_client.get(f"/api/jobs/{job_id}/download")

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert DEMO_MODULE_NAME in response.headers["content-disposition"]


def test_events_endpoint_replays_history_and_closes(
    auth_client: TestClient, demo_module_zip: bytes
) -> None:
    from app.pipeline.events import bus

    job_id = _create_job(auth_client, demo_module_zip)
    bus.publish(job_id, "stage", "analyzing", status="ANALYZING")
    bus.publish(job_id, "log", "odoo: loading base", level="info")
    bus.publish(job_id, "done", "migration complete", level="success", partial=False)

    with auth_client.stream("GET", f"/api/jobs/{job_id}/events") as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        body = "".join(response.iter_text())

    assert "event: stage" in body
    assert "event: log" in body
    assert "event: done" in body

    payloads = [
        json.loads(line[len("data: ") :])
        for line in body.splitlines()
        if line.startswith("data: ")
    ]
    assert [p["kind"] for p in payloads] == ["stage", "log", "done"]
    assert payloads[0]["data"]["status"] == "ANALYZING"
    assert payloads[2]["level"] == "success"


def test_events_endpoint_honours_last_event_id(
    auth_client: TestClient, demo_module_zip: bytes
) -> None:
    from app.pipeline.events import bus

    job_id = _create_job(auth_client, demo_module_zip)
    bus.publish(job_id, "log", "first")
    bus.publish(job_id, "log", "second")
    bus.publish(job_id, "done", "finished")

    with auth_client.stream(
        "GET", f"/api/jobs/{job_id}/events", headers={"Last-Event-ID": "1"}
    ) as response:
        body = "".join(response.iter_text())

    assert "first" not in body
    assert "second" in body


def test_events_endpoint_404s_for_unknown_job(auth_client: TestClient) -> None:
    with auth_client.stream("GET", "/api/jobs/nope/events") as response:
        assert response.status_code == 404


def test_attempts_are_exposed_for_the_tracker(
    auth_client: TestClient, demo_module_zip: bytes
) -> None:
    job_id = _create_job(auth_client, demo_module_zip)
    repo = _repo()
    repo.add_attempt(
        job_id,
        Attempt(
            attempt_no=0,
            stage=AttemptStage.VALIDATE,
            status=ValidationStatus.FAILED,
            exit_code=1,
            log="Traceback ...",
            target_file="models/sale_order.py",
        ),
    )
    repo.add_attempt(
        job_id,
        Attempt(
            attempt_no=1,
            stage=AttemptStage.VALIDATE,
            status=ValidationStatus.PASSED,
            exit_code=0,
            log="Modules loaded.",
        ),
    )

    attempts = auth_client.get(f"/api/jobs/{job_id}").json()["attempts"]

    assert [a["attempt_no"] for a in attempts] == [0, 1]
    assert [a["status"] for a in attempts] == ["FAILED", "PASSED"]


def test_static_assets_are_served(auth_client: TestClient) -> None:
    assert auth_client.get("/static/theme.css").status_code == 200
    assert auth_client.get("/static/landing.css").status_code == 200
    assert auth_client.get("/static/app.js").status_code == 200

