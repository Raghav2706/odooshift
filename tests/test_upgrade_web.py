"""The one-click upgrade page and its API, against an in-memory Odoo."""

from __future__ import annotations

import io
import json
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from app.upgrade import web
from app.upgrade.snapshot import COUNT
from tests.conftest import DEMO_MODULE_DIR, DEMO_MODULE_NAME
from tests.test_upgrade import ROWS, FakeReader, _values

SECRET = "sk-prod-never-store-me"
STAGING_SECRET = "sk-staging-never-store-me"
PROD = "https://zafco.odoo.com"
STAGING = "https://zafco-staging-1.dev.odoo.com"


class InstanceReader(FakeReader):
    """A FakeReader that also lists installed modules."""

    def __init__(self, version: str, values: dict, rows: list[dict]) -> None:
        super().__init__(version, values)
        self.rows = rows

    def search_read(self, model, domain, fields, *, limit=0, order=None):
        return self.rows if model == "ir.module.module" else []


@pytest.fixture
def odoo(monkeypatch):
    """URL -> reader; every connection the API opens is recorded."""
    rows = ROWS + [{"name": DEMO_MODULE_NAME, "author": "", "license": "LGPL-3",
                    "installed_version": "18.0.1.0", "state": "installed", "website": ""}]
    instances = {
        PROD: InstanceReader("18.0+e", _values(), rows),
        STAGING: InstanceReader("19.0+e", _values(), rows),
    }
    opened = []

    def factory(connection):
        opened.append(connection)
        return instances[connection.url]

    monkeypatch.setattr(web, "READER_FACTORY", factory)
    monkeypatch.setattr(web, "OCA_FETCH", lambda url: 200)
    instances["opened"] = opened
    return instances


def _repo_zip() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path in DEMO_MODULE_DIR.rglob("*"):
            if path.is_file():
                rel = path.relative_to(DEMO_MODULE_DIR).as_posix()
                archive.write(path, f"zafco-odoo-main/custom/{DEMO_MODULE_NAME}/{rel}")
        archive.writestr("zafco-odoo-main/README.md", "checkout")
    return buffer.getvalue()


def _form(**overrides) -> dict:
    form = {"url": PROD, "database": "zafco-main", "login": "bot@zafco.com",
            "api_key": SECRET, "target_version": "19.0", "profile": "zafco",
            "check_oca": "true", "take_baseline": "true"}
    form.update(overrides)
    return form


