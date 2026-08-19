"""Central configuration for OdooShift.

Every tunable lives here and is overridable by environment variable so the
pipeline never hard-codes a limit. Bounds (upload size, retry cap, install
timeout, AI output size) are non-negotiable engineering rules -- see README
section "Safety and bounds".
"""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

#: Project root (the directory containing ``app/``). Relative paths resolve
#: against this rather than the process cwd, so launching uvicorn from a
#: different directory cannot silently create a second data directory.
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Load the project's own .env, by absolute path. Bare `load_dotenv()` searches
# upward from the *current working directory*, so launching from anywhere but
# the project root would silently ignore the file -- and a missing API key looks
# exactly like a deliberate rules-only run. `override=False` keeps a real
# environment variable ahead of the file, which is what deployments expect.
load_dotenv(PROJECT_ROOT / ".env", override=False)


def _resolve_data_dir(raw: str) -> Path:
    """Resolve a data-directory setting against the project root."""
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = PROJECT_ROOT / candidate
    return candidate.resolve()


#: Canonical Odoo version strings understood by the tool, oldest first.
KNOWN_VERSIONS: tuple[str, ...] = (
    "14.0",
    "15.0",
    "16.0",
    "17.0",
    "18.0",
    "19.0",
    "20.0",
)

#: Adjacent hops the knowledge base migrates. Real Odoo upgrades are done one
#: major version at a time (OpenUpgrade works the same way), so a request like
#: 14.0 -> 20.0 is planned as a chain of these hops rather than one rule set.
#: That keeps the KB linear -- 6 rule files instead of 21 version pairs.
#:
#: A hop is listed here once ``app/kb/rules_<src>_to_<tgt>.py`` exists. Hops
#: whose rule module is still empty are reported as such by ``/api/versions``
#: instead of being presented as a clean migration.
VERSION_HOPS: tuple[tuple[str, str], ...] = tuple(
    (KNOWN_VERSIONS[i], KNOWN_VERSIONS[i + 1]) for i in range(len(KNOWN_VERSIONS) - 1)
)

def implemented_hops() -> frozenset[tuple[str, str]]:
    """Hops the knowledge base actually covers, asked of the registry.

    Derived rather than hardcoded so a rule module and the API's coverage claim
    cannot drift apart: adding a rule is what makes a hop "implemented".

    Imported lazily because ``app.kb.rules`` imports this module.
    """
    from app.kb.rules import load_rules

    return load_rules().implemented_hops()

#: Odoo Docker image used to validate a migrated module for a target version.
#: A version absent from this map cannot be validated -- see
#: ``VALIDATABLE_VERSIONS``.
DOCKER_IMAGE_BY_VERSION: dict[str, str] = {
    "14.0": "odoo:14",
    "15.0": "odoo:15",
    "16.0": "odoo:16",
    "17.0": "odoo:17",
    "18.0": "odoo:18",
    "19.0": "odoo:19",
    # Odoo 20 has no published Docker image yet. Migrations targeting it run to
    # REPORTING with validation SKIPPED, and are reported as unverified.
}

#: Target versions the sandbox can actually install and therefore verify.
VALIDATABLE_VERSIONS: frozenset[str] = frozenset(DOCKER_IMAGE_BY_VERSION)


def version_index(version: str) -> int:
    """Position of a canonical version in :data:`KNOWN_VERSIONS`."""
    return KNOWN_VERSIONS.index(version)


def plan_hops(source: str, target: str) -> tuple[tuple[str, str], ...]:
    """Return the adjacent hops needed to migrate ``source`` to ``target``.

    ``plan_hops("14.0", "17.0")`` yields the 14→15, 15→16 and 16→17 hops.
    Raises :class:`ValueError` when the target is not strictly newer than the
    source -- downgrades are not a migration this tool performs.
    """
    start, end = version_index(source), version_index(target)
    if end <= start:
        raise ValueError(
            f"target {target} must be newer than source {source}; "
            "downgrades are not supported"
        )
    return tuple(
        (KNOWN_VERSIONS[i], KNOWN_VERSIONS[i + 1]) for i in range(start, end)
    )


def unimplemented_hops(source: str, target: str) -> tuple[tuple[str, str], ...]:
    """Hops in the plan that have no rules yet, so callers can be told."""
    covered = implemented_hops()
    return tuple(h for h in plan_hops(source, target) if h not in covered)


