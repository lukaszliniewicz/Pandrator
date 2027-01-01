"""A family that speaks several languages keeps its preferred voice for each one."""

from __future__ import annotations

from pandrator.logic import preset_voice_metadata, tts_service_catalogue


def test_every_family_with_several_languages_keeps_them_on_the_built_catalogue() -> None:
    checked: list[tuple[str, str]] = []
    for service in tts_service_catalogue.get_service_configs({}):
        catalogues = service.get("voice_catalogues") or {}
        rows = {
            row.get("id"): row
            for row in service.get("model_catalog") or []
            if isinstance(row, dict)
        }
        defaults = service.get("default_voices_by_language") or {}
        for model, voices in catalogues.items():
            family = preset_voice_metadata._family(service, rows.get(model, {}))
            available = {str(voice).lower() for voice in voices}
            wanted = {
                language: voice
                for language, voice in preset_voice_metadata._preferred(family).items()
                if voice.lower() in available
            }
            if len(wanted) < 2:
                continue
            checked.append((service["id"], model))
            kept = defaults.get(model) or {}
            assert {language: str(kept.get(language, "")).lower() for language in wanted} == {
                language: voice.lower() for language, voice in wanted.items()
            }, (
                service["id"],
                model,
                family,
            )
    assert checked, "the built catalogue has no family with several languages"
