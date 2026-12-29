import concurrent.futures
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from importlib import metadata
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import psutil
import pytest

from pandrator.logic import nemo_normalizer
from pandrator.logic.text_pipeline_cache import TextPipelineCache, using

_VERSIONS = {"nemo_text_processing": "1.2.0", "pynini": "2.1.6.post1"}

# The worker's PID goes to a file, not to stdout: a worker that outlives its
# parent holds the parent's inherited pipes open, and a test reading them
# would wait for it instead of finding it.
_WORKER_PARENT_SCRIPT = """
import concurrent.futures, multiprocessing, os, sys
from pathlib import Path
from pandrator.logic import nemo_normalizer
if __name__ == "__main__":
    pool = concurrent.futures.ProcessPoolExecutor(
        max_workers=1,
        mp_context=multiprocessing.get_context("spawn"),
        initializer=nemo_normalizer._exit_with_parent,
    )
    Path(sys.argv[1]).write_text(str(pool.submit(os.getpid).result()))
    os._exit(0)
"""


def _worker_is_gone(pid: int) -> bool:
    try:
        if not psutil.pid_exists(pid):
            return True
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def _many_numbered_lines(count: int) -> list[str]:
    """Short different lines, each one core of the normalising pass."""
    return [f"Pay 5 dollars on 3 May, part {index}." for index in range(1, count + 1)]


def _long_text() -> str:
    """More than 64 cores: numbered lines, an apostrophe word, a 320-word run."""
    lines = _many_numbered_lines(80)
    lines.append("\u2019tis enough, and 12 of them cost $1,234.50.")
    lines.append("word " * 320)
    return f"{nemo_normalizer._CHAPTER_MARKER}Chapter 1\n\n" + "\n\n".join(lines)


def _cores_in(text: str) -> list[str]:
    pieces = [part for part in nemo_normalizer._PROTECTED_BOUNDARY_RE.split(text) if part]
    return nemo_normalizer._cores_of(pieces, "en")


def _normalized_with(text: str, workers: int) -> str:
    with patch.object(nemo_normalizer, "_worker_count", return_value=workers):
        return nemo_normalizer.normalize_text_for_tts(text, "en")


def _answer_locally(core: str) -> str:
    return f"local({core})"


def _stub_normalizer(answer=_answer_locally) -> MagicMock:
    normalizer = MagicMock()
    normalizer.normalize.side_effect = lambda text, **_kwargs: answer(text)
    return normalizer


def _rows(path: Path) -> list[tuple[str, str, str]]:
    with sqlite3.connect(path) as connection:
        return connection.execute(
            "SELECT key, stage, value FROM entries ORDER BY key"
        ).fetchall()


class _BreakingPool:
    """A pool of futures: answers every task but the failing ones."""

    def __init__(self, failing_calls: set[int]) -> None:
        self.failing_calls = failing_calls
        self.calls = 0
        self.futures: list[concurrent.futures.Future] = []

    def __enter__(self) -> "_BreakingPool":
        return self

    def __exit__(self, *_exc_info) -> bool:
        return False

    def shutdown(self, **_how) -> None:
        pass

    def wait(self, waiting, **_how):
        """One answer at a time, in the order the tasks were given."""

        first = min(waiting, key=self.futures.index)
        return {first}, waiting - {first}

    def submit(self, _function, task):
        call = self.calls
        self.calls += 1
        future: concurrent.futures.Future = concurrent.futures.Future()
        self.futures.append(future)
        if call in self.failing_calls:
            future.set_exception(RuntimeError("a worker died"))
        else:
            future.set_result([(True, _answer_locally(core)) for core in task])
        return future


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

        self.assertEqual(result, "[[Chapter]]Chapter 2\nPay five dollars.")
        self.assertEqual(normalizer.normalize.call_count, 1)

    @patch("pandrator.logic.nemo_normalizer._get_normalizer")
    def test_measure_dots_are_dropped_only_in_text_that_is_normalised(self, get_normalizer):
        text = f"{nemo_normalizer._CHAPTER_MARKER}He is 6 ft. tall.\nShe is 5 ft. tall."
        get_normalizer.return_value = None
        self.assertEqual(text, nemo_normalizer.normalize_text_for_tts(text, "en"))

        normalizer = MagicMock()
        normalizer.normalize.side_effect = lambda core, **_kwargs: core
        get_normalizer.return_value = normalizer
        self.assertEqual(
            f"{nemo_normalizer._CHAPTER_MARKER}He is 6 ft. tall.\nShe is 5 ft tall.",
            nemo_normalizer.normalize_text_for_tts(text, "en"),
        )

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