def normalize_version(raw: str) -> str:
    """Return the canonical ``<major>.0`` form of an Odoo version string.

    Accepts ``"19"``, ``"19.0"``, ``"19.0.1.0.0"`` and whitespace padding.
    Raises :class:`ValueError` if the value is not a recognised version.
    """
    candidate = (raw or "").strip()
    if not candidate:
        raise ValueError("version must not be empty")
    major = candidate.split(".", 1)[0]
    if not major.isdigit():
        raise ValueError(f"unrecognised Odoo version: {raw!r}")
    canonical = f"{int(major)}.0"
    if canonical not in KNOWN_VERSIONS:
        raise ValueError(f"unsupported Odoo version: {raw!r}")
    return canonical


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError as exc:  # pragma: no cover - operator error
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _load_or_create_secret(data_dir: Path) -> str:
    """Return the session-signing secret, generating one on first run.

    Persisting it means a dev restart does not invalidate every session. In
    production ``ODOOSHIFT_SECRET_KEY`` should be set explicitly: a file-backed
    secret cannot be shared across hosts, and rotating it logs everyone out.
    """
    path = data_dir / ".secret_key"
    if path.exists():
        existing = path.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    secret = secrets.token_urlsafe(48)
    data_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(secret, encoding="utf-8")
    try:  # best effort on POSIX; Windows ACLs are left alone
        path.chmod(0o600)
    except OSError:  # pragma: no cover - platform dependent
        pass
    return secret


