import importlib.util
import re
import tempfile
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, call, patch

from pandrator.logic import sentence_segmenter
from pandrator.logic.text_pipeline_cache import TextPipelineCache, active, using
from pandrator.logic.text_preprocessor import (
    CHUNK_SIZE,
    _coalesce_nonterminal_sentence_splits,
    _ensure_line_terminal_punctuation,
    _get_sentence_splitter,
    _parallel_preprocess_text,
    _split_text_into_chunks,
    _split_with_sentence_splitter,
    append_short_sentences,
    find_best_split_index,
    normalize_all_caps_words,
    preprocess_text,
    split_into_sentences,
    split_long_sentences_2,
)


class TextPreprocessorTests(unittest.TestCase):
    def test_fallback_reuses_language_prefixes_without_changing_splits(self):
        from sentence_splitter import SentenceSplitter

        examples = {
            "en": ["Dr. Smith waited. Then he left.", "A different paragraph. More text."],
            "pl": ["To jest tekst. A to następne zdanie.", "Inny akapit. I jeszcze jeden."],
            "fr": ["Mme. Martin attend. Puis elle part.", "Un autre paragraphe. Encore du texte."],
            "nl": ["Dit is tekst. Nog een zin.", "Een andere alinea. Meer tekst."],
            "de": ["Dr. Schmidt wartet. Dann geht er.", "Ein anderer Absatz. Noch mehr Text."],
        }
        expected = {
            language: [SentenceSplitter(language=language).split(text) for text in texts]
            for language, texts in examples.items()
        }
        _get_sentence_splitter.cache_clear()
        try:
            with patch(
                "pandrator.logic.text_preprocessor.SentenceSplitter", wraps=SentenceSplitter
            ) as constructor:
                for language, texts in examples.items():
                    actual = [_split_with_sentence_splitter(text, language) for text in texts]
                    self.assertEqual(actual, expected[language])
                self.assertEqual(constructor.call_count, len(examples))
        finally:
            _get_sentence_splitter.cache_clear()

    @patch("pandrator.logic.text_preprocessor.sentence_segmenter.split_text")
    def test_single_newlines_are_wrapping_and_blank_lines_are_paragraphs(self, split_text):
        split_text.side_effect = [
            ["First sentence.", "Second sentence."],
            ["New paragraph."],
        ]
        settings = {
            "language": "en",
            "max_sentence_length": 200,
            "enable_sentence_splitting": True,
            "enable_sentence_appending": False,
            "enable_nemo_normalization": False,
            "tts_service": "XTTS",
        }

        sentences = preprocess_text("First sentence.\nSecond sentence.\n\nNew paragraph.", settings)

        self.assertEqual(
            split_text.call_args_list,
            [call("First sentence. Second sentence."), call("New paragraph.")],
        )
        self.assertEqual([item["paragraph"] for item in sentences], ["no", "yes", "yes"])

    @patch("pandrator.logic.text_preprocessor.sentence_segmenter.split_text")
    def test_sentence_appending_does_not_cross_source_paragraphs(self, split_text):
        split_text.side_effect = [["First dialogue."], ["Second dialogue."]]
        settings = {
            "language": "en",
            "max_sentence_length": 200,
            "enable_sentence_splitting": True,
            "enable_sentence_appending": True,
            "enable_nemo_normalization": False,
            "tts_service": "XTTS",
        }

        sentences = preprocess_text("First dialogue.\n\nSecond dialogue.", settings)

        self.assertEqual(
            [item["original_sentence"] for item in sentences],
            ["First dialogue.", "Second dialogue."],
        )
        self.assertEqual([item["paragraph"] for item in sentences], ["yes", "yes"])

    @patch("pandrator.logic.text_preprocessor.sentence_segmenter.split_text")
    def test_wtpsplit_is_primary_sentence_segmenter(self, split_text):
        split_text.return_value = ["See Sec. IV, Ch. IX, and pp. 12-14.", "Then continue."]

        result = split_into_sentences(
            "See Sec. IV, Ch. IX, and pp. 12-14. Then continue.",
            "en",
            "XTTS",
        )

        self.assertEqual(result, split_text.return_value)

    @patch("pandrator.logic.text_preprocessor._split_with_sentence_splitter")
    @patch("pandrator.logic.text_preprocessor.sentence_segmenter.split_text", return_value=None)
    def test_rule_based_segmenter_is_used_as_wtpsplit_fallback(self, _split_text, legacy_split):
        legacy_split.return_value = ["One.", "Two."]

        result = split_into_sentences("One. Two.", "en", "XTTS")

        self.assertEqual(result, ["One.", "Two."])
        legacy_split.assert_called_once_with("One. Two.", "en")

    @patch("pandrator.logic.text_preprocessor.sentence_segmenter.split_text", return_value=None)
    def test_the_fallback_knows_the_abbreviations_of_the_text_whoever_reads_it(self, _split_text):
        text = "Spotkał m.in. prof. Nowaka i dr. Kowalskiego. Potem wyszedł."
        for service in ("XTTS", "audio_cpp", "Qwen3 TTS", "Azure Speech"):
            with self.subTest(service):
                self.assertEqual(
                    ["Spotkał m.in. prof. Nowaka i dr. Kowalskiego.", "Potem wyszedł."],
                    split_into_sentences(text, "pl", service),
                )

    @patch("pandrator.logic.text_preprocessor.sentence_segmenter.split_text")
    def test_sentence_packing_rejoins_neural_clause_cuts_before_testing_fit(self, split_text):
        first = "A lantern warmed the small kitchen while rain tapped on the old windows through the quiet evening."
        left_clause = (
            "The travelers followed a narrow track through the valley, carrying provisions and maps "
            "as the last light faded and the evening wind grew cold;"
        )
        right_clause = (
            "after sunset they reached a village beside the river, where warm windows shone above "
            "the old stone bridge and a friendly host prepared a room."
        )
        last = "The river passed beneath the stone bridge and disappeared beyond the fields."
        complete_sentence = left_clause + " " + right_clause
        self.assertLessEqual(len(complete_sentence), 350)
        self.assertGreater(len(first + " " + complete_sentence), 350)
        self.assertGreater(len(complete_sentence + " " + last), 350)
        split_text.return_value = [first, left_clause, right_clause, last]
        source = " ".join(split_text.return_value)
        for policy, threshold, isolated in (
            ("auto", 350, True),
            ("auto", 351, False),
            ("sentences", 900, True),
            ("clauses", 1, False),
        ):
            with self.subTest(policy=policy, threshold=threshold):
                rows = preprocess_text(source, {
                    "language": "en",
                    "tts_service": "XTTS",
                    "audiobook_preparation": True,
                    "max_sentence_length": 350,
                    "enable_sentence_appending": True,
                    "enable_nemo_normalization": False,
                    "normalize_all_caps": False,
                    "audiobook_sentence_packing": policy,
                    "audiobook_sentence_packing_threshold": threshold,
                })
                blocks = [row["original_sentence"] for row in rows]
                self.assertEqual(source, " ".join(blocks))
                self.assertTrue(all(len(block) <= 350 for block in blocks))
                if isolated:
                    self.assertEqual([first, complete_sentence, last], blocks)
                else:
                    self.assertEqual([first + " " + left_clause, right_clause + " " + last], blocks)

    @patch("pandrator.logic.text_preprocessor.sentence_segmenter.split_text")
    def test_whole_sentence_mode_respects_cjk_terminal_quotes_without_appending(self, split_text):
        split_text.return_value = ["「確かに、", "次の句です。」", "別の文です。"]
        rows = preprocess_text("「確かに、次の句です。」別の文です。", {
            "language": "ja",
            "audiobook_preparation": True,
            "audiobook_sentence_packing": "sentences",
            "enable_sentence_appending": False,
            "enable_nemo_normalization": False,
            "max_sentence_length": 350,
        })
        self.assertEqual(
            [row["original_sentence"] for row in rows],
            ["「確かに、次の句です。」", "別の文です。"],
        )

    @patch("pandrator.logic.text_preprocessor._sequential_preprocess_text", return_value=[])
    @patch("pandrator.logic.text_preprocessor._parallel_preprocess_text")
    @patch("pandrator.logic.text_preprocessor.sentence_segmenter.is_available", return_value=True)
    def test_large_documents_avoid_loading_wtpsplit_in_worker_processes(
        self,
        _is_available,
        parallel_preprocess,
        sequential_preprocess,
    ):
        settings = {"enable_nemo_normalization": False}

        preprocess_text("a" * (CHUNK_SIZE + 1), settings)

        sequential_preprocess.assert_called_once()
        parallel_preprocess.assert_not_called()

    @patch("pandrator.logic.text_preprocessor.sentence_segmenter.split_text")
    def test_preparation_preserves_unicode_punctuation(self, split_text):
        split_text.side_effect = lambda text: [text]
        examples = {
            "fr": "« L’esprit s’ouvre à l’expérience… »",
            "en": "“It’s a test”—with a dash, and pages 2–4.",
            "de": "„Das ist’s – wirklich!“",
            "ja": "「意識とは何でしょうか？」",
            "zh": "“什么是意识？”",
        }
        for language, text in examples.items():
            with self.subTest(language=language):
                result = preprocess_text(text, {
                    "language": language,
                    "enable_nemo_normalization": False,
                    "enable_sentence_splitting": False,
                    "enable_sentence_appending": False,
                    "remove_diacritics": False,
                    "remove_quotation_marks": False,
                    "normalize_all_caps": False,
                    "max_sentence_length": 200,
                    "tts_service": "audio_cpp",
                })
                self.assertEqual([row["original_sentence"] for row in result], [text])

    @patch("pandrator.logic.text_preprocessor.sentence_segmenter.split_text")
    def test_explicit_quote_removal_preserves_french_apostrophes(self, split_text):
        split_text.side_effect = lambda text: [text]
        result = preprocess_text("« L’esprit s’ouvre à l’expérience. »", {
            "language": "fr",
            "enable_nemo_normalization": False,
            "enable_sentence_splitting": False,
            "enable_sentence_appending": False,
            "remove_quotation_marks": True,
            "max_sentence_length": 200,
            "tts_service": "audio_cpp",
        })
        self.assertEqual(result[0]["original_sentence"], "L’esprit s’ouvre à l’expérience.")

    def test_terminal_punctuation_before_nested_closing_marks(self):
        text = 'He asked “Stop!』'
        self.assertEqual(_ensure_line_terminal_punctuation(text), text)
        self.assertEqual(
            _ensure_line_terminal_punctuation('He asked “Stop”』'),
            'He asked “Stop”』.',
        )

    def test_trailing_comma_semicolon_and_colon_become_full_stop_in_place(self):
        cases = [
            ("Dear Father,", "Dear Father."),
            ("She wrote:", "She wrote."),
            ("First item;", "First item."),
            ('"Wait,"', '"Wait."'),
            ("He asked “Wait,”", "He asked “Wait.”"),
            ("(first item;)", "(first item.)"),
            ("[note:]", "[note.]"),
            ("« Bonjour, »", "« Bonjour. »"),
            ("Elle écrivit :", "Elle écrivit."),
            ("« Elle écrivit : »", "« Elle écrivit. »"),
            ("Premier point\u202f;", "Premier point."),
            ("123 Main St.,", "123 Main St."),
            ("123 Main St.,,", "123 Main St."),
            ("Wait…,", "Wait…"),
            ('He asked, "Really?",', 'He asked, "Really?"'),
            ("Wait—,", "Wait—"),
            ("Wait—,,", "Wait—"),
            ('"Wait—,"', '"Wait—"'),
            ("Dear Father,,", "Dear Father."),
            ("Wait;,", "Wait."),
            ("Note:,", "Note."),
            ('He said "Wait,",', 'He said "Wait."'),
            ('He said ("Wait,"),', 'He said ("Wait.")'),
        ]
        for source, expected in cases:
            with self.subTest(source=source):
                self.assertEqual(_ensure_line_terminal_punctuation(source), expected)

    def test_greek_trailing_question_mark_is_terminal_punctuation(self):
        cases = [
            ("Τι κάνεις;", "Τι κάνεις;"),
            ("Τι κάνεις\u037e", "Τι κάνεις\u037e"),
            ("«Τι κάνεις;»", "«Τι κάνεις;»"),
            ('"Τι κάνεις;"', '"Τι κάνεις;"'),
            ("Τι κάνεις;,", "Τι κάνεις;"),
            ("Τι κάνεις;,,", "Τι κάνεις;"),
            ("Αγαπητέ πατέρα,", "Αγαπητέ πατέρα."),
            ("Έγραψε:", "Έγραψε."),
            ("«Έγραψε:»", "«Έγραψε.»"),
            ("Πρώτο σημείο", "Πρώτο σημείο."),
            ("Περίμενε—", "Περίμενε—"),
        ]
        for language in ("el", "el-GR", "EL", "el_gr"):
            for source, expected in cases:
                with self.subTest(language=language, source=source):
                    self.assertEqual(
                        _ensure_line_terminal_punctuation(source, language), expected
                    )

    def test_other_languages_still_replace_a_trailing_greek_question_mark(self):
        for language in ("en", "fr", "de", "ru", "", None):
            for source, expected in (
                ("Τι κάνεις;", "Τι κάνεις."),
                ("«Τι κάνεις;»", "«Τι κάνεις.»"),
                ("Τι κάνεις;,", "Τι κάνεις."),
                # U+037E is only ever a question mark, so every language keeps it.
                ("Τι κάνεις\u037e", "Τι κάνεις\u037e"),
                ("«Τι κάνεις\u037e»", "«Τι κάνεις\u037e»"),
            ):
                with self.subTest(language=language, source=source):
                    self.assertEqual(
                        _ensure_line_terminal_punctuation(source, language), expected
                    )
        self.assertEqual(_ensure_line_terminal_punctuation("Τι κάνεις;"), "Τι κάνεις.")

    def test_automatic_language_keeps_a_trailing_question_mark_in_mostly_greek_paragraphs(
        self,
    ):
        cases = [
            # Greek paragraphs keep `;`; other clause marks still become a full stop.
            ("Τι κάνεις;", "Τι κάνεις;"),
            ("«Τι κάνεις;»", "«Τι κάνεις;»"),
            ("Τι κάνεις;,", "Τι κάνεις;"),
            ("Αγαπητέ πατέρα,", "Αγαπητέ πατέρα."),
            # English paragraphs end a trailing `;` with a full stop.
            ("He paused;", "He paused."),
            ("«He paused;»", "«He paused.»"),
            # Mixed paragraphs follow the majority of their letters.
            ("Είπε ότι το Paris είναι ωραίο;", "Είπε ότι το Paris είναι ωραίο;"),
            ("He said the word καλά;", "He said the word καλά."),
            # Half Greek is not mostly Greek.
            ("abcd αβγδ;", "abcd αβγδ."),
            # No letters at all is not Greek.
            ("123;", "123."),
            # U+037E stays in every case.
            ("He asked\u037e", "He asked\u037e"),
        ]
        for language in ("auto", "AUTO"):
            for source, expected in cases:
                with self.subTest(language=language, source=source):
                    self.assertEqual(
                        _ensure_line_terminal_punctuation(source, language), expected
                    )
        with self.subTest("each paragraph is judged on its own letters"):
            self.assertEqual(
                _ensure_line_terminal_punctuation("Τι κάνεις;\n\nHe paused;", "auto"),
                "Τι κάνεις;\n\nHe paused.",
            )

    @patch("pandrator.logic.text_preprocessor.sentence_segmenter.split_text", return_value=None)
    def test_preprocess_text_keeps_greek_question_marks_in_legacy_and_audiobook_modes(
        self, _split_text
    ):
        source = (
            "Τι κάνεις;\n\n«Τι κάνεις;»\n\nΠού πας\u037e\n\nΑγαπητέ πατέρα,\n\nΚαλά."
        )
        greek = ["Τι κάνεις;", "«Τι κάνεις;»", "Πού πας\u037e", "Αγαπητέ πατέρα.", "Καλά."]
        expected = {
            "el": greek,
            "el-GR": greek,
            "auto": greek,
            "en": ["Τι κάνεις.", "«Τι κάνεις.»", "Πού πας\u037e", "Αγαπητέ πατέρα.", "Καλά."],
        }
        for language, sentences in expected.items():
            for audiobook_preparation in (False, True):
                with self.subTest(
                    language=language, audiobook_preparation=audiobook_preparation
                ):
                    rows = preprocess_text(
                        source,
                        {
                            "language": language,
                            "audiobook_preparation": audiobook_preparation,
                            "enable_sentence_splitting": True,
                            "enable_sentence_appending": False,
                            "enable_nemo_normalization": False,
                            "max_sentence_length": 200,
                            "tts_service": "XTTS",
                        },
                    )
                    self.assertEqual([row["original_sentence"] for row in rows], sentences)

    @patch("pandrator.logic.text_preprocessor.sentence_segmenter.split_text")
    def test_greek_question_mark_ends_a_sentence_when_whole_sentences_are_kept(
        self, split_text
    ):
        split_text.return_value = ["Τι κάνεις;", "Καλά είμαι."]
        expected = {
            "el": ["Τι κάνεις;", "Καλά είμαι."],
            "auto": ["Τι κάνεις;", "Καλά είμαι."],
            "en": ["Τι κάνεις; Καλά είμαι."],
        }
        for language, sentences in expected.items():
            with self.subTest(language=language):
                rows = preprocess_text(
                    "Τι κάνεις; Καλά είμαι.",
                    {
                        "language": language,
                        "audiobook_preparation": True,
                        "audiobook_sentence_packing": "sentences",
                        "enable_sentence_appending": False,
                        "enable_nemo_normalization": False,
                        "max_sentence_length": 350,
                    },
                )
                self.assertEqual([row["original_sentence"] for row in rows], sentences)

    def test_automatic_language_coalesces_by_the_paragraph_letters(self):
        cases = [
            (["Τι κάνεις;", "Καλά είμαι."], ["Τι κάνεις;", "Καλά είμαι."]),
            (["He paused;", "Then he left."], ["He paused; Then he left."]),
            # The English majority decides, though the cut sentence is Greek.
            (
                ["Τι κάνεις;", "he asked, and then he walked away."],
                ["Τι κάνεις; he asked, and then he walked away."],
            ),
        ]
        for sentences, expected in cases:
            with self.subTest(sentences=sentences):
                self.assertEqual(
                    _coalesce_nonterminal_sentence_splits(sentences, "auto"), expected
                )

    def test_trailing_dash_keeps_cutoff_without_appending_full_stop(self):
        cases = [
            "Wait—",
            "Wait–",
            "Wait--",
            '"I never meant to—"',
            "“Wait–”",
            '"Wait--"',
            "(Wait—)",
            "He asked “Wait—”』",
        ]
        for source in cases:
            with self.subTest(source=source):
                self.assertEqual(_ensure_line_terminal_punctuation(source), source)
        self.assertEqual(_ensure_line_terminal_punctuation("Wait-"), "Wait-.")

    def test_existing_terminal_punctuation_and_plain_paragraph_behavior_preserved(self):
        unchanged = [
            "Hello.",
            "Stop!",
            "Really?",
            "And then…",
            "これはテストです。",
            "次の行です！",
            "質問です？",
        ]
        for source in unchanged:
            with self.subTest(source=source):
                self.assertEqual(_ensure_line_terminal_punctuation(source), source)
        self.assertEqual(_ensure_line_terminal_punctuation("Chapter One"), "Chapter One.")

    @patch("pandrator.logic.text_preprocessor.sentence_segmenter.split_text")
    def test_mid_paragraph_dash_clause_still_coalesces_in_sentence_mode(self, split_text):
        split_text.return_value = ["He stopped—", "then turned back."]
        rows = preprocess_text(
            "He stopped— then turned back.",
            {
                "language": "en",
                "audiobook_preparation": True,
                "audiobook_sentence_packing": "sentences",
                "enable_sentence_appending": False,
                "enable_nemo_normalization": False,
                "max_sentence_length": 350,
            },
        )
        self.assertEqual(
            [row["original_sentence"] for row in rows],
            ["He stopped— then turned back."],
        )

    @patch("pandrator.logic.text_preprocessor.sentence_segmenter.split_text", return_value=None)
    def test_preprocess_text_normalizes_trailing_punctuation_in_legacy_and_audiobook_modes(
        self, _split_text
    ):
        source = (
            '"Wait,"\n\n'
            "She wrote:\n\n"
            "(first item;)\n\n"
            '"I never meant to—"\n\n'
            "Wait–\n\n"
            "Wait--\n\n"
            "Chapter One"
        )
        expected = [
            '"Wait."',
            "She wrote.",
            "(first item.)",
            '"I never meant to—"',
            "Wait–",
            "Wait--",
            "Chapter One.",
        ]
        for audiobook_preparation in (False, True):
            with self.subTest(audiobook_preparation=audiobook_preparation):
                rows = preprocess_text(
                    source,
                    {
                        "language": "en",
                        "audiobook_preparation": audiobook_preparation,
                        "enable_sentence_splitting": True,
                        "enable_sentence_appending": False,
                        "enable_nemo_normalization": False,
                        "max_sentence_length": 200,
                        "tts_service": "XTTS",
                    },
                )
                self.assertEqual([row["original_sentence"] for row in rows], expected)

    def test_preprocessor_pipeline_integration(self):
        settings = {
            "pdf_preprocessed": False,
            "source_file": "",
            "disable_paragraph_detection": True,
            "language": "en",
            "max_sentence_length": 200,
            "enable_sentence_splitting": True,
            "enable_sentence_appending": False,
            "remove_diacritics": False,
            "remove_quotation_marks": False,
            "tts_service": "XTTS"
        }
        text = "This is a test—with a dash. And “fancy quotes”."
        sentences = preprocess_text(text, settings)
        
        self.assertEqual(len(sentences), 2)
        self.assertEqual(sentences[0]["original_sentence"], "This is a test—with a dash.")
        self.assertEqual(sentences[1]["original_sentence"], 'And “fancy quotes”.')

    @patch("pandrator.logic.text_preprocessor.nemo_normalizer.normalize_text_for_tts")
    @patch("pandrator.logic.text_preprocessor.sentence_segmenter.split_text")
    def test_nemo_normalization_runs_before_sentence_splitting(self, split_text, normalize_text):
        normalize_text.return_value = "It costs twelve dollars. Continue."
        split_text.return_value = ["It costs twelve dollars.", "Continue."]
        settings = {
            "disable_paragraph_detection": True,
            "language": "en",
            "max_sentence_length": 200,
            "enable_sentence_splitting": True,
            "enable_sentence_appending": False,
            "enable_nemo_normalization": True,
            "tts_service": "XTTS",
        }

        sentences = preprocess_text("It costs $12. Continue.", settings)

        normalize_text.assert_called_once_with("It costs $12. Continue.", "en", report=None)
        split_text.assert_called_once_with("It costs twelve dollars. Continue.")
        self.assertEqual(sentences[0]["original_sentence"], "It costs twelve dollars.")

    @patch("pandrator.logic.text_preprocessor.sentence_segmenter.split_text")
    def test_chapter_markers_are_not_sent_to_sentence_segmenter(self, split_text):
        seen_texts = []

        def fake_split(text):
            seen_texts.append(text)
            return [text.strip()]

        split_text.side_effect = fake_split
        settings = {
            "disable_paragraph_detection": True,
            "language": "en",
            "max_sentence_length": 200,
            "enable_sentence_splitting": True,
            "enable_sentence_appending": False,
            "enable_nemo_normalization": False,
            "tts_service": "XTTS",
        }

        sentences = preprocess_text(
            "[[Chapter]]By CHARLES DICKENS\n\nThis is body text.",
            settings,
        )

        self.assertTrue(seen_texts)
        self.assertTrue(all("[[Chapter]]" not in text for text in seen_texts))
        self.assertEqual(sentences[0]["original_sentence"], "By CHARLES DICKENS.")
        self.assertEqual(sentences[0]["chapter"], "yes")
        self.assertEqual(sentences[1]["original_sentence"], "This is body text.")
        self.assertEqual(sentences[1]["chapter"], "no")

    @patch("pandrator.logic.text_preprocessor.sentence_segmenter.split_text")
    def test_japanese_terminal_punctuation_does_not_get_ascii_period(self, split_text):
        seen_texts = []

        def fake_split(text):
            seen_texts.append(text)
            return [text.strip()]

        split_text.side_effect = fake_split
        settings = {
            "disable_paragraph_detection": True,
            "language": "ja",
            "max_sentence_length": 200,
            "enable_sentence_splitting": True,
            "enable_sentence_appending": False,
            "enable_nemo_normalization": False,
            "tts_service": "Kokoro",
        }

        preprocess_text("これはテストです。\n\n次の行です！\n\n質問です？\n\n全角です．", settings)

        self.assertEqual(
            seen_texts,
            ["これはテストです。", "次の行です！", "質問です？", "全角です．"],
        )
        self.assertTrue(all("。." not in text for text in seen_texts))
        self.assertTrue(all("！." not in text for text in seen_texts))
        self.assertTrue(all("？." not in text for text in seen_texts))
        self.assertTrue(all("．." not in text for text in seen_texts))

    @patch("pandrator.logic.text_preprocessor.sentence_segmenter.split_text")
    def test_adjacent_chapter_markers_merge_without_segmenter_damage(self, split_text):
        split_text.return_value = ["Body starts here."]
        settings = {
            "disable_paragraph_detection": True,
            "language": "en",
            "max_sentence_length": 200,
            "enable_sentence_splitting": True,
            "enable_sentence_appending": False,
            "enable_nemo_normalization": False,
            "tts_service": "XTTS",
        }

        sentences = preprocess_text(
            "[[Chapter]]STAVE ONE\n\n[[Chapter]]MARLEY'S GHOST\n\nBody starts here.",
            settings,
        )

        self.assertEqual(sentences[0]["original_sentence"], "STAVE ONE. MARLEY'S GHOST.")
        self.assertEqual(sentences[0]["chapter"], "yes")
        split_text.assert_called_once_with("Body starts here.")

    @patch("pandrator.logic.text_preprocessor.sentence_segmenter.split_text")
    def test_sentence_before_chapter_marker_keeps_paragraph_boundary(self, split_text):
        split_text.side_effect = [
            ["The last sentence of the previous chapter."],
            ["The first sentence of the next chapter."],
        ]
        settings = {
            "disable_paragraph_detection": True,
            "language": "en",
            "max_sentence_length": 200,
            "enable_sentence_splitting": True,
            "enable_sentence_appending": False,
            "enable_nemo_normalization": False,
            "tts_service": "XTTS",
        }

        sentences = preprocess_text(
            "The last sentence of the previous chapter.\n\n"
            "[[Chapter]]STAVE TWO\n\n"
            "The first sentence of the next chapter.",
            settings,
        )

        self.assertEqual(sentences[0]["original_sentence"], "The last sentence of the previous chapter.")
        self.assertEqual(sentences[0]["paragraph"], "yes")
        self.assertEqual(sentences[1]["original_sentence"], "STAVE TWO.")
        self.assertEqual(sentences[1]["chapter"], "yes")

    def test_punctuation_split_keeps_closing_quote_with_previous_part(self):
        text = (
            'This long passage keeps building pressure inside a quoted clause with enough words '
            'to require a split and then Scrooge answered "Never," and the sentence continues '
            'with more material after the quotation so the second part should not begin with a quote.'
        )

        for opening, closing in [('"', '"'), ('“', '”'), ('„', '“')]:
            quoted = text.replace('"Never,"', f'{opening}Never,{closing}')
            with self.subTest(closing=closing):
                split_index = find_best_split_index(quoted, "en", 160)
                self.assertIsNotNone(split_index)
                self.assertNotEqual(quoted[split_index], closing)
                self.assertTrue(quoted[:split_index].rstrip().endswith(',' + closing))

    def test_conjunction_fallback_chooses_balanced_split(self):
        text = (
            "This is a long clause without commas and it keeps going because the author wanted "
            "the rhythm to continue and the fallback should probably find a conjunction or another "
            "soft boundary before falling back to an arbitrary word boundary near the hard limit."
        )

        split_index = find_best_split_index(text, "en", 200)

        self.assertIsNotNone(split_index)
        self.assertGreater(split_index, 80)
        self.assertLessEqual(split_index, 200)

    @patch("pandrator.logic.text_preprocessor.sentence_segmenter.split_text")
    def test_long_sentence_marks_only_internal_splits_as_clause_boundaries(self, split_text):
        sentence = (
            "This long opening clause carries enough detail to need a split, and the second clause "
            "continues with still more narration before the complete sentence finally comes to rest."
        )
        split_text.return_value = [sentence]

        parts = preprocess_text(
            sentence,
            {
                "language": "en",
                "max_sentence_length": 80,
                "enable_sentence_splitting": True,
                "enable_sentence_appending": False,
                "enable_nemo_normalization": False,
                "tts_service": "XTTS",
            },
        )

        self.assertGreater(len(parts), 1)
        self.assertTrue(all(part["sentence_continues_after"] for part in parts[:-1]))
        self.assertFalse(parts[-1]["sentence_continues_after"])

    def test_narration_append_preserves_opening_quote_space(self):
        rows = [
            {
                "original_sentence": "nephew.",
                "paragraph": "no",
                "chapter": "no",
                "sentence_continues_after": False,
            },
            {
                "original_sentence": '"You are welcome."',
                "paragraph": "no",
                "chapter": "no",
                "sentence_continues_after": False,
            },
        ]

        result = append_short_sentences(rows, 200)

        self.assertEqual(result[0]["original_sentence"], 'nephew. "You are welcome."')

        rows[1]["original_sentence"] = "‘You are welcome.’"
        result = append_short_sentences(rows, 200)

        self.assertEqual(result[0]["original_sentence"], "nephew. ‘You are welcome.’")

    def test_narration_append_keeps_closing_quote_with_previous_text(self):
        rows = [
            {
                "original_sentence": 'He answered "Humbug!',
                "paragraph": "no",
                "chapter": "no",
                "sentence_continues_after": False,
            },
            {
                "original_sentence": '"',
                "paragraph": "no",
                "chapter": "no",
                "sentence_continues_after": False,
            },
        ]

        result = append_short_sentences(rows, 200)

        self.assertEqual(result[0]["original_sentence"], 'He answered "Humbug!"')

    def test_narration_append_preserves_cjk_seam(self):
        rows = [
            {"original_sentence": "これは", "paragraph": "no", "chapter": "no"},
            {"original_sentence": "テストです。", "paragraph": "no", "chapter": "no"},
        ]

        result = append_short_sentences(rows, 200)

        self.assertEqual(result[0]["original_sentence"], "これはテストです。")

