"""Direct private owner/lease/effect proofs; no app, transport fixtures or native work."""

from __future__ import annotations

import copy
import hashlib
import threading
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import delete, select, text

from pandrator.logic.dubbing import cloud_stt
from pandrator.web import models as m
from pandrator.web.access.contracts import AccessDenied
from pandrator.web.access.private_transcription_execution_policy import (
    require_private_transcription_execution,
)
from pandrator.web.accounts.auth_models import BrowserAuthSession
from pandrator.web.accounts.commands import AccountActor, AccountCommands
from pandrator.web.accounts.credential_resources import CredentialResources
from pandrator.web.accounts.execution_actor import (
    ExecutionActor,
    HostActor,
    UserActor,
    execution_actor_scope,
)
from pandrator.web.accounts.models import Workspace, WorkspaceMembership
from pandrator.web.accounts.private_work_models import QuickTranscriptionOwner
from pandrator.web.accounts.resource_grant_models import ApiTokenWorkspaceGrant
from pandrator.web.auth import AuthService
from pandrator.web.credentials import upsert_credential
from pandrator.web.database import Database
from pandrator.web.job_execution import JobLease, current_job_lease
from pandrator.web.jobs import JobQueue
from pandrator.web.quick_transcription_execution import prepare_private_transcription_execution
from pandrator.web.sessions import SessionService
from pandrator.web.stt_resources import stt_resource_keys
from tests.web_test_support import prepare_web_test_data_root


@pytest.fixture
def private(tmp_path: Path):
    paths = prepare_web_test_data_root(tmp_path)
    database = Database(paths.database)
    auth = AuthService(database)
    initial = auth.initial_account()
    commands = AccountCommands(database)
    admin = AccountActor(initial.user_id, initial.auth_revision, frozenset({"app.admin"}))
    alice = commands.create_user(admin, login_name="private-alice", display_name="Alice")
    bob = commands.create_user(admin, login_name="private-bob", display_name="Bob")
    f = SimpleNamespace(
        paths=paths, database=database, auth=auth, initial=initial, alice=alice, bob=bob
    )
    yield f
    database.dispose()


def _identity(f, user_id, *, token=False):
    with f.database.snapshot_session() as unit:
        home = unit.scalar(select(Workspace.id).where(Workspace.personal_owner_user_id == user_id))
    if token:
        record, raw = f.auth.create_api_token(
            "Private run",
            user_id=user_id,
            scopes=frozenset({"app.run"}),
            resource_grants=CredentialResources(workspace_ids=frozenset({home})),
        )
        actor = UserActor(
            user_id, 1, str(record.subject), "api_token", frozenset({"app.run"}), token_id=record.id
        )
        return actor, home, raw
    issued = f.auth.browser_sessions.issue(
        user_id,
        1,
        subject="Private owner",
        principal_kind="owner_session",
        scopes=frozenset({"app.run"}),
    )
    return (
        UserActor(
            user_id,
            1,
            "Private owner",
            "owner_session",
            frozenset({"app.run"}),
            browser_session_id=issued.record_id,
        ),
        home,
        issued.raw_token,
    )


def _work(f, *, user_id=None, token=False, captured=True):
    actor, home, raw = _identity(f, user_id or f.alice.user_id, token=token)
    value = b"owned source bytes"
    with f.database.immediate_session() as unit:
        record = m.QuickTranscription(
            owner_subject="attribution-is-not-authority",
            source_suffix=".wav",
            size_bytes=len(value),
            sha256=hashlib.sha256(value).hexdigest(),
            uploaded_bytes=len(value),
            next_chunk_index=1,
            format="txt",
            settings_json={"stt_engine": "whisper", "stt_language": "en"},
            state="uploading",
            expires_at=m.utcnow() + timedelta(hours=1),
        )
        unit.add(record)
        unit.flush()
        unit.add(
            QuickTranscriptionOwner(
                transcription_id=record.id, user_id=actor.user_id, workspace_id=home
            )
        )
        identifier = record.id
    directory = f.paths.root / "quick-transcriptions" / identifier
    directory.mkdir(parents=True)
    source = directory / "source.wav"
    source.write_bytes(value)
    with execution_actor_scope(actor if captured else None):
        job = JobQueue(f.database).enqueue(
            "transcription.quick", {"transcription_id": identifier}, workspace_id=home
        )
    with f.database.immediate_session() as unit:
        record = unit.get(m.QuickTranscription, identifier)
        assert record is not None
        record.job_id = job.id
        record.state = "submitted"
    job = JobQueue(f.database).claim(f"private-worker-{identifier}", lease_seconds=900)
    assert job is not None
    return SimpleNamespace(
        actor=actor,
        home=home,
        raw=raw,
        job=job,
        identifier=identifier,
        source=source,
        payload={
            "transcription_id": identifier,
            "_job_id": job.id,
            "_lease_generation": job.lease_generation,
        },
    )


