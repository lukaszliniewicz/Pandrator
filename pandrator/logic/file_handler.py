import subprocess


def extract_text_from_epub(
    epub_path: str, remove_footnotes: bool = False, filter_citations: bool = True, *,
    epub_table_mode: str = "headers", epub_image_mode: str = "descriptions",
) -> str:
    """Extracts and combines text from all documents in an EPUB file using robust heuristics."""
    from .source_cleaning.deterministic import extract_epub_with_diagnostics

    return extract_epub_with_diagnostics(
        epub_path,
        remove_footnotes=remove_footnotes,
        filter_citations=filter_citations,
        epub_table_mode=epub_table_mode,
        epub_image_mode=epub_image_mode,
    ).require_text()

def convert_doc_to_text(doc_path: str, output_txt_path: str) -> bool:
    """Converts a document (e.g., .docx, .mobi) to a text file using ebook-convert."""
    def run_ebook_convert(command):
        try:
            subprocess.run(
                command,
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            return True
        except (subprocess.CalledProcessError, FileNotFoundError):
            return False

    return run_ebook_convert(["ebook-convert", doc_path, output_txt_path])