class ParallelPreprocessorContractTests(unittest.TestCase):
    def test_out_of_order_completion_retains_source_order_and_skips_empty_chunks(self):
        chunks = ["first", "empty", "last"]
        rows = [{"original_sentence": "First."}, {"original_sentence": "Last."}]
        futures = [Future() for _ in chunks]
        for future, result in zip(futures, ([rows[0]], [], [rows[1]]), strict=True):
            future.set_result(result)
        executor = MagicMock()
        executor.__enter__.return_value = executor
        executor.submit.side_effect = futures
        progress = MagicMock()
        with (
            patch("pandrator.logic.text_preprocessor._split_text_into_chunks", return_value=chunks),
            patch(
                "pandrator.logic.text_preprocessor.concurrent.futures.ProcessPoolExecutor",
                return_value=executor,
            ),
            patch(
                "pandrator.logic.text_preprocessor.concurrent.futures.as_completed",
                return_value=reversed(futures),
            ),
        ):
            result = _parallel_preprocess_text("fixture", {}, progress_callback=progress)
        self.assertEqual(
            [
                {"original_sentence": "First.", "sentence_number": "1"},
                {"original_sentence": "Last.", "sentence_number": "2"},
            ],
            result,
        )
        self.assertEqual(3, executor.submit.call_count)
        values = [call.args[0] for call in progress.call_args_list]
        self.assertEqual(sorted(values), values)
        self.assertEqual(3, len(values))
        self.assertAlmostEqual(0.9, values[-1])

    def test_worker_failure_propagates_before_returning_partial_narration(self):
        first, failed = Future(), Future()
        first.set_result([{"original_sentence": "First."}])
        error = ValueError("worker failed")
        failed.set_exception(error)
        executor = MagicMock()
        executor.__enter__.return_value = executor
        executor.submit.side_effect = [first, failed]
        with (
            patch(
                "pandrator.logic.text_preprocessor._split_text_into_chunks",
                return_value=["first", "failed"],
            ),
            patch(
                "pandrator.logic.text_preprocessor.concurrent.futures.ProcessPoolExecutor",
                return_value=executor,
            ),
            patch(
                "pandrator.logic.text_preprocessor.concurrent.futures.as_completed",
                return_value=[first, failed],
            ),
        ):
            with self.assertRaises(ValueError) as raised:
                _parallel_preprocess_text("fixture", {})
        self.assertIs(error, raised.exception)
        executor.__exit__.assert_called_once()

    # CodeRabbit's example on #184. "He paused. " is the last sentence end before
    # the second chunk's paragraph break, so a cut there split the paragraph.
    MIXED_PARAGRAPH = "He paused. Τι κάνεις;"
    CHUNK_BORDER_TEXT = ("Filler.\n\n" * 700) + MIXED_PARAGRAPH + "\n\n" + ("More.\n\n" * 2000)
    CHUNK_BORDER_TEXTS = {
        "mixed paragraph": CHUNK_BORDER_TEXT,
        # Every chunk's target end falls inside a paragraph of several sentences.
        "every paragraph has sentences": "One. Two. Three.\n\n" * 1500,
        # A cut inside a run of three newlines, which marks a scene gap.
        "scene gaps": CHUNK_BORDER_TEXT.replace("\n\n", "\n\n\n"),
    }

    @staticmethod
    def paragraphs(text):
        return [paragraph.strip() for paragraph in re.split(r"\n{2,}", text) if paragraph.strip()]

    def test_chunks_end_at_paragraph_breaks_and_keep_every_paragraph_whole(self):
        for name, text in self.CHUNK_BORDER_TEXTS.items():
            with self.subTest(text=name):
                self.assertGreater(len(text), CHUNK_SIZE)

                chunks = _split_text_into_chunks(text)

                self.assertGreater(len(chunks), 1)
                self.assertEqual(text, "".join(chunks))
                for chunk in chunks[:-1]:
                    self.assertTrue(chunk.endswith("\n\n"), repr(chunk[-30:]))
                self.assertEqual(
                    self.paragraphs(text),
                    [paragraph for chunk in chunks for paragraph in self.paragraphs(chunk)],
                )
        self.assertIn(
            self.MIXED_PARAGRAPH,
            [
                paragraph
                for chunk in _split_text_into_chunks(self.CHUNK_BORDER_TEXT)
                for paragraph in self.paragraphs(chunk)
            ],
        )

    def test_a_last_paragraph_with_no_later_break_is_one_final_chunk(self):
        head = "One. Two.\n\n" * 1000
        tail = "A long last paragraph. It has sentences. " * 500
        text = head + tail
        self.assertGreater(len(text), CHUNK_SIZE)
        # The second chunk's target end falls inside the last paragraph.
        self.assertLess(len(head), 2 * (len(text) // 4))

        chunks = _split_text_into_chunks(text)

        self.assertEqual(2, len(chunks))
        self.assertEqual(text, "".join(chunks))
        self.assertTrue(chunks[0].endswith("One. Two.\n\n"), repr(chunks[0][-30:]))
        self.assertTrue(chunks[1].endswith(tail))

    def test_parallel_and_sequential_preparation_agree_on_paragraphs(self):
        def prepare(text, settings, *, parallel):
            with (
                patch(
                    "pandrator.logic.text_preprocessor.sentence_segmenter.is_available",
                    return_value=False,
                ),
                patch(
                    "pandrator.logic.text_preprocessor.sentence_segmenter.split_text",
                    return_value=None,
                ),
                # Threads stand in for worker processes, so the patched
                # segmenter reaches every chunk.
                patch(
                    "pandrator.logic.text_preprocessor.concurrent.futures.ProcessPoolExecutor",
                    ThreadPoolExecutor,
                ),
                patch(
                    "pandrator.logic.text_preprocessor.CHUNK_SIZE",
                    CHUNK_SIZE if parallel else len(text),
                ),
                patch(
                    "pandrator.logic.text_preprocessor._parallel_preprocess_text",
                    wraps=_parallel_preprocess_text,
                ) as parallel_path,
            ):
                rows = preprocess_text(text, settings)
            self.assertEqual(parallel, parallel_path.called)
            return [(row["original_sentence"], row["paragraph"]) for row in rows]

        base = {
            "language": "auto",
            "enable_nemo_normalization": False,
            "max_sentence_length": 160,
            "tts_service": "XTTS",
        }
        for preparation, settings in (
            ("legacy", base),
            (
                "audiobook",
                {**base, "audiobook_preparation": True, "audiobook_dialogue_flow": "off"},
            ),
        ):
            for name, text in self.CHUNK_BORDER_TEXTS.items():
                with self.subTest(preparation=preparation, text=name):
                    sequential = prepare(text, settings, parallel=False)
                    parallel = prepare(text, settings, parallel=True)

                    self.assertEqual(sequential, parallel)
            # The mixed paragraph's rows, and how its closing `;` is read under
            # `auto`, match the sequential path: one paragraph, ending at its last row.
            with self.subTest(preparation=preparation, text="mixed paragraph rows"):
                rows = prepare(self.CHUNK_BORDER_TEXT, settings, parallel=True)
                mixed = [
                    flag
                    for sentence, flag in rows
                    if "He paused" in sentence or "κάνεις" in sentence
                ]
                self.assertTrue(mixed)
                self.assertEqual(["no"] * (len(mixed) - 1) + ["yes"], mixed)


class AudiobookSegmentationTests(unittest.TestCase):
    @staticmethod
    def row(text, paragraph="no", **extra):
        row = {
            "original_sentence": text,
            "paragraph": paragraph,
            "chapter": "no",
            "split_part": None,
            "sentence_continues_after": False,
        }
        row.update(extra)
        return row

    def test_greedy_packing_accepts_exact_limit_and_starts_overflow_next(self):
        rows = [
            self.row("One."),
            self.row("Two."),
            self.row("Three."),
            self.row("Four.", paragraph="yes"),
        ]

        packed = append_short_sentences(
            rows, 16, audiobook_preparation=True
        )

        self.assertEqual(
            [row["original_sentence"] for row in packed],
            ["One. Two. Three.", "Four."],
        )
        self.assertEqual([row["paragraph"] for row in packed], ["no", "yes"])

        exact = append_short_sentences(
            [self.row("One."), self.row("Four.", paragraph="yes")],
            10,
            audiobook_preparation=True,
        )
        self.assertEqual([row["original_sentence"] for row in exact], ["One. Four."])

    def test_preserving_sentence_boundaries_isolates_every_oversized_sentence_part(self):
        first = "A lantern warmed the small kitchen while rain tapped on the old windows through the quiet evening."
        clause_one = (
            "The travelers followed a narrow track through the valley, carrying provisions and maps while "
            "the last light faded behind the hills, and they continued carefully along the winding road "
            "as the evening air grew colder"
        )
        clause_two = (
            "After sunset they reached a village beside the river, where warm windows shone above the "
            "stone bridge and a welcoming host prepared a room before the heavy clouds gathered over the fields"
        )
        oversized = f"{clause_one}; {clause_two}."
        last = "The river passed beneath the stone bridge and disappeared beyond the fields."
        self.assertGreater(len(oversized), 350)

        parts = split_long_sentences_2(
            self.row(oversized), 350, "en", audiobook_preparation=True
        )
        rows = [self.row(first), *parts, self.row(last, paragraph="yes")]
        preserved = append_short_sentences(
            rows,
            350,
            preserve_sentence_boundaries=True,
            audiobook_preparation=True,
        )

        self.assertEqual([row["original_sentence"] for row in preserved], [
            first, *(part["original_sentence"] for part in parts), last,
        ])
        self.assertTrue(all(row.get("split_part") is None for row in (preserved[0], preserved[-1])))
        self.assertTrue(all(row.get("split_part") is not None for row in preserved[1:-1]))
        self.assertTrue(all(len(row["original_sentence"]) <= 350 for row in preserved))
        self.assertEqual(["no"] * (len(preserved) - 1) + ["yes"], [
            row["paragraph"] for row in preserved
        ])
        self.assertEqual(
            " ".join(" ".join(row["original_sentence"] for row in preserved).split()),
            " ".join(" ".join([first, oversized, last]).split()),
        )

        compact = append_short_sentences(
            rows, 350, audiobook_preparation=True
        )
        self.assertEqual(len(compact), 2)
        self.assertTrue(compact[0]["original_sentence"].startswith(first))
        self.assertTrue(compact[0]["original_sentence"].endswith(parts[0]["original_sentence"]))
        self.assertTrue(compact[1]["original_sentence"].startswith(parts[-1]["original_sentence"]))
        self.assertTrue(compact[1]["original_sentence"].endswith(last))

    def test_preserving_sentence_boundaries_keeps_word_and_byte_split_parts_isolated(self):
        from pandrator.logic.text_preprocessor import (
            _limit_segment_tokenizer_bytes,
            _limit_segment_words,
        )

        first = "A lantern warmed the small kitchen while rain tapped on the old windows through the quiet evening."
        oversized = (
            "The travelers followed a narrow track through the valley, carrying provisions and maps while "
            "the last light faded behind the hills, and they continued carefully along the winding road "
            "as the evening air grew colder; after sunset they reached a village beside the river, where "
            "warm windows shone above the stone bridge and a welcoming host prepared a room before the "
            "heavy clouds gathered over the fields."
        )
        last = "The river passed beneath the stone bridge and disappeared beyond the fields."
        source = self.row(oversized)

        for parts, word_limit, byte_limit in (
            (_limit_segment_words(source, 20, "en", audiobook_preparation=True), 20, None),
            (_limit_segment_tokenizer_bytes(source, 145, "en", audiobook_preparation=True), None, 145),
        ):
            with self.subTest(parts=len(parts), word_limit=word_limit, byte_limit=byte_limit):
                self.assertGreater(len(parts), 1)
                rows = [self.row(first), *parts, self.row(last, paragraph="yes")]
                packed = append_short_sentences(
                    rows,
                    350,
                    max_segment_words=word_limit,
                    max_segment_tokenizer_bytes=byte_limit,
                    preserve_sentence_boundaries=True,
                    audiobook_preparation=True,
                )
                self.assertEqual(
                    [row["original_sentence"] for row in packed],
                    [first, *(part["original_sentence"] for part in parts), last],
                )
                self.assertTrue(all(row.get("split_part") is not None for row in packed[1:-1]))
                self.assertTrue(all(len(row["original_sentence"]) <= 350 for row in packed))
                if word_limit is not None:
                    self.assertTrue(
                        all(len(row["original_sentence"].split()) <= word_limit for row in packed)
                    )
                if byte_limit is not None:
                    self.assertTrue(all(
                        sum(
                            3 if character == " " else len(character.encode("utf-8"))
                            for character in row["original_sentence"]
                        ) <= byte_limit
                        for row in packed
                    ))

    def test_preserving_mode_still_packs_complete_sentences_with_all_budgets(self):
        rows = [
            self.row("One two."),
            self.row("Three four."),
            self.row("Five six."),
            self.row("Seven eight.", paragraph="yes"),
        ]
        packed = append_short_sentences(
            rows,
            30,
            max_segment_words=4,
            max_segment_tokenizer_bytes=40,
            preserve_sentence_boundaries=True,
            audiobook_preparation=True,
        )
        self.assertEqual(
            [row["original_sentence"] for row in packed],
            ["One two. Three four.", "Five six. Seven eight."],
        )
        self.assertEqual(["no", "yes"], [row["paragraph"] for row in packed])

    def test_preserving_mode_keeps_split_dialogue_parts_out_of_cross_paragraph_merge(self):
        dialogue_metadata = {"source": "punctuation", "paragraph_count": 1}
        rows = [
            self.row(
                "The split dialogue tail.",
                paragraph="yes",
                split_part="0b",
                dialogue_flow=dialogue_metadata.copy(),
                speech_boundary_after="dialogue_turn",
            ),
            self.row(
                "The next complete dialogue turn.",
                paragraph="yes",
                dialogue_flow=dialogue_metadata.copy(),
                speech_boundary_after="paragraph",
            ),
        ]
        packed = append_short_sentences(
            rows,
            200,
            dialogue_merge_allowed=True,
            preserve_sentence_boundaries=True,
            audiobook_preparation=True,
        )
        self.assertEqual(len(packed), 2)
        self.assertEqual(packed[0]["split_part"], "0b")
        self.assertEqual(packed[0]["speech_boundary_after"], "dialogue_turn")
        self.assertEqual(packed[1]["speech_boundary_after"], "paragraph")

    def test_packing_respects_word_and_tokenizer_byte_budgets(self):
        rows = [
            self.row("Élan starts."),
            self.row("A second sentence.", paragraph="yes"),
        ]

        by_words = append_short_sentences(
            rows,
            200,
            max_segment_words=3,
            audiobook_preparation=True,
        )
        self.assertEqual(len(by_words), 2)
        self.assertTrue(
            all(len(row["original_sentence"].split()) <= 3 for row in by_words)
        )

        by_bytes = append_short_sentences(
            rows,
            200,
            max_segment_tokenizer_bytes=24,
            audiobook_preparation=True,
        )
        self.assertEqual(len(by_bytes), 2)

        from pandrator.logic.text_preprocessor import (
            _limit_segment_tokenizer_bytes,
            _limit_segment_words,
        )

        source = self.row(
            "Élan carried several important letters through the old city.",
            paragraph="yes",
        )
        word_parts = _limit_segment_words(
            source, 4, "en", audiobook_preparation=True
        )
        byte_parts = _limit_segment_tokenizer_bytes(
            source, 24, "en", audiobook_preparation=True
        )
        self.assertTrue(
            all(len(part["original_sentence"].split()) <= 4 for part in word_parts)
        )
        self.assertTrue(
            all(
                sum(
                    3 if character == " " else len(character.encode("utf-8"))
                    for character in part["original_sentence"]
                )
                <= 24
                for part in byte_parts
            )
        )
        self.assertEqual(
            " ".join(part["original_sentence"] for part in word_parts),
            "Élan carried several important letters through the old city.",
        )

    def test_dialogue_merge_requires_opt_in_metadata_and_all_budgets(self):
        dialogue_metadata = {"source": "punctuation", "paragraph_count": 1}
        rows = [
            self.row(
                "The first speaker gives a long answer.",
                paragraph="yes",
                dialogue_flow=dialogue_metadata.copy(),
                speech_boundary_after="dialogue_turn",
            ),
            self.row(
                "The second speaker gives another answer.",
                paragraph="yes",
                dialogue_flow=dialogue_metadata.copy(),
                speech_boundary_after="paragraph",
            ),
        ]

        kept = append_short_sentences(
            rows, 200, dialogue_merge_allowed=False, audiobook_preparation=True
        )
        self.assertEqual(len(kept), 2)

        merged = append_short_sentences(
            rows,
            200,
            dialogue_merge_allowed=True,
            audiobook_preparation=True,
        )
        self.assertEqual(len(merged), 1)
        self.assertIn("\n\n", merged[0]["original_sentence"])
        self.assertEqual(merged[0]["dialogue_flow"]["paragraph_count"], 2)
        self.assertEqual(merged[0]["speech_boundary_after"], "paragraph")
        self.assertEqual(merged[0]["paragraph"], "yes")

        too_many_words = append_short_sentences(
            rows,
            200,
            max_segment_words=10,
            dialogue_merge_allowed=True,
            audiobook_preparation=True,
        )
        self.assertEqual(len(too_many_words), 2)

    def test_audiobook_split_prefers_clause_punctuation_and_balanced_whitespace(self):
        sentence = "a" * 49 + ";" + "b" * 49
        split_index = find_best_split_index(
            sentence, "en", 80, audiobook_preparation=True
        )
        self.assertEqual(split_index, 50)

        punctuation_before_nearby_space = "a" * 68 + "; " + "b" * 50
        self.assertEqual(
            find_best_split_index(
                punctuation_before_nearby_space,
                "en",
                80,
                audiobook_preparation=True,
            ),
            69,
        )

        whitespace_only = "alpha " * 14 + "omega"
        parts = split_long_sentences_2(
            self.row(whitespace_only, paragraph="yes"),
            40,
            "en",
            audiobook_preparation=True,
        )
        self.assertTrue(all(len(part["original_sentence"]) <= 40 for part in parts))
        self.assertTrue(all(len(part["original_sentence"]) >= 20 for part in parts))

    def test_oversized_sentence_splits_losslessly_and_terminal_flags_stay_final(self):
        sentence = (
            "The first clause is long enough to speak clearly, and the second clause "
            "continues the idea; the final clause closes it with care."
        )
        source = self.row(
            sentence,
            paragraph="yes",
            dialogue_flow={"source": "punctuation", "paragraph_count": 1},
            speech_boundary_after="paragraph",
        )

        parts = split_long_sentences_2(
            source, 48, "en", audiobook_preparation=True
        )

        self.assertGreater(len(parts), 2)
        self.assertTrue(all(0 < len(part["original_sentence"]) <= 48 for part in parts))
        self.assertEqual(
            " ".join(part["original_sentence"] for part in parts),
            " ".join(sentence.split()),
        )
        self.assertTrue(all(part["paragraph"] == "no" for part in parts[:-1]))
        self.assertTrue(all(part["sentence_continues_after"] for part in parts[:-1]))
        self.assertTrue(all("speech_boundary_after" not in part for part in parts[:-1]))
        self.assertTrue(all("dialogue_flow" not in part for part in parts[:-1]))
        self.assertEqual(parts[-1]["paragraph"], "yes")
        self.assertEqual(parts[-1]["speech_boundary_after"], "paragraph")
        self.assertEqual(parts[-1]["dialogue_flow"]["paragraph_count"], 1)

    def test_hard_character_fallback_is_limited_to_single_long_tokens(self):
        one_token = split_long_sentences_2(
            self.row("unbreakabletoken"),
            5,
            "en",
            audiobook_preparation=True,
        )
        self.assertEqual(
            [part["original_sentence"] for part in one_token],
            ["unbre", "akabl", "etoke", "n"],
        )

        with self.assertRaisesRegex(ValueError, "safe whitespace boundary"):
            split_long_sentences_2(
                self.row("unbreakabletoken followed by words"),
                5,
                "en",
                audiobook_preparation=True,
            )
        with self.assertRaisesRegex(ValueError, "CJK narration exceeds"):
            split_long_sentences_2(
                self.row("これは句読点のない文章です"),
                5,
                "ja",
                audiobook_preparation=True,
            )

    def test_numeric_commas_are_not_clause_boundaries_and_quotes_stay_with_punctuation(self):
        from pandrator.logic.text_preprocessor import (
            _extend_split_index_past_closing_punctuation,
            _is_numeric_comma_boundary,
        )

        self.assertTrue(_is_numeric_comma_boundary("1,234", 2, "comma"))
        self.assertEqual(
            _extend_split_index_past_closing_punctuation('“Stop!” next', 6), 7
        )


class TextPipelineCacheSeamTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.cache_path = Path(self.temporary.name) / "cache" / "text-pipeline.sqlite3"

    def _cache(self) -> TextPipelineCache:
        cache = TextPipelineCache(self.cache_path)
        self.addCleanup(cache.close)
        return cache

    @staticmethod
    def _split(text: str) -> list[str]:
        return [part for part in re.split(r"(?<=[.!?])\s+", text) if part]

    def test_records_are_equal_uncached_cold_and_warm(self):
        # The two libraries are stubbed at their own calls, so the cache
        # answers for them on the warm run and Pandrator's rules run as ever.
        normalizer = MagicMock()
        normalizer.normalize.side_effect = lambda core, **_kwargs: core.replace("3", "three")
        segmenter = MagicMock()
        segmenter.split.side_effect = lambda paragraph, **_options: self._split(paragraph)
        settings = {
            "language": "en",
            "max_sentence_length": 200,
            "enable_sentence_splitting": True,
            "enable_sentence_appending": False,
            "enable_nemo_normalization": True,
            "tts_service": "XTTS",
        }
        text = "The first sentence has 3 words. A second one.\n\nA new paragraph."

        with (
            patch("pandrator.logic.nemo_normalizer._cache_identity", return_value={"language": "en"}),
            patch("pandrator.logic.sentence_segmenter._cache_identity", return_value={"model": "stub"}),
            patch("pandrator.logic.nemo_normalizer._get_normalizer", return_value=normalizer),
            patch("pandrator.logic.sentence_segmenter._create_segmenter", return_value=segmenter),
            patch.object(sentence_segmenter, "_SEGMENTER", None),
            patch.object(sentence_segmenter, "_SEGMENTER_FAILED_AT", None),
        ):
            uncached = preprocess_text(text, settings)
            cold_cache = self._cache()
            with using(cold_cache):
                cold = preprocess_text(text, settings)
            cold_cache.close()
            library_calls = (normalizer.normalize.call_count, segmenter.split.call_count)
            warm_cache = self._cache()
            with using(warm_cache):
                warm = preprocess_text(text, settings)

        self.assertIn("three", repr(uncached))
        self.assertEqual(uncached, cold)
        self.assertEqual(uncached, warm)
        self.assertGreater(cold_cache.misses, 0)
        self.assertEqual(0, warm_cache.misses)
        self.assertEqual(
            library_calls, (normalizer.normalize.call_count, segmenter.split.call_count)
        )

    @patch("pandrator.logic.text_preprocessor.sentence_segmenter.is_available")
    @patch("pandrator.logic.text_preprocessor.sentence_segmenter.split_text")
    def test_dialogue_context_decides_the_chunking_before_the_model_is_asked(
        self, split_text, is_available
    ):
        split_text.side_effect = self._split
        settings = {
            "language": "en",
            "max_sentence_length": 200,
            "enable_sentence_splitting": True,
            "enable_sentence_appending": False,
            "enable_nemo_normalization": False,
            "tts_service": "XTTS",
            "audiobook_preparation": True,
            "audiobook_dialogue_flow": "auto",
        }
        text = "A sentence. " * 2000

        with using(self._cache()):
            records = preprocess_text(text, settings)

        is_available.assert_not_called()
        self.assertTrue(records)

    def test_active_is_none_after_using_exits_normally_or_by_an_exception(self):
        cache = self._cache()

        with using(cache):
            self.assertIs(cache, active())
        self.assertIsNone(active())

        with self.assertRaises(RuntimeError):
            with using(cache):
                raise RuntimeError("cancel")
        self.assertIsNone(active())




WRAPPED_PLAIN_TEXT = (
    "Chapter one begins here.\n\n"
    "It is a truth universally acknowledged, that a single man in\n"
    "possession of a good fortune, must be in want of a wife.\n\n"
    "She wrote _never_ again, and *such* a thing was not said.\n"
    "The price was $5\n"
    "million for the house.\n\n"
    "* * *\n\n"
    "The next scene opens quietly.\n"
)
# The same book as an author would type it: no hard wraps, no markup, one scene gap.
CLEAN_PLAIN_TEXT = (
    "Chapter one begins here.\n\n"
    "It is a truth universally acknowledged, that a single man in possession of a good fortune, "
    "must be in want of a wife.\n\n"
    "She wrote never again, and such a thing was not said. The price was $5 million for the house.\n\n\n\n"
    "The next scene opens quietly.\n"
)


def _prepared_sentences(text, *, nemo):
    settings = {
        "audiobook_preparation": True,
        "language": "en",
        "max_sentence_length": 200,
        "enable_sentence_splitting": True,
        "enable_sentence_appending": True,
        "enable_nemo_normalization": nemo,
        "source_file": "book.txt",
        "tts_service": "XTTS",
    }
    return [sentence["original_sentence"] for sentence in preprocess_text(text, settings)]


class PlainTextMarksWrappedLinesAndCapsTests(unittest.TestCase):
    def test_wrapped_text_with_marks_reads_as_the_clean_text_with_and_without_nemo(self):
        for nemo in (False, True):
            with self.subTest(nemo=nemo):
                wrapped = _prepared_sentences(WRAPPED_PLAIN_TEXT, nemo=nemo)
                self.assertEqual(wrapped, _prepared_sentences(CLEAN_PLAIN_TEXT, nemo=nemo))
                spoken = " ".join(wrapped)
                self.assertNotIn("underscore", spoken)
                self.assertNotIn("asterisk", spoken)

    def test_numbers_across_a_wrapped_line_are_read_whole(self):
        if importlib.util.find_spec("nemo_text_processing") is None:
            self.skipTest("NeMo text processing is not installed")
        self.assertIn("five million dollars", " ".join(_prepared_sentences(WRAPPED_PLAIN_TEXT, nemo=True)))

    def test_wrapped_chinese_lines_join_without_a_space(self):
        from pandrator.logic.text_preprocessor import _prepare_plain_text_marks

        self.assertEqual("这是北京。", _prepare_plain_text_marks("这是北\n京。"))
        self.assertEqual('He said "yes" and left.', _prepare_plain_text_marks('He said "yes"\nand left.'))

    def test_acronyms_keep_their_capitals_with_an_ending(self):
        from pandrator.logic.text_preprocessor import normalize_all_caps_words

        self.assertEqual("The USA'S position.", normalize_all_caps_words("The USA'S position."))

    def test_marks_that_are_not_emphasis_or_separators_stay(self):
        text = "Set snake_case_name to 2*3*4 and mark the note* here.\n\nPlain sentence."

        sentences = _prepared_sentences(text, nemo=False)

        self.assertEqual(
            sentences,
            ["Set snake_case_name to 2*3*4 and mark the note* here.", "Plain sentence."],
        )

    def test_separator_lines_of_dots_and_rules_are_scene_gaps(self):
        text = "First part ends.\n\n...\n\nSecond part starts.\n---\nThird part."

        sentences = _prepared_sentences(text, nemo=False)

        self.assertEqual(
            sentences,
            ["First part ends.", "Second part starts.", "Third part."],
        )

    def test_capitals_with_diacritics_are_recased_as_whole_words(self):
        cases = {
            "Sprawa ZAŁATWIONE SPRAWY NATO.": "Sprawa Załatwione Sprawy NATO.",
            "Eine ÜBERRASCHUNG für alle.": "Eine Überraschung für alle.",
            "Le roman L'ÉTRANGER est célèbre.": "Le roman L'Étranger est célèbre.",
            "Este CAPÍTULO trata de NATO.": "Este Capítulo trata de NATO.",
            "KAPITOLA ŘEKA": "Kapitola Řeka",
            "ЗАВЕРШЕНО": "ЗАВЕРШЕНО",
            "I DON'T know.": "I Don't know.",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(normalize_all_caps_words(source), expected)

    def test_korean_sentence_of_64_characters_splits_at_a_space_within_the_limit(self):
        korean = "가나다라마바사 " * 7 + "아자차카타파하거"
        self.assertEqual(len(korean), 64)

        parts = split_long_sentences_2(
            {
                "original_sentence": korean,
                "paragraph": "yes",
                "chapter": "no",
                "split_part": None,
                "sentence_continues_after": False,
            },
            63,
            "ko",
            audiobook_preparation=True,
        )

        self.assertGreaterEqual(len(parts), 2)
        self.assertTrue(all(len(part["original_sentence"]) <= 63 for part in parts))
        self.assertEqual(
            "".join(part["original_sentence"] for part in parts).replace(" ", ""),
            korean.replace(" ", ""),
        )

    def test_english_sentence_with_one_chinese_character_splits_at_a_space(self):
        english = "中 " + "quiet river runs past old houses " * 7 + "end."
        self.assertGreater(len(english), 200)

        parts = split_long_sentences_2(
            {
                "original_sentence": english,
                "paragraph": "yes",
                "chapter": "no",
                "split_part": None,
                "sentence_continues_after": False,
            },
            200,
            "en",
            audiobook_preparation=True,
        )

        self.assertTrue(all(len(part["original_sentence"]) <= 200 for part in parts))
        self.assertEqual(" ".join(part["original_sentence"] for part in parts).split(), english.split())

    def test_unspaced_cjk_refusal_quotes_the_first_80_characters(self):
        passage = "これは句読点のない文章です" * 8

        with self.assertRaises(ValueError) as raised:
            split_long_sentences_2(
                {
                    "original_sentence": passage,
                    "paragraph": "yes",
                    "chapter": "no",
                    "split_part": None,
                    "sentence_continues_after": False,
                },
                5,
                "ja",
                audiobook_preparation=True,
            )

        self.assertIn("CJK narration exceeds", str(raised.exception))
        self.assertIn(passage[:80], str(raised.exception))


def test_nested_and_double_emphasis_marks_are_removed():
    from pandrator.logic.text_preprocessor import _prepare_plain_text_marks

    text = "It was ***very*** cold and __dark__, _so_ **cold**; my_file_name and 2*3*4 stay."
    assert _prepare_plain_text_marks(text) == (
        "It was very cold and dark, so cold; my_file_name and 2*3*4 stay."
    )


if __name__ == "__main__":
    unittest.main()
