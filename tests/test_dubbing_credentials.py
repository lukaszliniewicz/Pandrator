import unittest

from pandrator.logic import llm_handler
from pandrator.logic.dubbing import credentials


class DubbingCredentialTests(unittest.TestCase):
    def _settings(self, **overrides):
        settings = {
            "correction_model": "anthropic/claude-sonnet-4-6",
            "translation_backend": "llm",
            "translation_model": "anthropic/claude-sonnet-4-6",
            "llm_provider_configs": llm_handler.get_provider_configs(None),
            "llm_default_model": "openai/gpt-5.4-mini",
        }
        settings.update(overrides)
        return settings

    def test_settings_use_deepl_accepts_current_and_legacy_state(self):
        self.assertTrue(credentials.settings_use_deepl(self._settings(translation_backend="deepl")))
        self.assertTrue(credentials.settings_use_deepl({"translation_provider": "DeepL"}))
        self.assertFalse(credentials.settings_use_deepl(self._settings()))



if __name__ == "__main__":
    unittest.main()