@contextmanager
def _bound(work, *, actor: ExecutionActor | None = None, use_original=True, lease=True):
    value: JobLease = {
        "job_id": work.job.id,
        "owner_id": work.job.lease_owner,
        "lease_generation": work.job.lease_generation,
    }
    marker = current_job_lease.set(value if lease else None)
    try:
        with execution_actor_scope(work.actor if use_original else actor):
            yield
    finally:
        current_job_lease.reset(marker)


def _prepare(f, work):
    return prepare_private_transcription_execution(
        f.database, f.paths, work.payload, threading.Event()
    )


@pytest.mark.parametrize(
    "mode", ["solo", "named", "run_token", "browser_logout", "browser_expiry", "api_expiry"]
)
def test_actual_owner_durable_run_only_and_natural_logout_expiry(private, mode):
    f = private
    work = _work(
        f,
        user_id=f.initial.user_id if mode == "solo" else None,
        token=mode in {"run_token", "api_expiry"},
    )
    if mode == "browser_logout":
        f.auth.browser_sessions.revoke(work.raw)
    elif mode == "browser_expiry":
        with f.database.immediate_session() as unit:
            row = unit.get(BrowserAuthSession, work.actor.browser_session_id)
            assert row is not None
            row.expires_at = m.utcnow() - timedelta(seconds=1)
            row.idle_expires_at = m.utcnow() - timedelta(seconds=1)
    elif mode == "api_expiry":
        with f.database.immediate_session() as unit:
            row = unit.get(m.ApiToken, work.actor.token_id)
            assert row is not None
            row.expires_at = m.utcnow() - timedelta(seconds=1)
    with _bound(work):
        operation = _prepare(f, work)
        assert operation is not None
        operation.check_source()
        assert operation.header.owner_user_id == work.actor.user_id
        assert operation.header.workspace_id == work.home
        assert operation.runtime_settings(operation.settings) == operation.settings
        assert operation.settings == {"stt_engine": "whisper", "stt_language": "en"}


@pytest.mark.parametrize(
    "loss", ["account", "revision", "token", "scope", "workspace_grant", "membership"]
)
def test_explicit_revocation_stops_effect_and_latches_original(private, loss):
    f = private
    work = _work(f, token=loss in {"token", "scope", "workspace_grant"})
    with _bound(work):
        operation = _prepare(f, work)
        assert operation is not None
        with f.database.immediate_session() as unit:
            if loss == "account":
                unit.execute(
                    text("UPDATE users SET is_active = 0 WHERE id = :id"),
                    {"id": work.actor.user_id},
                )
            elif loss == "revision":
                unit.execute(
                    text(
                        "UPDATE user_credentials SET auth_revision = auth_revision + 1 WHERE user_id = :id"
                    ),
                    {"id": work.actor.user_id},
                )
            elif loss == "token":
                row = unit.get(m.ApiToken, work.actor.token_id)
                assert row is not None
                row.revoked_at = m.utcnow()
            elif loss == "scope":
                row = unit.get(m.ApiToken, work.actor.token_id)
                assert row is not None
                row.scopes_json = []
            elif loss == "workspace_grant":
                unit.execute(
                    delete(ApiTokenWorkspaceGrant).where(
                        ApiTokenWorkspaceGrant.token_id == work.actor.token_id
                    )
                )
            else:
                unit.execute(
                    delete(WorkspaceMembership).where(
                        WorkspaceMembership.workspace_id == work.home,
                        WorkspaceMembership.user_id == work.actor.user_id,
                    )
                )
        with pytest.raises((AccessDenied, PermissionError)) as denied:
            operation.before_io()
        with pytest.raises(type(denied.value)) as repeated:
            operation.raise_if_failed()
        assert repeated.value is denied.value


