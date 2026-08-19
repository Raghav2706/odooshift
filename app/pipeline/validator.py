"""VALIDATE stage: install the migrated module in a disposable Odoo container.

This is the only stage that proves anything. A job may reach a non-partial
``DONE`` only when the install here exits 0.

Sandbox shape:

* A **private bridge network with ``internal=True``**, so Odoo can reach its
  Postgres and nothing else -- no internet, no host network.
* Two containers, both memory-capped, ``no-new-privileges``, pid-limited, and
  removed in a ``finally`` block whether the install passes, fails, times out,
  or the process is interrupted.
* The module is **uploaded with ``put_archive``, not bind-mounted.** No host path
  is exposed to the container, and it sidesteps host path translation entirely
  (which matters on Windows, and doubly so under OneDrive).

When no Docker daemon is reachable the stage returns ``SKIPPED`` rather than
failing. A ``SKIPPED`` result is reported as **unverified** everywhere -- it is
never presented as a pass.
"""

from __future__ import annotations

import io
import tarfile
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from app.config import Settings, get_settings
from app.models import ValidationStatus

#: Where the module is uploaded inside the Odoo container. The official image
#: already has this on its addons path.
ADDONS_PATH = "/mnt/extra-addons"

#: Database credentials for the throwaway Postgres. Not secrets: the container is
#: unreachable from outside its internal network and is destroyed afterwards.
DB_USER = "odoo"
DB_PASSWORD = "odoo"
DB_NAME_PREFIX = "scratch_"

#: Cap on retained log text, so a runaway install cannot exhaust memory or bloat
#: the database. The tail is what matters -- that is where the traceback is.
MAX_LOG_CHARS = 200_000

LogSink = Callable[[str], None]


@dataclass
class ValidationOutcome:
    """Result of one install attempt."""

    status: ValidationStatus
    exit_code: int | None = None
    log: str = ""
    duration_seconds: float = 0.0
    timed_out: bool = False
    #: Populated only when ``status`` is ``SKIPPED``.
    skipped_reason: str | None = None
    #: Image tags actually used, for the report.
    images: dict[str, str] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        """True only on a real, verified install."""
        return self.status is ValidationStatus.PASSED

    @property
    def verified(self) -> bool:
        """Whether the sandbox actually ran. ``SKIPPED`` is not verification."""
        return self.status in (ValidationStatus.PASSED, ValidationStatus.FAILED)


class DockerUnavailable(RuntimeError):
    """Raised internally when no usable Docker daemon is present."""


def _normalise_member(info: tarfile.TarInfo) -> tarfile.TarInfo:
    """Give every uploaded file a predictable owner and mode.

    Windows does not have POSIX modes, so ``tarfile`` synthesises them from the
    read-only flag -- which is how an addon can arrive in the container
    unreadable. Normalising here means the upload behaves identically whichever
    OS the server runs on.
    """
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    info.mode = 0o755 if info.isdir() else 0o644
    return info