class NeMoNormalizerRetryTests(unittest.TestCase):
    """A failed load is remembered for a minute, and asked for once per text."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.cache_path = Path(self.temporary.name) / "cache" / "text-pipeline.sqlite3"
        for name in ("_NORMALIZER_CACHE", "_FAILED_AT"):
            patched = patch.dict(getattr(nemo_normalizer, name), clear=True)
            patched.start()
            self.addCleanup(patched.stop)
        # These tests stand in for NeMo, so no child process may run it.
        no_child = patch.object(nemo_normalizer, "_build_grammars_in_child")
        no_child.start()
        self.addCleanup(no_child.stop)

    def test_a_language_that_failed_to_load_is_tried_again_after_a_minute(self):
        normalizer = MagicMock()
        clock = {"now": 0.0}
        with (
            patch.object(
                nemo_normalizer,
                "_create_normalizer",
                side_effect=[RuntimeError("cache still being written"), normalizer],
            ) as create_normalizer,
            patch.object(nemo_normalizer.time, "monotonic", lambda: clock["now"]),
        ):
            self.assertIsNone(nemo_normalizer._get_normalizer("en"))
            clock["now"] = 30.0
            self.assertIsNone(nemo_normalizer._get_normalizer("en"))
            self.assertEqual(1, create_normalizer.call_count)
            clock["now"] = 61.0
            self.assertIs(nemo_normalizer._get_normalizer("en"), normalizer)
            self.assertEqual(2, create_normalizer.call_count)

        self.assertNotIn("en", nemo_normalizer._FAILED_AT)
        self.assertIs(nemo_normalizer._NORMALIZER_CACHE["en"], normalizer)

    @patch(
        "pandrator.logic.nemo_normalizer._create_normalizer",
        side_effect=RuntimeError("no grammars"),
    )
    def test_a_text_asks_for_the_normalizer_once_even_when_it_fails(self, create_normalizer):
        text = "Pay 5 dollars.\n\nIt costs $12.\n\nSee you on 3 May."
        clock = {"now": 0.0}

        def advancing() -> float:
            clock["now"] += 61.0
            return clock["now"]

        cache = TextPipelineCache(self.cache_path)
        self.addCleanup(cache.close)
        with (
            patch.object(nemo_normalizer, "_cache_identity", return_value={"language": "en"}),
            patch.object(nemo_normalizer, "_worker_count", return_value=0),
            patch.object(nemo_normalizer.time, "monotonic", advancing),
            using(cache),
        ):
            result = nemo_normalizer.normalize_text_for_tts(text, "en")
        cache.close()

        self.assertEqual(text, result)
        self.assertEqual(1, create_normalizer.call_count)


class _InlineProcess:
    """Stands in for a spawned process and runs its work here."""

    def __init__(self, target, args):
        self.target, self.args, self.exitcode = target, args, None

    def start(self) -> None:
        with patch.dict(os.environ):
            self.target(*self.args)
        self.exitcode = 0

    def join(self) -> None:
        pass


class NeMoFirstBuildTests(unittest.TestCase):
    """The first use of a language builds its grammars away from this process."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        environment = patch.dict(os.environ, {"PANDRATOR_NEMO_CACHE_DIR": str(self.folder)})
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("_NORMALIZER_CACHE", "_FAILED_AT"):
            patched = patch.dict(getattr(nemo_normalizer, name), clear=True)
            patched.start()
            self.addCleanup(patched.stop)

    def _write_tagger(self, language: str) -> MagicMock:
        folder = Path(nemo_normalizer._get_cache_dir(language))
        (folder / f"_cased_{language}_tn_True_deterministic.far").write_bytes(b"far")
        return MagicMock()

    def test_the_first_build_is_announced_and_runs_in_a_child(self):
        messages: list[str] = []
        context = MagicMock()
        context.Process.side_effect = _InlineProcess
        with (
            patch.object(nemo_normalizer.multiprocessing, "get_context", return_value=context),
            patch.object(nemo_normalizer, "_create_normalizer", side_effect=self._write_tagger),
        ):
            nemo_normalizer._get_normalizer("de", messages.append)

        self.assertEqual(
            [
                "Preparing the reading rules for German. "
                "This happens once and takes up to a minute.",
                "Normalizing narration text",
            ],
            messages,
        )
        self.assertEqual(
            ["_cased_de_tn_True_deterministic.far"], os.listdir(self.folder / "de")
        )

    def test_built_grammars_are_loaded_without_a_message_or_a_child(self):
        self._write_tagger("de")
        messages: list[str] = []
        with (
            patch.object(nemo_normalizer, "_build_grammars_in_child") as child,
            patch.object(nemo_normalizer, "_create_normalizer"),
        ):
            nemo_normalizer._get_normalizer("de", messages.append)
        self.assertEqual([], messages)
        child.assert_not_called()

    def test_each_language_is_recognised_by_its_own_tagger_file(self):
        for name in (
            "de_tn_True_deterministic_verbalizer.far",
            "en_tn_post_processing.far",
        ):
            Path(nemo_normalizer._get_cache_dir(name[:2]), name).write_bytes(b"far")
        self.assertFalse(nemo_normalizer._grammars_built("de"))
        self.assertFalse(nemo_normalizer._grammars_built("en"))
        for name, language in (
            ("en_tn_True_deterministic_cased__tokenize.far", "en"),
            ("zh_tn_True_deterministic__tokenize.far", "ja"),
            ("ko_tn_True_tokenize.far", "ko"),
            ("_hy_tn_cased.far", "hy"),
        ):
            Path(nemo_normalizer._get_cache_dir(language), name).write_bytes(b"far")
            self.assertTrue(nemo_normalizer._grammars_built(language), language)

    def test_a_language_cannot_replace_anothers_rules(self):
        # NeMo writes Hindi's verbalizer under the English one's name.
        name = "en_tn_True_deterministic_verbalizer.far"
        english = Path(nemo_normalizer._get_cache_dir("en"), name)
        english.write_bytes(b"English")

        def build(language: str) -> None:
            Path(nemo_normalizer._get_cache_dir(language), name).write_bytes(b"Hindi")

        context = MagicMock()
        context.Process.side_effect = _InlineProcess
        with (
            patch.object(nemo_normalizer.multiprocessing, "get_context", return_value=context),
            patch.object(nemo_normalizer, "_create_normalizer", side_effect=build),
        ):
            nemo_normalizer._build_grammars_in_child("hi")

        self.assertEqual(b"English", english.read_bytes())
        self.assertEqual(b"Hindi", (self.folder / "hi" / name).read_bytes())

    def test_a_child_that_fails_leaves_the_build_to_this_process(self):
        with self.assertLogs(level="WARNING") as logs:
            nemo_normalizer._build_grammars_in_child("xx")
        self.assertIn("building them here", "\n".join(logs.output))
        self.assertEqual([], os.listdir(self.folder / "xx"))


