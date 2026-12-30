import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import ClassVar
from unittest import mock

from pandrator.logic import graphics_card
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.providers import capabilities
from tests.web_test_support import prepare_web_test_data_root


class GpuCapabilityTests(unittest.TestCase):
    def test_native_memory_values_and_malformed_values_keep_existing_fallback(self):
        for raw, expected in (
            (0, 0),
            (8192, 8192),
            ("8192", 8192),
            (4.5, 4),
            (None, 0),
            (-1, 0),
            ("bad", 0),
            (object(), 0),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(
                    expected,
                    graphics_card._device("fixture", vram_mb=raw, source="fixture")["vram_mb"],
                )

    def test_linux_drm_probe_reads_amd_vram(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            device = root / "card1" / "device"
            device.mkdir(parents=True)
            (device / "vendor").write_text("0x1002\n", encoding="ascii")
            (device / "device").write_text("0x67df\n", encoding="ascii")
            (device / "mem_info_vram_total").write_text(
                str(8 * 1024 * 1024 * 1024), encoding="ascii"
            )

            with (
                mock.patch.object(graphics_card.sys, "platform", "linux"),
                mock.patch.object(
                    graphics_card, "_linux_pci_name", return_value="AMD Radeon RX 480"
                ),
            ):
                devices = graphics_card._probe_linux_drm(root)

        self.assertEqual(1, len(devices))
        self.assertEqual("AMD Radeon RX 480", devices[0]["name"])
        self.assertEqual(8192, devices[0]["vram_mb"])
        self.assertEqual("0x67df", devices[0]["device_id"])

    def test_probe_gpu_merges_linux_drm_memory_with_vulkan_identity(self):
        drm = graphics_card._device(
            "AMD GPU (0x67df)",
            vendor_id="0x1002",
            device_id="0x67df",
            vram_mb=8192,
            source="linux-drm",
        )
        vulkan = graphics_card._device(
            "AMD Radeon RX 480 Graphics (RADV POLARIS10)",
            vendor_id="0x1002",
            device_id="0x67df",
            source="vulkan",
            apis=["vulkan"],
        )

        with (
            mock.patch.object(graphics_card.sys, "platform", "linux"),
            mock.patch.object(graphics_card, "_probe_nvidia_smi", return_value=[]),
            mock.patch.object(graphics_card, "_probe_linux_drm", return_value=[drm]),
            mock.patch.object(graphics_card, "_probe_windows_video_controllers", return_value=[]),
            mock.patch.object(graphics_card, "_probe_macos_displays", return_value=[]),
            mock.patch.object(graphics_card, "_probe_vulkan", return_value=[vulkan]),
        ):
            result = graphics_card.probe_gpu()

        self.assertTrue(result["available"])
        self.assertEqual(1, len(result["devices"]))
        device = result["devices"][0]
        self.assertEqual("AMD Radeon RX 480 Graphics (RADV POLARIS10)", device["name"])
        self.assertEqual("AMD", device["vendor"])
        self.assertEqual(8192, device["vram_mb"])
        self.assertIs(False, device["integrated"])
        self.assertEqual(["linux-drm", "vulkan"], device["sources"])
        self.assertEqual(["vulkan"], device["apis"])

    def test_vulkan_probe_ignores_cpu_renderers(self):
        summary = """
GPU0:
    vendorID           = 0x1002
    deviceID           = 0x67df
    deviceType         = PHYSICAL_DEVICE_TYPE_DISCRETE_GPU
    deviceName         = AMD Radeon RX 480 Graphics (RADV POLARIS10)
GPU1:
    vendorID           = 0x10005
    deviceID           = 0x0000
    deviceType         = PHYSICAL_DEVICE_TYPE_CPU
    deviceName         = llvmpipe (LLVM 22.1.8, 256 bits)
"""
        completed = mock.Mock(stdout=summary)
        with (
            mock.patch.object(graphics_card.shutil, "which", return_value="vulkaninfo"),
            mock.patch.object(graphics_card.subprocess, "run", return_value=completed),
        ):
            devices = graphics_card._probe_vulkan()

        self.assertEqual(1, len(devices))
        self.assertEqual("AMD", devices[0]["vendor"])
        self.assertEqual("0x67df", devices[0]["device_id"])

    def test_burn_encoder_profiles_require_matching_gpu_and_render_node(self):
        gpu = {"devices": [{"vendor": "AMD"}]}
        supported = {"libx264", "libx265", "h264_vaapi", "h264_nvenc", "h264_amf"}
        render_node = Path("/dev/dri/renderD128")
        with (
            mock.patch.object(capabilities, "ffmpeg_video_encoder_ids", return_value=supported),
            mock.patch.object(capabilities.sys, "platform", "linux"),
            mock.patch.object(capabilities.Path, "glob", return_value=iter([render_node])),
        ):
            profiles = capabilities.probe_burn_video_encoders("ffmpeg", gpu)

        self.assertEqual(["libx264", "libx265", "h264_vaapi"], [item["id"] for item in profiles])

    def test_burn_encoder_discovery_never_initializes_hardware(self):
        gpu = {"devices": [{"vendor": "AMD"}]}
        completed = mock.Mock(
            stdout=" V..... libx264 Software H.264\n V..... h264_vaapi VA-API H.264\n V..... hevc_vaapi VA-API HEVC\n"
        )
        with (
            mock.patch.object(capabilities.sys, "platform", "linux"),
            mock.patch.object(
                capabilities.Path, "glob", return_value=iter([Path("/dev/dri/renderD128")])
            ),
            mock.patch.object(capabilities.subprocess, "run", return_value=completed) as run,
        ):
            profiles = capabilities.probe_burn_video_encoders("ffmpeg", gpu)

        self.assertEqual(["libx264", "h264_vaapi", "hevc_vaapi"], [item["id"] for item in profiles])
        run.assert_called_once_with(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            check=True,
        )

    def test_windows_probe_does_not_fall_back_to_cim_queries(self):
        with (
            mock.patch.object(graphics_card.os, "name", "nt"),
            mock.patch.object(graphics_card, "_probe_windows_display_devices", return_value=[]),
            mock.patch.object(
                graphics_card, "_probe_windows_registry_display_devices", return_value=[]
            ),
            mock.patch.object(graphics_card.shutil, "which", return_value="powershell"),
            mock.patch.object(graphics_card.subprocess, "run") as run,
        ):
            devices = graphics_card._probe_windows_video_controllers()

        self.assertEqual([], devices)
        run.assert_not_called()


class CapabilityCacheTests(unittest.TestCase):
    STABLE_CAPABILITIES: ClassVar[dict[str, object]] = {
        "ffmpeg": {
            "available": True,
            "path": "ffmpeg",
            "burn_path": "ffmpeg",
            "burn_video_encoders": [],
        },
        "gpu": {"available": False, "devices": []},
        "pycroppdf": {"available": True, "local_only": True},
        "recording": {
            "browser_required": True,
            "normalization_available": True,
        },
        "stt": {"crispasr": False, "models": {}},
        "rvc": {"available": False},
        "services": {"rvc": False},
        "operations": {
            "record_voice": True,
            "transcribe_voice": False,
        },
    }

    def test_probe_and_store_returns_its_own_generation_timestamp(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(Path(directory) / "data")
            service = capabilities.CapabilityService(paths, ttl_seconds=60)
            probe_count = [0]

            def probe(_paths):
                probe_count[0] += 1
                return {**self.STABLE_CAPABILITIES, "probe": probe_count[0]}

            class Clock:
                second = 0

                def now(self, tz):
                    self.second += 1
                    return datetime(2026, 1, 1, 0, 0, self.second, tzinfo=tz)

            with (
                mock.patch.object(capabilities, "probe_stable_capabilities", side_effect=probe),
                mock.patch.object(capabilities, "datetime", Clock()),
            ):
                snapshot, generated_at = service._probe_and_store()
                # Another forced probe finishes before the first read uses its timestamp.
                later = service.get(local_mode=True, force=True)

            self.assertEqual(1, snapshot["probe"])
            self.assertEqual("2026-01-01T00:00:01+00:00", generated_at)
            self.assertEqual(2, later["probe"])
            self.assertEqual("2026-01-01T00:00:02+00:00", later["_meta"]["generated_at"])

    def test_concurrent_cold_reads_reuse_the_first_probe(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(Path(directory) / "data")
            service = capabilities.CapabilityService(paths, ttl_seconds=60)
            calls = [0]
            barrier = threading.Barrier(4)

            def probe(_paths):
                calls[0] += 1
                time.sleep(0.05)
                return dict(self.STABLE_CAPABILITIES)

            def read(_index):
                barrier.wait(timeout=5)
                return service.get(local_mode=True)

            with mock.patch.object(capabilities, "probe_stable_capabilities", side_effect=probe):
                with ThreadPoolExecutor(max_workers=4) as pool:
                    results = list(pool.map(read, range(4)))

        self.assertEqual(1, calls[0])
        self.assertEqual(4, len(results))
        self.assertTrue(all(result["_meta"] for result in results))

    def test_an_engine_the_manager_installed_counts_as_installed(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(Path(directory) / "data")
            before = capabilities.probe_stable_capabilities(paths)["services"]
            marker = Path(directory) / "services" / "kokoro" / "current.json"
            marker.parent.mkdir(parents=True)
            marker.write_text("{}", encoding="utf-8")
            after = capabilities.probe_stable_capabilities(paths)["services"]

        self.assertFalse(before["kokoro"])
        self.assertTrue(after["kokoro"])
        self.assertFalse(after["xtts"])

    def test_api_reuses_stable_probe_and_force_refreshes_explicitly(self):
        with tempfile.TemporaryDirectory() as directory:
            prepare_web_test_data_root(directory)
            bootstrap = BootstrapTokenStore()
            token = bootstrap.issue()
            app = create_app(
                data_root=directory,
                testing=True,
                bootstrap_tokens=bootstrap,
                capability_ttl_seconds=60,
            )
            database = app.extensions["pandrator"]["database"]
            try:
                client = app.test_client()
                client.post("/api/v1/auth/bootstrap", json={"token": token})
                with mock.patch.object(
                    capabilities,
                    "probe_stable_capabilities",
                    return_value=self.STABLE_CAPABILITIES,
                ) as probe:
                    first = client.get("/api/v1/capabilities").get_json()
                    second = client.get("/api/v1/capabilities").get_json()
                    remote = client.get(
                        "/api/v1/capabilities",
                        environ_overrides={"REMOTE_ADDR": "203.0.113.5"},
                    ).get_json()
                    refreshed = client.get("/api/v1/capabilities?refresh=true").get_json()

                self.assertEqual(2, probe.call_count)
                self.assertFalse(first["_meta"]["cache_hit"])
                self.assertTrue(second["_meta"]["cache_hit"])
                self.assertFalse(refreshed["_meta"]["cache_hit"])
                self.assertEqual("local", first["mode"])
                self.assertTrue(first["operations"]["reveal_folder"])
                self.assertFalse(first["recording"]["secure_context_required"])
                self.assertEqual("remote", remote["mode"])
                self.assertFalse(remote["operations"]["reveal_folder"])
                self.assertFalse(remote["operations"]["pycroppdf_fallback"])
                self.assertTrue(remote["recording"]["secure_context_required"])
            finally:
                database.dispose()

    def test_capabilities_table_is_never_read_or_written_and_restarts_probe_afresh(self):
        from pandrator.web.db.models import CapabilitySnapshot

        with tempfile.TemporaryDirectory() as directory:
            prepare_web_test_data_root(directory)
            bootstrap = BootstrapTokenStore()
            token = bootstrap.issue()
            app = create_app(
                data_root=directory,
                testing=True,
                bootstrap_tokens=bootstrap,
                capability_ttl_seconds=60,
            )
            database = app.extensions["pandrator"]["database"]
            try:
                with database.session() as session:
                    session.add(CapabilitySnapshot(payload_json={"stale_marker": "old process"}))
                client = app.test_client()
                client.post("/api/v1/auth/bootstrap", json={"token": token})
                with mock.patch.object(
                    capabilities,
                    "probe_stable_capabilities",
                    return_value=self.STABLE_CAPABILITIES,
                ) as probe:
                    first = client.get("/api/v1/capabilities").get_json()
                    self.assertFalse(first["_meta"]["cache_hit"])
                    self.assertEqual(1, probe.call_count)
                    self.assertNotIn("stale_marker", first)
                with database.session() as session:
                    rows = session.query(CapabilitySnapshot).all()
                    self.assertEqual(1, len(rows))
                    self.assertEqual({"stale_marker": "old process"}, rows[0].payload_json)
            finally:
                database.dispose()

            with tempfile.TemporaryDirectory() as second_directory:
                paths = prepare_web_test_data_root(Path(second_directory) / "data")
                with mock.patch.object(
                    capabilities,
                    "probe_stable_capabilities",
                    return_value={"marker": "first"},
                ) as first_probe:
                    capabilities.CapabilityService(paths, ttl_seconds=60).get(local_mode=True)
                with mock.patch.object(
                    capabilities,
                    "probe_stable_capabilities",
                    return_value={"marker": "second"},
                ) as second_probe:
                    payload = capabilities.CapabilityService(paths, ttl_seconds=60).get(
                        local_mode=True
                    )
                self.assertEqual(1, first_probe.call_count)
                self.assertEqual(1, second_probe.call_count)
                self.assertEqual("second", payload["marker"])
                self.assertFalse(payload["_meta"]["cache_hit"])

    def test_expired_capabilities_are_served_while_a_new_probe_is_made(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(Path(directory) / "data")
            clock = [100.0]
            calls: list[int] = []
            background_started = threading.Event()
            release = threading.Event()

            def probe(_paths):
                if not calls:
                    calls.append(1)
                    return {"marker": "old"}
                background_started.set()
                release.wait(120)
                return {"marker": "new"}

            service = capabilities.CapabilityService(paths, ttl_seconds=60)
            with (
                mock.patch.object(capabilities, "probe_stable_capabilities", side_effect=probe),
                mock.patch.object(capabilities, "monotonic", side_effect=lambda: clock[0]),
            ):
                first = service.get(local_mode=True)
                self.assertEqual("old", first["marker"])
                self.assertFalse(first["_meta"]["cache_hit"])
                clock[0] = 161.0
                stale = service.get(local_mode=True)
                self.assertEqual("old", stale["marker"])
                self.assertTrue(stale["_meta"]["cache_hit"])
                self.assertTrue(background_started.wait(30))
                self.assertEqual("old", service.get(local_mode=True)["marker"])
                release.set()
                thread = service._refresh_thread
                assert thread is not None
                thread.join(timeout=30)
                self.assertFalse(thread.is_alive())
                fresh = service.get(local_mode=True)
                self.assertEqual("new", fresh["marker"])
                self.assertTrue(fresh["_meta"]["cache_hit"])


if __name__ == "__main__":
    unittest.main()


class SttRoutingCapabilityTests(unittest.TestCase):
    def _stt(self, *, installed=True, version="0.8.40", ffmpeg=True):
        from pandrator.logic import audio_cpp_assets
        from pandrator.logic.dubbing import qwen_alignment, qwen_asr
        from pandrator.logic.dubbing.stt_backends import CrispASRRuntimeStatus

        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            runtime = CrispASRRuntimeStatus(
                installed, "fake-crispasr" if installed else "", version, ("cpu",), "fixture"
            )
            with (
                mock.patch.object(capabilities, "probe_crispasr_runtime", return_value=runtime),
                mock.patch.object(capabilities, "probe_gpu", return_value={"devices": []}),
                mock.patch.object(capabilities, "probe_burn_video_encoders", return_value=[]),
                mock.patch.object(
                    capabilities.shutil, "which", return_value="fake-ffmpeg" if ffmpeg else None
                ),
                mock.patch.object(capabilities, "_crispasr_model_cached", return_value=False),
                mock.patch.object(
                    capabilities,
                    "crispasr_install_preferences",
                    return_value={"configured": True, "engine": "parakeet", "quantization": "q4_k"},
                ),
                mock.patch.object(
                    qwen_asr,
                    "capabilities",
                    return_value={"cached_assets": {}, "word_timing": "native_or_canary"},
                ),
                mock.patch.object(
                    qwen_alignment,
                    "capabilities",
                    return_value={"id": "qwen3-forced-aligner", "available": False},
                ),
                mock.patch.object(
                    audio_cpp_assets,
                    "availability",
                    return_value={
                        "runtime": {"available": True, "executable": "fake", "reason": ""}
                    },
                ),
            ):
                return capabilities.probe_stable_capabilities(paths)["stt"]

    def test_auto_is_policy_and_runtime_availability_does_not_claim_weights(self):
        stt = self._stt()
        self.assertEqual("auto", stt["default_engine"])
        self.assertEqual("parakeet", stt["installer_preferences"]["engine"])
        self.assertNotIn("auto", stt["models"])
        policy = stt["policies"]["auto"]
        self.assertEqual("policy", policy["kind"])
        self.assertTrue(policy["available"])
        self.assertEqual(["parakeet", "qwen3", "whisper"], policy["strategy"])
        self.assertNotIn("installed", policy)
        self.assertFalse(policy["recognition_failure_fallback"])
        self.assertTrue(all(not model["installed"] for model in stt["models"].values()))
        self.assertTrue(stt["audio_cpp_tools"]["runtime"]["available"])
        self.assertFalse(self._stt(installed=False)["policies"]["auto"]["available"])

    def test_recognizer_and_aligner_support_are_distinct_operations(self):
        stt = self._stt()
        qwen = stt["models"]["qwen3"]
        recognition = qwen["language_support"]
        alignment = stt["forced_aligners"][0]["language_support"]
        self.assertEqual("asr", recognition["operation"])
        self.assertEqual("crispasr:qwen3", recognition["native_route"])
        self.assertEqual(30, len(recognition["languages"]))
        self.assertIn("ar", recognition["languages"])
        self.assertEqual("alignment", alignment["operation"])
        self.assertEqual(11, len(alignment["languages"]))
        self.assertNotIn("ar", alignment["languages"])
        self.assertEqual("unknown", stt["models"]["moss"]["language_support"]["coverage"])
        self.assertEqual(100, len(stt["models"]["whisper"]["language_support"]["languages"]))
        self.assertEqual(25, len(stt["models"]["parakeet"]["language_support"]["languages"]))
        self.assertFalse(qwen["requires_explicit_language_for_timestamps"])
        self.assertTrue(qwen["requires_resolved_language_for_timestamps"])

    def test_recognizer_language_metadata_and_coverage_share_one_lookup(self):
        native = capabilities.supported_stt_languages
        with mock.patch.object(capabilities, "supported_stt_languages", wraps=native) as lookup:
            stt = self._stt()
        self.assertEqual(
            sorted(capabilities.MODELS),
            sorted(call.args[0] for call in lookup.call_args_list),
        )
        for engine, record in stt["models"].items():
            with self.subTest(engine=engine):
                languages = native(engine)
                expected = list(languages) if languages is not None else None
                self.assertEqual(expected, record["supported_languages"])
                self.assertEqual(
                    "exact" if languages is not None else "unknown",
                    record["language_support"]["coverage"],
                )

    def test_detector_requirements_are_honest_and_do_not_raise_whisper_minimum(self):
        detector = self._stt()["language_detector"]
        self.assertTrue(detector["available"])
        self.assertEqual(15000, detector["max_sample_ms"])
        self.assertEqual(120, detector["timeout_seconds"])
        self.assertEqual("cpu", detector["compute_backend"])
        self.assertEqual(0.70, detector["confidence_threshold"])
        self.assertTrue(detector["confidence_threshold_provisional"])
        self.assertEqual("ggml-tiny.bin", detector["model"]["filename"])
        self.assertEqual(77691713, detector["model"]["size"])
        self.assertEqual(64, len(detector["model"]["sha256"]))
        old = self._stt(version="0.8.35")
        self.assertFalse(old["language_detector"]["available"])
        self.assertTrue(old["models"]["whisper"]["language_detection"])
        self.assertFalse(old["models"]["parakeet"]["language_detection"])
        self.assertFalse(old["models"]["qwen3"]["language_detection"])
        self.assertFalse(old["models"]["qwen3"]["available"])
        self.assertFalse(self._stt(ffmpeg=False)["language_detector"]["available"])
