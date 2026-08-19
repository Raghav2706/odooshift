"""Tests for configuration and version normalisation."""

from __future__ import annotations

import pytest

from app.config import (
    KNOWN_VERSIONS,
    VALIDATABLE_VERSIONS,
    VERSION_HOPS,
    Settings,
    implemented_hops,
    normalize_version,
    plan_hops,
    reset_settings_cache,
    unimplemented_hops,
)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("14", "14.0"),
        ("18", "18.0"),
        ("18.0", "18.0"),
        ("19.0.1.0.0", "19.0"),
        ("  20  ", "20.0"),
    ],
)
def test_normalize_version(raw: str, expected: str) -> None:
    assert normalize_version(raw) == expected


@pytest.mark.parametrize("raw", ["", "   ", "abc", "v19", "13.0", "21.0"])
def test_normalize_version_rejects_bad_input(raw: str) -> None:
    with pytest.raises(ValueError):
        normalize_version(raw)


def test_hops_are_adjacent_and_normalized() -> None:
    assert len(VERSION_HOPS) == len(KNOWN_VERSIONS) - 1
    for source, target in VERSION_HOPS:
        assert normalize_version(source) == source
        assert normalize_version(target) == target
        assert KNOWN_VERSIONS.index(target) - KNOWN_VERSIONS.index(source) == 1
    assert implemented_hops() <= set(VERSION_HOPS)


def test_plan_hops_chains_every_intermediate_version() -> None:
    assert plan_hops("18.0", "19.0") == (("18.0", "19.0"),)
    assert plan_hops("14.0", "17.0") == (
        ("14.0", "15.0"),
        ("15.0", "16.0"),
        ("16.0", "17.0"),
    )
    assert len(plan_hops("14.0", "20.0")) == 6


@pytest.mark.parametrize("source,target", [("19.0", "18.0"), ("18.0", "18.0")])
def test_plan_hops_rejects_non_forward_migration(source: str, target: str) -> None:
    with pytest.raises(ValueError, match="must be newer"):
        plan_hops(source, target)


def test_unimplemented_hops_reports_gaps_honestly() -> None:
    """Every real hop now has rules, so nothing between 14 and 19 is a gap."""
    assert unimplemented_hops("18.0", "19.0") == ()
    assert unimplemented_hops("14.0", "19.0") == ()
    # Odoo 20 is unreleased, so the hop into it is still uncovered.
    assert unimplemented_hops("19.0", "20.0") == (("19.0", "20.0"),)


def test_odoo_20_is_known_but_not_validatable() -> None:
    """No published Docker image, so a result targeting it cannot be proven."""
    assert "20.0" in KNOWN_VERSIONS
    assert "20.0" not in VALIDATABLE_VERSIONS
    assert "19.0" in VALIDATABLE_VERSIONS


def test_docker_image_lookup() -> None:
    settings = Settings()

    assert settings.docker_image_for("14.0") == "odoo:14"
    assert settings.docker_image_for("19.0") == "odoo:19"
    with pytest.raises(ValueError):
        settings.docker_image_for("20.0")
    with pytest.raises(ValueError):
        settings.docker_image_for("42.0")


def test_db_url_defaults_inside_data_dir(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ODOOSHIFT_DATA_DIR", str(tmp_path / "d"))
    monkeypatch.delenv("ODOOSHIFT_DB_URL", raising=False)
    reset_settings_cache()

    settings = Settings()

    assert settings.db_url.endswith("odooshift.sqlite")
    assert settings.jobs_dir == settings.data_dir / "jobs"


def test_bounds_are_env_overridable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ODOOSHIFT_MAX_CORRECTION_ATTEMPTS", "5")
    monkeypatch.setenv("ODOOSHIFT_INSTALL_TIMEOUT_SECONDS", "45")
    monkeypatch.setenv("ODOOSHIFT_DOCKER_ENABLED", "no")
    reset_settings_cache()

    settings = Settings()

    assert settings.max_correction_attempts == 5
    assert settings.install_timeout_seconds == 45
    assert settings.docker_enabled is False


def test_invalid_int_env_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ODOOSHIFT_MAX_UPLOAD_BYTES", "twenty")
    reset_settings_cache()

    with pytest.raises(ValueError, match="must be an integer"):
        Settings()


def test_the_suite_can_never_reach_a_real_model() -> None:
    """No test may make a billed API call, whatever sits in the developer's .env.

    Regression test. Only ANTHROPIC_API_KEY was scrubbed, so once a real NVIDIA
    key was added to .env the suite began making live 49B calls -- every e2e test
    that lets the Orchestrator build its own AiTransformer, which is most of
    them. Slow, non-deterministic, and someone's money.
    """
    from app.ai.provider import NullProvider, build_provider, resolve_provider_name
    from app.config import Settings

    settings = Settings()

    assert resolve_provider_name(settings) == "none"
    assert isinstance(build_provider(settings), NullProvider)
    assert settings.nemotron_api_key is None
    assert settings.anthropic_api_key is None


def test_an_orchestrator_built_in_a_test_has_no_live_provider(tmp_path) -> None:
    """The default path, not just the settings: `ai=None` must stay offline."""
    from app.ai.provider import NullProvider
    from app.db import get_session_factory, init_db
    from app.pipeline.orchestrator import Orchestrator
    from app.storage import LocalArtifactStore, SqlJobRepository
    from app.config import get_settings

    init_db()
    settings = get_settings()
    orchestrator = Orchestrator(
        SqlJobRepository(get_session_factory()), LocalArtifactStore(settings)
    )

    assert isinstance(orchestrator._ai.provider, NullProvider)
    assert orchestrator._ai.enabled is False
