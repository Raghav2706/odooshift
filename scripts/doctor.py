"""Report whether the sandbox and the AI provider are actually usable.

Run this before blaming a job's ``SKIPPED`` validation on the pipeline::

    python scripts/doctor.py

Checks the daemon, the images, and the configured model, and prints the exact
next step for whatever is missing. Read-only: it pulls nothing and starts
nothing.
"""

from __future__ import annotations

import platform
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import (  # noqa: E402
    DOCKER_IMAGE_BY_VERSION,
    Settings,
    get_settings,
)

OK = "  [ok]  "
BAD = "  [--]  "
WARN = "  [??]  "


def _heading(text: str) -> None:
    print(f"\n{text}\n{'-' * len(text)}")


def check_docker(settings: Settings) -> bool:
    """Report on the daemon and the images the sandbox needs."""
    _heading("Sandbox (Docker)")

    if not settings.docker_enabled:
        print(f"{WARN}validation is disabled by ODOOSHIFT_DOCKER_ENABLED=false")
        print("        Unset it to let jobs be verified.")
        return False

    try:
        import docker
    except ImportError:
        print(f"{BAD}the 'docker' package is not installed")
        print("        pip install -r requirements.txt")
        return False

    try:
        client = docker.from_env(timeout=10)
        client.ping()
    except Exception as exc:
        print(f"{BAD}no usable Docker daemon: {type(exc).__name__}: {exc}")
        _print_install_hint()
        return False

    version = client.version().get("Version", "unknown")
    print(f"{OK}daemon reachable (Docker {version})")

    # Images are pulled on demand, so a miss is information, not a failure.
    wanted = [settings.postgres_image, *sorted(set(DOCKER_IMAGE_BY_VERSION.values()))]
    missing = []
    for tag in wanted:
        try:
            client.images.get(tag)
            print(f"{OK}{tag} present")
        except Exception:
            missing.append(tag)
            print(f"{WARN}{tag} not pulled yet (the first job will fetch it)")

    if missing:
        print("\n        To pre-pull and avoid a slow first run:")
        for tag in missing:
            print(f"          docker pull {tag}")
    return True


def _print_install_hint() -> None:
    """Platform-specific setup, printed only when the daemon is unreachable."""
    if platform.system() != "Windows":
        print("        Start Docker, then re-run this script.")
        return

    print("\n        Docker Desktop on Windows needs WSL2. In an ADMIN terminal:")
    print("          wsl --install")
    print("          # reboot, then install Docker Desktop:")
    print("          winget install -e --id Docker.DockerDesktop")
    print("          # reboot again, launch Docker Desktop, wait for 'Engine running'")
    print("\n        Both steps require a restart. Until then jobs still run and")
    print("        report validation as SKIPPED, which is never shown as a pass.")


def check_ai(settings: Settings) -> bool:
    """Report which model, if any, the TRANSFORM step will use."""
    _heading("AI provider")

    from app.ai.provider import ProviderUnavailable, build_provider, resolve_provider_name

    resolved = resolve_provider_name(settings)
    print(f"        ODOOSHIFT_AI_PROVIDER={settings.ai_provider!r} -> {resolved!r}")

    if resolved == "none":
        print(f"{WARN}no provider configured; the pipeline runs rules only")
        print("        Findings needing judgement are reported as needs_review.")
        print("\n        For Nemotron on NVIDIA NIM:")
        print("          set NVIDIA_API_KEY=nvapi-...")
        print("\n        For Nemotron served locally (vLLM / Ollama):")
        print("          set ODOOSHIFT_NEMOTRON_BASE_URL=http://localhost:8000/v1")
        print("          set ODOOSHIFT_NEMOTRON_MODEL=<the served model id>")
        return False

    try:
        provider = build_provider(settings)
    except ProviderUnavailable as exc:
        print(f"{BAD}{exc}")
        return False

    print(f"{OK}{provider.describe()}")
    print(f"        cache: {'on' if settings.ai_cache_enabled else 'off'} "
          f"({settings.cache_db_path})")
    print(f"        bounds: {settings.ai_max_output_tokens} output tokens, "
          f"{settings.ai_max_input_chars:,} input chars, "
          f"{settings.ai_timeout_seconds}s timeout")
    print("\n        Reachability is not tested here -- that would spend tokens.")
    return True


def check_rules(settings: Settings) -> None:
    """Report which hops have rules."""
    _heading("Rule coverage")

    from app.config import KNOWN_VERSIONS, VERSION_HOPS
    from app.kb.rules import load_rules

    registry = load_rules()
    implemented = registry.implemented_hops()
    for hop in VERSION_HOPS:
        mark = OK if hop in implemented else BAD
        note = "" if hop in implemented else "  (no rules -- Odoo 20 is unreleased)"
        print(f"{mark}{hop[0]} -> {hop[1]}{note}")
    print(f"\n        {len(registry)} rules across {len(KNOWN_VERSIONS)} versions")


def main() -> int:
    settings = get_settings()
    print("OdooShift doctor")
    print(f"  data dir: {settings.data_dir}")
    print(f"  platform: {platform.system()} {platform.release()}")

    docker_ok = check_docker(settings)
    ai_ok = check_ai(settings)
    check_rules(settings)

    _heading("Summary")
    if docker_ok:
        print(f"{OK}jobs can be verified by a real install")
    else:
        print(f"{WARN}jobs will report validation as SKIPPED (never as a pass)")
    if ai_ok:
        print(f"{OK}findings needing judgement will be sent to a model")
    else:
        print(f"{WARN}findings needing judgement will be left for review")

    # Neither gap is an error: the pipeline is designed to degrade honestly.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
