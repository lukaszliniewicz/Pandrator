"""Managed service task execution and rollback without per-instance state."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Collection
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import requests

from ..application_work import ApplicationWork, saved_secret
from ..components.audiocpp_first_sentence import (
    has_ready_voice,
    speech_check_language,
    speech_check_request_language,
    speech_check_voice,
)
from ..components.slots import active_component_path, component_pointer
from ..control_files import atomic_json as _atomic_json
from ..errors import CancellationRequested, ManagerError
from ..failures import explain
from ..model_maintenance import (
    can_undo,
    ensure_application_quiescent_for_model_maintenance,
    has_begun,
)
from ..models import (
    TERMINAL_OPERATION_STATES,
    HealthState,
    ManagedProcessSpec,
    TaskSpec,
    TaskState,
)
from ..network import load_network_configuration
from ..runtime_specs import (
    PANDRATOR_CORE_SERVICES,
    PANDRATOR_MCP_SERVICE,
    PANDRATOR_SERVICE_START_ORDER,
    PANDRATOR_SERVICE_STOP_ORDER,
    PANDRATOR_WORKER_SERVICE,
    PANDRATOR_WORKER_SERVICES,
    pandrator_runtime_specs,
)
from ..state import ManagerStore
from .application_recovery import (
    _ApplicationServiceState,
    _ApplicationStartJournal,
    load_application_start_journal,
    require_application_specs_match,
    save_application_start_journal,
)
from .contracts import OperationTaskContext, UnsupportedTask
from .source_tasks import ComponentSourceTasks


@dataclass(frozen=True, slots=True)
class _ServiceValidationJournal:
    target_spec: ManagedProcessSpec
    previous_spec: ManagedProcessSpec | None
    kept_running: bool


def _application_database_revision(layout) -> str | None:
    """The revision of Pandrator's database; empty without one, None if unknown."""

    database = layout.data / "pandrator.sqlite3"
    if not database.is_file():
        return ""
    try:
        with closing(
            sqlite3.connect(
                f"{database.resolve(strict=True).as_uri()}?mode=ro",
                uri=True,
                timeout=1,
            )
        ) as connection:
            row = connection.execute("SELECT version_num FROM alembic_version LIMIT 1").fetchone()
    except (OSError, sqlite3.Error, ValueError):
        return None
    return str(row[0] or "") if row is not None else ""


def _first_start(execution: OperationTaskContext, task: TaskSpec) -> Callable[[str, int], None]:
    """Tell how far a first start is by what it has written of the estimate."""

    definition = execution.registry.definition(str(task.component_id))
    expected = (definition.estimated_download_bytes or 0) + (
        definition.estimated_installed_bytes or 0
    )

    def report(detail: str, written: int) -> None:
        # An estimate may be low: the end is said by the start itself.
        fraction = min(0.95, written / expected) if expected else None
        execution.report_progress(fraction, detail)

    return report


SPEECH_CHECK_LIMIT_SECONDS = 240.0
SPEECH_CHECK_REPORT_SECONDS = 20.0
SPEECH_CHECK_SLOW_DETAIL = (
    "Trying your new voice. A large model can take a few minutes the first time"
)


def speech_check_file(layout, operation_id: str) -> Path:
    """Where one operation keeps the sound of its first sentence."""

    return layout.require_within(
        layout.state / "operations" / operation_id / "speech-check.wav",
        roots=(layout.state,),
    )


def _speech_check_record(
    status: str,
    *,
    device: str,
    device_changed_from: str | None,
    **fields,
) -> dict:
    record = {
        "status": status,
        "model": None,
        "voice": None,
        "language": None,
        "text": None,
        "seconds": 0.0,
        "audio_url": None,
        "reason": "",
        "device": device,
        "device_changed_from": device_changed_from,
    }
    record.update(fields)
    return record


def _system_language(environment) -> str:
    for key in ("LC_ALL", "LC_MESSAGES", "LANG", "LANGUAGE"):
        value = str(environment.get(key) or "").strip()
        if not value:
            continue
        value = value.split(":", 1)[0]
        value = value.split(".", 1)[0].split("@", 1)[0].replace("_", "-")
        if value and value.upper() not in {"C", "POSIX"}:
            return value
    return "en"


def _speech_check_request(
    url: str,
    payload: dict,
    execution: OperationTaskContext,
    timeout: float,
    *,
    slow_after: float,
    slow_detail: str,
) -> requests.Response:
    outcome: dict[str, object] = {}

    def send() -> None:
        try:
            with requests.Session() as session:
                session.trust_env = False
                outcome["response"] = session.post(
                    url,
                    json=payload,
                    timeout=(5, max(1.0, timeout)),
                )
        except BaseException as error:
            outcome["error"] = error

    thread = threading.Thread(
        target=send,
        name="pandrator-speech-check",
        daemon=True,
    )
    started = time.monotonic()
    reported_slow = False
    thread.start()
    while thread.is_alive():
        if execution.cancellation.requested:
            raise CancellationRequested()
        elapsed = time.monotonic() - started
        if not reported_slow and elapsed >= slow_after:
            execution.report_progress(None, slow_detail)
            reported_slow = True
        if elapsed >= timeout:
            raise TimeoutError("audio.cpp did not answer in time.")
        thread.join(timeout=0.2)
    error = outcome.get("error")
    if isinstance(error, BaseException):
        raise error
    response = outcome.get("response")
    if not isinstance(response, requests.Response):
        raise RuntimeError("audio.cpp gave no answer.")
    return response


