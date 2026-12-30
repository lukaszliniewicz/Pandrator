"""What is set for a voice reaches the engine, and the page shows it."""

from __future__ import annotations

import json
import tempfile
import unittest
from unittest import mock

import requests

from pandrator.logic import tts_handler
from pandrator.logic.audio_cpp_speech_payload import left_out_speed_note
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.accounts.identity import initial_personal_workspace
from pandrator.web.api import create_app
from pandrator.web.db.models import GenerationSegment, SessionSetting, WorkspaceSetting
from pandrator.web.generation.generation_provider_preflight import generation_provider_preflight
from pandrator.web.plans.generation_audio_identity import (
    _material_settings,
    plan_audio_identities,
    settings_hash_matches,
)
from pandrator.web.plans.voice_conversion import new_recording_conversion
from pandrator.web.settings.settings_policy import (
    BUILTIN_DEFAULTS,
    SETTING_SECTIONS,
    adapt_runtime_settings,
    merge_over,
    stable_hash,
)
from pandrator.web.settings.workspace_settings import branch_settings_hash
from tests.web_test_support import prepare_web_test_data_root

# name: (value set here, the built-in default of 0.22.2)
XTTS_VALUES = {
    "temperature": (0.3, 0.75),
    "length_penalty": (0.8, 1.0),
    "repetition_penalty": (9.0, 5.0),
    "top_k": (20, 50),
    "top_p": (0.5, 0.85),
    "do_sample": (False, True),
    "num_beams": (3, 1),
    "enable_text_splitting": (False, True),
    "stream_chunk_size": (50, 100),
    "gpt_cond_len": (20, 12),
    "gpt_cond_chunk_len": (6, 4),
    "max_ref_len": (30, 12),
    "sound_norm_refs": (True, False),
    "overlap_wav_len": (512, 1024),
}


class VoiceSettingsReachTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        prepare_web_test_data_root(self.temporary.name)
        tokens = BootstrapTokenStore()
        token = tokens.issue()
        app = create_app(data_root=self.temporary.name, testing=True, bootstrap_tokens=tokens)
        services = app.extensions["pandrator"]
        self.generation = services["generation"]
        self.plan = None
        self.database = services["database"]
        self.addCleanup(self.database.dispose)
        self.settings = services["workspace_settings"]
        self.client = app.test_client()
        csrf = self.client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()[
            "csrf_token"
        ]
        self.headers = {"X-CSRF-Token": csrf}
        self.session_id = self.client.post(
            "/api/v1/sessions", json={"name": "Voices"}, headers=self.headers
        ).get_json()["id"]
        with self.database.session() as session:
            self.workspace_id = initial_personal_workspace(session).id

    def store(self, *, workspace=None, service=None, project=None, service_id="xtts"):
        """Replace what is saved on the three stored layers."""
        with self.database.session() as session:
            session.query(WorkspaceSetting).delete()
            session.query(SessionSetting).delete()
            session.add(
                SessionSetting(
                    session_id=self.session_id,
                    section="tts",
                    value_json={"service": service_id, **(project or {})},
                    revision=1,
                )
            )
            if workspace is not None:
                session.add(
                    WorkspaceSetting(
                        workspace_id=self.workspace_id,
                        key="defaults.tts",
                        value_json=workspace,
                        revision=1,
                    )
                )
            if service is not None:
                session.add(
                    WorkspaceSetting(
                        workspace_id=self.workspace_id,
                        key="services.tts",
                        value_json={
                            "provider_configs": [
                                {"id": service_id, "name": service_id, "settings": service}
                            ]
                        },
                        revision=1,
                    )
                )

    def resolve(self, run=None):
        return self.settings.resolve(self.session_id, ["tts", "audio"], run)[0]

    def xtts_request(self, run=None):
        """The XTTS values in the request that would leave for these settings."""
        runtime = adapt_runtime_settings("tts", self.resolve(run)["tts"])
        sent: list[dict] = []

        def stand_in(_session, method, url, **kwargs):
            if method.upper() == "POST":
                sent.append(kwargs["json"])
            response = requests.Response()
            response.status_code = 400
            response._content = b"{}"
            response.url = url
            return response

        with (
            mock.patch.object(requests.sessions.Session, "request", stand_in),
            mock.patch("pandrator.logic.model_acquisition.require_model_acquisition"),
            mock.patch("pandrator.logic.tts_handler.require_model_acquisition", create=True),
        ):
            try:
                tts_handler.text_to_audio(
                    "A short sentence.",
                    {**runtime, "voice": "a.wav", "speaker": "a.wav", "max_attempts": 1},
                )
            except Exception:  # The stand-in refuses every request.
                pass
        self.assertEqual(1, len(sent), sent)
        return json.loads(sent[0].get("instructions") or "{}").get("xtts", {})

    def test_an_xtts_value_is_sent_from_every_layer_and_nothing_else(self):
        self.store()
        self.assertEqual({}, self.xtts_request())
        for name, (value, _built_in) in XTTS_VALUES.items():
            for layer in ("workspace", "service", "project", "run"):
                with self.subTest(name=name, layer=layer):
                    self.store(**({} if layer == "run" else {layer: {name: value}}))
                    run = {"tts": {name: value}} if layer == "run" else None
                    self.assertEqual({name: value}, self.xtts_request(run))

    def test_saved_send_switches_keep_their_meaning(self):
        for name, (value, built_in) in XTTS_VALUES.items():
            switch = f"xtts_send_{name}"
            for project, expected in (
                ({switch: True}, {name: built_in}),
                ({switch: True, name: value}, {name: value}),
                # What a frozen run of an earlier version holds for every value.
                ({switch: False, name: built_in}, {}),
                # Changed without effect at the time: it acts now.
                ({switch: False, name: value}, {name: value}),
            ):
                with self.subTest(project=project):
                    self.store(project=project)
                    self.assertEqual(expected, self.xtts_request())

    def test_unchanged_settings_keep_the_hash_that_takes_store(self):
        self.store()
        current = self.resolve()
        earlier = {section: dict(values) for section, values in current.items()}
        for name, (_value, built_in) in XTTS_VALUES.items():
            earlier["tts"][name] = built_in
            earlier["tts"][f"xtts_send_{name}"] = False
        self.assertEqual(
            stable_hash(_material_settings(earlier)),
            stable_hash(_material_settings(current)),
        )
        self.store(project={"temperature": 0.3})
        self.assertNotEqual(
            stable_hash(_material_settings(earlier)),
            stable_hash(_material_settings(self.resolve())),
        )

    def test_a_model_chosen_later_beats_an_old_xtts_model(self):
        both = {"model": "tts-1", "xtts_model": "tts-1"}
        for layers in (
            {"project": {**both, "model": "gpt-4o-mini-tts"}},
            {"workspace": both, "project": {"model": "gpt-4o-mini-tts"}},
            {"workspace": {"model": "tts-1-hd"}, "project": {"xtts_model": "gpt-4o-mini-tts"}},
        ):
            with self.subTest(layers=layers):
                self.store(service_id="openai", **layers)
                resolved = self.resolve()["tts"]
                runtime = adapt_runtime_settings("tts", resolved)
                self.assertEqual("gpt-4o-mini-tts", runtime["xtts_model"])
                self.assertEqual("gpt-4o-mini-tts", resolved["model"])
        self.store(service_id="openai", project=both)
        self.assertEqual(
            "gpt-4o-mini-tts",
            self.resolve({"tts": {"model": "gpt-4o-mini-tts"}})["tts"]["xtts_model"],
        )
        # An emptied model is filled with the service's own under both names.
        self.store(service_id="openai", workspace=both, project={"model": ""})
        filled = self.resolve()["tts"]
        self.assertTrue(filled["model"])
        self.assertEqual(filled["model"], filled["xtts_model"])

    def test_a_patched_model_is_stored_under_both_names(self):
        self.store(service_id="openai", project={"model": "tts-1", "xtts_model": "tts-1"})
        current = self.client.get(
            f"/api/v1/sessions/{self.session_id}/settings/tts", headers=self.headers
        ).get_json()
        saved = self.client.patch(
            f"/api/v1/sessions/{self.session_id}/settings/tts",
            json={"value": {"model": "gpt-4o-mini-tts"}},
            headers={**self.headers, "If-Match": f'"{current["revision"]}"'},
        )
        self.assertEqual(200, saved.status_code, saved.get_json())
        self.assertEqual("gpt-4o-mini-tts", saved.get_json()["override"]["xtts_model"])

    def test_a_speed_the_model_cannot_take_is_left_out_with_a_note(self):
        speech = {"service": "audio_cpp", "model": "voxcpm2_q8_0", "speed": 1.2}
        self.store(service_id="audio_cpp", project=speech)
        resolved = self.resolve()
        projection = generation_provider_preflight(
            self.database, resolved, session_id=self.session_id
        )
        self.assertEqual(
            "Speed 1.2 is left out: VoxCPM2 has no speed control and speaks at its own pace.",
            projection["speed_note"],
        )
        runtime = adapt_runtime_settings("tts", resolved["tts"])
        endpoint = tts_handler.get_service_config(runtime, "audio_cpp")
        payload = tts_handler._build_audio_cpp_audio_payload("Hello.", runtime, endpoint)
        self.assertNotIn("speed", payload)
        self.assertNotIn("speed", payload.get("options", {}))
        # A speed given for this model is still refused.
        with self.assertRaisesRegex(ValueError, "VoxCPM2 speed is unsupported"):
            tts_handler._build_audio_cpp_audio_payload(
                "Hello.", {**runtime, "audio_cpp_speed": 1.2}, endpoint
            )
        self.assertEqual("", left_out_speed_note({"speed": 1.2}, "kokoro_tts", "kokoro"))
        self.assertEqual("", left_out_speed_note({"speed": 1}, "voxcpm2", "voxcpm2_q8_0"))
        self.assertEqual(
            "Speed 1.2 is left out: Ming3 TTS takes Slow, Medium or Fast instead, "
            "as Speed under Model tuning.",
            left_out_speed_note({"speed": 1.2}, "ming3_tts", "ming3_tts_q8_0"),
        )

    def page(self, section):
        response = self.client.get(
            f"/api/v1/sessions/{self.session_id}/settings/{section}", headers=self.headers
        )
        self.assertEqual(200, response.status_code, response.get_json())
        return response.get_json()

    def test_the_page_shows_the_defaults_saved_for_the_speech_service(self):
        self.store(
            service_id="voxcpm",
            workspace={"voxcpm_cfg_value": 2.0},
            service={"voxcpm_cfg_value": 3.0, "voxcpm_inference_timesteps": 40},
        )
        page = self.page("tts")
        self.assertEqual(3.0, page["effective"]["voxcpm_cfg_value"])
        self.assertEqual(40, page["effective"]["voxcpm_inference_timesteps"])
        self.assertEqual("provider", page["origins"]["voxcpm_cfg_value"])
        self.assertNotIn("provider_configs", page["effective"])

    def test_what_the_page_reads_is_what_a_run_resolves(self):
        stored = {
            "tts": {"voxcpm_cfg_value": 2.5, "voice": "a", "temperature": 0.4},
            "stt": {"stt_language": "de", "stt_beam_size": 3},
        }
        service = {"voxcpm_cfg_value": 3.0, "speed": 1.1, "temperature": 0.2}
        cases = (
            {},
            {"workspace": True},
            {"service": True},
            {"project": True},
            {"workspace": True, "service": True, "project": True},
        )
        for service_id in ("xtts", "voxcpm", "openai", "audio_cpp", "kokoro"):
            for layers in cases:
                with self.subTest(service_id=service_id, layers=sorted(layers)):
                    self.store(
                        service_id=service_id,
                        workspace=stored["tts"] if "workspace" in layers else None,
                        service=service if "service" in layers else None,
                        project={"model": "m", "speed": 0.9} if "project" in layers else None,
                    )
                    resolved = self.resolve_all()
                    for section in SETTING_SECTIONS:
                        shown = self.page(section)["effective"]
                        used = dict(resolved[section])
                        if section == "tts":
                            used.pop("provider_configs", None)
                            # Synthesis takes a chosen voice for the speaker.
                            if used.get("voice"):
                                used["speaker"] = used["voice"]
                            # A voice or model nobody named is filled in for the
                            # run; the page reports those in its route.
                            route = self.page(section)["tts_route"]
                            for name, other in (("model", "xtts_model"), ("voice", "speaker")):
                                if not shown.get(name):
                                    self.assertEqual(route[name] or "", used.get(name) or "")
                                    for key in (name, other):
                                        used.pop(key, None)
                                        shown.pop(key, None)
                        self.assertEqual(shown, used, section)

    def identity(self, snapshot=None):
        """The identity a recording of the one block would be checked against."""
        if self.plan is None:
            self.generation.create_plan(
                self.session_id,
                source_revision_id=None,
                settings={},
                segments=[{"text": "One."}],
            )
            with self.database.session() as session:
                self.plan = session.query(
                    GenerationSegment.plan_revision_id, GenerationSegment.id
                ).one()
        revision_id, segment_id = self.plan
        with self.database.session() as session:
            return plan_audio_identities(
                session, revision_id, snapshot or self.settings.resolve(self.session_id)[0]
            )[segment_id]

    def recorded_in_0222(self, **held):
        """The hash on a take of 0.22.2: today's material with what it wrote instead."""
        material = _material_settings(self.resolve())
        for name, (_value, built_in) in XTTS_VALUES.items():
            material.setdefault(name, built_in)
        material.update(held)
        return stable_hash({"tts": material, "rvc": new_recording_conversion(self.resolve())})

    def test_a_recording_made_with_only_the_old_model_name_stays_current(self):
        self.store(project={"xtts_model": "my-xtts"})
        recorded = self.recorded_in_0222(model=tts_handler.XTTS_DEFAULT_MODEL)
        identity = self.identity()
        self.assertNotEqual(recorded, identity["settings_hash"])
        self.assertTrue(settings_hash_matches(identity, recorded))
        self.assertLessEqual(len(identity["legacy_settings_hashes"]), 8)
        for changed in (
            {"xtts_model": "another-xtts"},
            {"model": "another-xtts", "xtts_model": "another-xtts"},
            {"model": tts_handler.XTTS_DEFAULT_MODEL},
        ):
            with self.subTest(changed=changed):
                self.store(project=changed)
                self.assertFalse(settings_hash_matches(self.identity(), recorded))

    def test_a_recording_made_beside_an_emptied_value_stays_current(self):
        for layers, held in (
            (
                {"project": {"temperature": None}},
                {"temperature": None, "xtts_send_temperature": False},
            ),
            ({"project": {"temperature": ""}}, {"temperature": "", "xtts_send_temperature": False}),
            (
                {"workspace": {"temperature": None}},
                {"temperature": None, "xtts_send_temperature": False},
            ),
            (
                {"project": {"temperature": None, "xtts_send_temperature": True}},
                {"temperature": None, "xtts_send_temperature": True},
            ),
            (
                {"workspace": {"xtts_send_temperature": True}, "project": {"temperature": None}},
                {"temperature": None, "xtts_send_temperature": True},
            ),
        ):
            with self.subTest(layers=layers):
                self.store(**layers)
                recorded = self.recorded_in_0222(**held)
                identity = self.identity()
                self.assertTrue(settings_hash_matches(identity, recorded))
                self.assertLessEqual(len(identity["legacy_settings_hashes"]), 8)
                self.store(project={"temperature": 0.3})
                self.assertFalse(settings_hash_matches(self.identity(), recorded))

    def test_a_run_frozen_by_0222_keeps_its_identity_after_the_value_changed(self):
        self.store()
        frozen = self.resolve()
        frozen["tts"].update(temperature=None, xtts_send_temperature=False)
        recorded = self.recorded_in_0222(temperature=None, xtts_send_temperature=False)
        self.store(project={"temperature": 0.3})
        self.assertTrue(settings_hash_matches(self.identity(frozen), recorded))

    def test_a_branch_with_an_emptied_value_does_not_look_changed(self):
        self.store(project={"temperature": None}, workspace={"top_k": None})
        with self.database.session() as session:
            snapshot = self.settings.get_in_session(session, self.session_id, "tts")
        earlier = dict(BUILTIN_DEFAULTS["tts"])
        for name, (_value, built_in) in XTTS_VALUES.items():
            earlier[name] = built_in
            earlier[f"xtts_send_{name}"] = False
        earlier.update({"top_k": None})
        earlier.update(snapshot["session_context"])
        earlier.update({"service": "xtts", "temperature": None})
        self.assertEqual(stable_hash(earlier), branch_settings_hash(snapshot))

    def save(self, layer, value, *, patch=False):
        """Save a layer as a page or an assistant does, and return what is stored."""
        url = (
            f"/api/v1/sessions/{self.session_id}/settings/tts"
            if layer == "project"
            else "/api/v1/settings/defaults.tts"
        )
        current = self.client.get(url, headers=self.headers).get_json()
        response = (self.client.patch if patch else self.client.put)(
            url,
            json={"value": value},
            headers={**self.headers, "If-Match": f'"{current["revision"]}"'},
        )
        self.assertEqual(200, response.status_code, response.get_json())
        with self.database.session() as session:
            if layer == "project":
                return session.get(SessionSetting, (self.session_id, "tts")).value_json
            return session.query(WorkspaceSetting).filter_by(key="defaults.tts").one().value_json

    def test_a_layer_saved_whole_drops_the_old_switch_of_a_value_it_changes(self):
        stored = {"temperature": 0.3, "xtts_send_temperature": True}
        for layer in ("project", "workspace"):
            for value, expected in ((None, {}), (0.6, {"temperature": 0.6})):
                with self.subTest(layer=layer, value=value):
                    self.store(**{layer: stored})
                    whole = {**stored, "temperature": value}
                    if layer == "project":
                        whole["service"] = "xtts"
                    saved = self.save(layer, whole)
                    self.assertNotIn("xtts_send_temperature", saved)
                    self.assertEqual(expected, self.xtts_request())
            with self.subTest(layer=layer, value="unchanged"):
                self.store(**{layer: stored})
                whole = {**stored, "service": "xtts"} if layer == "project" else dict(stored)
                saved = self.save(layer, whole)
                self.assertIs(True, saved["xtts_send_temperature"])
                self.assertEqual({"temperature": 0.3}, self.xtts_request())
            with self.subTest(layer=layer, value="switch changed too"):
                self.store(**{layer: stored})
                whole = {"temperature": 0.75, "xtts_send_temperature": False}
                saved = self.save(
                    layer, {**whole, "service": "xtts"} if layer == "project" else whole
                )
                self.assertIs(False, saved["xtts_send_temperature"])

    def test_a_patched_value_drops_the_old_switch_of_its_layer(self):
        stored = {
            "temperature": 0.3,
            "xtts_send_temperature": True,
            "top_k": 20,
            "xtts_send_top_k": True,
        }
        self.store(project=stored)
        saved = self.save("project", {"temperature": None}, patch=True)
        self.assertNotIn("xtts_send_temperature", saved)
        self.assertIs(True, saved["xtts_send_top_k"])
        self.assertEqual({"top_k": 20}, self.xtts_request())

    def test_a_cleared_value_is_not_sent_for_a_switch_saved_below_it(self):
        below = {"temperature": 0.3, "xtts_send_temperature": True}
        self.store(workspace=below, project={"temperature": None})
        self.assertEqual({}, self.xtts_request())
        self.assertNotIn("xtts_send_temperature", self.page("tts")["effective"])
        self.store(workspace=below)
        self.assertEqual({}, self.xtts_request({"tts": {"temperature": ""}}))
        # A run made again from frozen settings merges the same way.
        frozen = merge_over({"tts": {**below, "service": "xtts"}}, {"tts": {"temperature": None}})
        self.assertNotIn("xtts_send_temperature", frozen["tts"])

    def resolve_all(self):
        return self.settings.resolve(self.session_id)[0]

    def test_an_update_does_not_make_a_translation_branch_look_changed(self):
        self.store(project={"voice": "a", "temperature": 0.3}, service={"voxcpm_cfg_value": 3.0})
        with self.database.session() as session:
            snapshot = self.settings.get_in_session(session, self.session_id, "tts")
        # What 0.22.2 hashed: its built-ins, without the service's saved defaults.
        earlier = dict(BUILTIN_DEFAULTS["tts"])
        for name, (_value, built_in) in XTTS_VALUES.items():
            earlier[name] = built_in
            earlier[f"xtts_send_{name}"] = False
        earlier.update(snapshot["session_context"])
        earlier.update({"service": "xtts", "voice": "a", "speaker": "a", "temperature": 0.3})
        self.assertEqual(stable_hash(earlier), branch_settings_hash(snapshot))


if __name__ == "__main__":
    unittest.main()
