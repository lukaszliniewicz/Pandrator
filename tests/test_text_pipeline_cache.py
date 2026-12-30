import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from pandrator.logic.text_pipeline_cache import (
    TextPipelineCache,
    active,
    identity_digest,
    using,
)


class TextPipelineCacheTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "cache" / "text-pipeline.sqlite3"

    @staticmethod
    def compute_upper(text: str) -> str:
        return text.upper()

    def test_an_answer_is_read_back_by_a_new_instance_on_the_same_file(self):
        calls = []
        cold = TextPipelineCache(self.path)

        first = cold.answer(
            "nemo", "digest", "number 2", lambda text: calls.append(text) or text.upper()
        )
        cold.close()

        warm = TextPipelineCache(self.path)
        second = warm.answer(
            "nemo", "digest", "number 2", lambda text: calls.append(text) or text.upper()
        )
        warm.close()

        self.assertEqual("NUMBER 2", first)
        self.assertEqual("NUMBER 2", second)
        self.assertEqual(["number 2"], calls)

    def test_a_compute_that_raises_is_not_kept(self):
        attempts = []

        def failing(text: str) -> str:
            attempts.append(text)
            if len(attempts) == 1:
                raise RuntimeError("NeMo failed")
            return text.upper()

        cache = TextPipelineCache(self.path)
        with self.assertRaises(RuntimeError):
            cache.answer("nemo", "digest", "text", failing)
        cache.close()

        again = TextPipelineCache(self.path)
        self.assertEqual("TEXT", again.answer("nemo", "digest", "text", failing))
        again.close()

        self.assertEqual(["text", "text"], attempts)

    def test_another_digest_misses(self):
        computed = []
        cache = TextPipelineCache(self.path)

        cache.answer("nemo", "first", "text", lambda text: computed.append(text) or text)
        cache.answer("nemo", "second", "text", lambda text: computed.append(text) or text)
        cache.close()

        self.assertEqual(["text", "text"], computed)

    def test_the_same_text_twice_in_one_run_is_computed_once(self):
        computed = []
        cache = TextPipelineCache(self.path)

        for _ in range(2):
            cache.answer(
                "wtpsplit", "digest", "One. Two.", lambda text: computed.append(text) or text
            )
        cache.close()

        self.assertEqual(["One. Two."], computed)
        self.assertEqual(1, cache.hits)
        self.assertEqual(1, cache.misses)

    def test_a_path_that_cannot_be_opened_logs_once_and_computes_everything(self):
        self.path.mkdir(parents=True)
        computed = []
        cache = TextPipelineCache(self.path)

        with self.assertLogs("pandrator.logic.text_pipeline_cache", level="WARNING") as logs:
            for text in ("first", "second"):
                self.assertEqual(
                    text.upper(),
                    cache.answer(
                        "nemo",
                        "digest",
                        text,
                        lambda value: computed.append(value) or value.upper(),
                    ),
                )
            cache.close()

        self.assertEqual(["first", "second"], computed)
        self.assertEqual(1, len(logs.output))
        self.assertIn(str(self.path), logs.output[0])

    def test_holds_reports_what_is_kept_without_counting_or_marking_it_used(self):
        cache = TextPipelineCache(self.path)
        self.assertFalse(cache.holds("digest", "text"))
        self.assertEqual((0, 0), (cache.hits, cache.misses))

        self.assertEqual("TEXT", cache.answer("nemo", "digest", "text", self.compute_upper))
        self.assertEqual((0, 1), (cache.hits, cache.misses))
        self.assertTrue(cache.holds("digest", "text"))
        self.assertFalse(cache.holds("digest", "another text"))
        self.assertFalse(cache.holds("another digest", "text"))
        self.assertEqual((0, 1), (cache.hits, cache.misses))
        cache.close()

        # A connection's own context commits but does not close it, and
        # Windows cannot remove the folder of a file still open.
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("UPDATE entries SET used_at = 1.0")

        stored = TextPipelineCache(self.path)
        self.assertTrue(stored.holds("digest", "text"))
        self.assertEqual((0, 0), (stored.hits, stored.misses))
        stored.close()

        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(
                [(1.0,)],
                connection.execute("SELECT used_at FROM entries").fetchall(),
            )

    def test_the_least_recently_used_answers_go_beyond_the_cap(self):
        first = TextPipelineCache(self.path, max_entries=2)
        first.answer("nemo", "digest", "alpha", self.compute_upper)
        first.close()

        second = TextPipelineCache(self.path, max_entries=2)
        second.answer("nemo", "digest", "beta", self.compute_upper)
        second.close()

        third = TextPipelineCache(self.path, max_entries=2)
        third.answer("nemo", "digest", "alpha", self.compute_upper)
        third.answer("nemo", "digest", "gamma", self.compute_upper)
        third.close()

        computed = []
        fourth = TextPipelineCache(self.path, max_entries=2)
        for text in ("alpha", "beta", "gamma"):
            fourth.answer(
                "nemo", "digest", text, lambda value: computed.append(value) or value.upper()
            )
        fourth.close()

        self.assertEqual(["beta"], computed)


class TextPipelineCacheContextTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.cache = TextPipelineCache(Path(self.temporary.name) / "text-pipeline.sqlite3")
        self.addCleanup(self.cache.close)

    def test_active_is_the_cache_inside_using_and_none_outside(self):
        self.assertIsNone(active())

        with using(self.cache) as entered:
            self.assertIs(self.cache, entered)
            self.assertIs(self.cache, active())

        self.assertIsNone(active())

    def test_active_is_none_after_an_exception(self):
        with self.assertRaises(RuntimeError):
            with using(self.cache):
                raise RuntimeError("cancel")

        self.assertIsNone(active())

    def test_identity_digest_is_stable_and_distinguishes_identities(self):
        identity = {"language": "en", "options": {"deterministic": True}}

        self.assertEqual(
            identity_digest("nemo", identity),
            identity_digest("nemo", dict(reversed(list(identity.items())))),
        )
        self.assertNotEqual(
            identity_digest("nemo", identity), identity_digest("nemo", {"language": "de"})
        )
        self.assertNotEqual(
            identity_digest("nemo", identity), identity_digest("wtpsplit", identity)
        )


if __name__ == "__main__":
    unittest.main()