def _task_journal(layout, operation_id: str, folder: str, task_id: str) -> Path:
    staging = layout.require_within(layout.staging, roots=(layout.root,))
    operation_staging = layout.require_within(staging / operation_id, roots=(staging,))
    filename = hashlib.sha256(task_id.encode("utf-8")).hexdigest() + ".json"
    return layout.require_within(
        operation_staging / folder / filename,
        roots=(operation_staging,),
    )


def service_stop_journal(layout, operation_id: str, task_id: str) -> Path:
    """Where a task writes down what ran before it stops a service."""

    return _task_journal(layout, operation_id, "service-stops", task_id)


def keep_launch_contracts(execution: OperationTaskContext, component_id: str) -> None:
    """Write down how the services of a component started before it is changed.

    The choices for the new version are stored at the end of the operation. A
    Manager that starts again in between cannot work out either from what it has:
    the new folder is in use already, with the choices for the old one.
    """

    if execution.supervisor is None:
        return
    layout = execution.context.layout
    path = _task_journal(layout, execution.operation.id, "launch-contracts", component_id)
    try:
        pointer = json.loads(component_pointer(layout, component_id).read_text(encoding="utf-8"))
        changed = pointer.get("activated_by") == execution.operation.id
    except (OSError, ValueError, AttributeError):
        changed = False
    if changed or path.is_file():
        return
    _atomic_json(
        path,
        {
            "component_id": component_id,
            "specs": [
                spec.model_dump(mode="json")
                for spec in execution.supervisor.component_specs(component_id)
            ],
        },
    )


def journalled_launch_contracts(
    layout, store: ManagerStore
) -> dict[str, tuple[ManagedProcessSpec, ...]]:
    """How the services of components that an unfinished operation holds start.

    A component that is missing here is as its stored choices and its folder say.
    """

    found: dict[str, tuple[ManagedProcessSpec, ...]] = {}
    for operation in store.list_operations(limit=500):
        if operation.state in TERMINAL_OPERATION_STATES and not can_undo(store, operation):
            continue
        said: dict[str, tuple[ManagedProcessSpec, ...]] = {}
        for record in store.operation_tasks(operation.id):
            task = record.task
            if (
                task.component_id is None
                or record.state == TaskState.ROLLED_BACK
                or not has_begun((record,))
            ):
                continue
            try:
                specs = _contracts_in(layout, operation.id, task)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                logging.warning("The journal of %s in %s is unreadable", task.id, operation.id)
                continue
            if specs is not None:
                # A later task of the operation knows better than one before it.
                said[task.component_id] = specs
        found = {**said, **found}
    return found


def _contracts_in(
    layout, operation_id: str, task: TaskSpec
) -> tuple[ManagedProcessSpec, ...] | None:
    """What the journal of one task says is registered, if it has one."""

    folders = {
        "activate_component": ("launch-contracts", task.component_id),
        "validate_service": ("service-validation", task.id),
        "start_application": ("application-starts", task.id),
    }
    if task.kind not in folders:
        return None
    path = _task_journal(layout, operation_id, *folders[task.kind])
    if not path.is_file():
        return None
    journal = json.loads(path.read_text(encoding="utf-8"))
    if task.kind == "activate_component":
        said = journal["specs"]
    elif task.kind == "validate_service":
        said = [journal["target_spec"]]
    else:
        previous = {key: state["spec"] for key, state in journal["previous"].items()}
        said = [spec for spec in {**previous, **journal["target"]}.values() if spec is not None]
    return tuple(ManagedProcessSpec.model_validate(spec) for spec in said)


