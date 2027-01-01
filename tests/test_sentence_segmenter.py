import tempfile
import threading
import time
import unittest
from importlib import metadata
from pathlib import Path
from unittest.mock import MagicMock, patch

from pandrator.logic import sentence_segmenter
from pandrator.logic.text_pipeline_cache import TextPipelineCache, using

_VERSIONS = {"wtpsplit-lite": "0.2.0", "onnxruntime": "1.28.0"}
_IDENTITY = {
    "model": "segment-any-text/sat-12l-sm",
    "model_commit": "0" * 40,
    "model_bytes": 556287754,
    "tokenizer": "facebookAI/xlm-roberta-base",
    "tokenizer_commit": "1" * 40,
}


def _pipeline_version(name: str) -> str:
    if name not in _VERSIONS:
        raise metadata.PackageNotFoundError(name)
    return _VERSIONS[name]


class SentenceSegmenterTests(unittest.TestCase):
    def setUp(self):
        for name, value in (("_SEGMENTER", None), ("_SEGMENTER_FAILED_AT", None)):
            patched = patch.object(sentence_segmenter, name, value)
            patched.start()
            self.addCleanup(patched.stop)

    def test_default_model_is_high_quality_sentence_model(self):
        self.assertEqual(sentence_segmenter.WTPSPLIT_MODEL, "sat-12l-sm")

    @patch("pandrator.logic.sentence_segmenter._create_segmenter")
    def test_segments_paragraphs_and_trims_boundary_whitespace(self, create_segmenter):
        segmenter = MagicMock()
        segmenter.split.side_effect = [
            ["Dr. Smith spoke. ", "Then he left."],
            ["Prof. Jones stayed. "],
        ]
        create_segmenter.return_value = segmenter

        result = sentence_segmenter.split_text(
            "Dr. Smith spoke. Then he left.\n\nProf. Jones stayed."
        )

        self.assertEqual(
            result,
            ["Dr. Smith spoke.", "Then he left.", "Prof. Jones stayed."],
        )
        self.assertEqual(segmenter.split.call_count, 2)
        segmenter.split.assert_any_call(
            "Dr. Smith spoke. Then he left.",
            threshold=0.05,
            stride=128,
            block_size=256,
            weighting="hat",
            treat_newline_as_space=True,
        )

    @patch(
        "pandrator.logic.sentence_segmenter._create_segmenter", side_effect=RuntimeError("missing")
    )
    def test_returns_none_when_runtime_is_unavailable(self, _create_segmenter):
        self.assertIsNone(sentence_segmenter.split_text("One. Two."))
        self.assertIsNone(sentence_segmenter._get_segmenter())

    def test_a_failed_model_is_tried_again_after_a_minute(self):
        stand_in = MagicMock()
        clock = {"now": 0.0}
        with (
            patch.object(
                sentence_segmenter,
                "_create_segmenter",
                side_effect=[RuntimeError("download failed"), stand_in],
            ) as create_segmenter,
            patch.object(sentence_segmenter.time, "monotonic", lambda: clock["now"]),
        ):
            self.assertIsNone(sentence_segmenter._get_segmenter())
            clock["now"] = 30.0
            self.assertIsNone(sentence_segmenter._get_segmenter())
            self.assertEqual(1, create_segmenter.call_count)
            clock["now"] = 61.0
            self.assertIs(sentence_segmenter._get_segmenter(), stand_in)
            self.assertEqual(2, create_segmenter.call_count)
            self.assertIsNone(sentence_segmenter._SEGMENTER_FAILED_AT)

    @patch("pandrator.logic.sentence_segmenter._create_segmenter")
    def test_predict_boundaries_preserves_probabilities_and_character_indices(
        self, create_segmenter
    ):
        segmenter = MagicMock()
        segmenter.predict_proba.return_value = [0.01, 0.8, 0.2, 0.9]
        create_segmenter.return_value = segmenter

        result = sentence_segmenter.predict_boundaries("A. B", threshold=0.25)

        self.assertEqual(result["probabilities"], [0.01, 0.8, 0.2, 0.9])
        self.assertEqual(
            result["boundaries"],
            [{"index": 1, "probability": 0.8}, {"index": 3, "probability": 0.9}],
        )
        segmenter.predict_proba.assert_called_once_with(
            "A. B",
            stride=128,
            block_size=256,
            weighting="hat",
        )

    @patch("pandrator.logic.sentence_segmenter._create_segmenter")
    def test_predict_boundaries_returns_none_when_prediction_fails(self, create_segmenter):
        segmenter = MagicMock()
        segmenter.predict_proba.side_effect = RuntimeError("bad model")
        create_segmenter.return_value = segmenter

        self.assertIsNone(sentence_segmenter.predict_boundaries("A. B"))


