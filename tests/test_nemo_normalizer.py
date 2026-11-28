import tempfile
import unittest
from importlib import metadata
from pathlib import Path
from unittest.mock import MagicMock, patch

from pandrator.logic import nemo_normalizer
from pandrator.logic.text_pipeline_cache import TextPipelineCache, using

_VERSIONS = {"nemo_text_processing": "1.2.0", "pynini": "2.1.6.post1"}


def _patched_versions(missing: str | None = None):
    """NeMo's and pynini's versions, from a name, with an optional absence."""

    def version(name: str) -> str:
        if name == missing or name not in _VERSIONS:
            raise metadata.PackageNotFoundError(name)
        return _VERSIONS[name]

    return patch("pandrator.logic.nemo_normalizer.metadata.version", side_effect=version)


class NeMoNormalizerTests(unittest.TestCase):
    def test_supported_language_aliases(self):
        self.assertEqual(nemo_normalizer.normalize_nemo_language("en-US"), "en")
        self.assertEqual(nemo_normalizer.normalize_nemo_language("English"), "en")
        self.assertIsNone(nemo_normalizer.normalize_nemo_language("zh-cn"))
        self.assertIsNone(nemo_normalizer.normalize_nemo_language("vi"))
        self.assertEqual(nemo_normalizer.normalize_nemo_language("German (v3)"), "de")
        self.assertIsNone(nemo_normalizer.normalize_nemo_language("pl"))
        self.assertIsNone(nemo_normalizer.normalize_nemo_language("ru"))

    @patch("pandrator.logic.nemo_normalizer._get_normalizer")
    def test_normalization_preserves_chapter_markers_and_newlines(self, get_normalizer):
        normalizer = MagicMock()
        normalizer.normalize.side_effect = lambda text, **_kwargs: text.replace("2", "two").replace("5", "five")
        get_normalizer.return_value = normalizer

        result = nemo_normalizer.normalize_text_for_tts("[[Chapter]]Chapter 2\nPay 5 dollars.", "en")

        self.assertEqual(result, "[[Chapter]]Chapter two\nPay five dollars.")
        self.assertEqual(normalizer.normalize.call_count, 2)

    @patch("pandrator.logic.nemo_normalizer._get_normalizer")
    def test_unsupported_language_is_a_noop(self, get_normalizer):
        text = "Rozdzial 2."

        self.assertEqual(nemo_normalizer.normalize_text_for_tts(text, "pl"), text)
        get_normalizer.assert_not_called()

    @patch("pandrator.logic.nemo_normalizer._get_normalizer")
    def test_internal_token_markup_falls_back_to_source_text(self, get_normalizer):
        normalizer = MagicMock()
        normalizer.normalize.return_value = 'tokens { cardinal { integer: "twelve" } }'
        get_normalizer.return_value = normalizer

        self.assertEqual(nemo_normalizer.normalize_text_for_tts("12", "en"), "12")

    @patch("pandrator.logic.nemo_normalizer._get_normalizer")
    def test_leading_apostrophe_words_keep_literal_spacing_and_numbers(self, get_normalizer):
        normalizer = MagicMock()
        normalizer.normalize.side_effect = lambda text, **_kwargs: text.replace("5", "five")
        get_normalizer.return_value = normalizer

        result = nemo_normalizer.normalize_text_for_tts(
            "in ’em, and pay 5 dollars; 'tis enough.",
            "en",
        )

        self.assertEqual(result, "in ’em, and pay five dollars; 'tis enough.")

    @patch("pandrator.logic.nemo_normalizer._get_normalizer")
    def test_leading_apostrophe_literal_is_not_rewritten_by_normalizer(self, get_normalizer):
        normalizer = MagicMock()
        normalizer.normalize.side_effect = lambda text, **_kwargs: text.replace("’tis", "BROKEN")
        get_normalizer.return_value = normalizer

        result = nemo_normalizer.normalize_text_for_tts("’tis what I said.", "en")

        self.assertEqual(result, "’tis what I said.")


class NeMoNormalizerCacheTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.cache_path = Path(self.temporary.name) / "cache" / "text-pipeline.sqlite3"

    def _cache(self) -> TextPipelineCache:
        cache = TextPipelineCache(self.cache_path)
        self.addCleanup(cache.close)
        return cache

    def _normalize_through(self, text: str, cache: TextPipelineCache) -> str:
        with using(cache):
            result = nemo_normalizer.normalize_text_for_tts(text, "en")
        cache.close()
        return result

    @patch("pandrator.logic.nemo_normalizer._get_normalizer")
    def test_a_second_run_reads_the_kept_answers_without_the_normalizer(self, get_normalizer):
        normalizer = MagicMock()
        normalizer.normalize.side_effect = lambda text, **_kwargs: text.replace("2", "two")
        get_normalizer.return_value = normalizer

        with _patched_versions():
            first = self._normalize_through("Pay 2 dollars.", self._cache())
        get_normalizer.reset_mock()

        with _patched_versions():
            second = self._normalize_through("Pay 2 dollars.", self._cache())

        self.assertEqual("Pay two dollars.", first)
        self.assertEqual(first, second)
        get_normalizer.assert_not_called()

    @patch("pandrator.logic.nemo_normalizer._get_normalizer")
    def test_a_core_whose_normalizer_raised_once_is_normalized_on_the_next_run(self, get_normalizer):
        normalizer = MagicMock()
        normalizer.normalize.side_effect = [RuntimeError("grammar failed"), "Pay two dollars."]
        get_normalizer.return_value = normalizer

        with _patched_versions():
            failed = self._normalize_through("Pay 2 dollars.", self._cache())
            recovered = self._normalize_through("Pay 2 dollars.", self._cache())

        self.assertEqual("Pay 2 dollars.", failed)
        self.assertEqual("Pay two dollars.", recovered)
        self.assertEqual(2, normalizer.normalize.call_count)

    @patch("pandrator.logic.nemo_normalizer._get_normalizer")
    def test_a_missing_pynini_leaves_the_cache_unused(self, get_normalizer):
        normalizer = MagicMock()
        normalizer.normalize.side_effect = lambda text, **_kwargs: text.replace("2", "two")
        get_normalizer.return_value = normalizer

        with _patched_versions(missing="pynini"):
            first = self._normalize_through("Pay 2 dollars.", self._cache())
            second = self._normalize_through("Pay 2 dollars.", self._cache())

        self.assertEqual("Pay two dollars.", first)
        self.assertEqual(first, second)
        self.assertEqual(2, get_normalizer.call_count)
        self.assertEqual(2, normalizer.normalize.call_count)

    @patch("pandrator.logic.nemo_normalizer._get_normalizer")
    def test_a_kept_internal_markup_answer_still_falls_back_to_the_source_text(self, get_normalizer):
        normalizer = MagicMock()
        normalizer.normalize.return_value = 'tokens { cardinal { integer: "twelve" } }'
        get_normalizer.return_value = normalizer

        with _patched_versions():
            first = self._normalize_through("12", self._cache())
        get_normalizer.reset_mock()

        with _patched_versions():
            second = self._normalize_through("12", self._cache())

        self.assertEqual("12", first)
        self.assertEqual("12", second)
        get_normalizer.assert_not_called()

    @patch("pandrator.logic.nemo_normalizer._get_normalizer")
    def test_another_nemo_or_pynini_version_misses(self, get_normalizer):
        normalizer = MagicMock()
        normalizer.normalize.side_effect = lambda text, **_kwargs: text.replace("2", "two")
        get_normalizer.return_value = normalizer

        with _patched_versions():
            self._normalize_through("Pay 2 dollars.", self._cache())
        for name, version in (("nemo_text_processing", "1.3.0"), ("pynini", "2.1.7")):
            with self.subTest(package=name):
                calls = normalizer.normalize.call_count
                with patch.dict(_VERSIONS, {name: version}), _patched_versions():
                    self._normalize_through("Pay 2 dollars.", self._cache())
                self.assertEqual(calls + 1, normalizer.normalize.call_count)

    @patch("pandrator.logic.nemo_normalizer._get_normalizer", return_value=None)
    def test_a_normalizer_that_cannot_load_leaves_the_text_as_without_a_cache(self, _get_normalizer):
        text = (
            f"{nemo_normalizer._CHAPTER_MARKER}\n  Pay 2 dollars.\n\n"
            "\u2019tis 3 o'clock.  \n" + "word " * 400
        )

        uncached = nemo_normalizer.normalize_text_for_tts(text, "en")
        cache = self._cache()
        with _patched_versions():
            cached = self._normalize_through(text, cache)

        self.assertEqual(text, uncached)
        self.assertEqual(text, cached)
        self.assertGreater(cache.misses, 0)
        again = self._cache()
        with _patched_versions():
            self._normalize_through(text, again)
        self.assertEqual(0, again.hits)


if __name__ == "__main__":
    unittest.main()