def _wait(client: TestClient, run_id: str, timeout: float = 120.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        run = client.get(f"/api/upgrade/runs/{run_id}").json()
        if run["status"] not in ("queued", "running", "verifying"):
            return run
        time.sleep(0.1)
    raise AssertionError(f"run {run_id} did not finish: {run}")


def _start(client: TestClient, *, repo: bool = True, **overrides) -> dict:
    files = {"repository": ("repo.zip", _repo_zip(), "application/zip")} if repo else None
    response = client.post("/api/upgrade/runs", data=_form(**overrides), files=files)
    assert response.status_code == 201, response.text
    return response.json()


# --- pages ---------------------------------------------------------------------


def test_page_requires_sign_in(client: TestClient) -> None:
    response = client.get("/upgrade")
    assert response.status_code == 303
    assert response.headers["location"].startswith("/?auth=login")


def test_page_and_options_for_signed_in_user(auth_client: TestClient) -> None:
    page = auth_client.get("/upgrade")
    assert page.status_code == 200 and "upgradeApp()" in page.text
    options = auth_client.get("/api/upgrade/options").json()
    assert [p["key"] for p in options["profiles"]] == ["zafco"]
    assert {c["id"] for c in options["profiles"][0]["companies"]} == {50, 56, 70, 100, 61, 97, 98, 99, 74}
    assert [s["key"] for s in options["steps"]][0] == "inventory"
    assert "19.0" in options["module_lists"]


def test_api_requires_sign_in(client: TestClient) -> None:
    assert client.get("/api/upgrade/runs").status_code == 401
    assert client.post("/api/upgrade/runs", data=_form()).status_code == 401


# --- prepare ------------------------------------------------------------------------


def test_one_click_prepare_end_to_end(auth_client: TestClient, odoo, settings) -> None:
    run = _start(auth_client)
    run = _wait(auth_client, run["id"])

    assert run["status"] == "done", run
    assert run["summary"]["counts"]["own"] > 0
    assert run["summary"]["migrated"] == 1
    assert all(state in ("done", "warn") for state in run["steps"].values()), run["steps"]
    [migration] = run["migrations"]
    assert migration["module"] == DEMO_MODULE_NAME and migration["status"] == "DONE"
    assert run["has_baseline"] is True
    assert "owner_id" not in run

    # Only production was read, with the key given.
    assert [c.url for c in odoo["opened"]] == [PROD]
    assert odoo["opened"][0].secret == SECRET

    plan = auth_client.get(f"/api/upgrade/runs/{run['id']}/plan")
    assert plan.status_code == 200 and "Odoo 18.0 → 19.0" in plan.text

    download = auth_client.get(f"/api/upgrade/runs/{run['id']}/download")
    assert download.status_code == 200
    names = zipfile.ZipFile(io.BytesIO(download.content)).namelist()
    assert any(n.endswith(f"addons/{DEMO_MODULE_NAME}/__manifest__.py") for n in names)
    assert any(n.endswith("UPGRADE_PLAN.md") for n in names)
    assert any(n.endswith("baseline.json") for n in names)

    run_dir = settings.data_dir / "upgrades" / run["id"]
    assert not (run_dir / "repo").exists()  # the upload is gone after the run
    # The key is nowhere on disk.
    for path in run_dir.rglob("*"):
        if path.is_file():
            assert SECRET.encode() not in path.read_bytes(), path

    listed = auth_client.get("/api/upgrade/runs").json()
    assert [r["id"] for r in listed] == [run["id"]]


def test_prepare_without_repository_lists_own_code(auth_client: TestClient, odoo) -> None:
    run = _wait(auth_client, _start(auth_client, repo=False, check_oca="false")["id"])
    assert run["status"] == "done"
    assert run["migrations"] == []
    plan = auth_client.get(f"/api/upgrade/runs/{run['id']}/plan").text
    assert "No repository checkout given" in plan and "`zafco_stock`" in plan


def test_events_replay_and_close(auth_client: TestClient, odoo) -> None:
    run = _wait(auth_client, _start(auth_client, repo=False)["id"])
    with auth_client.stream("GET", f"/api/upgrade/runs/{run['id']}/events") as response:
        body = "".join(response.iter_text())
    assert "event: log" in body and "event: done" in body
    assert SECRET not in body


def test_downgrade_is_reported_as_failure(auth_client: TestClient, odoo) -> None:
    run = _wait(auth_client, _start(auth_client, repo=False, target_version="17.0")["id"])
    assert run["status"] == "failed"
    assert run["error"]


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"url": "http://zafco.odoo.com"}, "https"),
        ({"url": "zafco.odoo.com"}, "URL"),
        ({"api_key": ""}, None),
        ({"target_version": "99.0"}, "unknown target"),
        ({"profile": "nobody"}, "unknown profile"),
        ({"cutoff": "yesterday"}, "cutoff"),
    ],
)
def test_bad_input_is_refused(auth_client: TestClient, odoo, overrides, message) -> None:
    response = auth_client.post("/api/upgrade/runs", data=_form(**overrides))
    assert response.status_code == 422
    if message:
        assert message in response.json()["detail"]
    assert auth_client.get("/api/upgrade/runs").json() == []