class ScalarSentenceBoundaryContractTests(unittest.TestCase):
    def setUp(self):
        for name, value in (("_SEGMENTER", None), ("_SEGMENTER_FAILED_AT", None)):
            patched = patch.object(sentence_segmenter, name, value)
            patched.start()
            self.addCleanup(patched.stop)

    @patch("pandrator.logic.sentence_segmenter._create_segmenter")
    def test_array_and_tuple_probabilities_retain_character_indices(self, create_segmenter):
        import numpy as np

        segmenter = MagicMock()
        create_segmenter.return_value = segmenter
        values = [0.1, 0.25, 0.8, 0.9]
        array = np.array(values, dtype=np.float64)
        for result in (array, array.reshape(1, -1), (array, np.zeros(4))):
            with self.subTest(shape=getattr(result, "shape", "tuple")):
                segmenter.predict_proba.return_value = result
                actual = sentence_segmenter.predict_boundaries("A. B", threshold=0.25)
                self.assertEqual(values, actual["probabilities"])
                self.assertEqual(
                    [
                        {"index": 2, "probability": 0.8},
                        {"index": 3, "probability": 0.9},
                    ],
                    actual["boundaries"],
                )
        create_segmenter.assert_called_once_with()

    @patch("pandrator.logic.sentence_segmenter._create_segmenter")
    def test_malformed_prediction_does_not_poison_shared_model(self, create_segmenter):
        segmenter = MagicMock()
        create_segmenter.return_value = segmenter
        for malformed in ([[0.1, 0.8]], 0.8):
            with self.subTest(malformed=malformed):
                segmenter.predict_proba.return_value = malformed
                self.assertIsNone(sentence_segmenter.predict_boundaries("A."))
                segmenter.predict_proba.return_value = [0.1, 0.8]
                self.assertEqual(
                    [0.1, 0.8], sentence_segmenter.predict_boundaries("A.")["probabilities"]
                )
        self.assertIsNotNone(sentence_segmenter._get_segmenter())
        create_segmenter.assert_called_once_with()

    @patch("pandrator.logic.sentence_segmenter._create_segmenter")
    def test_empty_input_does_not_load_model(self, create_segmenter):
        self.assertEqual([], sentence_segmenter.split_text(""))
        self.assertEqual(
            {"threshold": 0.25, "probabilities": [], "boundaries": []},
            sentence_segmenter.predict_boundaries(""),
        )
        create_segmenter.assert_not_called()


