"""The two promises of the left-out list, held against many ways of cleaning.

Every word of the source is in the cleaned text or once in the list, and putting
an entry back changes nothing but its own place.
"""

from __future__ import annotations

import json
import random
import re
from dataclasses import replace

import pytest

from pandrator.logic.source_cleaning import (
    LeftOut,
    SourceBlock,
    SourceDocument,
    apply_cleaning_operations,
    build_cleaned_epub_source_document,
)
from pandrator.logic.source_cleaning.deterministic import extract_clean_epub_with_left_out
from pandrator.logic.source_cleaning.deterministic.parser import unpack_epub_structure
from pandrator.logic.source_cleaning.left_out import before_blocks, finalize_left_out
from pandrator.logic.source_cleaning.pdf_text_adapter import build_source_document_from_text
from pandrator.web.sources.source_left_out import insert_passages
from tests.left_out_assertions import (
    WORD_RE,
    assert_before_matches_cleaned_text,
    assert_each_goes_back_to_its_own_place,
    assert_words_accounted_for,
)
from tests.test_source_cleaning_keeps_text import write_book


def tag(number: int) -> str:
    """Letters that make a word one of its kind; digits would be a word of their own."""
    return f"{chr(97 + number // 26)}{chr(97 + number % 26)}q"


ONE_OF_A_KIND = re.compile(r"[A-Z]\w+q\b")


def random_document(rng: random.Random) -> SourceDocument:
    """A few blocks as a book gives them: repeated lines, numbers, joined pages."""
    blocks: list[SourceBlock] = []
    for number in range(1, rng.randint(2, 10)):
        t = tag(number)
        text = rng.choice(
            [
                f"First{t} second{t} third{t} fourth{t}.",
                f"Echo{t} echo{t} echo{t} stay{t}.",
                "Echo.",
                "The running head",
                str(number),
                f"He paid {number * 100} dollars{t}.",
                "* * *",
                "",
            ]
        )
        attributes = {}
        earlier = [block for block in blocks[-2:] if block.text]
        if earlier and text and rng.random() < 0.35:
            before = rng.choice(earlier)
            kind = rng.choice(["", "layout_"])
            mode = rng.choice(["space", "keep_hyphen", "remove_hyphen"])
            if mode != "space":
                before.text += f" left{t}-"
                text = f"right{t} {text}"
            attributes = {
                f"{kind}continuation_from_block_id": before.block_id,
                f"{kind}continuation_join": mode,
            }
        blocks.append(
            SourceBlock(
                f"b{number}", text, number, number, page=number // 3 + 1, attributes=attributes
            )
        )
    return SourceDocument("pdf_structured", "book.pdf", "book.pdf", blocks=blocks)


def random_operations(
    rng: random.Random, document: SourceDocument, *, joining: bool = True
) -> list[dict]:
    """What a model may propose; without ``joining`` each block stays on its own."""
    blocks = document.blocks
    operations: list[dict] = []

    def shortened(targets: list[SourceBlock], fresh: str) -> str:
        # A model does not see what was deleted before.
        gone = apply_cleaning_operations(
            document, operations, trusted_operations=99
        ).deleted_block_ids
        words = " ".join(block.text for block in targets if block.block_id not in gone).split()
        kept = [word for word in words if rng.random() < rng.choice([0.5, 0.9, 1])]
        if rng.random() < 0.3:
            kept.insert(rng.randint(0, len(kept)), fresh)
        if len(kept) > 1 and rng.random() < 0.3:
            kept[rng.randrange(len(kept) - 1)] += "\n\n"
        return " ".join(kept)

    for _operation in range(rng.randint(1, 5) if blocks else 0):
        first = rng.randrange(len(blocks))
        targets = blocks[first : first + rng.randint(1, 4)]
        target = targets[0]
        reason = rng.choice(["page number", "footnote", "a shorter wording", ""])
        kind = rng.choice(
            [
                "delete_blocks",
                "delete_range",
                "delete_by_selector",
                "mark_chapter",
                "unmark_chapter",
            ]
            + ["replace_block"]
            + ["replace_range", "replace_range", "merge"] * joining
        )
        if kind == "delete_blocks":
            chosen = rng.sample(blocks, rng.randint(1, min(3, len(blocks))))
            operation = {"block_ids": [block.block_id for block in chosen]}
        elif kind == "delete_by_selector":
            operation = {
                "selector": {"text_regex": rng.choice(["^Echo\\.$", "^The running", "^\\d+$"])}
            }
        elif kind in {"mark_chapter", "unmark_chapter"}:
            operation = {"block_id": target.block_id}
            if kind == "mark_chapter" and rng.random() < 0.6:
                operation["title"] = shortened([target], "title")
        elif kind == "replace_block":
            operation = {
                "block_id": target.block_id,
                "replacement": shortened([target], "fresh"),
            }
        elif kind == "merge":
            # A broken paragraph is mended in its first line, the rest is deleted.
            merged = " ".join(block.text for block in targets)
            operations.append(
                {"op": "replace_block", "block_id": target.block_id, "replacement": merged}
            )
            kind = "delete_blocks"
            operation = {"block_ids": [block.block_id for block in targets[1:]]}
        else:
            operation = {"start_line": target.line_start, "end_line": targets[-1].line_end}
            if kind == "replace_range":
                operation["replacement"] = shortened(targets, "fresh")
        operations.append({"op": kind, "reason": reason, **operation})
    return operations