def _zip_with(name: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(name, "x")
    return buffer.getvalue()


@pytest.mark.parametrize("payload", [b"not a zip", _zip_with("../../escape.py"), _zip_with("/abs.py")])
def test_unsafe_repository_is_refused(auth_client: TestClient, odoo, settings, payload) -> None:
    response = auth_client.post(
        "/api/upgrade/runs", data=_form(),
        files={"repository": ("repo.zip", payload, "application/zip")},
    )
    assert response.status_code == 422
    assert not (settings.data_dir.parent / "escape.py").exists()
    assert auth_client.get("/api/upgrade/runs").json() == []


def test_runs_are_private(auth_client: TestClient, other_client: TestClient, odoo) -> None:
    run = _wait(auth_client, _start(auth_client, repo=False)["id"])
    for path in ("", "/plan", "/download", "/events", "/verification"):
        assert other_client.get(f"/api/upgrade/runs/{run['id']}{path}").status_code == 404
    assert other_client.get("/api/upgrade/runs").json() == []
    assert other_client.delete(f"/api/upgrade/runs/{run['id']}").status_code == 404


def test_restart_marks_run_interrupted(auth_client: TestClient, odoo, settings) -> None:
    run = _wait(auth_client, _start(auth_client, repo=False)["id"])
    path = settings.data_dir / "upgrades" / run["id"] / "run.json"
    record = json.loads(path.read_text())
    record["status"] = "running"
    path.write_text(json.dumps(record))
    shown = auth_client.get(f"/api/upgrade/runs/{run['id']}").json()
    assert shown["status"] == "interrupted"


def test_delete_run(auth_client: TestClient, odoo, settings) -> None:
    run = _wait(auth_client, _start(auth_client, repo=False)["id"])
    assert auth_client.delete(f"/api/upgrade/runs/{run['id']}").status_code == 204
    assert not (settings.data_dir / "upgrades" / run["id"]).exists()


# --- verify ---------------------------------------------------------------------------


def _verify(client: TestClient, run_id: str, **overrides):
    form = {"url": STAGING, "database": "zafco-staging-1", "login": "bot@zafco.com",
            "api_key": STAGING_SECRET}
    form.update(overrides)
    return client.post(f"/api/upgrade/runs/{run_id}/verify", data=form)


def test_verify_passes_when_totals_match(auth_client: TestClient, odoo, settings) -> None:
    run = _wait(auth_client, _start(auth_client, repo=False)["id"])
    response = _verify(auth_client, run["id"], source_api_key=SECRET)
    assert response.status_code == 200, response.text
    run = _wait(auth_client, run["id"])
    assert run["verification"]["status"] == "passed", run["verification"]
    assert run["verification"]["passed"] is True
    report = auth_client.get(f"/api/upgrade/runs/{run['id']}/verification")
    assert report.status_code == 200 and "PASS" in report.text
    # Staging and (for drift) production were read; neither key was kept.
    assert [c.url for c in odoo["opened"][-2:]] == [STAGING, PROD]
    for path in (settings.data_dir / "upgrades").rglob("*"):
        if path.is_file():
            assert STAGING_SECRET.encode() not in path.read_bytes()


def test_verify_fails_when_a_total_moved(auth_client: TestClient, odoo) -> None:
    run = _wait(auth_client, _start(auth_client, repo=False)["id"])
    odoo[STAGING].values["sale.order"][50] = {COUNT: 2, "amount_total": 499.0}
    assert _verify(auth_client, run["id"]).status_code == 200
    run = _wait(auth_client, run["id"])
    assert run["verification"]["status"] == "failed"
    assert run["verification"]["failures"] >= 1
    assert "FAIL" in auth_client.get(f"/api/upgrade/runs/{run['id']}/verification").text


def test_verify_refuses_production_as_staging(auth_client: TestClient, odoo) -> None:
    run = _wait(auth_client, _start(auth_client, repo=False)["id"])
    response = _verify(auth_client, run["id"], url=PROD, database="zafco-main")
    assert response.status_code == 422
    assert "same database" in response.json()["detail"]


def test_verify_needs_a_baseline(auth_client: TestClient, odoo) -> None:
    run = _wait(auth_client, _start(auth_client, repo=False, take_baseline="false")["id"])
    assert run["has_baseline"] is False
    assert _verify(auth_client, run["id"]).status_code == 409