class SentenceSegmenterCacheTests(unittest.TestCase):
    def setUp(self):
        for name, value in (("_SEGMENTER", None), ("_SEGMENTER_FAILED_AT", None)):
            patched = patch.object(sentence_segmenter, name, value)
            patched.start()
            self.addCleanup(patched.stop)
        for patched in (
            patch.object(sentence_segmenter, "_ONNX_RUNTIME_IMPORT_ERROR", None),
            patch.object(
                sentence_segmenter, "cached_sentence_segmenter_identity", lambda: dict(_IDENTITY)
            ),
            patch("pandrator.logic.sentence_segmenter.metadata.version", _pipeline_version),
        ):
            patched.start()
            self.addCleanup(patched.stop)
        self.segmenter = MagicMock()
        self.segmenter.split.side_effect = lambda paragraph, **_options: [paragraph]

    def _fresh_cache_path(self) -> Path:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Path(directory.name) / "cache" / "text-pipeline.sqlite3"

    def _cache(self, path: Path) -> TextPipelineCache:
        cache = TextPipelineCache(path)
        self.addCleanup(cache.close)
        return cache

    def _split_through(self, text: str, cache: TextPipelineCache) -> list[str] | None:
        with using(cache):
            result = sentence_segmenter.split_text(text)
        cache.close()
        return result

    @patch("pandrator.logic.sentence_segmenter._create_segmenter")
    def test_a_second_run_reads_the_kept_answers_without_the_segmenter(self, create_segmenter):
        create_segmenter.return_value = self.segmenter
        path = self._fresh_cache_path()
        first = self._split_through("One paragraph. Two sentences.", self._cache(path))
        create_segmenter.reset_mock(return_value=False)
        calls_after_first = self.segmenter.split.call_count
        with patch.object(sentence_segmenter, "_SEGMENTER", None):
            second = self._split_through("One paragraph. Two sentences.", self._cache(path))

        self.assertEqual(["One paragraph. Two sentences."], first)
        self.assertEqual(first, second)
        self.assertEqual(calls_after_first, self.segmenter.split.call_count)
        create_segmenter.assert_not_called()

    @patch("pandrator.logic.sentence_segmenter._create_segmenter")
    def test_without_a_local_model_identity_the_segmenter_runs_every_time(self, create_segmenter):
        create_segmenter.return_value = self.segmenter
        path = self._fresh_cache_path()
        with patch.object(sentence_segmenter, "cached_sentence_segmenter_identity", lambda: None):
            first = self._split_through("One paragraph. Two sentences.", self._cache(path))
            second = self._split_through("One paragraph. Two sentences.", self._cache(path))

        self.assertEqual(first, second)
        self.assertEqual(2, self.segmenter.split.call_count)

    @patch("pandrator.logic.sentence_segmenter._create_segmenter")
    def test_another_model_tokenizer_or_library_version_misses(self, create_segmenter):
        create_segmenter.return_value = self.segmenter
        text = "One paragraph. Two sentences."
        changes = [
            ("model_commit", {**_IDENTITY, "model_commit": "2" * 40}, {}),
            ("model_bytes", {**_IDENTITY, "model_bytes": 1}, {}),
            ("tokenizer_commit", {**_IDENTITY, "tokenizer_commit": "3" * 40}, {}),
            ("wtpsplit-lite", dict(_IDENTITY), {"wtpsplit-lite": "0.3.0"}),
            ("onnxruntime", dict(_IDENTITY), {"onnxruntime": "1.29.0"}),
        ]
        for name, identity, versions in changes:
            with self.subTest(change=name):
                path = self._fresh_cache_path()
                self.segmenter.split.reset_mock()
                self._split_through(text, self._cache(path))
                with (
                    patch.object(
                        sentence_segmenter,
                        "cached_sentence_segmenter_identity",
                        lambda identity=identity: dict(identity),
                    ),
                    patch.dict(_VERSIONS, versions),
                ):
                    self._split_through(text, self._cache(path))
                self.assertEqual(2, self.segmenter.split.call_count)

    @patch("pandrator.logic.sentence_segmenter._create_segmenter")
    def test_a_change_of_any_split_option_misses(self, create_segmenter):
        create_segmenter.return_value = self.segmenter
        for option, value in (
            ("threshold", 0.5),
            ("stride", 64),
            ("block_size", 128),
            ("weighting", "mean"),
            ("treat_newline_as_space", False),
        ):
            with self.subTest(option=option):
                path = self._fresh_cache_path()
                self.segmenter.split.reset_mock()
                self._split_through("One paragraph. Two sentences.", self._cache(path))
                self.assertEqual(1, self.segmenter.split.call_count)
                with patch.dict(sentence_segmenter._SPLIT_OPTIONS, {option: value}):
                    self._split_through("One paragraph. Two sentences.", self._cache(path))
                self.assertEqual(2, self.segmenter.split.call_count)


