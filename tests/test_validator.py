"""Tests for the Docker sandbox validator.

The daemon is faked for everything except the ``@pytest.mark.docker`` test at the
bottom, so the sandbox's *contract* is verified on any machine: it must never
raise, must return SKIPPED when Docker is missing, must tear containers down on
every path, and must never present an unverified result as a pass.
"""

from __future__ import annotations

import shutil
import threading
import time
from pathlib import Path

import pytest

from app.config import Settings, reset_settings_cache
from app.models import ValidationStatus
from app.pipeline.validator import (
    ADDONS_PATH,
    DB_PASSWORD,
    DB_USER,
    SandboxValidator,
    ValidationOutcome,
    _tar_directory,
    _truncate_log,
    validate_module,
)
from tests.test_analyzer import build_module


# --- fake daemon ----------------------------------------------------------------


class FakeContainer:
    """Records what the validator did to it."""

    def __init__(
        self,
        name: str,
        *,
        log_lines=(),
        exit_code=0,
        ready=True,
        hangs=False,
        silent=False,
    ):
        self.name = name
        self.log_lines = list(log_lines)
        self.exit_code = exit_code
        self.ready = ready
        #: When true, ``wait`` raises the way the docker SDK does for a container
        #: that is still running -- how a real hung install behaves.
        self.hangs = hangs
        #: When true, the log stream blocks instead of ending, and only unblocks
        #: on ``kill``. This is what a genuinely wedged install looks like, and
        #: it is the case a deadline check inside the log loop cannot catch.
        self.silent = silent
        self._released = threading.Event()
        self.started = False
        self.removed = False
        self.killed = False
        self.uploads: list[tuple[str, int]] = []

    def exec_run(self, _command):
        class Result:
            exit_code = 0 if self.ready else 1

        return Result()

    def put_archive(self, path, data):
        self.uploads.append((path, len(data)))
        return True

    def start(self):
        self.started = True

    def logs(self, **_kwargs):
        for line in self.log_lines:
            yield line.encode("utf-8")
        if self.silent:
            # Block the way a real follow-stream does: no more output, and no
            # end of stream either, until the container dies.
            self._released.wait(timeout=10)

    def wait(self, **_kwargs):
        if self.hangs:
            raise TimeoutError("container is still running")
        return {"StatusCode": self.exit_code}

    def kill(self):
        self.killed = True
        self._released.set()

    def remove(self, **_kwargs):
        self.removed = True


class FakeNetwork:
    def __init__(self, name: str):
        self.name = name
        self.removed = False

    def remove(self):
        self.removed = True


class FakeImages:
    def __init__(self, present=()):
        self.present = set(present)
        self.pulled: list[str] = []

    def get(self, tag):
        if tag not in self.present:
            raise RuntimeError("not found")
        return object()

    def pull(self, tag):
        self.pulled.append(tag)
        self.present.add(tag)


class FakeContainers:
    def __init__(self, owner):
        self.owner = owner

    def run(self, image, **kwargs):
        container = FakeContainer(kwargs.get("name", "db"), ready=self.owner.db_ready)
        self.owner.created.append(("run", image, kwargs, container))
        container.started = True
        return container

    def create(self, image, **kwargs):
        container = FakeContainer(
            kwargs.get("name", "odoo"),
            log_lines=self.owner.odoo_logs,
            exit_code=self.owner.odoo_exit,
            hangs=self.owner.odoo_hangs,
            silent=self.owner.odoo_silent,
        )
        self.owner.created.append(("create", image, kwargs, container))
        return container


class FakeNetworks:
    def __init__(self, owner):
        self.owner = owner

    def create(self, name, **kwargs):
        network = FakeNetwork(name)
        self.owner.networks_created.append((name, kwargs, network))
        return network


