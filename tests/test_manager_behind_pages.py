"""What the Manager's pages and command line need: space, causes, facts."""

from __future__ import annotations

import errno
import json
import shutil
import sqlite3
import subprocess
import threading
import time
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
import requests

from pandrator_manager import cli, computer, lifecycle, updates
from pandrator_manager.api import create_api
from pandrator_manager.application import create_application
from pandrator_manager.cli_plan import describe_plan
from pandrator_manager.components.audiocpp import AUDIO_CPP_VERSION
from pandrator_manager.errors import CancellationRequested, ManagerError
from pandrator_manager.failures import explain
from pandrator_manager.models import (
    ComputeVariant,
    DesiredComponentState,
    OperationKind,
    OperationRecord,
    OperationState,
)
from pandrator_manager.planning import PlannerValidationError
from pandrator_manager.tray import TrayApplication

SECRET = "s" * 48
KOKORO = "kokoro_82m_q8_0"


def _wrapped(error: BaseException) -> Exception:
    outer = RuntimeError("The task failed.")
    outer.__cause__ = error
    return outer


@pytest.mark.parametrize(
    "error,words,retry",
    [
        (
            requests.ConnectionError(
                "HTTPSConnectionPool(host='github.com', port=443): Max retries exceeded "
                "with url: /x (Caused by NameResolutionError)"
            ),
            "There is no connection to github.com.",
            True,
        ),
        (OSError(errno.ENOSPC, "No space left on device"), "The disk is full.", True),
        (
            subprocess.CalledProcessError(1, "x", stderr="OSError: [WinError 112] full"),
            "The disk is full.",
            True,
        ),
        (PermissionError(errno.EACCES, "denied"), "virus scanner", True),
        (ValueError("Artifact SHA-256 verification failed."), "arrived damaged", True),
        (CancellationRequested(), "stopped before it finished", True),
        (ConnectionResetError("reset by peer"), "The download of a file stopped.", True),
    ],
)
def test_causes_are_said_in_words_through_the_wrapping(tmp_path, error, words, retry):
    failure = explain(_wrapped(error), folder=tmp_path)
    assert failure is not None and words in failure.explanation and failure.retry is retry


def test_sqlite_means_a_full_disk_only_when_little_is_free(tmp_path):
    error = sqlite3.OperationalError("unable to open database file")

    def free(megabytes):
        return mock.patch(
            "pandrator_manager.failures.shutil.disk_usage",
            return_value=SimpleNamespace(free=megabytes * 1024 * 1024),
        )

    with free(5000):
        assert explain(error, folder=tmp_path) is None
    with free(50):
        assert "The disk is full." in explain(error, folder=tmp_path).explanation


def test_an_unknown_cause_has_no_explanation(tmp_path):
    assert explain(RuntimeError("something else"), folder=tmp_path) is None
    record = OperationRecord(
        id="o", plan_id="p", kind=OperationKind.INSTALL, state=OperationState.FAILED
    )
    assert record.explanation is None and record.retry is False
    assert "explanation" not in record.model_dump_json()


def _audio_plan(application, **keywords):
    return application.plan(
        kind=OperationKind.INSTALL,
        desired={
            "audio_cpp": DesiredComponentState(
                compute=ComputeVariant.CPU, options={"models": [KOKORO]}
            )
        },
        **keywords,
    )


@pytest.fixture
def application(tmp_path):
    with mock.patch("pandrator_manager.components.host.host_glibc_version", return_value=(2, 43)):
        yield create_application(tmp_path / "workspace")


def _disk(free):
    return mock.patch(
        "pandrator_manager.preflight.shutil.disk_usage",
        return_value=SimpleNamespace(total=10**13, used=0, free=free),
    )


