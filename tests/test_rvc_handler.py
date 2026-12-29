import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from pydub import AudioSegment

from pandrator.logic import rvc_handler


def wav_bytes() -> bytes:
    output = io.BytesIO()
    AudioSegment.silent(duration=100).export(output, format="wav")
    return output.getvalue()


class RVCHandlerTests(unittest.TestCase):
    @patch("pandrator.logic.rvc_handler.requests.get")
    def test_is_available_uses_health_endpoint(self, get):
        get.return_value = Mock(
            json=lambda: {"ready": True},
            raise_for_status=lambda: None,
        )

        self.assertTrue(rvc_handler.is_rvc_available())
        get.assert_called_once_with(
            "http://127.0.0.1:8050/health",
            timeout=rvc_handler.RVC_HEALTH_TIMEOUT_SECONDS,
        )

    @patch("pandrator.logic.rvc_handler.requests.get")
    def test_a_service_that_cannot_list_its_models_does_not_stop_a_run(self, get):
        healthy = Mock(json=lambda: {"ready": True}, raise_for_status=lambda: None)
        for answer in (rvc_handler.requests.ReadTimeout(), rvc_handler.requests.HTTPError("404")):
            get.side_effect = [healthy, answer]
            rvc_handler.require_rvc({"rvc_model": "alpha"})

    @patch("pandrator.logic.rvc_handler.requests.post")
    def test_process_with_rvc_posts_audio_and_parameters(self, post):
        post.return_value = Mock(ok=True, content=wav_bytes())
        source = AudioSegment.silent(duration=100)

        converted = rvc_handler.process_with_rvc(
            source,
            {"rvc_model": "alpha", "pitch": 2, "volume_envelope": 0.75},
        )

        self.assertEqual(len(converted), len(source))
        request = post.call_args
        self.assertEqual(request.kwargs["data"]["model"], "alpha")
        self.assertEqual(request.kwargs["data"]["pitch"], 2)
        self.assertEqual(request.kwargs["data"]["volume_envelope"], 0.75)

    @patch("pandrator.logic.rvc_handler.requests.post")
    def test_upload_copies_model_and_refreshes_service(self, post):
        post.return_value = Mock(raise_for_status=lambda: None)
        with tempfile.TemporaryDirectory() as temp_dir:
            source_dir = Path(temp_dir) / "source"
            models_dir = Path(temp_dir) / "models"
            source_dir.mkdir()
            pth = source_dir / "alpha.pth"
            index = source_dir / "alpha.index"
            pth.write_bytes(b"pth")
            index.write_bytes(b"index")

            model_name = rvc_handler.upload_rvc_model(str(pth), str(index), str(models_dir))

            self.assertEqual(model_name, "alpha")
            self.assertEqual((models_dir / "alpha" / "alpha.pth").read_bytes(), b"pth")
            self.assertEqual((models_dir / "alpha" / "alpha.index").read_bytes(), b"index")
            post.assert_called_once()


if __name__ == "__main__":
    unittest.main()


class RVCModelNameTests(unittest.TestCase):
    def test_model_name_keeps_unicode_letters_and_cleans_separators(self):
        self.assertEqual(rvc_handler.rvc_model_name("alice.pth"), "alice")
        self.assertEqual(rvc_handler.rvc_model_name("Алиса Ивановна.pth"), "Алиса_Ивановна")
        self.assertEqual(rvc_handler.rvc_model_name("日本語.pth"), "日本語")
        self.assertEqual(rvc_handler.rvc_model_name("..\\CON.pth"), "_CON")
        self.assertEqual(rvc_handler.rvc_model_name("CON.v1.pth"), "_CON.v1")
        self.assertEqual(rvc_handler.rvc_model_name("COM¹.pth"), "_COM¹")
        self.assertEqual(rvc_handler.rvc_model_name("Conrad.v1.pth"), "Conrad.v1")
        self.assertEqual(rvc_handler.rvc_model_name("a/b\x00c.pth"), "bc")


class RVCReplacementTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.models = Path(directory.name) / "models" / "rvc"
        self.source = Path(directory.name) / "source"
        self.source.mkdir()
        service = patch("pandrator.logic.rvc_handler.requests.post")
        service.start()
        self.addCleanup(service.stop)

    def _install(self, content: bytes, index_ending: str = ".index") -> str:
        weights = self.source / "alpha.pth"
        index = self.source / f"alpha{index_ending}"
        weights.write_bytes(content)
        index.write_bytes(content)
        return rvc_handler.upload_rvc_model(str(weights), str(index), str(self.models))

    def _files(self) -> dict[str, bytes]:
        return {
            path.relative_to(self.models).as_posix(): path.read_bytes()
            for path in self.models.rglob("*")
            if path.is_file()
        }

    def test_the_model_before_comes_back_until_the_new_one_is_recorded(self):
        self._install(b"old", ".idx")
        old = {"alpha/alpha.pth": b"old", "alpha/alpha.idx": b"old"}
        rvc_handler.discard_replaced_rvc_model(str(self.models), "alpha")
        self._install(b"new")
        new = {"alpha/alpha.pth": b"new", "alpha/alpha.index": b"new"}
        self.assertEqual(new, self._files())
        rvc_handler.restore_replaced_rvc_model(str(self.models), "alpha")
        self.assertEqual(old, self._files())
        self._install(b"new")
        rvc_handler.discard_replaced_rvc_model(str(self.models), "alpha")
        self.assertEqual(new, self._files())
        self.assertEqual([], list((self.models.parent / ".rvc-replaced").iterdir()))

    def test_a_copy_that_fails_changes_nothing(self):
        self._install(b"old")
        before = self._files()
        with patch("pandrator.logic.rvc_handler.shutil.copy", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self._install(b"new")
        self.assertEqual(before, self._files())

    def test_a_retry_after_a_broken_off_installation_starts_from_the_recorded_model(self):
        self._install(b"recorded")
        rvc_handler.discard_replaced_rvc_model(str(self.models), "alpha")
        recorded = self._files()
        self._install(b"never recorded")
        self.assertTrue(rvc_handler.replaced_rvc_model_is_kept(str(self.models), "alpha"))
        with patch("pandrator.logic.rvc_handler.shutil.copy", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self._install(b"retry")
        self.assertEqual(recorded, self._files())

    def test_a_first_model_that_is_not_recorded_is_taken_out(self):
        self._install(b"new")
        rvc_handler.restore_replaced_rvc_model(str(self.models), "alpha")
        self.assertEqual({}, self._files())


class RVCUploadNameTests(unittest.TestCase):
    @patch("pandrator.logic.rvc_handler.requests.post")
    def test_upload_uses_the_cleaned_original_name_with_unicode(self, post):
        post.return_value = Mock(raise_for_status=lambda: None)
        with tempfile.TemporaryDirectory() as temp_dir:
            source_dir = Path(temp_dir) / "source"
            models_dir = Path(temp_dir) / "models"
            source_dir.mkdir()
            pth = source_dir / "Война-и-мир.pth"
            index = source_dir / "Война-и-мир.index"
            pth.write_bytes(b"pth")
            index.write_bytes(b"index")

            model_name = rvc_handler.upload_rvc_model(str(pth), str(index), str(models_dir))

            self.assertEqual(model_name, "Война-и-мир")
            self.assertEqual((models_dir / "Война-и-мир" / "Война-и-мир.pth").read_bytes(), b"pth")