def halves_apart(text: str) -> str:
    """A word joined over a page break, as its two halves stand in the source."""
    return re.sub(r"(left\w\wq)(right\w\wq)", r"\1 \2", text)


@pytest.mark.parametrize("seed", range(20))
def test_any_operations_keep_both_promises(seed):
    rng = random.Random(seed)
    for _case in range(100):
        document = random_document(rng)
        operations = random_operations(rng, document)
        result = apply_cleaning_operations(document, operations, trusted_operations=99)
        source = document.plain_text()
        cleaned = halves_apart(result.cleaned_text)
        left_out = [
            replace(entry, text=halves_apart(entry.text), before=halves_apart(entry.before))
            for entry in result.left_out
        ]
        try:
            assert_words_accounted_for(source, cleaned, left_out)
            assert_before_matches_cleaned_text(cleaned, left_out)
            assert_each_goes_back_to_its_own_place(source, cleaned, left_out, seed=seed)
        except AssertionError as error:
            raise AssertionError(f"{document.plain_lines()}\n{operations}\n{result}") from error


def in_order(text: str) -> list[str]:
    """The words of the source in their order, without those a model made up."""
    return [word for word in WORD_RE.findall(text) if word not in {"fresh", "title", "Chapter"}]


@pytest.mark.parametrize("seed", range(10))
def test_with_everything_put_back_the_source_is_whole_again(seed):
    """What the extraction left out finds its place after a model has cleaned the text."""
    rng = random.Random(seed)
    for _case in range(100):
        paragraphs = [
            rng.choice(
                [
                    f"One{tag(n)} two{tag(n)} three{tag(n)}.",
                    f"A long line that ends here{tag(n)}\nand goes on below it{tag(n)}.",
                    f"[[Chapter]]CHAPTER {n}\nThe Pool of Tears, in which Alice{tag(n)} swims a while.",
                    "Echo.",
                    "* * *",
                ]
            )
            for n in range(1, rng.randint(2, 8))
        ]
        text = "\n\n".join(paragraphs)
        early = sorted(
            (rng.randint(0, len(paragraphs)) for _entry in range(rng.randint(0, 4))),
        )
        entries = finalize_left_out(
            [
                LeftOut(
                    rng.choice(
                        [f"Omitted{tag(n)}.", f"Omitted{tag(n)}.\n\nMore{tag(n)}.", "Echo."]
                    ),
                    "publishing_details",
                    "",
                    before_index=index,
                )
                for n, index in enumerate(early)
            ],
            text,
        )
        source = insert_passages(text, entries)[0]
        document = build_source_document_from_text(text, filename="book.epub")
        document.left_out = before_blocks(entries, text, document.blocks)
        # Between two paragraphs made into one there is no place left.
        operations = random_operations(rng, document, joining=False)
        document = SourceDocument.from_dict(json.loads(json.dumps(document.to_dict())))
        result = apply_cleaning_operations(document, operations, trusted_operations=99)
        try:
            assert_words_accounted_for(source, result.cleaned_text, result.left_out)
            assert_before_matches_cleaned_text(result.cleaned_text, result.left_out)
            whole = assert_each_goes_back_to_its_own_place(
                source, result.cleaned_text, result.left_out, seed=seed
            )
            assert in_order(whole) == in_order(source)
        except AssertionError as error:
            raise AssertionError(f"{text!r}\n{entries}\n{operations}\n{result}") from error