class NeMoNormalizerWorkerTests(unittest.TestCase):
    """The real NeMo: the same answers whether workers or this process run it."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.cache_path = Path(self.temporary.name) / "cache" / "text-pipeline.sqlite3"

    def test_worker_processes_and_this_process_normalise_a_text_identically(self):
        pytest.importorskip("nemo_text_processing")
        text = _long_text()
        self.assertGreaterEqual(len(_cores_in(text)), nemo_normalizer._PARALLEL_MIN_CORES)

        sequential = _normalized_with(text, 0)
        with patch("pandrator.logic.nemo_normalizer.logging.warning") as warning:
            parallel = _normalized_with(text, 2)

        self.assertEqual(sequential, parallel)
        warning.assert_not_called()

    def test_a_preparation_through_workers_keeps_the_same_entries_and_warms(self):
        pytest.importorskip("nemo_text_processing")
        text = _long_text()

        parallel_cache = TextPipelineCache(self.cache_path)
        self.addCleanup(parallel_cache.close)
        with patch.object(nemo_normalizer, "_worker_count", return_value=2):
            with using(parallel_cache):
                parallel = nemo_normalizer.normalize_text_for_tts(text, "en")
        parallel_cache.close()

        sequential_path = Path(self.temporary.name) / "sequential" / "text-pipeline.sqlite3"
        sequential_cache = TextPipelineCache(sequential_path)
        self.addCleanup(sequential_cache.close)
        with patch.object(nemo_normalizer, "_worker_count", return_value=0):
            with using(sequential_cache):
                sequential = nemo_normalizer.normalize_text_for_tts(text, "en")
        sequential_cache.close()

        self.assertEqual(sequential, parallel)
        self.assertEqual(_rows(sequential_path), _rows(self.cache_path))

        warm = TextPipelineCache(self.cache_path)
        self.addCleanup(warm.close)
        with (
            patch("concurrent.futures.ProcessPoolExecutor") as executor,
            patch.object(nemo_normalizer, "_get_normalizer") as get_normalizer,
            using(warm),
        ):
            self.assertEqual(
                sequential, nemo_normalizer.normalize_text_for_tts(text, "en")
            )

        executor.assert_not_called()
        get_normalizer.assert_not_called()
        self.assertGreater(warm.hits, 0)


class NeMoNormalizerWorkerFallbackTests(unittest.TestCase):
    """Worker bookkeeping with a stubbed normaliser, in this process only."""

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
    def test_cores_of_lists_exactly_the_cores_the_pass_asks_for(self, get_normalizer):
        received: list[str] = []

        def record(core: str) -> str:
            received.append(core)
            return f"<{core}>"

        get_normalizer.return_value = _stub_normalizer(record)
        text = "\n\n".join(
            [
                f"{nemo_normalizer._CHAPTER_MARKER}Chapter 2",
                "Pay 5 dollars.",
                "Pay 5 dollars.",
                "in \u2019em, and 5 more; 'tis enough.",
                "word " * 320,
                "The last 3 words.",
            ]
        )

        with patch.object(nemo_normalizer, "_worker_count", return_value=0):
            nemo_normalizer.normalize_text_for_tts(text, "en")

        self.assertEqual(_cores_in(text), received)
        self.assertEqual(2, received.count("Pay 5 dollars."))
        self.assertNotIn("\u2019tis", received)
        self.assertGreater(len(received), 5)

    @patch("pandrator.logic.nemo_normalizer._get_normalizer")
    def test_a_pool_that_cannot_start_is_answered_in_this_process(self, get_normalizer):
        get_normalizer.return_value = _stub_normalizer()
        text = "\n\n".join(_many_numbered_lines(20))

        sequential = _normalized_with(text, 0)
        with (
            patch("concurrent.futures.ProcessPoolExecutor", side_effect=OSError("no spawn")),
            self.assertLogs(level="WARNING") as logs,
        ):
            parallel = _normalized_with(text, 2)

        self.assertEqual(sequential, parallel)
        self.assertEqual(1, len(logs.records))
        self.assertIn("normalizing the remaining 20 segments here", logs.output[0])

    @patch("pandrator.logic.nemo_normalizer._get_normalizer")
    def test_a_pool_that_breaks_keeps_what_it_answered(self, get_normalizer):
        get_normalizer.return_value = _stub_normalizer()
        text = "\n\n".join(_many_numbered_lines(20))

        sequential = _normalized_with(text, 0)
        pool = _BreakingPool(failing_calls={1})
        with (
            patch("concurrent.futures.ProcessPoolExecutor", return_value=pool),
            patch("concurrent.futures.wait", side_effect=pool.wait),
            self.assertLogs(level="WARNING") as logs,
        ):
            parallel = _normalized_with(text, 2)

        self.assertEqual(sequential, parallel)
        self.assertEqual(1, len(logs.records))
        self.assertIn("(a worker died)", logs.output[0])
        self.assertIn("normalizing the remaining 12 segments here", logs.output[0])

    @patch("pandrator.logic.nemo_normalizer._get_normalizer")
    def test_a_workers_failure_keeps_that_cores_source_text(self, get_normalizer):
        def raise_for_bad(core: str) -> str:
            if core == "bad line.":
                raise RuntimeError("grammar exploded")
            return _answer_locally(core)

        with patch.object(
            nemo_normalizer, "_WORKER_NORMALIZER", _stub_normalizer(raise_for_bad)
        ):
            answers = nemo_normalizer._worker_normalize(["good line.", "bad line."])
        self.assertEqual(
            [(True, "local(good line.)"), (False, "RuntimeError: grammar exploded")],
            answers,
        )

        get_normalizer.return_value = _stub_normalizer(raise_for_bad)
        text = "good one.\n\nbad line.\n\ngood two."
        with (
            patch.object(nemo_normalizer, "_worker_count", return_value=1),
            patch.object(
                nemo_normalizer,
                "_answers_in_workers",
                return_value={"bad line.": (False, "RuntimeError: grammar exploded")},
            ),
            self.assertLogs(level="WARNING") as worker_logs,
        ):
            from_worker = nemo_normalizer.normalize_text_for_tts(text, "en")
        with self.assertLogs(level="WARNING") as local_logs:
            from_local = _normalized_with(text, 0)

        self.assertEqual(from_local, from_worker)
        self.assertIn("bad line.", from_worker)
        self.assertNotIn("local(bad line.)", from_worker)
        self.assertIn(
            "NeMo text normalization skipped a text segment", worker_logs.output[0]
        )
        self.assertIn(
            "NeMo text normalization skipped a text segment", local_logs.output[0]
        )

    @patch("pandrator.logic.nemo_normalizer._get_normalizer")
    def test_no_pool_below_the_threshold(self, get_normalizer):
        get_normalizer.return_value = _stub_normalizer()
        text = "\n\n".join(_many_numbered_lines(20))

        with patch("concurrent.futures.ProcessPoolExecutor") as executor:
            result = nemo_normalizer.normalize_text_for_tts(text, "en")

        executor.assert_not_called()
        self.assertEqual(_normalized_with(text, 0), result)

    def test_the_worker_count_starts_at_the_threshold_and_stops_at_four(self):
        with patch("os.cpu_count", return_value=16):
            self.assertEqual(0, nemo_normalizer._worker_count(63))
            self.assertEqual(4, nemo_normalizer._worker_count(64))
            self.assertEqual(4, nemo_normalizer._worker_count(400))
        with patch("os.cpu_count", return_value=4):
            self.assertEqual(3, nemo_normalizer._worker_count(64))
        with patch("os.cpu_count", return_value=3):
            self.assertEqual(2, nemo_normalizer._worker_count(64))
        with patch("os.cpu_count", return_value=2):
            self.assertEqual(0, nemo_normalizer._worker_count(64))
            self.assertEqual(0, nemo_normalizer._worker_count(400))

    @patch("pandrator.logic.nemo_normalizer._get_normalizer")
    def test_a_cache_that_holds_every_core_starts_no_pool_and_loads_no_normaliser(
        self, get_normalizer
    ):
        get_normalizer.return_value = _stub_normalizer()
        text = _long_text()
        with (
            _patched_versions(),
            patch.object(nemo_normalizer, "_worker_count", return_value=0),
        ):
            first = self._normalize_through(text, self._cache())

        warm = self._cache()
        get_normalizer.reset_mock()
        with (
            _patched_versions(),
            patch("concurrent.futures.ProcessPoolExecutor") as executor,
            using(warm),
        ):
            second = nemo_normalizer.normalize_text_for_tts(text, "en")

        self.assertEqual(first, second)
        executor.assert_not_called()
        get_normalizer.assert_not_called()
        self.assertGreater(warm.hits, 0)


class NeMoWorkerExitTests(unittest.TestCase):
    """A worker must not outlive the process that started it."""

    def test_a_worker_ends_when_the_process_that_started_it_dies(self):
        tree = Path(nemo_normalizer.__file__).resolve().parents[2]
        environment = dict(os.environ)
        inherited = environment.get("PYTHONPATH")
        environment["PYTHONPATH"] = (
            os.pathsep.join([str(tree), inherited]) if inherited else str(tree)
        )
        environment["PYTHONNOUSERSITE"] = "1"

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        pid_file = Path(folder.name) / "worker.pid"
        stderr_file = Path(folder.name) / "stderr.txt"
        with stderr_file.open("w", encoding="utf-8") as stderr:
            parent = subprocess.run(
                [sys.executable, "-c", _WORKER_PARENT_SCRIPT, str(pid_file)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=stderr,
                timeout=120,
                env=environment,
            )

        self.assertEqual(
            0, parent.returncode, stderr_file.read_text(encoding="utf-8")
        )
        worker_pid = int(pid_file.read_text(encoding="utf-8"))
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not _worker_is_gone(worker_pid):
            time.sleep(0.1)
        try:
            self.assertTrue(
                _worker_is_gone(worker_pid),
                f"worker {worker_pid} was still alive 30 s after its parent died",
            )
        finally:
            if not _worker_is_gone(worker_pid):
                try:
                    psutil.Process(worker_pid).kill()
                except psutil.NoSuchProcess:
                    pass

    def test_worker_start_watches_the_parent_before_loading_the_normaliser(self):
        previous = nemo_normalizer._WORKER_NORMALIZER
        self.addCleanup(setattr, nemo_normalizer, "_WORKER_NORMALIZER", previous)
        parent = MagicMock()
        exit_with_parent = parent._exit_with_parent
        create_normalizer = parent._create_normalizer
        create_normalizer.return_value = "the normaliser"

        with (
            patch.object(nemo_normalizer, "_exit_with_parent", exit_with_parent),
            patch.object(nemo_normalizer, "_create_normalizer", create_normalizer),
        ):
            nemo_normalizer._worker_start("en")

        self.assertEqual(
            [call._exit_with_parent(), call._create_normalizer("en")],
            parent.mock_calls,
        )
        self.assertEqual("the normaliser", nemo_normalizer._WORKER_NORMALIZER)

    def test_watching_the_parent_does_nothing_in_the_jobs_own_process(self):
        with patch("pandrator.logic.nemo_normalizer.threading.Thread") as thread:
            nemo_normalizer._exit_with_parent()

        thread.assert_not_called()


def test_only_a_measured_unit_dot_is_removed_from_the_source():
    untouched = [
        ("en", "hello. how are you. fine, thanks. and you."),
        ("en", "He sold it on eBay. eBay kept a share."),
        ("en", "Mr. de la Cruz came at 5 p.m. and left"),
        ("de", "usw. und so weiter"),
        ("en", "It weighed 2 lbs. Then he left."),
        ("en", "lbs. of tea"),
    ]
    for language, text in untouched:
        assert nemo_normalizer._remove_expanded_measure_dots(text, language) == text
    assert nemo_normalizer._remove_expanded_measure_dots(
        "It weighed 2 lbs. of tea, and then some.", "en"
    ) == "It weighed 2 lbs of tea, and then some."
    assert nemo_normalizer._remove_expanded_measure_dots("He is 6 ft. tall.", "en") == (
        "He is 6 ft tall."
    )
    assert nemo_normalizer._remove_expanded_measure_dots(
        "Er war 2 Std. später da.", "de"
    ) == "Er war 2 Std später da."


def test_expanded_unit_keeps_no_full_stop_inside_a_sentence():
    pytest.importorskip("nemo_text_processing")

    assert nemo_normalizer.normalize_text_for_tts(
        "It weighed 2 lbs. of tea, and then some.", "en"
    ) == "It weighed two pounds of tea, and then some."
    assert nemo_normalizer.normalize_text_for_tts("He is 6 ft. tall.", "en") == (
        "He is six feet tall."
    )
    assert nemo_normalizer.normalize_text_for_tts("It weighed 2 lbs.", "en") == (
        "It weighed two pounds."
    )
    assert nemo_normalizer.normalize_text_for_tts(
        "hello. how are you. fine, thanks. and you.", "en"
    ) == "hello. how are you. fine, thanks. and you."
    assert nemo_normalizer.normalize_text_for_tts("usw. und so weiter", "de") == (
        "usw. und so weiter"
    )


if __name__ == "__main__":
    unittest.main()