def test_too_little_space_stops_the_installation_with_the_numbers(application):
    estimate = _audio_plan(application, persist=False).estimated_disk_bytes
    with _disk(estimate // 2), pytest.raises(ManagerError) as raised:
        _audio_plan(application)
    (check,) = raised.value.details["checks"]
    root = str(application.context.layout.root)
    assert check["code"] == "disk.headroom"
    assert check["details"]["workspace"] == root
    assert check["details"]["missing_bytes"] == estimate - estimate // 2
    assert f"Not enough space in {root}: this needs about" in raised.value.message
    assert "Free up about" in raised.value.message
    assert "or choose a smaller model." in raised.value.message

    with _disk(int(estimate * 1.05)):
        plan = _audio_plan(application)
    status = {item.code: item.status for item in plan.preflight}
    assert status["disk.headroom"] == "warning"
    with _disk(estimate * 2 + 10**11):
        plan = _audio_plan(application)
    assert {item.code: item.status for item in plan.preflight}["disk.headroom"] == "pass"


def test_an_installed_engine_built_from_source_only_warns(application):
    with (
        _disk(1024),
        mock.patch(
            "pandrator_manager.preflight.active_component_path",
            return_value=application.context.layout.root,
        ),
    ):
        plan = application.plan(
            kind=OperationKind.INSTALL,
            desired={"silero": DesiredComponentState()},
            persist=False,
        )
    check = next(item for item in plan.preflight if item.code == "disk.headroom")
    assert check.status == "warning" and "An update often needs less" in check.message


def test_an_unknown_component_says_what_was_probably_meant(application):
    for name, expected in (
        ("kokro", "Did you mean kokoro?"),
        ("supertonic", "is a model of audio_cpp: use --component audio_cpp --model supertonic"),
    ):
        with pytest.raises(PlannerValidationError, match=expected):
            application.planner.normalize_desired({name: DesiredComponentState()})


def test_the_command_line_shows_a_plan_in_words(application):
    plan = _audio_plan(application, persist=False)
    client = SimpleNamespace(
        status=lambda: {"configuration_revision": 0},
        components=lambda: [],
        create_plan=lambda *a, **k: plan,
    )
    workspace = str(application.context.layout.workspace)

    def run(*arguments):
        output = StringIO()
        with (
            redirect_stdout(output),
            redirect_stderr(StringIO()),
            mock.patch("pandrator_manager.cli.ManagerClient.ensure_running", return_value=client),
        ):
            assert cli.main(["--workspace", workspace, *arguments]) == 0
        return output.getvalue()

    text = run("install", "--model", KOKORO)
    assert "Install Local speech models (audio.cpp)" in text
    assert "Models to add: Kokoro" in text and "MB)" in text
    assert f"Folder: {application.context.layout.root}" in text
    assert "is free" in text
    assert text.rstrip().endswith(
        "Nothing has been changed. Run the same command with --yes to go ahead."
    )
    assert json.loads(run("install", "--model", KOKORO, "--json"))["id"] == plan.id


def test_waiting_prints_what_the_operation_is_doing(capsys):
    def record(state, detail=None):
        return OperationRecord(
            id="o", plan_id="p", kind=OperationKind.INSTALL, state=state, detail=detail
        )

    later = iter(
        [
            record(OperationState.RUNNING, "Downloading model 1 of 2"),
            record(OperationState.RUNNING, "Downloading model 2 of 2"),
            record(OperationState.SUCCEEDED),
        ]
    )
    client = SimpleNamespace(
        request=lambda *a: SimpleNamespace(json=lambda: next(later).model_dump(mode="json"))
    )
    with mock.patch("pandrator_manager.cli.time.sleep"):
        cli._wait_for_operation(client, record(OperationState.RUNNING, "Checking"))
    captured = capsys.readouterr()
    assert captured.err.splitlines() == [
        "Checking",
        "Downloading model 1 of 2",
        "Downloading model 2 of 2",
    ]
    assert not captured.out


@pytest.mark.parametrize(
    ("state", "code"),
    [
        (OperationState.SUCCEEDED, 0),
        (OperationState.FAILED, 2),
        (OperationState.CANCELLED, 2),
        (OperationState.RECOVERY_REQUIRED, 3),
    ],
)
def test_a_command_that_waited_ends_like_its_operation(tmp_path, state, code):
    record = OperationRecord(id="o", plan_id="p", kind=OperationKind.INSTALL, state=state)
    client = SimpleNamespace(
        status=lambda: {"configuration_revision": 1},
        components=lambda: [],
        create_plan=lambda *a, **k: SimpleNamespace(confirmations=()),
        submit_operation=lambda *a, **k: record,
    )
    with mock.patch("pandrator_manager.cli.ManagerClient.ensure_running", return_value=client):
        assert code == cli.main(
            ["--workspace", str(tmp_path), "install", "--component", "audio_cpp", "--yes", "--wait"]
        )


@pytest.mark.parametrize("as_json", [False, True])
def test_a_waited_install_whose_start_failed_says_so_and_exits_one(tmp_path, capsys, as_json):
    failed = {
        "code": "port_in_use",
        "message": "Port 8097 is in use.",
        "retry": True,
    }
    record = OperationRecord(
        id="o",
        plan_id="p",
        kind=OperationKind.INSTALL,
        state=OperationState.SUCCEEDED,
        recovery={"failed_start": failed},
    )
    client = SimpleNamespace(
        status=lambda: {"configuration_revision": 1},
        components=lambda: [],
        create_plan=lambda *a, **k: SimpleNamespace(confirmations=()),
        submit_operation=lambda *a, **k: record,
    )
    arguments = [
        "--workspace",
        str(tmp_path),
        "install",
        "--component",
        "audio_cpp",
        "--yes",
        "--wait",
    ]
    if as_json:
        arguments.append("--json")
    with mock.patch(
        "pandrator_manager.cli.ManagerClient.ensure_running",
        return_value=client,
    ):
        code = cli.main(arguments)
    assert code == 1
    captured = capsys.readouterr()
    assert "pandrator-manager start" in captured.err
    assert "recovery page" in captured.err
    assert json.loads(captured.out)["recovery"] == {"failed_start": failed}


def test_an_older_program_can_read_an_operation(application):
    plan = application.plan(
        kind=OperationKind.INSTALL,
        desired={"audio_cpp": DesiredComponentState(options={"models": [KOKORO]})},
    )
    record = OperationRecord(
        id="o",
        plan_id=plan.id,
        kind=OperationKind.INSTALL,
        state=OperationState.RUNNING,
        detail="Downloading model 1 of 1",
        recovery={"failure": {"explanation": "The disk is full.", "retry": True}},
    )
    # What it stores and what it answers are the same, with the released fields.
    answered = record.model_dump(mode="json")
    assert json.loads(record.model_dump_json()) == answered
    assert set(answered) == {
        "id",
        "plan_id",
        "kind",
        "state",
        "progress",
        "current_task_id",
        "error_code",
        "error_message",
        "recovery",
        "created_at",
        "updated_at",
        "finished_at",
    }
    assert answered["recovery"]["detail"] == "Downloading model 1 of 1"
    assert OperationRecord.model_validate(answered) == record
    assert record.explanation == "The disk is full." and record.retry is True


def _api(application):
    supervisor = SimpleNamespace(snapshot=lambda: [], spec=lambda _id: None)
    api = create_api(application, supervisor, client_secret=SECRET)
    return api.test_client(), {"Authorization": f"Bearer {SECRET}"}


def test_the_computer_is_described(application):
    card = {"name": "NVIDIA GeForce RTX 3060", "vendor": "NVIDIA", "vram_mb": 12288}
    with mock.patch.object(
        computer.graphics_card, "probe_gpu", return_value={"devices": [card]}
    ) as probe:
        client, headers = _api(application)
        first = client.get("/v1/computer", headers=headers).get_json()
        client.get("/v1/computer", headers=headers)
    assert probe.call_count == 1
    assert client.get("/v1/computer").status_code == 401
    assert first["computer"]["graphics"] == [
        {"name": card["name"], "memory_bytes": 12884901888, "integrated": False}
    ]
    assert first["computer"]["workspace"] == str(application.context.layout.root)
    assert first["computer"]["free_bytes"] > 0 and first["computer"]["processor_threads"]
    assert first["measurements"]["graphics_card"] == "NVIDIA GeForce RTX 3090"
    assert set(first["measurements"]) == {"measured_on", "graphics_card", "processor", "runtime"}


def test_a_slow_probe_is_not_waited_for_longer_than_five_seconds(tmp_path):
    release = threading.Event()

    def slow(_environment):
        release.wait(120)
        return {"devices": []}

    with (
        mock.patch.object(computer.graphics_card, "probe_gpu", slow),
        mock.patch.object(computer, "PROBE_SECONDS", 0.1),
    ):
        probe = computer.ComputerProbe()
        assert probe.describe(tmp_path)["graphics"] is None
        release.set()


def test_measured_figures_travel_with_the_model(application):
    models = {item.id: item for item in application.registry.definition("audio_cpp").models}
    figures = models[KOKORO].model_info["measured"]
    assert figures["graphics_speed"] > 1 and figures["processor_speed"] > 1
    assert "measured" not in models["xtts_v2_gguf_q8_0"].model_info
    from pandrator.logic.audio_cpp_catalogue import catalogue_page

    rows = {item["id"]: item for item in catalogue_page(query=KOKORO)["items"]}
    assert rows[KOKORO]["measured"] == models[KOKORO].model_info["measured"]


def test_both_packages_ship_the_same_figures():
    root = Path(__file__).resolve().parents[1]
    assert (root / "pandrator/model_measurements.json").read_bytes() == (
        root / "pandrator_manager/model_measurements.json"
    ).read_bytes()


def test_a_plan_that_deletes_user_data_says_how_much(application):
    data = application.context.layout.data
    (data / "take.wav").write_bytes(b"x" * 1000)
    database = sqlite3.connect(data / "pandrator.sqlite3")
    database.execute("CREATE TABLE sessions (id TEXT)")
    database.executemany("INSERT INTO sessions VALUES (?)", [("a",), ("b",)])
    database.commit()
    database.close()

    client, headers = _api(application)
    response = client.post(
        "/v1/uninstall/plans",
        json={"purge_data": True},
        headers={**headers, "Idempotency-Key": "purge"},
    )
    assert response.status_code == 201, response.get_json()
    # Inside the impacts, so that an older Manager can still read the plan.
    assert "user_data" not in response.get_json()
    user_data = response.get_json()["impacts"]["uninstall"]["user_data"]
    assert user_data["path"] == str(data) and user_data["projects"] == 2
    assert user_data["bytes"] >= 1000 and "bytes_at_least" not in user_data
    assert "user_data" not in application.uninstall_plan(purge_data=False).impacts["uninstall"]

    def counted():
        plan = application.uninstall_plan(purge_data=True)
        return plan.impacts["uninstall"]["user_data"]

    with mock.patch("pandrator_manager.lifecycle._COUNT_SECONDS", 0.0):
        assert counted()["bytes_at_least"] is True

    (data / "pandrator.sqlite3").write_bytes(b"not a database" * 100)
    assert "projects" not in counted()


def test_a_plan_of_an_older_manager_still_says_that_data_goes(application):
    plan = application.uninstall_plan(purge_data=True).model_dump(mode="json")
    assert "Deletes all your projects and all recordings in " in describe_plan(plan)
    del plan["impacts"]["uninstall"]["user_data"]
    assert "Deletes all your projects and all recordings. This cannot be undone." in describe_plan(
        plan
    )
    kept = application.uninstall_plan(purge_data=False).model_dump(mode="json")
    assert "Your projects, voices and recordings are kept." in describe_plan(kept)


def _checking(application, *, pandrator, manager):
    return updates.UpdateCheck(
        application.context,
        components=application.list_components,
        pandrator_release=pandrator,
        manager_release=manager,
    )


def _offline():
    raise ConnectionError("no network")


def test_updates_are_kept_and_survive_a_lost_connection(application):
    calls = []

    def newer(version):
        def ask():
            calls.append(version)
            return version

        return ask

    application.updates = _checking(application, pandrator=_offline, manager=_offline)
    client, headers = _api(application)
    nothing = client.get("/v1/updates", headers=headers).get_json()
    assert nothing["manager"]["available"] is None and nothing["manager"]["newer"] is False
    assert nothing["pandrator"] == {
        "installed": None,
        "available": None,
        "newer": False,
        "checked_at": None,
        "recent": False,
    }
    assert nothing["components"] == {}

    application.updates = _checking(application, pandrator=newer("9.0.0"), manager=newer("99.0.0"))
    client, headers = _api(application)
    first = client.get("/v1/updates", headers=headers).get_json()
    assert first["manager"]["newer"] is True and first["manager"]["recent"] is True
    assert first["manager"]["checked_at"].endswith("Z")
    assert client.get("/v1/updates", headers=headers).get_json() == first
    # Asking again at once gets the answer just received.
    assert client.get("/v1/updates?refresh=1", headers=headers).get_json() == first
    assert len(calls) == 2
    later = time.time() + 90
    with mock.patch.object(type(application.context.clock), "time", lambda _self: later):
        latest = client.get("/v1/updates?refresh=1", headers=headers).get_json()
    assert len(calls) == 4

    application.updates = _checking(application, pandrator=_offline, manager=_offline)
    client, headers = _api(application)
    assert client.get("/v1/updates?refresh=1", headers=headers).get_json() == latest


def test_one_answer_does_not_make_the_other_recent(application):
    now = [1_800_000_000.0]
    with mock.patch.object(type(application.context.clock), "time", lambda _self: now[0]):
        _checking(application, pandrator=lambda: "9.0.0", manager=lambda: "0.0.1").read()
        now[0] += updates.KEEP.total_seconds() + 60
        later = _checking(application, pandrator=lambda: "9.1.0", manager=_offline).read()
    assert later["pandrator"]["available"] == "9.1.0" and later["pandrator"]["recent"] is True
    # Nothing newer was known twelve hours ago; nobody can say so now.
    assert later["manager"]["available"] == "0.0.1" and later["manager"]["recent"] is False


def test_a_source_that_hangs_is_asked_once_and_holds_nothing_up(application):
    release, asked = threading.Event(), []

    def hangs():
        asked.append(1)
        release.wait(120)
        return "99.0.0"

    check = _checking(application, pandrator=lambda: "9.0.0", manager=hangs)
    with mock.patch.object(updates, "_ASK_SECONDS", 0.1):
        first = check.read()
        check.read(refresh=True)
    assert first["pandrator"]["available"] == "9.0.0" and first["manager"]["available"] is None
    assert len(asked) == 1
    (thread,) = [
        item for item in threading.enumerate() if item.name == "pandrator-manager-updates-manager"
    ]
    assert thread.daemon
    release.set()
    thread.join(30)
    assert check.read()["manager"]["available"] == "99.0.0"


def test_only_another_version_makes_a_component_newer(application):
    def item(revision):
        return {
            "definition": {"id": "audio_cpp"},
            "inspection": {"state": "present", "installed_revision": revision},
        }

    current = f"audio-cpp-{AUDIO_CPP_VERSION}-cuda-x"
    for revision, without_tools, expected in (
        (current, False, False),
        ("audio-cpp-0.9.1-cuda-x", False, True),
        (current, True, True),
    ):
        check = updates.UpdateCheck(
            application.context,
            components=lambda revision=revision: [item(revision)],
            pandrator_release=lambda: None,
            manager_release=lambda: None,
        )
        with (
            mock.patch.object(
                updates, "active_component_path", return_value=application.context.layout.root
            ),
            mock.patch.object(updates, "tools_missing", return_value=without_tools),
        ):
            assert check.read()["components"] == {"audio_cpp": {"newer": expected}}


def test_release_tags_of_the_repository_are_read(application):
    refs = {
        b"refs/heads/main": b"a",
        b"refs/tags/v.0.20.8": b"b",
        b"refs/tags/v.0.21.0": b"c",
        b"refs/tags/v.0.22.0+fork.1": b"d",
    }
    with mock.patch.object(updates.porcelain, "ls_remote", return_value=SimpleNamespace(refs=refs)):
        assert updates.newest_tag(application.context, "https://example.invalid") == "0.21.0"


class _TrayClient:
    def __init__(self, *, installed, fail=False):
        self.installed, self.fail, self.launched = installed, fail, threading.Event()

    def application(self, action=None, *, idempotency_key=None):
        return {"installed": self.installed}

    def launch(self, *, idempotency_key=None):
        self.launched.wait(10)
        if self.fail:
            raise ManagerError("application_start_failed", "Port 8097 is in use.")
        return "http://127.0.0.1:8097/#signed-in"

    def recovery_url(self, *, idempotency_key=None):
        return "http://127.0.0.1:8098/recovery"


def _open_from_tray(client):
    opened, told, done = [], [], threading.Event()
    tray = TrayApplication(client)
    tray.notify = lambda title, message: told.append((title, message))

    def open_url(url):
        opened.append(url)
        done.set()

    with mock.patch("pandrator_manager.tray.open_desktop_url", open_url):
        tray.open_pandrator()
        # The menu has its thread back while Pandrator is still starting,
        # and a second click does not start it twice.
        assert not done.is_set() or not client.installed
        tray.open_pandrator()
        client.launched.set()
        assert done.wait(10)
    return opened, told


def test_the_tray_opens_pandrator_after_starting_it():
    assert _open_from_tray(_TrayClient(installed=True)) == (
        ["http://127.0.0.1:8097/#signed-in"],
        [],
    )


def test_the_tray_opens_the_manager_and_says_why_when_it_cannot_start():
    opened, told = _open_from_tray(_TrayClient(installed=True, fail=True))
    assert opened == ["http://127.0.0.1:8098/recovery"]
    assert told == [("Pandrator could not be opened", "Port 8097 is in use.")]


def test_retry_plans_again_and_starts_nothing(application):
    plan = _audio_plan(application)
    operation, _ = application.submit_operation(
        plan_id=plan.id,
        plan_digest=plan.digest,
        accepted_confirmations=tuple(item.key for item in plan.confirmations),
        idempotency_key="one",
    )
    client, headers = _api(application)

    def retry(key):
        return client.post(
            f"/v1/operations/{operation.id}/retry",
            json={},
            headers={**headers, "Idempotency-Key": key},
        )

    assert retry("while-queued").status_code == 409
    operation.state = OperationState.FAILED
    application.store.update_operation(operation)
    response = retry("after")
    assert response.status_code == 201, response.get_json()
    again = response.get_json()
    assert again["id"] != plan.id and again["desired"] == plan.model_dump(mode="json")["desired"]
    assert [item.id for item in application.store.list_operations()] == [operation.id]


def test_the_port_warning_says_which_port_and_what_to_do(application):
    with mock.patch(
        "pandrator_manager.preflight.HostPreflight._port_available", return_value=False
    ):
        plan = _audio_plan(application, persist=False)
    message = next(item.message for item in plan.preflight if item.code == "port.8060")
    assert "Port 8060, which" in message and "Close that program" in message


def test_the_free_space_of_a_folder_that_is_not_there_yet(tmp_path):
    assert computer.free_bytes(tmp_path / "a" / "b") == pytest.approx(
        shutil.disk_usage(tmp_path).free, rel=0.1
    )


def test_an_engine_without_a_fixed_version_is_not_called_up_to_date(application):
    def item(**source):
        return {
            "definition": {"id": "engine", "repo_url": "https://example.org/engine", **source},
            "inspection": {"state": "present", "installed_revision": "a" * 40},
        }

    for source, expected in (
        ({}, None),
        ({"source_revision": "a" * 40}, False),
        ({"source_revision": "b" * 40}, True),
    ):
        check = updates.UpdateCheck(
            application.context,
            components=lambda source=source: [item(**source)],
            pandrator_release=lambda: None,
            manager_release=lambda: None,
        )
        assert check.read()["components"] == {"engine": {"newer": expected}}


def test_counting_stops_in_folders_that_hold_no_files(tmp_path):
    (tmp_path / "a" / "b" / "c").mkdir(parents=True)
    assert lifecycle._tree_size(tmp_path, seconds=0) == (0, 0, True)
    assert lifecycle._tree_size(tmp_path) == (0, 0, False)