class FakeDocker:
    """Minimal stand-in for ``docker.DockerClient``."""

    def __init__(
        self,
        *,
        ping_ok=True,
        odoo_logs=("odoo: Modules loaded.\n",),
        odoo_exit=0,
        odoo_hangs=False,
        odoo_silent=False,
        db_ready=True,
        images_present=("odoo:19", "postgres:15"),
    ):
        self.ping_ok = ping_ok
        self.odoo_logs = list(odoo_logs)
        self.odoo_exit = odoo_exit
        self.odoo_hangs = odoo_hangs
        self.odoo_silent = odoo_silent
        self.db_ready = db_ready
        self.images = FakeImages(images_present)
        self.containers = FakeContainers(self)
        self.networks = FakeNetworks(self)
        self.created: list[tuple] = []
        self.networks_created: list[tuple] = []

    def ping(self):
        if not self.ping_ok:
            raise ConnectionError("daemon not running")
        return True

    # -- helpers for assertions
    #
    # Anchored on the role segment: a bare `"odoo" in name` substring test also
    # matches the Postgres container, which is named `odooshift-db-<suffix>`.
    @staticmethod
    def _role_prefix(role: str) -> str:
        return f"odooshift-{role}-"

    def container_named(self, role: str) -> FakeContainer:
        prefix = self._role_prefix(role)
        for _kind, _image, _kwargs, container in self.created:
            if container.name.startswith(prefix):
                return container
        raise AssertionError(f"no {role!r} container was created")

    def kwargs_for(self, role: str) -> dict:
        prefix = self._role_prefix(role)
        for _kind, _image, kwargs, container in self.created:
            if container.name.startswith(prefix):
                return kwargs
        raise AssertionError(f"no {role!r} container was created")


@pytest.fixture(autouse=True)
def enable_docker(monkeypatch: pytest.MonkeyPatch):
    """Re-enable Docker for these tests.

    The global ``isolated_settings`` fixture disables it so no other test can
    reach a daemon; here the daemon is faked, and the point is to exercise the
    sandbox path rather than the disabled short-circuit.
    """
    monkeypatch.setenv("ODOOSHIFT_DOCKER_ENABLED", "true")
    reset_settings_cache()
    yield
    reset_settings_cache()


@pytest.fixture
def module(tmp_path: Path) -> Path:
    return build_module(
        tmp_path, {"__manifest__.py": '{"name": "P", "version": "19.0.1.0.0"}'}
    )


def run_validate(module: Path, fake: FakeDocker, settings=None) -> ValidationOutcome:
    validator = SandboxValidator(settings or Settings(), client_factory=lambda: fake)
    return validator.validate(
        module,
        module_name=module.name,
        target_version="19.0",
        job_id="job1234567890",
        on_log=lambda _line: None,
    )


# --- SKIPPED paths ---------------------------------------------------------------


def test_missing_daemon_is_skipped_not_failed(module: Path) -> None:
    """The demo must never hard-fail because Docker is absent."""
    outcome = run_validate(module, FakeDocker(ping_ok=False))

    assert outcome.status is ValidationStatus.SKIPPED
    assert outcome.passed is False
    assert outcome.verified is False, "SKIPPED is not verification"
    assert "No usable Docker daemon" in outcome.skipped_reason