def random_book(rng: random.Random):
    """The files of an EPUB, its contents, and the notes that two markers lead to."""
    twice: list[str] = []
    notes: dict[str, str] = {}
    endnotes: list[str] = []
    contents: list[tuple[str, str]] = []
    chapters: list[tuple[str, str]] = []
    number = 0

    def marker(name: str, href: str) -> str:
        sign = rng.choice([str(number), "a", "*", f"[{number}]"])
        return f'<a epub:type="noteref" id="r{name}" href="{href}#{name}">{sign}</a>'

    def note(name: str, back: str) -> str:
        label = rng.choice(
            [f"{number}. ", "1914. ", "[a] ", f'<a href="{back}#r{name}">{number}</a> ', ""]
        )
        body = rng.choice(
            [
                f"This{tag(number)} means{tag(number)} that she had never gone home at all.",
                f"This{tag(number)} means{tag(number)} what it says.</p><p>And more was told later.",
                f"Smith{tag(number)}, J. (1998), The Old Harbour, London: Faber, p. 12.",
            ]
        )
        ending = rng.choice(["", "", f' <a epub:type="backlink" href="{back}#r{name}">Back</a>'])
        notes[name] = f"<p>{label}{body}{ending}</p>"
        return notes[name]

    for chapter in range(1, rng.randint(2, 5)):
        href = f"c{chapter}.xhtml"
        title = f"Chapter {chapter}"
        body = rng.choice(
            [f'<h1 id="t">{title}</h1>', f'<h1 id="t">{title}: Water{tag(chapter)}</h1>', ""]
        )
        for _paragraph in range(rng.randint(1, 5)):
            number += 1
            name = f"fn{number}"
            opening = 'class="chapter" id="t"' if not body else ""
            kind = rng.choice(
                ["plain", "plain", "aside", "heading", "endnote", "legal", "echo", "twice"]
            )
            line = f"Line{tag(number)} of the story was long enough to be read aloud"
            if kind == "aside":
                body += f"<p {opening}>{line}.{marker(name, '')}</p>"
                body += f'<aside epub:type="footnote" id="{name}">{note(name, href)}</aside>'
            elif kind == "heading":
                body += f"<p {opening}>{line}.{marker(name, '')}</p>"
                body += (
                    f'<div epub:type="footnote" id="{name}"><h4>Notes</h4>{note(name, href)}</div>'
                )
            elif kind in {"endnote", "twice"}:
                markers = f"{marker(name, 'footnotes.xhtml')} " * (1 + (kind == "twice"))
                body += f"<p {opening}>{line}.{markers}</p>"
                endnotes.append(f'<div id="{name}">{note(name, href)}</div>')
                twice += [notes[name]] * (kind == "twice")
            elif kind == "legal":
                body += f"<p>Copyright 19{number:02} by Example{tag(number)} Press. All rights reserved.</p>"
            elif kind == "echo":
                body += "<p>Echo, said the mountain, and the valley kept quiet for once.</p>"
            else:
                body += f"<p {opening}>{line}.</p>"
        chapters.append((href, body))
        contents.append((f"{href}#t", title))
    if rng.random() < 0.5:
        endnotes.append("<p>An unread remark that no marker leads to.</p>")
    links = "".join(f'<p><a href="{href}">{title}</a></p>' for href, title in contents)
    legal = "<h1>A Book</h1><p>Copyright 1901 by Example Press. All rights reserved.</p>"
    documents = [
        ("title.xhtml", legal),
        ("toc.xhtml", f"<h1>Contents</h1>{links}"),
        *chapters,
        ("footnotes.xhtml", f"<h1>Notes</h1>{''.join(endnotes)}"),
    ]
    if rng.random() < 0.3:
        documents.insert(2, documents.pop())
    return documents, contents, twice


@pytest.mark.parametrize("seed", range(12))
def test_an_epub_keeps_both_promises_by_rules_and_after_a_model(seed, tmp_path):
    rng = random.Random(seed)
    for case in range(12):
        documents, contents, twice = random_book(rng)
        ncx = contents if rng.random() < 0.6 else []
        path = write_book(tmp_path / f"{case}.epub", documents, ncx=ncx)
        settings = {"remove_footnotes": rng.random() < 0.5, "filter_citations": rng.random() < 0.5}
        cleaned, left_out = extract_clean_epub_with_left_out(str(path), **settings)
        source = "\n\n".join(
            block["text"]
            for document in unpack_epub_structure(str(path))["parsed_documents"].values()
            for block in document["blocks"]
        )
        # Titles from the contents, and a kept note that is read at both its markers.
        added = [title for _href, title in contents]
        added += [note for note in twice if cleaned.count(ONE_OF_A_KIND.search(note)[0]) > 1]
        rules = {
            "named_rules": ("footnote_marker",),
            "added": re.sub("<.*?>", " ", " ".join(added)),
        }
        operations: list[dict] = []
        try:
            assert_words_accounted_for(source, cleaned, left_out, **rules)
            assert_before_matches_cleaned_text(cleaned, left_out)
            assert_each_goes_back_to_its_own_place(source, cleaned, left_out, seed=seed, **rules)

            document = build_cleaned_epub_source_document(str(path), cleaned)
            document.left_out = before_blocks(left_out, cleaned, document.blocks)
            operations = random_operations(rng, document)
            result = apply_cleaning_operations(document, operations, trusted_operations=99)
            cleaned, left_out = result.cleaned_text, result.left_out
            assert_words_accounted_for(source, cleaned, left_out, **rules)
            assert_before_matches_cleaned_text(cleaned, left_out)
            assert_each_goes_back_to_its_own_place(source, cleaned, left_out, seed=seed, **rules)
        except AssertionError as error:
            raise AssertionError(
                f"{documents}\n{settings}\n{operations}\n{left_out}\n{cleaned!r}"
            ) from error