def _tar_directory(source: Path, arcname: str) -> bytes:
    """Build an in-memory tar of ``source``, rooted at ``arcname``."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        archive.add(
            str(source), arcname=arcname, recursive=True, filter=_normalise_member
        )
    return buffer.getvalue()


def _truncate_log(text: str) -> str:
    """Keep the tail of an oversized log, flagging what was dropped."""
    if len(text) <= MAX_LOG_CHARS:
        return text
    dropped = len(text) - MAX_LOG_CHARS
    return f"[... {dropped} earlier characters omitted ...]\n" + text[-MAX_LOG_CHARS:]


class _LogPump(threading.Thread):
    """Drains a container's log stream on its own thread.

    Exists so the caller can impose a wall-clock bound on the install: the
    docker log iterator blocks indefinitely on a silent container, so it cannot
    be the thing that watches the clock.
    """

    def __init__(self, container, emit: LogSink, splitter) -> None:
        super().__init__(name="odooshift-logs", daemon=True)
        self._container = container
        self._emit = emit
        self._splitter = splitter
        self._lines: list[str] = []
        #: Guards ``_lines`` -- the reader thread appends while the main thread
        #: may read after a ``join`` timeout expires.
        self._lock = threading.Lock()

    def run(self) -> None:  # pragma: no cover - exercised via the fake daemon
        try:
            stream = self._container.logs(
                stream=True, follow=True, stdout=True, stderr=True
            )
        except Exception:
            return
        try:
            for line in self._splitter(stream):
                with self._lock:
                    self._lines.append(line)
                self._emit(line.rstrip("\n"))
        except Exception:
            # The stream breaks when the container is killed. That is the
            # expected end of a timed-out install, not an error to report.
            pass

    def text(self) -> str:
        """Everything collected so far. Safe to call while still running."""
        with self._lock:
            return "".join(self._lines)


class SandboxValidator:
    """Runs ``odoo -i <module> --stop-after-init`` in throwaway containers."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        client_factory: Callable[[], object] | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        #: Injectable so tests can drive a fake daemon.
        self._client_factory = client_factory

    # -- availability -----------------------------------------------------------

    #: Timeout for a mere "is anything there?" probe. Deliberately short: the
    #: health endpoint probes on every request, and a half-started Docker Desktop
    #: answers slowly rather than not at all.
    PROBE_TIMEOUT_SECONDS = 5.0

    def _connect(self, *, probe: bool = False):
        """Return a live Docker client, or raise :class:`DockerUnavailable`.

        Args:
            probe: When true, use a short timeout because the caller only wants
                to know whether a daemon is reachable. A run needs the opposite
                -- see below -- and applying the run's timeout to a probe is how
                a liveness check turns into a ten-minute hang.
        """
        if not self._settings.docker_enabled:
            raise DockerUnavailable(
                "Docker validation is disabled (ODOOSHIFT_DOCKER_ENABLED=false)."
            )
        try:
            if self._client_factory is not None:
                client = self._client_factory()
            else:
                import docker

                # `from_env()` defaults to a 60s per-request timeout, which is
                # shorter than the install budget it has to outlive -- a plain
                # default would abort the wait and report a passing install as
                # a timeout. Pulls need considerably longer still.
                timeout = (
                    self.PROBE_TIMEOUT_SECONDS
                    if probe
                    else max(600, self._settings.install_timeout_seconds + 120)
                )
                client = docker.from_env(timeout=timeout)
            client.ping()
        except DockerUnavailable:
            raise
        except Exception as exc:
            raise DockerUnavailable(
                f"No usable Docker daemon: {type(exc).__name__}: {exc}"
            ) from exc
        return client

    def available(self) -> tuple[bool, str | None]:
        """Whether a usable daemon is present, and why not if absent.

        Bounded by :attr:`PROBE_TIMEOUT_SECONDS` so callers that ask often --
        ``/api/health``, the doctor, the ``docker`` test skip -- stay responsive.
        """
        try:
            self._connect(probe=True)
        except DockerUnavailable as exc:
            return False, str(exc)
        return True, None

    # -- entry point ------------------------------------------------------------

    def validate(
        self,
        module_root: Path,
        *,
        module_name: str,
        target_version: str,
        job_id: str,
        on_log: LogSink | None = None,
    ) -> ValidationOutcome:
        """Install ``module_root`` in a sandbox for ``target_version``.

        Returns ``SKIPPED`` -- never raises -- when Docker is unavailable or the
        target version has no published image.
        """
        started = time.monotonic()

        try:
            image = self._settings.docker_image_for(target_version)
        except ValueError as exc:
            return ValidationOutcome(
                status=ValidationStatus.SKIPPED,
                skipped_reason=(
                    f"Odoo {target_version} has no published Docker image, so the "
                    f"migrated module cannot be installed and verified ({exc})."
                ),
            )

        try:
            client = self._connect()
        except DockerUnavailable as exc:
            return ValidationOutcome(
                status=ValidationStatus.SKIPPED, skipped_reason=str(exc)
            )

        try:
            return self._run(
                client,
                module_root,
                module_name=module_name,
                image=image,
                job_id=job_id,
                target_version=target_version,
                on_log=on_log,
                started=started,
            )
        except DockerUnavailable as exc:  # daemon died mid-run
            return ValidationOutcome(
                status=ValidationStatus.SKIPPED,
                skipped_reason=str(exc),
                duration_seconds=time.monotonic() - started,
            )
        except Exception as exc:
            # An infrastructure failure is not a migration failure. Report it as
            # unverified rather than blaming the user's module.
            return ValidationOutcome(
                status=ValidationStatus.SKIPPED,
                skipped_reason=(
                    f"The sandbox could not be run: {type(exc).__name__}: {exc}"
                ),
                duration_seconds=time.monotonic() - started,
            )

    # -- the run ----------------------------------------------------------------

    def _run(
        self,
        client,
        module_root: Path,
        *,
        module_name: str,
        image: str,
        job_id: str,
        target_version: str,
        on_log: LogSink | None,
        started: float,
    ) -> ValidationOutcome:
        settings = self._settings
        suffix = job_id[:12]
        network = None
        postgres = None
        odoo = None
        emit = on_log or (lambda _line: None)

        try:
            self._ensure_image(client, settings.postgres_image, emit)
            self._ensure_image(client, image, emit)

            network = client.networks.create(
                f"odooshift-net-{suffix}",
                driver="bridge",
                # No route off this network: Odoo can reach Postgres, nothing else.
                internal=True,
            )
            emit(f"sandbox: created internal network {network.name}")

            postgres = self._start_postgres(client, network, suffix, emit)
            self._await_postgres(postgres, emit)

            odoo, db_name = self._create_odoo(
                client, network, suffix, image, module_name, job_id, target_version
            )
            emit(
                f"sandbox: uploading {module_name} to {ADDONS_PATH} "
                "(no host path is mounted)"
            )
            odoo.put_archive(ADDONS_PATH, _tar_directory(module_root, module_name))
            odoo.start()
            emit(
                f"odoo: installing {module_name} into {db_name} "
                f"(timeout {settings.install_timeout_seconds}s)"
            )

            # Logs are pumped on a background thread while THIS thread waits on
            # the container with the real time budget.
            #
            # The obvious shape -- iterate the log stream and check the clock
            # each time round -- cannot enforce a timeout, because the iterator
            # blocks waiting for a line that a hung container never sends. The
            # deadline would only be noticed by an install that is still
            # talking, which is the one case that does not need killing.
            pump = self._start_log_pump(odoo, emit)
            exit_code = self._try_exit_code(
                odoo, timeout=settings.install_timeout_seconds
            )

            timed_out = exit_code is None
            if timed_out:
                self._kill(odoo)

            # Let the pump drain whatever the container emitted as it died,
            # then stop waiting on it regardless: teardown must not hang.
            pump.join(timeout=10)
            log_text = pump.text()
            if timed_out:
                log_text += (
                    f"\n[odooshift] install exceeded "
                    f"{settings.install_timeout_seconds}s and was killed\n"
                )

            if timed_out:
                status = ValidationStatus.FAILED
                emit(
                    f"odoo: install exceeded "
                    f"{settings.install_timeout_seconds}s and was killed"
                )
            elif exit_code == 0:
                status = ValidationStatus.PASSED
                emit("odoo: install exited 0 -- module installed")
            else:
                status = ValidationStatus.FAILED
                emit(f"odoo: install exited {exit_code}")

            return ValidationOutcome(
                status=status,
                exit_code=exit_code,
                log=_truncate_log(log_text),
                duration_seconds=time.monotonic() - started,
                timed_out=timed_out,
                images={"odoo": image, "postgres": settings.postgres_image},
            )
        finally:
            # Always tear down, in reverse order of creation.
            self._discard(odoo)
            self._discard(postgres)
            if network is not None:
                try:
                    network.remove()
                except Exception:  # pragma: no cover - best effort
                    pass

    def _ensure_image(self, client, tag: str, emit: LogSink) -> None:
        """Pull ``tag`` only if it is not already present locally.

        The pull is streamed and reported by layer. A first run fetches roughly
        a gigabyte of Odoo, which takes minutes -- long enough that a silent
        blocking call looks like a hang, and long enough to trip the SDK's
        per-request timeout.
        """
        try:
            client.images.get(tag)
            return
        except Exception:
            pass

        emit(f"sandbox: pulling {tag} -- first run only, this can take minutes")
        try:
            api = client.api
        except AttributeError:  # a fake daemon without the low-level API
            client.images.pull(tag)
            emit(f"sandbox: pulled {tag}")
            return

        repository, _, requested_tag = tag.rpartition(":")
        seen: set[str] = set()
        for event in api.pull(
            repository or tag, tag=requested_tag or None, stream=True, decode=True
        ):
            if error := event.get("error"):
                raise RuntimeError(f"could not pull {tag}: {error}")
            status = event.get("status") or ""
            layer = event.get("id") or ""
            # One line per layer per phase, rather than every progress tick.
            if status in ("Pulling fs layer", "Download complete", "Pull complete"):
                key = f"{layer}:{status}"
                if key not in seen:
                    seen.add(key)
                    emit(f"sandbox: {tag} {layer} {status.lower()}")
        emit(f"sandbox: pulled {tag}")

    def _start_postgres(self, client, network, suffix: str, emit: LogSink):
        emit(f"sandbox: starting {self._settings.postgres_image}")
        return client.containers.run(
            self._settings.postgres_image,
            name=f"odooshift-db-{suffix}",
            detach=True,
            network=network.name,
            environment={
                "POSTGRES_USER": DB_USER,
                "POSTGRES_PASSWORD": DB_PASSWORD,
                "POSTGRES_DB": "postgres",
            },
            # The sandbox is thrown away, so durability buys nothing and costs a
            # lot of install time. The cluster stays on the container's normal
            # writable layer: putting PGDATA on a tmpfs would charge the whole
            # database to `mem_limit` and let a large install get OOM-killed
            # mid-write, which surfaces as an unexplained failure rather than a
            # migration problem.
            command=["postgres", "-c", "fsync=off", "-c", "full_page_writes=off"],
            mem_limit=self._settings.container_memory,
            security_opt=["no-new-privileges"],
            **self._common_limits(),
        )

    def _await_postgres(self, container, emit: LogSink, timeout: float = 60.0) -> None:
        """Block until Postgres accepts connections, or raise."""
        deadline = time.monotonic() + timeout
        attempt = 0
        while time.monotonic() < deadline:
            attempt += 1
            try:
                result = container.exec_run(["pg_isready", "-U", DB_USER])
                code = getattr(result, "exit_code", None)
                if code is None and isinstance(result, tuple):
                    code = result[0]
                if code == 0:
                    emit(f"sandbox: postgres ready after {attempt} check(s)")
                    return
            except Exception:
                pass
            time.sleep(0.5)
        raise RuntimeError("Postgres in the sandbox never became ready")

    @staticmethod
    def _without_demo_value(target_version: str) -> str:
        """The right spelling of ``--without-demo`` for this Odoo series.

        Up to 18 it takes a comma-separated module list, where ``all`` means
        every module. From 19 it is a boolean.
        """
        try:
            major = int(target_version.split(".")[0])
        except (ValueError, IndexError):  # pragma: no cover - normalized upstream
            return "all"
        return "True" if major >= 19 else "all"

    def _create_odoo(
        self,
        client,
        network,
        suffix: str,
        image: str,
        module_name: str,
        job_id: str,
        target_version: str,
    ):
        db_name = f"{DB_NAME_PREFIX}{job_id[:8]}"
        command = [
            "odoo",
            "--init",
            module_name,
            "--database",
            db_name,
            "--addons-path",
            f"/usr/lib/python3/dist-packages/odoo/addons,{ADDONS_PATH}",
            "--stop-after-init",
            "--no-http",
            # Demo data would install unrelated fixtures and slow the run; the
            # question here is whether the module loads, not what it contains.
            #
            # Odoo 19 turned this into a plain boolean. Sending the old `all`
            # there earns "invalid boolean value: 'all', assume True" -- harmless
            # today, but a deprecation warning in our own output undermines the
            # log we ask people to trust.
            f"--without-demo={self._without_demo_value(target_version)}",
            "--log-level=info",
        ]
        container = client.containers.create(
            image,
            name=f"odooshift-odoo-{suffix}",
            command=command,
            # The connection details go in the ENVIRONMENT, not the command.
            #
            # The official image's entrypoint builds its own DB_ARGS from these
            # four variables and appends them AFTER our arguments:
            #
            #     exec odoo "$@" "${DB_ARGS[@]}"
            #
            # Odoo's parser lets the last occurrence win, so a `--db_host` in
            # `command` is silently overridden by the entrypoint's default of
            # `db` -- a host that does not exist on our network. Setting the
            # variables the entrypoint actually reads is the only way to be
            # heard, and it also lets its `wait-for-psql.py` target the right
            # server.
            environment={
                "HOST": f"odooshift-db-{suffix}",
                "PORT": "5432",
                "USER": DB_USER,
                "PASSWORD": DB_PASSWORD,
            },
            network=network.name,
            mem_limit=self._settings.container_memory,
            security_opt=["no-new-privileges"],
            # Root inside the container, because `put_archive` writes root-owned
            # files and the addon must be readable. Contained by the internal
            # network, the dropped privileges above, and immediate teardown.
            user="root",
            **self._common_limits(),
        )
        return container, db_name

    def _common_limits(self) -> dict[str, object]:
        """Resource bounds applied to every sandbox container."""
        return {
            "pids_limit": 512,
            "auto_remove": False,  # removed explicitly so logs survive the wait
        }

    def _start_log_pump(self, container, emit: LogSink) -> _LogPump:
        """Begin following container output on a daemon thread."""
        pump = _LogPump(container, emit, self._iter_lines)
        pump.start()
        return pump

    @staticmethod
    def _iter_lines(stream) -> Iterator[str]:
        """Normalise a docker log stream into text lines."""
        buffer = b""
        for chunk in stream:
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8", errors="replace")
            buffer += chunk
            while b"\n" in buffer:
                raw, buffer = buffer.split(b"\n", 1)
                yield raw.decode("utf-8", errors="replace") + "\n"
        if buffer:
            yield buffer.decode("utf-8", errors="replace")

    @staticmethod
    def _try_exit_code(container, *, timeout: float) -> int | None:
        """Exit code if the container has finished, else ``None``.

        ``None`` genuinely means "still running or unreachable" -- the docker SDK
        raises on a wait timeout -- which is what lets the caller distinguish a
        hung install from a completed one.
        """
        try:
            result = container.wait(timeout=timeout)
        except Exception:
            return None
        if isinstance(result, dict):
            return result.get("StatusCode")
        return result

    @staticmethod
    def _kill(container) -> None:
        try:
            container.kill()
        except Exception:  # pragma: no cover - already dead
            pass

    @staticmethod
    def _discard(container) -> None:
        if container is None:
            return
        try:
            container.remove(force=True, v=True)
        except Exception:  # pragma: no cover - best effort teardown
            pass


def validate_module(
    module_root: Path,
    *,
    module_name: str,
    target_version: str,
    job_id: str,
    on_log: LogSink | None = None,
    settings: Settings | None = None,
) -> ValidationOutcome:
    """Convenience wrapper around :class:`SandboxValidator`."""
    return SandboxValidator(settings).validate(
        module_root,
        module_name=module_name,
        target_version=target_version,
        job_id=job_id,
        on_log=on_log,
    )