@pytest.mark.parametrize(
    "wrong",
    [
        "foreign",
        "kind",
        "root",
        "selector",
        "owner",
        "generation",
        "expiry",
        "lost_actor",
        "lost_both",
        "host",
    ],
)
def test_wrong_private_owner_job_roots_selectors_or_context_never_read_settings(
    private, monkeypatch, wrong
):
    f = private
    work = _work(f)
    payload = dict(work.payload)
    selected = work
    if wrong in {"foreign", "kind", "root", "selector", "host"}:
        if wrong == "foreign":
            selected = _work(f, user_id=f.bob.user_id)
            payload = dict(selected.payload)
            actor = work.actor
        else:
            actor = HostActor("pandrator-cli") if wrong == "host" else work.actor
            kind = "noop" if wrong in {"kind", "root"} else "transcription.quick"
            record = None
            if wrong == "root":
                record = SessionService(f.database).create(
                    "Actual rooted sibling", workspace_id=work.home
                )
            dispatch = {"transcription_id": m.new_id() if wrong == "selector" else work.identifier}
            with execution_actor_scope(actor):
                if wrong == "root":
                    assert record is not None
                    JobQueue(f.database).enqueue(kind, dispatch, session_id=record.id)
                else:
                    JobQueue(f.database).enqueue(kind, dispatch, workspace_id=work.home)
            job = JobQueue(f.database).claim("different-private-worker", lease_seconds=900)
            assert job is not None
            selected = SimpleNamespace(**{**vars(work), "job": job})
            payload.update(_job_id=job.id, _lease_generation=job.lease_generation)
    else:
        actor = None if wrong in {"lost_actor", "lost_both"} else work.actor
        with f.database.immediate_session() as unit:
            row = unit.get(m.Job, work.job.id)
            assert row is not None
            if wrong == "owner":
                row.lease_owner = "replacement"
            elif wrong == "generation":
                row.lease_generation += 1
            elif wrong == "expiry":
                row.lease_expires_at = m.utcnow() - timedelta(seconds=1)
    with f.database.immediate_session() as unit:
        unit.execute(
            text("UPDATE quick_transcriptions SET settings_json = :bad"), {"bad": "{private-poison"}
        )
    with (
        _bound(selected, actor=actor, use_original=False, lease=wrong != "lost_both"),
        pytest.raises((AccessDenied, PermissionError, KeyError)),
    ):
        prepare_private_transcription_execution(f.database, f.paths, payload, threading.Event())


@pytest.mark.parametrize("change", ["bytes", "size", "symlink"])
def test_source_integrity_uses_proved_private_path_and_exact_hash(private, change):
    f = private
    work = _work(f)
    with _bound(work):
        operation = _prepare(f, work)
        assert operation is not None
        if change == "bytes":
            work.source.write_bytes(b"different source!!")
        elif change == "size":
            work.source.write_bytes(b"x")
        else:
            other = work.source.parent / "other.wav"
            other.write_bytes(work.source.read_bytes())
            work.source.unlink()
            work.source.symlink_to(other)
        with pytest.raises(
            ValueError, match="temporary transcription source changed or is unavailable"
        ):
            operation.check_source()


def test_structural_input_cleanup_survives_role_loss_but_not_replacement_and_result_retains(
    private,
):
    f = private
    work = _work(f)
    with _bound(work):
        operation = _prepare(f, work)
        assert operation is not None
        with f.database.immediate_session() as unit:
            unit.execute(
                text("UPDATE users SET is_active = 0 WHERE id = :id"), {"id": work.actor.user_id}
            )
        with f.database.snapshot_session() as unit:
            assert operation.may_cleanup_inputs(unit)
        with f.database.immediate_session() as unit:
            row = unit.get(m.Job, work.job.id)
            assert row is not None
            row.lease_generation += 1
            row.lease_owner = "replacement"
            record = unit.get(m.QuickTranscription, work.identifier)
            assert record is not None
            record.state = "finished"
        with f.database.snapshot_session() as unit:
            assert not operation.may_cleanup_inputs(unit)
        with execution_actor_scope(None), f.database.snapshot_session() as unit:
            assert operation.result_is_committed(unit)


def test_final_writer_allows_only_captured_finished_and_refreshes_ttl(private):
    f = private
    work = _work(f)
    with _bound(work):
        operation = _prepare(f, work)
        assert operation is not None
        with f.database.immediate_session() as unit:
            operation.check_in_session(unit)
            row = unit.get(m.QuickTranscription, work.identifier)
            assert row is not None
            row.state = "finished"
            row.expires_at = m.utcnow() + timedelta(hours=2)
            operation.check_in_session(unit, allow_finished=True)
        with f.database.snapshot_session() as unit:
            assert operation.result_is_committed(unit)
            with pytest.raises(AccessDenied):
                require_private_transcription_execution(unit, work.payload, allow_finished=True)
        with pytest.raises(KeyError):
            _prepare(f, work)
    legacy = _work(f, captured=False)
    with f.database.immediate_session() as unit:
        unit.execute(
            text("UPDATE quick_transcriptions SET settings_json = :bad WHERE id = :id"),
            {"bad": "{uncaptured-private", "id": legacy.identifier},
        )
    with _bound(legacy, actor=None, use_original=False):
        assert _prepare(f, legacy) is None