class SentenceSegmenterReleaseTests(unittest.TestCase):
    def setUp(self):
        for name, value in (("_SEGMENTER", None), ("_SEGMENTER_FAILED_AT", None)):
            patched = patch.object(sentence_segmenter, name, value)
            patched.start()
            self.addCleanup(patched.stop)
        created = patch.object(sentence_segmenter, "_create_segmenter", side_effect=self._create)
        self.create = created.start()
        self.addCleanup(created.stop)
        self.addCleanup(sentence_segmenter.cancel_idle_release)

    def _create(self):
        model = MagicMock()
        model.split.side_effect = lambda paragraph, **_options: [paragraph]
        return model

    def test_a_released_model_is_loaded_again_and_cuts_the_same(self):
        before = sentence_segmenter.split_text("One. Two.")
        self.assertTrue(sentence_segmenter.release_model())
        self.assertIsNone(sentence_segmenter._SEGMENTER)
        self.assertFalse(sentence_segmenter.release_model())
        self.assertEqual(sentence_segmenter.split_text("One. Two."), before)
        self.assertEqual(self.create.call_count, 2)

    def test_the_model_goes_after_a_time_without_use(self):
        with patch.object(sentence_segmenter, "_IDLE_RELEASE_S", 0.05):
            sentence_segmenter.split_text("One. Two.")
            timer = sentence_segmenter._IDLE_TIMER
            self.assertTrue(timer.daemon)
            for _ in range(600):
                if sentence_segmenter._SEGMENTER is None:
                    break
                time.sleep(0.05)
        self.assertIsNone(sentence_segmenter._SEGMENTER)

    def test_a_model_used_meanwhile_stays(self):
        sentence_segmenter.split_text("One. Two.")
        sentence_segmenter._release_if_idle()
        self.assertIsNotNone(sentence_segmenter._SEGMENTER)
        self.assertIsNotNone(sentence_segmenter._IDLE_TIMER)

    def test_a_text_being_split_keeps_the_model_unless_one_waits(self):
        seen = []
        holding, done = threading.Event(), threading.Event()

        def slow(paragraph, **_options):
            holding.set()
            done.wait(30)
            seen.append(paragraph)
            return [paragraph]

        model = MagicMock()
        model.split.side_effect = slow
        with patch.object(sentence_segmenter, "_create_segmenter", return_value=model):
            splitting = threading.Thread(target=sentence_segmenter.split_text, args=("One.",))
            splitting.start()
            self.assertTrue(holding.wait(30))
            self.assertFalse(sentence_segmenter.release_model(wait=False))
            asked = threading.Event()
            lock = sentence_segmenter._SEGMENTER_LOCK

            class Watched:
                """The real lock, which says when somebody waits for it."""

                def acquire(self, blocking=True):
                    asked.set()
                    return lock.acquire(blocking=blocking)

                def release(self):
                    lock.release()

            with patch.object(sentence_segmenter, "_SEGMENTER_LOCK", Watched()):
                releasing = threading.Thread(target=sentence_segmenter.release_model)
                releasing.start()
                self.assertTrue(asked.wait(30))
                releasing.join(0.2)
                self.assertTrue(releasing.is_alive(), "the release did not wait")
                self.assertIs(sentence_segmenter._SEGMENTER, model)
            done.set()
            splitting.join(30)
            releasing.join(30)
        self.assertEqual(seen, ["One."])
        self.assertIsNone(sentence_segmenter._SEGMENTER)


if __name__ == "__main__":
    unittest.main()