class ServiceTasks(ComponentSourceTasks):
    """Service validation, application startup and stop task methods."""

    @staticmethod
    def _application_runtime_specs(
        execution: OperationTaskContext,
        preferences: dict[str, str],
    ) -> tuple[ManagedProcessSpec, ...]:
        exposure = load_network_configuration(
            execution.context.layout,
            environment=execution.context.environment,
        ).application
        return pandrator_runtime_specs(
            execution.context.layout,
            exposure=exposure,
            preferences={
                **{
                    key: value
                    for key, value in execution.context.environment.items()
                    if key == "PANDRATOR_WORKER_COUNT"
                },
                **preferences,
            },
        )

    def _execute_speech_check(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        definition = execution.registry.definition("audio_cpp")
        active = active_component_path(execution.context.layout, definition.id)
        receipt: dict = {}
        if active is not None:
            try:
                loaded = json.loads((active / "install.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                loaded = {}
            if isinstance(loaded, dict):
                receipt = loaded
        device = str(receipt.get("effective_backend") or "cpu")
        changed = receipt.get("device_changed_from")
        changed_from = changed if isinstance(changed, str) and changed else None

        def record(status: str, **fields) -> dict:
            return _speech_check_record(
                status,
                device=device,
                device_changed_from=changed_from,
                **fields,
            )

        keep_installation = False
        try:
            payload = self._run_speech_check(
                execution,
                task,
                definition,
                active,
                record,
            )
        except CancellationRequested:
            payload = record(
                "skipped",
                reason="The test sentence was stopped.",
            )
            keep_installation = True
        except Exception as error:
            logging.exception(
                "The first-sentence check failed for %s",
                execution.operation.id,
            )
            reason = str(error) or type(error).__name__
            payload = record(
                "failed",
                reason=(
                    "audio.cpp could not say the test sentence: "
                    f"{reason}. Open Pandrator and choose a voice under Voice "
                    "and audio, or check Programs that run the models."
                ),
            )
        operation = execution.operation
        operation.recovery = {**operation.recovery, "speech_check": payload}
        operation.updated_at = datetime.fromtimestamp(
            execution.context.clock.time(),
            timezone.utc,
        )
        try:
            execution.store.update_operation(operation)
        except Exception:
            logging.exception(
                "Could not store the first-sentence check for %s",
                operation.id,
            )
        return {
            **payload,
            **({"keep_installation": True} if keep_installation else {}),
        }

    def _run_speech_check(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
        definition,
        active: Path | None,
        record: Callable[..., dict],
    ) -> dict:
        from ..components.builtin import AudioCppComponentDriver

        metadata = {
            model.id: model.model_info
            for model in definition.models
            if isinstance(model.model_info, dict)
        }
        definition_ids = {model.id for model in definition.models}
        installed: tuple[str, ...] = ()
        if active is not None:
            installed = tuple(
                model_id
                for model_id in (AudioCppComponentDriver.installed_model_ids(active) or ())
                if model_id in definition_ids
            )
        candidates = [
            model_id
            for model_id in installed
            if model_id in metadata and has_ready_voice(metadata[model_id])
        ]
        if not candidates:
            if installed:
                reason = (
                    "The installed speech models need a voice recording or a "
                    "description, so the new voice was not tried."
                )
            else:
                reason = (
                    "No speech model with a ready-made voice is installed, so "
                    "the new voice was not tried."
                )
            return record("skipped", reason=reason)

        try:
            ensure_application_quiescent_for_model_maintenance(execution.context.layout)
        except ManagerError as error:
            if error.code == "application_busy":
                return record(
                    "skipped",
                    reason=(
                        "Pandrator is working on a job right now, so the new "
                        "voice was not tried. The first narration will use it."
                    ),
                )
            if error.code == "application_database_unavailable":
                return record(
                    "skipped",
                    reason=(
                        "Pandrator's activity could not be checked, so the new "
                        "voice was not tried. The first narration will use it."
                    ),
                )
            raise

        desired = execution.plan.desired.get("audio_cpp")
        desired_models: list[str] = []
        if desired is not None:
            raw_models = desired.options.get("models")
            if isinstance(raw_models, list):
                desired_models = [item for item in raw_models if isinstance(item, str)]
        ordered = [model_id for model_id in desired_models if model_id in candidates]
        ordered.extend(model_id for model_id in candidates if model_id not in ordered)
        model_id = ordered[0]
        model_info = metadata[model_id]
        preferred = str(task.inputs.get("interface_language") or "").strip()
        if not preferred:
            preferred = _system_language(execution.context.environment)
        language, text, chosen_tag = speech_check_language(model_info, preferred)
        voice = speech_check_voice(model_id, model_info, chosen_tag)
        family = str(model_info.get("family") or "").strip().lower()
        request_language = speech_check_request_language(family, chosen_tag)
        fields = {
            "model": model_id,
            "voice": voice or "",
            "language": language,
            "text": text,
        }

        supervisor = execution.supervisor
        if supervisor is None:
            return record(
                "failed",
                **fields,
                reason=(
                    "The process supervisor is unavailable, so the test "
                    "sentence could not be tried."
                ),
            )
        service_id = definition.service_key or "tts.audio_cpp"
        started_here = False
        try:
            snapshots = {service.id: service for service in supervisor.snapshot()}
            current = snapshots.get(service_id)
            was_running = bool(current is not None and current.process is not None)
            if not was_running:
                supervisor.start(
                    service_id,
                    cancellation=execution.cancellation,
                    stoppable=False,
                )
                started_here = True
            spec = supervisor.spec(service_id)
            port = spec.ports[0] if spec is not None and spec.ports else None
            if port is None:
                return record(
                    "failed",
                    **fields,
                    reason="audio.cpp has no address to try the test sentence.",
                )
            request = {
                "model": model_id,
                "input": text,
                "response_format": "wav",
            }
            if voice:
                request["voice"] = voice
            if request_language:
                request["language"] = request_language
            execution.report_progress(None, "Trying your new voice")
            began = time.monotonic()
            try:
                response = _speech_check_request(
                    f"http://127.0.0.1:{port}/v1/audio/speech",
                    request,
                    execution,
                    SPEECH_CHECK_LIMIT_SECONDS,
                    slow_after=SPEECH_CHECK_REPORT_SECONDS,
                    slow_detail=SPEECH_CHECK_SLOW_DETAIL,
                )
            except CancellationRequested:
                raise
            except TimeoutError:
                return record(
                    "skipped",
                    **fields,
                    reason=(
                        "Loading the model takes longer than four minutes on "
                        "this computer, so the new voice was not tried. The "
                        "first narration will use it."
                    ),
                )
            except Exception as error:
                return record(
                    "failed",
                    **fields,
                    reason=(
                        f"audio.cpp could not be reached: {error}. Open "
                        "Pandrator and check that it is running, or repair "
                        "audio.cpp on the Manager's page."
                    ),
                )
            seconds = round(time.monotonic() - began, 1)
            if response.status_code != 200:
                detail = " ".join((response.text or "").split())[:200]
                reason = f"audio.cpp refused the test sentence (HTTP {response.status_code})"
                if detail:
                    reason += f": {detail}"
                reason += (
                    ". Open Pandrator and choose another voice under Voice "
                    "and audio, or check Programs that run the models."
                )
                return record(
                    "failed",
                    **fields,
                    seconds=seconds,
                    reason=reason,
                )
            content = response.content
            if not content:
                return record(
                    "failed",
                    **fields,
                    seconds=seconds,
                    reason=(
                        "audio.cpp returned no sound for the test sentence. "
                        "Open Pandrator and choose another voice under Voice "
                        "and audio, or check Programs that run the models."
                    ),
                )
            path = speech_check_file(
                execution.context.layout,
                execution.operation.id,
            )
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            return record(
                "spoken",
                **fields,
                seconds=seconds,
                audio_url=(f"/v1/operations/{execution.operation.id}/speech-check.wav"),
                reason="",
            )
        finally:
            if started_here:
                try:
                    supervisor.stop(service_id)
                except Exception:
                    logging.warning(
                        "Could not stop audio.cpp after the test sentence",
                        exc_info=True,
                    )

    @staticmethod
    def _service_validation_journal_path(
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> Path:
        layout = execution.context.layout
        staging = layout.require_within(layout.staging, roots=(layout.root,))
        operation_staging = layout.require_within(
            staging / execution.operation.id,
            roots=(staging,),
        )
        filename = hashlib.sha256(task.id.encode("utf-8")).hexdigest() + ".json"
        return layout.require_within(
            operation_staging / "service-validation" / filename,
            roots=(operation_staging,),
        )

    @staticmethod
    def _load_service_validation_journal(
        execution: OperationTaskContext,
        task: TaskSpec,
        *,
        component_id: str,
        service_id: str,
    ) -> _ServiceValidationJournal | None:
        try:
            path = ServiceTasks._service_validation_journal_path(execution, task)
            journal = json.loads(path.read_text(encoding="utf-8"))
            if (
                not isinstance(journal, dict)
                or type(journal.get("schema_version")) is not int
                or journal.get("schema_version") != 1
                or journal.get("operation_id") != execution.operation.id
                or journal.get("task_id") != task.id
                or journal.get("component_id") != component_id
                or journal.get("service_id") != service_id
                or type(journal.get("kept_running")) is not bool
                or not isinstance(journal.get("target_spec"), dict)
                or "previous_spec" not in journal
                or (
                    journal["previous_spec"] is not None
                    and not isinstance(journal["previous_spec"], dict)
                )
            ):
                raise ValueError
            target_spec = ManagedProcessSpec.model_validate(journal["target_spec"])
            previous_spec = (
                ManagedProcessSpec.model_validate(journal["previous_spec"])
                if journal["previous_spec"] is not None
                else None
            )
            if (
                target_spec.component_id != component_id
                or target_spec.service_id != service_id
                or (
                    previous_spec is not None
                    and (
                        previous_spec.component_id != component_id
                        or previous_spec.service_id != service_id
                    )
                )
            ):
                raise ValueError
            return _ServiceValidationJournal(
                target_spec=target_spec,
                previous_spec=previous_spec,
                kept_running=journal["kept_running"],
            )
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError, RuntimeError) as error:
            raise RuntimeError(
                "The service validation journal is invalid or does not match this operation task."
            ) from error

    def _execute_validate_service(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        definition = self._definition(execution, task)
        if execution.supervisor is None or execution.service_spec_factory is None:
            raise UnsupportedTask(f"{definition.label} service validation is unavailable.")
        desired = execution.plan.desired[definition.id]
        resolved = execution.registry.driver(definition.id).resolve(
            execution.context,
            definition,
            desired,
        )
        spec = execution.service_spec_factory(definition.id, resolved)
        if spec is None:
            raise UnsupportedTask(f"{definition.label} has no managed runtime specification.")
        if spec.component_id != definition.id or spec.service_id != definition.service_key:
            raise RuntimeError("The managed service specification does not match this component.")
        stop_result = execution.prior_results.get(f"{definition.id}:stop", {})
        keep_running = bool(
            desired.options.get("start_after_install", False)
            or stop_result.get("was_running", False)
            or stop_result.get("desired_running", False)
        )
        journal = self._load_service_validation_journal(
            execution,
            task,
            component_id=definition.id,
            service_id=spec.service_id,
        )
        if journal is None:

            def save_journal(previous: ManagedProcessSpec | None) -> None:
                _atomic_json(
                    ServiceTasks._service_validation_journal_path(execution, task),
                    {
                        "schema_version": 1,
                        "operation_id": execution.operation.id,
                        "task_id": task.id,
                        "component_id": definition.id,
                        "service_id": spec.service_id,
                        "kept_running": keep_running,
                        "target_spec": spec.model_dump(mode="json"),
                        "previous_spec": (
                            previous.model_dump(mode="json") if previous is not None else None
                        ),
                    },
                )

            previous_spec = execution.supervisor.replace_spec(
                spec,
                before_replace=save_journal,
            )
        else:
            if spec != journal.target_spec or keep_running != journal.kept_running:
                raise RuntimeError(
                    "The managed service specification or running intent changed during validation recovery."
                )
            current_spec = execution.supervisor.spec(spec.service_id)
            if current_spec is not None and current_spec not in (
                journal.target_spec,
                journal.previous_spec,
            ):
                raise RuntimeError(
                    "The registered service specification does not match validation recovery."
                )
            execution.supervisor.stop(spec.service_id)
            execution.supervisor.replace_spec(spec)
            previous_spec = journal.previous_spec
            keep_running = journal.kept_running
        try:
            service = execution.supervisor.start(
                spec.service_id,
                cancellation=execution.cancellation,
                report=_first_start(execution, task),
                stoppable=False,
            )
        except Exception:
            if previous_spec is not None:
                execution.supervisor.replace_spec(previous_spec)
            else:
                execution.supervisor.unregister(spec.service_id)
            raise
        if not keep_running:
            execution.supervisor.stop(spec.service_id)
        return {
            "service_id": spec.service_id,
            "health": service.health.model_dump(mode="json") if service.health else None,
            "kept_running": keep_running,
            "previous_spec": (
                previous_spec.model_dump(mode="json") if previous_spec is not None else None
            ),
        }

    def _rollback_validate_service(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
        result: dict,
    ) -> None:
        if result:
            if not result.get("service_id"):
                return
            if execution.supervisor is None:
                raise RuntimeError(
                    "The process supervisor is unavailable for service validation recovery."
                )
            service_id = str(result["service_id"])
            if result.get("kept_running"):
                execution.supervisor.stop(service_id)
            previous = result.get("previous_spec")
            if isinstance(previous, dict):
                execution.supervisor.replace_spec(ManagedProcessSpec.model_validate(previous))
            else:
                execution.supervisor.unregister(service_id)
            return
        definition = self._definition(execution, task)
        if not definition.service_key:
            return
        journal = self._load_service_validation_journal(
            execution,
            task,
            component_id=definition.id,
            service_id=definition.service_key,
        )
        if journal is None:
            return
        if execution.supervisor is None:
            raise RuntimeError(
                "The process supervisor is unavailable for service validation recovery."
            )
        current_spec = execution.supervisor.spec(definition.service_key)
        if current_spec is not None and current_spec not in (
            journal.target_spec,
            journal.previous_spec,
        ):
            raise RuntimeError(
                "The registered service specification does not match validation recovery."
            )
        execution.supervisor.stop(definition.service_key)
        if journal.previous_spec is not None:
            execution.supervisor.replace_spec(journal.previous_spec)
        else:
            execution.supervisor.unregister(definition.service_key)

    @staticmethod
    def _application_autostart_failed(
        execution: OperationTaskContext,
        error: Exception,
    ) -> dict:
        explained = explain(error, folder=execution.context.layout.root)
        payload: dict[str, object] = {
            "code": (
                error.code if isinstance(error, ManagerError) else type(error).__name__.lower()
            ),
            "message": str(error)[:2000],
            "retry": True,
        }
        if explained is not None:
            payload["explanation"] = explained.explanation
            payload["retry"] = explained.retry
        operation = execution.operation
        operation.recovery = {**operation.recovery, "failed_start": payload}
        operation.updated_at = datetime.fromtimestamp(execution.context.clock.time(), timezone.utc)
        execution.store.update_operation(operation)
        execution.context.event_sink.emit(
            "application.autostart_failed",
            {"error": str(error)},
            component_id="pandrator",
            operation_id=operation.id,
        )
        return {"started": False, "error": str(error)}

    def _execute_start_application(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        journal = load_application_start_journal(execution, task)
        if execution.supervisor is None:
            if journal is not None:
                raise RuntimeError(
                    "The process supervisor is unavailable for application startup recovery."
                )
            return {
                "started": False,
                "error": "The process supervisor is unavailable.",
            }
        if (
            journal is None
            and task.inputs.get("only_if_running") is True
            and not any(
                service.id in PANDRATOR_CORE_SERVICES
                and (service.process is not None or service.desired_running)
                for service in execution.supervisor.snapshot()
            )
        ):
            return {"not_running": True}
        previous_pointer = execution.prior_results.get("pandrator:activate", {}).get(
            "previous_pointer"
        )
        previous_path = None
        if previous_pointer is not None:
            if (
                not isinstance(previous_pointer, dict)
                or not isinstance(previous_pointer.get("path"), str)
                or not previous_pointer["path"]
            ):
                raise RuntimeError(
                    "The application startup journal is invalid or does not match this operation task."
                )
            previous_path = Path(previous_pointer["path"])
        database_revision = (
            _application_database_revision(execution.context.layout)
            if journal is None
            else journal.database_revision
        )
        preferences: dict[str, str] = {}
        crispasr = execution.plan.desired.get("crispasr")
        if crispasr is not None and crispasr.present:
            engine = str(crispasr.options.get("engine") or "").strip()
            quantization = str(
                crispasr.quantization or crispasr.options.get("quantization") or ""
            ).strip()
            if engine:
                preferences["CRISPASR_DEFAULT_ENGINE"] = engine
            if quantization:
                preferences["CRISPASR_DEFAULT_QUANTIZATION"] = quantization
        try:
            specifications = self._application_runtime_specs(execution, preferences)
        except Exception as error:
            if journal is not None:
                raise
            return self._application_autostart_failed(execution, error)
        if not isinstance(specifications, tuple):
            raise RuntimeError("Pandrator startup did not produce its required managed services.")
        target: dict[str, ManagedProcessSpec] = {}
        for specification in specifications:
            if (
                not isinstance(specification, ManagedProcessSpec)
                or specification.component_id != "pandrator"
                or specification.service_id not in PANDRATOR_SERVICE_START_ORDER
                or specification.service_id in target
            ):
                raise RuntimeError(
                    "Pandrator startup did not produce its required managed services."
                )
            target[specification.service_id] = specification
        if not PANDRATOR_CORE_SERVICES.issubset(target):
            raise RuntimeError("Pandrator startup did not produce its required managed services.")
        with execution.supervisor.service_transition_guard():
            if journal is None:
                snapshots = {service.id: service for service in execution.supervisor.snapshot()}
                previous: dict[str, _ApplicationServiceState] = {}
                for service_id in PANDRATOR_SERVICE_START_ORDER:
                    snapshot = snapshots.get(service_id)
                    previous[service_id] = _ApplicationServiceState(
                        spec=execution.supervisor.spec(service_id),
                        was_running=bool(snapshot is not None and snapshot.process is not None),
                        desired_running=bool(snapshot is not None and snapshot.desired_running),
                    )
                core_healthy = True
                for service_id in PANDRATOR_CORE_SERVICES:
                    snapshot = snapshots.get(service_id)
                    if (
                        snapshot is None
                        or snapshot.health is None
                        or snapshot.health.state != HealthState.HEALTHY
                    ):
                        core_healthy = False
                        break
                if (
                    "pandrator:activate" not in execution.prior_results
                    and all(
                        previous[service_id].spec == specification
                        and previous[service_id].was_running
                        for service_id, specification in target.items()
                    )
                    and core_healthy
                ):
                    # Nothing was replaced and all of it runs: a restart would
                    # only break off the work.
                    health = snapshots[PANDRATOR_WORKER_SERVICE].health
                    return {
                        "started": True,
                        "service_id": PANDRATOR_WORKER_SERVICE,
                        "health": health.model_dump(mode="json") if health is not None else None,
                        "mcp_error": None,
                    }
                journal = save_application_start_journal(
                    execution,
                    task,
                    _ApplicationStartJournal(
                        previous,
                        target,
                        previous_path,
                        database_revision,
                    ),
                )
            elif target != journal.target:
                raise RuntimeError(
                    "The application launch specifications changed during startup recovery."
                )
            require_application_specs_match(execution.supervisor, journal)
            try:
                ApplicationWork(
                    execution.supervisor, saved_secret(execution.context.layout.credential)
                ).pause(
                    goes_on=True,
                    report=lambda detail: execution.report_progress(None, detail),
                    cancellation=execution.cancellation,
                )
                for service_id in PANDRATOR_SERVICE_STOP_ORDER:
                    if execution.supervisor.spec(service_id) is not None:
                        execution.supervisor.stop(service_id)
                selected_ids = set(journal.target)
                for service_id in PANDRATOR_SERVICE_STOP_ORDER:
                    if (
                        service_id not in selected_ids
                        and execution.supervisor.spec(service_id) is not None
                    ):
                        execution.supervisor.unregister(service_id)
                for service_id in PANDRATOR_SERVICE_START_ORDER:
                    if service_id in journal.target:
                        execution.supervisor.replace_spec(journal.target[service_id])
                service = execution.supervisor.start(
                    PANDRATOR_WORKER_SERVICE,
                    cancellation=execution.cancellation,
                    report=_first_start(execution, task),
                    stoppable=False,
                )
                for service_id in PANDRATOR_WORKER_SERVICES[1:]:
                    if service_id in selected_ids:
                        execution.supervisor.start(
                            service_id,
                            cancellation=execution.cancellation,
                            stoppable=False,
                        )
                mcp_error = None
                if PANDRATOR_MCP_SERVICE in selected_ids:
                    try:
                        execution.supervisor.start(PANDRATOR_MCP_SERVICE, stoppable=False)
                    except Exception as error:
                        mcp_error = str(error) or "Pandrator MCP could not be started."
                        execution.context.event_sink.emit(
                            "application.mcp_start_failed",
                            {"error": mcp_error, "action": "install"},
                            component_id="pandrator",
                            operation_id=execution.operation.id,
                            service_id=PANDRATOR_MCP_SERVICE,
                        )
            except Exception as error:
                for service_id in PANDRATOR_SERVICE_STOP_ORDER:
                    try:
                        if execution.supervisor.spec(service_id) is not None:
                            execution.supervisor.stop(service_id)
                    except Exception:
                        pass
                if isinstance(error, CancellationRequested):
                    raise
                # The old version runs again only on a database that is known to
                # be as it was: what is unknown counts as changed.
                if (
                    journal.previous_active_path is not None
                    and database_revision is not None
                    and _application_database_revision(execution.context.layout)
                    == database_revision
                ):
                    raise
                return self._application_autostart_failed(execution, error)
        execution.context.event_sink.emit(
            "application.started",
            {"action": "install"},
            component_id="pandrator",
            operation_id=execution.operation.id,
        )
        return {
            "started": True,
            "service_id": service.id,
            "health": (
                service.health.model_dump(mode="json") if service.health is not None else None
            ),
            "mcp_error": mcp_error,
        }

    def _rollback_start_application(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
        result: dict,
    ) -> None:
        journal = load_application_start_journal(execution, task)
        if journal is None and not result.get("started"):
            return
        if execution.supervisor is None:
            raise RuntimeError(
                "The process supervisor is unavailable for application startup recovery."
            )
        with execution.supervisor.service_transition_guard():
            if journal is not None:
                require_application_specs_match(execution.supervisor, journal)
            for service_id in PANDRATOR_SERVICE_STOP_ORDER:
                if execution.supervisor.spec(service_id) is not None:
                    execution.supervisor.stop(service_id)
            if journal is None:
                return
            for service_id in PANDRATOR_SERVICE_STOP_ORDER:
                if execution.supervisor.spec(service_id) is not None:
                    execution.supervisor.unregister(service_id)
            for service_id in PANDRATOR_SERVICE_START_ORDER:
                previous_spec = journal.previous[service_id].spec
                if previous_spec is not None:
                    execution.supervisor.register(previous_spec)

    def start_application_again(
        self, execution: OperationTaskContext, service_ids: Collection[str]
    ) -> None:
        """Start what ran before an undoing was finished, in the version that counts now."""

        supervisor = execution.supervisor
        if supervisor is None:
            return
        with supervisor.service_transition_guard():
            if not any(
                service.id in PANDRATOR_CORE_SERVICES and service.process is not None
                for service in supervisor.snapshot()
            ):
                for specification in self._application_runtime_specs(execution, {}):
                    supervisor.replace_spec(specification)
            for service_id in PANDRATOR_SERVICE_START_ORDER:
                if service_id in service_ids and supervisor.spec(service_id) is not None:
                    supervisor.start(service_id, stoppable=False)

    def _restore_application_after_rollback(self, execution: OperationTaskContext) -> None:
        records = {
            record.task.id: record
            for record in execution.store.operation_tasks(execution.operation.id)
        }
        for task in execution.plan.tasks:
            record = records.get(task.id)
            if (
                task.kind != "start_application"
                or record is None
                or record.state != TaskState.ROLLED_BACK
            ):
                continue
            journal = load_application_start_journal(execution, task)
            if journal is None:
                continue
            if execution.supervisor is None:
                raise RuntimeError(
                    "The process supervisor is unavailable for application startup recovery."
                )
            if (
                active_component_path(execution.context.layout, "pandrator")
                != journal.previous_active_path
            ):
                raise RuntimeError(
                    "The previous application slot has not been restored for rollback."
                )
            with execution.supervisor.service_transition_guard():
                for service_id in PANDRATOR_SERVICE_START_ORDER:
                    if execution.supervisor.spec(service_id) != journal.previous[service_id].spec:
                        raise RuntimeError(
                            "The previous application specifications have not been restored for rollback."
                        )
                for service_id in PANDRATOR_SERVICE_START_ORDER:
                    previous = journal.previous[service_id]
                    if service_id == PANDRATOR_MCP_SERVICE and not previous.was_running:
                        continue
                    if (
                        service_id == PANDRATOR_MCP_SERVICE
                        and previous.was_running
                        and not journal.previous[PANDRATOR_WORKER_SERVICE].was_running
                    ):
                        execution.context.event_sink.emit(
                            "application.mcp_start_failed",
                            {
                                "error": "Pandrator MCP was not restored because its primary worker was stopped.",
                                "action": "install-rollback",
                            },
                            component_id="pandrator",
                            operation_id=execution.operation.id,
                            service_id=PANDRATOR_MCP_SERVICE,
                        )
                        continue
                    if previous.was_running or (
                        service_id not in PANDRATOR_WORKER_SERVICES and previous.desired_running
                    ):
                        service = execution.supervisor.start(service_id, stoppable=False)
                        if service.health is None or service.health.state != HealthState.HEALTHY:
                            raise RuntimeError(
                                "The previous Pandrator service did not become healthy during rollback."
                            )

    @staticmethod
    def _service_stop_journal_path(
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> Path:
        return service_stop_journal(execution.context.layout, execution.operation.id, task.id)

    @staticmethod
    def _load_service_stop_receipt(
        execution: OperationTaskContext,
        task: TaskSpec,
        *,
        component_id: str,
        service_id: str | None,
    ) -> dict | None:
        try:
            path = ServiceTasks._service_stop_journal_path(execution, task)
            journal = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError) as error:
            raise RuntimeError(
                "The service stop journal is invalid or does not match this operation task."
            ) from error
        if (
            not isinstance(journal, dict)
            or type(journal.get("schema_version")) is not int
            or journal.get("schema_version") != 1
            or journal.get("operation_id") != execution.operation.id
            or journal.get("task_id") != task.id
            or journal.get("component_id") != component_id
            or journal.get("service_id") != service_id
            or type(journal.get("was_running")) is not bool
            or type(journal.get("desired_running")) is not bool
        ):
            raise RuntimeError(
                "The service stop journal is invalid or does not match this operation task."
            )
        receipt = {
            "service_id": journal["service_id"],
            "was_running": journal["was_running"],
            "desired_running": journal["desired_running"],
        }
        services = journal.get("services")
        if services is not None:
            if not isinstance(services, list) or not set(services) <= set(
                PANDRATOR_SERVICE_START_ORDER
            ):
                raise RuntimeError(
                    "The service stop journal is invalid or does not match this operation task."
                )
            receipt["services"] = services
        return receipt

    def _execute_stop_application(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        """Stop Pandrator, which is several services, before its files are moved."""

        idle = {"service_id": None, "was_running": False, "desired_running": False}
        result = self._load_service_stop_receipt(
            execution, task, component_id="pandrator", service_id=None
        )
        if execution.supervisor is None:
            if result is not None:
                raise RuntimeError(
                    "The process supervisor is unavailable for service stop recovery."
                )
            return idle
        if result is None:
            running = {
                service.id: service
                for service in execution.supervisor.snapshot()
                if service.id in PANDRATOR_SERVICE_STOP_ORDER
                and (service.process is not None or service.desired_running)
            }
            result = {
                **idle,
                "was_running": any(item.process is not None for item in running.values()),
                "desired_running": any(item.desired_running for item in running.values()),
                "services": sorted(running),
            }
            _atomic_json(
                ServiceTasks._service_stop_journal_path(execution, task),
                {
                    "schema_version": 1,
                    "operation_id": execution.operation.id,
                    "task_id": task.id,
                    "component_id": "pandrator",
                    **result,
                },
            )
        if result.get("services"):
            ApplicationWork(
                execution.supervisor, saved_secret(execution.context.layout.credential)
            ).pause(
                goes_on=True,
                report=lambda detail: execution.report_progress(None, detail),
                cancellation=execution.cancellation,
            )
        for service_id in PANDRATOR_SERVICE_STOP_ORDER:
            if execution.supervisor.spec(service_id) is not None:
                execution.supervisor.stop(service_id)
        return result

    def _execute_stop_service(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        definition = self._definition(execution, task)
        if definition.id == "pandrator":
            return self._execute_stop_application(execution, task)
        if not definition.service_key:
            return {
                "service_id": None,
                "was_running": False,
                "desired_running": False,
            }
        result = self._load_service_stop_receipt(
            execution,
            task,
            component_id=definition.id,
            service_id=definition.service_key,
        )
        if execution.supervisor is None:
            if result is not None:
                raise RuntimeError(
                    "The process supervisor is unavailable for service stop recovery."
                )
            return {
                "service_id": None,
                "was_running": False,
                "desired_running": False,
            }
        snapshots = {service.id: service for service in execution.supervisor.snapshot()}
        previous = snapshots.get(definition.service_key)
        if result is None:
            result = {
                "service_id": definition.service_key,
                "was_running": bool(previous is not None and previous.process is not None),
                "desired_running": bool(previous is not None and previous.desired_running),
            }
            _atomic_json(
                ServiceTasks._service_stop_journal_path(execution, task),
                {
                    "schema_version": 1,
                    "operation_id": execution.operation.id,
                    "task_id": task.id,
                    "component_id": definition.id,
                    **result,
                },
            )
        if previous is not None:
            execution.supervisor.stop(definition.service_key)
        return result

    def _rollback_stop_service(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
        result: dict,
    ) -> None:
        if not result:
            definition = self._definition(execution, task)
            if not definition.service_key and definition.id != "pandrator":
                return
            result = (
                self._load_service_stop_receipt(
                    execution,
                    task,
                    component_id=definition.id,
                    service_id=definition.service_key,
                )
                or {}
            )
        if result.get("services"):
            if execution.supervisor is None:
                raise RuntimeError("The process supervisor is unavailable for service rollback.")
            for service_id in PANDRATOR_SERVICE_START_ORDER:
                if service_id in result["services"]:
                    execution.supervisor.start(service_id, stoppable=False)
            # One that could not be stopped has not been started anew, and waits still.
            ApplicationWork(
                execution.supervisor, saved_secret(execution.context.layout.credential)
            ).go_on()
            return
        if (result.get("was_running") or result.get("desired_running")) and result.get(
            "service_id"
        ):
            if execution.supervisor is None:
                raise RuntimeError("The process supervisor is unavailable for service rollback.")
            execution.supervisor.start(str(result["service_id"]), stoppable=False)