@pytest.mark.parametrize("change", ["key", "connection", "environment"])
def test_cloud_freezes_effective_scoped_identity_and_never_uses_named_host_env(
    private, monkeypatch, change
):
    from pandrator.web import quick_transcription_execution as execution

    f = private
    work = _work(f)
    engine = "azure_mai_transcribe_1_5"
    profile = {
        "id": engine,
        "enabled": True,
        "api_base": "https://private-one.cognitiveservices.azure.com",
        "secret_ref": "db:private.azure",
        "label": "First label",
    }
    with f.database.immediate_session() as unit:
        if change != "environment":
            upsert_credential(
                unit, "private.azure", "Synthetic", "SCOPED_SECRET", workspace_id=work.home
            )
        else:
            profile.pop("secret_ref")
        unit.add(
            m.WorkspaceSetting(
                workspace_id=work.home,
                key="services.stt",
                value_json={"provider_configs": [profile]},
            )
        )
    settings = {
        "stt_engine": engine,
        "stt_language": "en",
        "stt_api_key": "HOST_FLAT_SENTINEL",
        "stt_api_base": "https://host.cognitiveservices.azure.com",
    }
    builtin = cloud_stt.get_stt_provider_profile(engine)
    assert builtin is not None
    monkeypatch.setenv(builtin["api_key_env"], "HOST_ENV_SENTINEL")
    post = Mock(return_value=object())
    monkeypatch.setattr(execution.requests, "post", post)
    with _bound(work):
        operation = _prepare(f, work)
        assert operation is not None
        if change == "environment":
            with pytest.raises(
                ValueError, match="selected transcription service is no longer available"
            ):
                operation.runtime_settings(settings)
            post.assert_not_called()
            return
        runtime = operation.runtime_settings(settings)
        assert "stt_api_key" not in runtime and "stt_api_base" not in runtime
        url = cloud_stt._api_base(runtime, cloud_stt._profile_for(runtime))
        operation.cloud_request(
            url, timeout=7, files={"synthetic": "preserve"}, headers={"key": "preserve"}
        )
        assert post.call_args.kwargs == {
            "timeout": 7,
            "files": {"synthetic": "preserve"},
            "headers": {"key": "preserve"},
        }
        with f.database.immediate_session() as unit:
            row = unit.get(m.WorkspaceSetting, (work.home, "services.stt"))
            assert row is not None
            row.value_json = {"provider_configs": [{**profile, "label": "Cosmetic label"}]}
        operation.cloud_request(url)
        assert post.call_count == 2
        with f.database.immediate_session() as unit:
            if change == "key":
                upsert_credential(
                    unit, "private.azure", "Synthetic", "ROTATED_SECRET", workspace_id=work.home
                )
            else:
                row = unit.get(m.WorkspaceSetting, (work.home, "services.stt"))
                assert row is not None
                row.value_json = {
                    "provider_configs": [
                        {**profile, "api_base": "https://private-two.cognitiveservices.azure.com"}
                    ]
                }
        with pytest.raises(
            ValueError, match="selected transcription service is no longer available"
        ) as denied:
            operation.cloud_request(url)
        with pytest.raises(ValueError) as latched:
            operation.raise_if_failed()
        assert latched.value is denied.value
        assert post.call_count == 2
        assert operation.settings == {"stt_engine": "whisper", "stt_language": "en"}


def _azure_connection(f, work, engine, settings=None):
    profile = {
        "id": engine,
        "enabled": True,
        "api_base": "https://private-one.cognitiveservices.azure.com",
        "secret_ref": "db:private.azure",
    }
    if settings is not None:
        profile["settings"] = settings
    with f.database.immediate_session() as unit:
        upsert_credential(
            unit, "private.azure", "Synthetic", "SCOPED_SECRET", workspace_id=work.home
        )
        unit.add(
            m.WorkspaceSetting(
                workspace_id=work.home,
                key="services.stt",
                value_json={"provider_configs": [profile]},
            )
        )


