"""OpenAI's retirement table lists the Speech aliases in the snapshot rows.

The unversioned ``gpt-4o-mini-tts`` alias is not a model with a lifecycle of its
own: OpenAI's deprecations table names it on the same line as
``gpt-4o-mini-tts-2025-03-20`` and ``gpt-4o-mini-tts-2025-12-15``, with one
shutdown date for all three. Recording it without that date told the catalogue
that a model still accepting requests today retires at no particular time.
"""

import unittest

from pandrator.logic.tts_model_lifecycle import model_lifecycle

OPENAI_SPEECH_ROW = (
    "gpt-4o-mini-tts",
    "gpt-4o-mini-tts-2025-03-20",
    "gpt-4o-mini-tts-2025-12-15",
)


class OpenAiSpeechRowTests(unittest.TestCase):
    def _row(self):
        entries = {}
        for model_id in OPENAI_SPEECH_ROW:
            entry = model_lifecycle("openai", model_id)
            self.assertIsNotNone(entry, f"{model_id} is missing from the lifecycle table")
            entries[model_id] = entry
        return entries

    def test_unversioned_alias_carries_a_shutdown_date(self):
        alias = self._row()["gpt-4o-mini-tts"]
        self.assertEqual("deprecated", alias["status"])
        self.assertEqual("2027-01-06", alias["shutdown_date"])

    def test_the_whole_row_agrees_with_the_alias(self):
        row = self._row()
        alias = row["gpt-4o-mini-tts"]
        for model_id, entry in row.items():
            with self.subTest(model_id=model_id):
                self.assertEqual(alias["shutdown_date"], entry["shutdown_date"])
                self.assertEqual(alias["source_url"], entry["source_url"])
                self.assertEqual(
                    alias["replacement_model_ids"], entry["replacement_model_ids"]
                )
                self.assertEqual(alias["migration_kind"], entry["migration_kind"])

    def test_the_lookup_returns_a_copy(self):
        alias = model_lifecycle("openai", "gpt-4o-mini-tts")
        alias["shutdown_date"] = "1999-01-01"
        self.assertEqual(
            "2027-01-06", model_lifecycle("openai", "gpt-4o-mini-tts")["shutdown_date"]
        )


if __name__ == "__main__":
    unittest.main()