@dataclass(frozen=True)
class Settings:
    """Immutable runtime settings, built once from the environment."""

    # storage
    data_dir: Path = field(
        default_factory=lambda: _resolve_data_dir(
            os.getenv("ODOOSHIFT_DATA_DIR", "./data")
        )
    )
    db_url: str = field(
        default_factory=lambda: os.getenv("ODOOSHIFT_DB_URL", "")
    )

    # AI
    #: ``nemotron`` | ``anthropic`` | ``none`` | ``auto``. ``auto`` prefers
    #: Nemotron when it is configured, falls back to Anthropic, and settles on
    #: ``none`` -- a supported state in which the rules-only pipeline still runs
    #: and anything needing judgement is reported as ``needs_review``.
    ai_provider: str = field(
        default_factory=lambda: os.getenv("ODOOSHIFT_AI_PROVIDER", "auto")
    )
    ai_max_output_tokens: int = field(
        default_factory=lambda: _env_int("ODOOSHIFT_AI_MAX_OUTPUT_TOKENS", 8000)
    )
    ai_timeout_seconds: int = field(
        default_factory=lambda: _env_int("ODOOSHIFT_AI_TIMEOUT_SECONDS", 180)
    )
    #: Largest file handed to a model. A file bigger than this is reported as
    #: needs-review rather than truncated: half a file is worse than no answer.
    ai_max_input_chars: int = field(
        default_factory=lambda: _env_int("ODOOSHIFT_AI_MAX_INPUT_CHARS", 120_000)
    )
    #: Cache identical (span, hop, model) transforms. Turn off to force fresh
    #: calls when comparing model behaviour.
    ai_cache_enabled: bool = field(
        default_factory=lambda: _env_bool("ODOOSHIFT_AI_CACHE_ENABLED", True)
    )

    # -- Nemotron (NVIDIA open models) --
    #: Any OpenAI-compatible endpoint: NVIDIA NIM as shipped, or a self-hosted
    #: vLLM / SGLang / Ollama / llama.cpp server. Only this and the model name
    #: change between hosted and local serving.
    nemotron_base_url: str = field(
        default_factory=lambda: os.getenv(
            "ODOOSHIFT_NEMOTRON_BASE_URL", "https://integrate.api.nvidia.com/v1"
        )
    )
    nemotron_api_key: str | None = field(
        default_factory=lambda: os.getenv("ODOOSHIFT_NEMOTRON_API_KEY")
        or os.getenv("NVIDIA_API_KEY")
        or None
    )
    nemotron_model: str = field(
        default_factory=lambda: os.getenv(
            "ODOOSHIFT_NEMOTRON_MODEL", "nvidia/llama-3.3-nemotron-super-49b-v1"
        )
    )
    #: Nemotron reasoning models gate their chain-of-thought on a system-prompt
    #: line. Left off: the reply must be one JSON object, and a reasoning trace
    #: is one more thing to strip before parsing.
    nemotron_reasoning: bool = field(
        default_factory=lambda: _env_bool("ODOOSHIFT_NEMOTRON_REASONING", False)
    )

    # -- Anthropic --
    anthropic_api_key: str | None = field(
        default_factory=lambda: os.getenv("ANTHROPIC_API_KEY") or None
    )
    ai_model: str = field(
        default_factory=lambda: os.getenv("ODOOSHIFT_AI_MODEL", "claude-sonnet-4-6")
    )

    # upload bounds
    max_upload_bytes: int = field(
        default_factory=lambda: _env_int("ODOOSHIFT_MAX_UPLOAD_BYTES", 20 * 1024 * 1024)
    )
    max_uncompressed_bytes: int = field(
        default_factory=lambda: _env_int(
            "ODOOSHIFT_MAX_UNCOMPRESSED_BYTES", 200 * 1024 * 1024
        )
    )
    max_zip_entries: int = field(
        default_factory=lambda: _env_int("ODOOSHIFT_MAX_ZIP_ENTRIES", 5000)
    )

    # pipeline bounds
    max_correction_attempts: int = field(
        default_factory=lambda: _env_int("ODOOSHIFT_MAX_CORRECTION_ATTEMPTS", 3)
    )
    #: Concurrent running jobs allowed per account. Each job holds an Odoo
    #: container plus a Postgres, so this is really "how many simultaneous 2 GB
    #: installs may one user start". Without a cap, a single account can exhaust
    #: the host -- which matters the moment signup is open to the internet.
    max_active_jobs_per_user: int = field(
        default_factory=lambda: _env_int("ODOOSHIFT_MAX_ACTIVE_JOBS_PER_USER", 2)
    )
    #: Whether ``POST /api/jobs`` starts the pipeline immediately. Turn off to
    #: accept uploads while workers are down (or, in tests, to inspect a job in
    #: its QUEUED state without racing a running pipeline).
    autorun_pipeline: bool = field(
        default_factory=lambda: _env_bool("ODOOSHIFT_AUTORUN_PIPELINE", True)
    )

    # auth
    #: Signs the session cookie. Generated and persisted on first run for dev
    #: convenience; set explicitly in production so restarts don't log everyone
    #: out and so multiple workers agree.
    secret_key: str = field(default_factory=lambda: os.getenv("ODOOSHIFT_SECRET_KEY", ""))
    session_max_age_seconds: int = field(
        default_factory=lambda: _env_int(
            "ODOOSHIFT_SESSION_MAX_AGE_SECONDS", 14 * 24 * 3600
        )
    )
    #: Set to false only when serving over plain HTTP on localhost.
    cookie_secure: bool = field(
        default_factory=lambda: _env_bool("ODOOSHIFT_COOKIE_SECURE", False)
    )

    # docker sandbox
    docker_enabled: bool = field(
        default_factory=lambda: _env_bool("ODOOSHIFT_DOCKER_ENABLED", True)
    )
    install_timeout_seconds: int = field(
        default_factory=lambda: _env_int("ODOOSHIFT_INSTALL_TIMEOUT_SECONDS", 120)
    )
    container_memory: str = field(
        default_factory=lambda: os.getenv("ODOOSHIFT_CONTAINER_MEMORY", "2g")
    )
    postgres_image: str = field(
        default_factory=lambda: os.getenv("ODOOSHIFT_POSTGRES_IMAGE", "postgres:15")
    )

    def __post_init__(self) -> None:
        if not self.secret_key:
            object.__setattr__(self, "secret_key", _load_or_create_secret(self.data_dir))
        if not self.db_url:
            # Default DB lives inside data_dir so a single directory holds all state.
            object.__setattr__(
                self,
                "db_url",
                f"sqlite+pysqlite:///{(self.data_dir / 'odooshift.sqlite').as_posix()}",
            )

    @property
    def jobs_dir(self) -> Path:
        """Root directory holding one sub-directory per job."""
        return self.data_dir / "jobs"

    @property
    def cache_db_path(self) -> Path:
        """SQLite file backing the AI transform cache."""
        return self.data_dir / "ai_cache.sqlite"

    @property
    def nemotron_configured(self) -> bool:
        """Whether Nemotron can be reached.

        A key is the usual signal, but a self-hosted endpoint often needs none,
        so pointing ``base_url`` away from NVIDIA's hosted API counts as
        configuration on its own.
        """
        if self.nemotron_api_key:
            return True
        return "integrate.api.nvidia.com" not in self.nemotron_base_url

    def docker_image_for(self, version: str) -> str:
        """Return the Odoo Docker image tag for a canonical version string."""
        try:
            return DOCKER_IMAGE_BY_VERSION[version]
        except KeyError as exc:  # pragma: no cover - guarded by normalize_version
            raise ValueError(f"no Docker image mapped for version {version!r}") from exc


_settings: Settings | None = None


def get_settings() -> Settings:
    """Return the process-wide :class:`Settings` singleton."""
    global _settings
    if _settings is None:
        _settings = Settings()
        _settings.data_dir.mkdir(parents=True, exist_ok=True)
        _settings.jobs_dir.mkdir(parents=True, exist_ok=True)
    return _settings


def reset_settings_cache() -> None:
    """Drop the cached settings so tests can re-read a patched environment."""
    global _settings
    _settings = None