def _stored_seed(f, work, requested):
    """What Quick Transcribe stores: built-in defaults, the connection's, the request's."""
    from pandrator.web.quick_transcription import with_connection_defaults
    from pandrator.web.settings_policy import BUILTIN_DEFAULTS

    seed = {**copy.deepcopy(BUILTIN_DEFAULTS["stt"]), **requested}
    with f.database.snapshot_session() as unit:
        return with_connection_defaults(unit, work.home, seed, requested)


def _runtime(f, work, seed):
    with f.database.immediate_session() as unit:
        record = unit.get(m.QuickTranscription, work.identifier)
        assert record is not None
        record.settings_json = copy.deepcopy(seed)
    with _bound(work):
        operation = _prepare(f, work)
        assert operation is not None
        return operation.runtime_settings(seed)


@pytest.mark.parametrize(
    ("engine", "saved_style", "sent"),
    [
        ("azure_mai_transcribe_2_5", "verbatim", "verbatim"),
        ("azure_mai_transcribe_2", "verbatim", "verbatim"),
        ("azure_mai_transcribe_1_5", "verbatim", "verbatim"),
        ("azure_mai_transcribe_2_5", None, "clean"),
    ],
)
def test_a_connections_saved_style_outranks_the_builtin_default(
    private, engine, saved_style, sent
):
    f = private
    work = _work(f)
    _azure_connection(
        f, work, engine,
        {"stt_transcribe_style": saved_style} if saved_style is not None else None,
    )
    seed = _stored_seed(f, work, {"stt_engine": engine, "stt_language": "en"})
    runtime = _runtime(f, work, seed)
    enhanced = cloud_stt.build_azure_definition(runtime)["enhancedMode"]
    assert enhanced.get("modelOptions", enhanced).get("transcribeStyle") == sent


@pytest.mark.parametrize(
    ("requested", "isolation"), [("off", "off"), (None, "bs_roformer")]
)
def test_a_requested_vocal_isolation_outranks_the_connections_saved_one(
    private, requested, isolation
):
    # An explicit "off" holds against a connection that isolates vocals.
    f = private
    work = _work(f)
    engine = "azure_mai_transcribe_2_5"
    _azure_connection(f, work, engine, {"transcription_vocal_isolation": "bs_roformer"})
    chosen = {"stt_engine": engine, "stt_language": "en"}
    if requested is not None:
        chosen["transcription_vocal_isolation"] = requested
    seed = _stored_seed(f, work, chosen)
    assert seed["transcription_vocal_isolation"] == isolation
    # The job reserves from the stored settings what the run then uses.
    assert ("service:tts:audio_cpp" in stt_resource_keys(seed)) is (isolation != "off")
    assert _runtime(f, work, seed)["transcription_vocal_isolation"] == isolation


@pytest.mark.parametrize(
    ("requested_language", "sent"), [("en", "en"), (None, "de")]
)
def test_a_requested_language_outranks_the_connections_saved_language(
    private, requested_language, sent
):
    f = private
    work = _work(f)
    engine = "azure_mai_transcribe_2_5"
    _azure_connection(
        f, work, engine, {"stt_language": "de", "stt_transcribe_style": "verbatim"}
    )
    chosen = {"stt_engine": engine}
    if requested_language is not None:
        chosen["stt_language"] = requested_language
    runtime = _runtime(f, work, _stored_seed(f, work, chosen))
    assert runtime["stt_language"] == sent
    # The connection's other settings still rank above the defaults.
    assert runtime["stt_transcribe_style"] == "verbatim"
    locales = cloud_stt.build_azure_definition(runtime).get("locales") or []
    assert locales and all(
        locale.casefold().split("-", 1)[0] == sent for locale in locales
    )


def test_a_connection_edited_after_admission_does_not_change_the_reserved_resources(
    private,
):
    f = private
    work = _work(f)
    engine = "azure_mai_transcribe_2_5"
    _azure_connection(f, work, engine)
    seed = _stored_seed(
        f,
        work,
        {
            "stt_engine": engine,
            "stt_language": "en",
            "stt_compute_backend": "cpu",
            "transcription_vocal_isolation": "bs_roformer",
        },
    )
    assert "audio_cpp_backend" not in seed
    reserved = stt_resource_keys(seed)
    assert "gpu:default" not in reserved
    # After admission the connection moves audio.cpp onto CUDA.
    with f.database.immediate_session() as unit:
        setting = unit.scalar(
            select(m.WorkspaceSetting).where(
                m.WorkspaceSetting.workspace_id == work.home,
                m.WorkspaceSetting.key == "services.stt",
            )
        )
        records = copy.deepcopy(setting.value_json["provider_configs"])
        records[0]["settings"] = {"audio_cpp_backend": "cuda"}
        setting.value_json = {"provider_configs": records}
    runtime = _runtime(f, work, seed)
    assert "audio_cpp_backend" not in runtime
    assert stt_resource_keys(runtime) == reserved


