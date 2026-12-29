"""The narrated text of an EPUB, for tests that do not ask what was left out."""

from pandrator.logic.source_cleaning.deterministic import extract_clean_epub_with_left_out


def extract_clean_epub(epub_path: str, *args, **kwargs) -> str:
    return extract_clean_epub_with_left_out(epub_path, *args, **kwargs)[0]