def test_docker_disabled_by_config_is_skipped(
    module: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ODOOSHIFT_DOCKER_ENABLED", "false")
    reset_settings_cache()

    outcome = run_validate(module, FakeDocker(), settings=Settings())

    assert outcome.status is ValidationStatus.SKIPPED
    assert "disabled" in outcome.skipped_reason


def test_target_without_an_image_is_skipped(module: Path) -> None:
    """Odoo 20 has no published image, so it cannot be verified."""
    validator = SandboxValidator(Settings(), client_factory=lambda: FakeDocker())

    outcome = validator.validate(
        module, module_name=module.name, target_version="20.0", job_id="j1"
    )

    assert outcome.status is ValidationStatus.SKIPPED
    assert "no published Docker image" in outcome.skipped_reason


def test_infrastructure_failure_is_skipped_not_blamed_on_the_module(
    module: Path,
) -> None:
    fake = FakeDocker()

    def explode(_name, **_kwargs):
        raise RuntimeError("network subsystem is broken")

    fake.networks.create = explode

    outcome = run_validate(module, fake)

    assert outcome.status is ValidationStatus.SKIPPED
    assert "could not be run" in outcome.skipped_reason
    assert "network subsystem is broken" in outcome.skipped_reason


def test_unready_postgres_is_skipped_not_a_migration_failure(
    module: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.pipeline.validator.time.sleep", lambda _s: None)
    fake = FakeDocker(db_ready=False)
    validator = SandboxValidator(Settings(), client_factory=lambda: fake)
    monkeypatch.setattr(validator, "_await_postgres", _raise_not_ready)

    outcome = validator.validate(
        module, module_name=module.name, target_version="19.0", job_id="j1"
    )

    assert outcome.status is ValidationStatus.SKIPPED


def _raise_not_ready(*_args, **_kwargs):
    raise RuntimeError("Postgres in the sandbox never became ready")


def test_available_reports_why_it_is_not(module: Path) -> None:
    ok, reason = SandboxValidator(
        Settings(), client_factory=lambda: FakeDocker(ping_ok=False)
    ).available()

    assert ok is False
    assert "daemon" in reason


# --- passing and failing installs ------------------------------------------------


def test_exit_zero_is_the_only_pass(module: Path) -> None:
    outcome = run_validate(
        module, FakeDocker(odoo_logs=("odoo: Modules loaded.\n",), odoo_exit=0)
    )

    assert outcome.status is ValidationStatus.PASSED
    assert outcome.exit_code == 0
    assert outcome.passed is True
    assert outcome.verified is True
    assert "Modules loaded" in outcome.log


def test_non_zero_exit_is_a_failure(module: Path) -> None:
    outcome = run_validate(
        module,
        FakeDocker(odoo_logs=("ParseError: while parsing views/v.xml:3\n",), odoo_exit=1),
    )

    assert outcome.status is ValidationStatus.FAILED
    assert outcome.exit_code == 1
    assert outcome.passed is False
    assert outcome.verified is True, "a real failure is still a verified result"
    assert "ParseError" in outcome.log


def test_install_log_is_captured_line_by_line(module: Path) -> None:
    lines = []
    validator = SandboxValidator(
        Settings(), client_factory=lambda: FakeDocker(odoo_logs=("a\n", "b\n", "c\n"))
    )

    validator.validate(
        module,
        module_name=module.name,
        target_version="19.0",
        job_id="j1",
        on_log=lines.append,
    )

    assert "a" in lines and "b" in lines and "c" in lines


def test_multiline_chunks_are_split_into_lines(module: Path) -> None:
    lines = []
    validator = SandboxValidator(
        Settings(), client_factory=lambda: FakeDocker(odoo_logs=("one\ntwo\nthree",))
    )

    validator.validate(
        module,
        module_name=module.name,
        target_version="19.0",
        job_id="j1",
        on_log=lines.append,
    )

    assert "one" in lines and "two" in lines and "three" in lines


def test_timeout_kills_the_container_and_fails(
    module: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ODOOSHIFT_INSTALL_TIMEOUT_SECONDS", "0")
    reset_settings_cache()
    # A hung container: its wait never returns, which is what makes the elapsed
    # budget a genuine timeout rather than a fast success.
    fake = FakeDocker(
        odoo_logs=("still working\n", "and working\n"), odoo_hangs=True
    )

    outcome = run_validate(module, fake, settings=Settings())

    assert outcome.status is ValidationStatus.FAILED
    assert outcome.timed_out is True
    assert outcome.exit_code is None
    assert "was killed" in outcome.log
    assert fake.container_named("odoo").killed is True


def test_a_silent_hang_is_still_killed_within_the_budget(
    module: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The timeout must not depend on the container saying anything.

    A wedged install produces no further output, so its log stream blocks
    forever. Checking the clock inside the log loop cannot catch that -- the
    check is only reached when a line arrives, which is precisely the case that
    does not need killing. The deadline therefore has to be enforced by waiting
    on the container, with the logs drained elsewhere.
    """
    monkeypatch.setenv("ODOOSHIFT_INSTALL_TIMEOUT_SECONDS", "0")
    reset_settings_cache()
    fake = FakeDocker(
        odoo_logs=("odoo: loading module\n",),
        odoo_hangs=True,
        odoo_silent=True,
    )

    started = time.monotonic()
    outcome = run_validate(module, fake, settings=Settings())
    elapsed = time.monotonic() - started

    assert outcome.timed_out is True
    assert outcome.status is ValidationStatus.FAILED
    # Generous, but far below the fake stream's own 10s release: the point is
    # that the validator returned without waiting for the stream to end.
    assert elapsed < 5.0, f"validator blocked on the log stream for {elapsed:.1f}s"

    assert fake.container_named("odoo").killed is True
    # Whatever it managed to say before wedging is still reported.
    assert "loading module" in outcome.log


def test_db_connection_is_passed_by_environment_not_argv(module: Path) -> None:
    """The image's entrypoint appends its own DB flags after ours.

    ``/entrypoint.sh`` ends with ``exec odoo "$@" "${DB_ARGS[@]}"``, where
    ``DB_ARGS`` is built from ``HOST``/``PORT``/``USER``/``PASSWORD`` and
    defaults ``HOST`` to ``db``. Odoo lets the last occurrence of an option win,
    so a ``--db_host`` in the command is silently replaced by a hostname that
    does not exist on our internal network -- every install would fail for
    infrastructure reasons and blame the module.
    """
    fake = FakeDocker()

    run_validate(module, fake, settings=Settings())

    kwargs = next(k for verb, _image, k, _c in fake.created if verb == "create")
    command = kwargs["command"]
    environment = kwargs["environment"]

    assert environment["HOST"].startswith("odooshift-db-")
    assert environment["USER"] == DB_USER
    assert environment["PASSWORD"] == DB_PASSWORD
    assert environment["PORT"] == "5432"
    # Nothing in argv that the entrypoint would override.
    assert not [arg for arg in command if arg.startswith("--db_")], (
        "DB options in the command are overridden by the entrypoint"
    )
    # The install itself is still fully specified.
    assert command[:3] == ["odoo", "--init", module.name]
    assert "--stop-after-init" in command
    assert "--no-http" in command


# --- sandbox construction --------------------------------------------------------


def test_network_is_internal_so_the_module_cannot_reach_the_internet(
    module: Path,
) -> None:
    fake = FakeDocker()

    run_validate(module, fake)

    _name, kwargs, _network = fake.networks_created[0]
    assert kwargs["internal"] is True


def test_module_is_uploaded_not_bind_mounted(module: Path) -> None:
    """No host path is exposed to the container."""
    fake = FakeDocker()

    run_validate(module, fake)

    odoo = fake.container_named("odoo")
    assert odoo.uploads, "the module was never uploaded"
    assert odoo.uploads[0][0] == ADDONS_PATH
    assert "volumes" not in fake.kwargs_for("odoo")
    assert "mounts" not in fake.kwargs_for("odoo")


def test_containers_are_resource_capped(module: Path) -> None:
    fake = FakeDocker()

    run_validate(module, fake)

    for needle in ("odoo", "db"):
        kwargs = fake.kwargs_for(needle)
        assert kwargs["mem_limit"] == "2g"
        assert kwargs["pids_limit"] == 512
        assert "no-new-privileges" in kwargs["security_opt"]


def test_install_command_is_the_documented_one(module: Path) -> None:
    fake = FakeDocker()

    run_validate(module, fake)

    command = fake.kwargs_for("odoo")["command"]
    assert command[0] == "odoo"
    assert "--init" in command
    assert module.name in command
    assert "--stop-after-init" in command
    assert "--no-http" in command
    # The uploaded module must be on the addons path.
    addons = command[command.index("--addons-path") + 1]
    assert ADDONS_PATH in addons


def test_without_demo_matches_the_target_series(module: Path) -> None:
    """Odoo 19 made ``--without-demo`` a boolean.

    Sending the older ``all`` there earns "invalid boolean value: 'all', assume
    True" in the install log. Harmless in effect, but a deprecation warning in
    our own output undermines the log we ask people to trust -- and it is the
    kind of thing that becomes fatal a release later.
    """
    assert SandboxValidator._without_demo_value("19.0") == "True"
    assert SandboxValidator._without_demo_value("20.0") == "True"
    assert SandboxValidator._without_demo_value("18.0") == "all"
    assert SandboxValidator._without_demo_value("14.0") == "all"

    fake = FakeDocker()
    run_validate(module, fake)  # run_validate targets 19.0

    command = fake.kwargs_for("odoo")["command"]
    assert "--without-demo=True" in command
    assert "--without-demo=all" not in command


def test_database_name_is_scoped_to_the_job(module: Path) -> None:
    fake = FakeDocker()

    run_validate(module, fake)

    command = fake.kwargs_for("odoo")["command"]
    database = command[command.index("--database") + 1]
    assert database.startswith("scratch_")


def test_missing_images_are_pulled_once(module: Path) -> None:
    fake = FakeDocker(images_present=())

    run_validate(module, fake)

    assert "odoo:19" in fake.images.pulled
    assert "postgres:15" in fake.images.pulled


def test_present_images_are_not_pulled(module: Path) -> None:
    fake = FakeDocker(images_present=("odoo:19", "postgres:15"))

    run_validate(module, fake)

    assert fake.images.pulled == []


# --- teardown --------------------------------------------------------------------


def test_containers_and_network_are_removed_on_success(module: Path) -> None:
    fake = FakeDocker()

    run_validate(module, fake)

    assert fake.container_named("odoo").removed is True
    assert fake.container_named("db").removed is True
    assert fake.networks_created[0][2].removed is True


def test_containers_are_removed_on_failure(module: Path) -> None:
    fake = FakeDocker(odoo_exit=1)

    run_validate(module, fake)

    assert fake.container_named("odoo").removed is True
    assert fake.container_named("db").removed is True


def test_containers_are_removed_when_the_run_explodes(module: Path) -> None:
    """Teardown must happen even on an unexpected error mid-run."""
    fake = FakeDocker()
    original = fake.containers.create

    def create_then_break(image, **kwargs):
        container = original(image, **kwargs)

        def explode(*_a, **_k):
            raise RuntimeError("upload failed")

        container.put_archive = explode
        return container

    fake.containers.create = create_then_break

    outcome = run_validate(module, fake)

    assert outcome.status is ValidationStatus.SKIPPED
    assert fake.container_named("db").removed is True
    assert fake.networks_created[0][2].removed is True


# --- helpers ---------------------------------------------------------------------


def test_tar_directory_roots_at_the_module_name(tmp_path: Path) -> None:
    import io
    import tarfile

    source = tmp_path / "mod"
    (source / "models").mkdir(parents=True)
    (source / "__manifest__.py").write_text("{}", encoding="utf-8")
    (source / "models" / "a.py").write_text("x = 1\n", encoding="utf-8")

    data = _tar_directory(source, "mod")

    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        names = archive.getnames()
    assert "mod/__manifest__.py" in names
    assert "mod/models/a.py" in names


def test_log_truncation_keeps_the_tail() -> None:
    """The traceback is at the end, so that is what must survive."""
    text = "x" * 250_000 + "\nTraceback (most recent call last):\n"

    truncated = _truncate_log(text)

    assert "Traceback" in truncated
    assert "characters omitted" in truncated
    assert len(truncated) < len(text)


def test_short_logs_are_untouched() -> None:
    assert _truncate_log("hello") == "hello"


# --- real Docker -----------------------------------------------------------------


#: Install budget for the real-Docker tests, well above the 120s production
#: default. The fixture depends on ``sale_management``, whose dependency tree
#: (sale, account, product, mail, portal, payment, web) takes minutes to install
#: into a cold database. At 120s the run would be killed mid-install and
#: reported as a failure, which says nothing about whether the migration was
#: correct -- the point of these tests.
DOCKER_TEST_TIMEOUT = "900"


@pytest.fixture
def generous_install_timeout(monkeypatch: pytest.MonkeyPatch):
    """Raise the install budget for a genuine cold install."""
    monkeypatch.setenv("ODOOSHIFT_INSTALL_TIMEOUT_SECONDS", DOCKER_TEST_TIMEOUT)
    reset_settings_cache()
    yield
    reset_settings_cache()


@pytest.mark.docker
def test_migrated_fixture_installs_in_a_real_odoo_container(
    demo_module_dir: Path, tmp_path: Path, generous_install_timeout
) -> None:
    """End to end: analyze, transform, then prove it with a real install.

    Requires a running Docker daemon and pulls ``odoo:19`` and ``postgres:15`` on
    first run (~1GB, several minutes). Deselect with ``-m "not docker"``.
    """
    from app.pipeline.transformer import transform_module

    work = tmp_path / "sale_discount_approval"
    shutil.copytree(demo_module_dir, work)
    transform_module(
        work,
        module_name="sale_discount_approval",
        source_version="18.0",
        target_version="19.0",
    )

    lines: list[str] = []
    outcome = validate_module(
        work,
        module_name="sale_discount_approval",
        target_version="19.0",
        job_id="dockertest01",
        on_log=lines.append,
    )

    if outcome.status is ValidationStatus.SKIPPED:
        pytest.skip(f"sandbox unavailable: {outcome.skipped_reason}")

    assert outcome.verified is True
    assert lines, "no install output was streamed"
    assert outcome.log

    # A timeout is not a verdict on the migration -- it means the budget was too
    # small -- so say so plainly rather than letting it read as a broken module.
    assert not outcome.timed_out, (
        f"install exceeded {DOCKER_TEST_TIMEOUT}s and was killed; raise "
        f"ODOOSHIFT_INSTALL_TIMEOUT_SECONDS. Tail:\n{outcome.log[-2000:]}"
    )
    # STRICT: the rules alone must produce a module Odoo 19 accepts.
    #
    # This used to accept any exit code, on the grounds that a failure was
    # "informative". Defensible while no passing install had ever been observed --
    # and a blind spot the moment one had, because a rule regression would leave
    # CI green. The fixture plus the rule set is a combination now seen to
    # install cleanly on both Windows and a Linux runner, so anything else is a
    # regression and should fail loudly.
    assert outcome.exit_code == 0, (
        f"the migrated fixture no longer installs (exit {outcome.exit_code} "
        f"after {outcome.duration_seconds:.0f}s). Install log tail:\n"
        f"{outcome.log[-4000:]}"
    )
    assert outcome.status is ValidationStatus.PASSED
    assert outcome.passed is True