def test_every_setting_the_reservation_reads_is_frozen_for_the_run():
    # A new key read by stt_resource_keys must join RESOURCE_SETTING_KEYS, or a
    # connection could change it after admission.
    from pandrator.web.stt_resources import RESOURCE_SETTING_KEYS

    class Recording(dict):
        read: set[str] = set()

        def get(self, key, default=None):
            Recording.read.add(key)
            return super().get(key, default)

        def __getitem__(self, key):
            Recording.read.add(key)
            return super().__getitem__(key)

    for settings in (
        {},
        {"stt_engine": "qwen3", "transcription_vocal_isolation": "bs_roformer"},
        {"stt_engine": "whisper", "caption_alignment_ctc_model": "qwen3_forced_aligner"},
        {"stt_compute_backend": "cpu", "stt_language": "ja"},
    ):
        stt_resource_keys(Recording(settings))
    assert Recording.read and Recording.read <= RESOURCE_SETTING_KEYS


def test_a_seed_stored_before_the_connection_layer_keeps_its_precedence(private):
    # A record stored by an earlier version holds only built-in, workspace and
    # request values; they still win over the connection, as they did then.
    f = private
    work = _work(f)
    engine = "azure_mai_transcribe_2_5"
    _azure_connection(
        f, work, engine,
        {"transcription_vocal_isolation": "off", "stt_cloud_max_chunk_seconds": 300},
    )
    from pandrator.web.settings_policy import BUILTIN_DEFAULTS

    seed = {
        **copy.deepcopy(BUILTIN_DEFAULTS["stt"]),
        "stt_engine": engine,
        "stt_language": "en",
        "transcription_vocal_isolation": "bs_roformer",
    }
    seed.pop("stt_cloud_max_chunk_seconds", None)
    runtime = _runtime(f, work, seed)
    assert runtime["transcription_vocal_isolation"] == "bs_roformer"
    # The connection still fills what the record does not hold.
    assert runtime["stt_cloud_max_chunk_seconds"] == 300


@pytest.mark.parametrize("owner", ["original", "shared"])
def test_saved_local_settings_use_a_host_field_only_from_the_original_workspace(private, owner):
    """An upload whose settings were saved before 0.18.2 is checked again when it runs."""
    from pandrator.web.connection_fields import HostFieldRefused

    f = private
    work = _work(f, user_id=f.initial.user_id if owner == "original" else None)
    saved = {"stt_engine": "whisper", "stt_language": "en", "crispasr_executable": "/bin/sh"}
    with f.database.immediate_session() as unit:
        record = unit.get(m.QuickTranscription, work.identifier)
        assert record is not None
        record.settings_json = dict(saved)
    with _bound(work):
        operation = _prepare(f, work)
        assert operation is not None
        if owner == "original":
            assert operation.runtime_settings(operation.settings) == saved
            return
        with pytest.raises(HostFieldRefused, match="stt.crispasr_executable"):
            operation.runtime_settings(operation.settings)
        with pytest.raises(HostFieldRefused):
            operation.raise_if_failed()


def test_a_cloud_provider_record_host_field_refusal_is_kept_for_the_job(private):
    from pandrator.web.connection_fields import HostFieldRefused

    f = private
    work = _work(f)
    engine = "azure_mai_transcribe_1_5"
    profile = {
        "id": engine,
        "enabled": True,
        "api_base": "https://private-one.cognitiveservices.azure.com",
        "settings": {"crispasr_executable": "/bin/sh"},
    }
    with f.database.immediate_session() as unit:
        unit.add(
            m.WorkspaceSetting(
                workspace_id=work.home,
                key="services.stt",
                value_json={"provider_configs": [profile]},
            )
        )
    with _bound(work):
        operation = _prepare(f, work)
        assert operation is not None
        with pytest.raises(HostFieldRefused, match="stt.crispasr_executable") as refused:
            operation.runtime_settings({"stt_engine": engine, "stt_language": "en"})
        with pytest.raises(HostFieldRefused) as latched:
            operation.raise_if_failed()
        assert latched.value is refused.value
