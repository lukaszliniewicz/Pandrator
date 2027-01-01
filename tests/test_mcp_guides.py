"""The guides, the skill and the prompts name what the server really offers.

Assistants act on these texts: a tool or an argument that does not exist costs them a failed
call. The tools' own schemas are the measure, so a renamed tool or a changed choice fails here.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import pytest

from pandrator.web.settings.settings_policy import BUILTIN_DEFAULTS
from pandrator_mcp.context import build_runtime
from pandrator_mcp.guide_registry import GuideRegistry, normalize_guide_topic
from pandrator_mcp.renamed_tools import RENAMED
from pandrator_mcp.schemas.guidance import GUIDE_TOPICS
from pandrator_mcp.server import build_server
from pandrator_mcp.settings import McpSettings
from pandrator_mcp.toolsets import TOOLSETS, WORK

PACKAGE = Path(__file__).resolve().parents[1] / "pandrator_mcp"
GUIDES = PACKAGE / "guides"
SKILL = PACKAGE / "skills" / "pandrator-workflows"

# Characters for each token, measured on these texts.
CHARACTERS_PER_TOKEN = 4.3
LARGEST_PATH = 300
LARGEST_TOGETHER = 18_500
# A little above what each guide has. A guide that needs more should lose something else first.
LARGEST = {
    "artifacts-and-revisions": 900,
    "audiobooks": 2_000,
    "collaboration": 1_350,
    "durable-work": 1_600,
    "generation-controls": 1_650,
    "manager-and-recovery": 700,
    "multivoice-audiobooks": 850,
    "overview": 950,
    "providers-and-voices": 1_000,
    "remote-targets": 900,
    "security-boundaries": 750,
    "sounds": 950,
    "subtitles": 1_550,
    "voice-casting": 1_150,
    "voiceover-and-dubbing": 1_900,
    "workflows": 1_250,
}
PATHS = ("audiobooks", "subtitles", "voiceover-and-dubbing")

_TOOL = re.compile(r"\bpandrator_[a-z0-9_]+\b")
_NOT_TOOLS = {"pandrator_mcp", "pandrator_features"}
_CALL = re.compile(r"\b(pandrator_[a-z0-9_]+)\(([^()]*(?:\([^()]*\)[^()]*)*)\)")
_VALUE = re.compile(r"""\b([a-z][a-z0-9_]*)=("[^"]*"|true|false|null|-?\d+(?:\.\d+)?)""")

ENTRIES = {entry.topic: entry for entry in GuideRegistry().list()}
TEXTS = {
    topic: (GUIDES / entry.file).read_text(encoding="utf-8") for topic, entry in ENTRIES.items()
}


def _tokens(text: str) -> int:
    return round(len(text) / CHARACTERS_PER_TOKEN)


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Any:
    missing = tmp_path_factory.mktemp("guides") / "missing-target.json"
    return build_server(
        build_runtime(McpSettings(target_name="unconfigured", configuration_path=missing))
    )


@pytest.fixture(scope="module")
def tools(server: Any) -> dict[str, dict[str, Any]]:
    from mcp import Client

    async def registered() -> dict[str, dict[str, Any]]:
        async with Client(server, raise_exceptions=True) as client:
            listed = (await client.list_tools()).tools
        return {tool.name: tool.model_dump(mode="json", by_alias=True) for tool in listed}

    return {name: tool["inputSchema"] for name, tool in asyncio.run(registered()).items()}


@pytest.fixture(scope="module")
def prompts(server: Any) -> dict[str, str]:
    from mcp import Client

    async def rendered() -> dict[str, str]:
        found = {}
        async with Client(server, raise_exceptions=True) as client:
            for prompt in (await client.list_prompts()).prompts:
                arguments = {item.name: "words" for item in prompt.arguments or []}
                kinds = [{}]
                if "kind" in arguments:
                    kinds = [
                        {"kind": kind}
                        for kind in (
                            "subtitle_correction",
                            "subtitle_translation",
                            "source_cleanup",
                            "speech_optimization",
                        )
                    ]
                for kind in kinds:
                    answer = await client.get_prompt(prompt.name, {**arguments, **kind})
                    name = " ".join((prompt.name, *kind.values()))
                    found[name] = "\n".join(message.content.text for message in answer.messages)
        return found

    return asyncio.run(rendered())


@pytest.fixture(scope="module")
def pages(prompts: dict[str, str]) -> dict[str, str]:
    """Everything an assistant is given to read, by the name to look it up under."""

    return {
        **{f"guide {topic}": text for topic, text in TEXTS.items()},
        **{
            str(path.relative_to(PACKAGE)): path.read_text(encoding="utf-8")
            for path in (*sorted(SKILL.rglob("*.md")), PACKAGE / "README.md")
        },
        **{f"prompt {name}": text for name, text in prompts.items()},
        "index.json": (GUIDES / "index.json").read_text(encoding="utf-8"),
    }


def _named(text: str) -> set[str]:
    return set(_TOOL.findall(text)) - _NOT_TOOLS


def _arguments(schema: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Each argument a tool takes, those inside its objects too, with its descriptions."""

    found: dict[str, list[dict[str, Any]]] = {}
    definitions = schema.get("$defs") or {}
    seen: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            reference = str(node.get("$ref") or "").rsplit("/", 1)[-1]
            if reference and reference not in seen:
                seen.add(reference)
                walk(definitions.get(reference))
            for name, value in (node.get("properties") or {}).items():
                found.setdefault(name, []).append(value)
                walk(value)
            for key in ("items", "anyOf", "oneOf", "allOf", "additionalProperties", "prefixItems"):
                walk(node.get(key))

    walk(schema)
    return found


def _accepts(description: dict[str, Any], written: str) -> bool:
    """Whether a value written in a guide can stand for an argument with this description."""

    value = json.loads(written)
    branches = description.get("anyOf") or description.get("oneOf")
    if branches:
        return any(_accepts(branch, written) for branch in branches)
    if "const" in description:
        return description["const"] == value
    if "enum" in description:
        return value in description["enum"]
    kinds = description.get("type")
    if kinds is None:
        return True
    names = {
        str: {"string"},
        bool: {"boolean"},
        int: {"integer", "number"},
        float: {"number"},
        type(None): {"null"},
    }[type(value)]
    if not names & ({kinds} if isinstance(kinds, str) else set(kinds)):
        return False
    if isinstance(value, bool) or not isinstance(value, int | float):
        return True
    return description.get("minimum", value) <= value <= description.get("maximum", value)


def _split(arguments: str) -> list[str]:
    """The arguments of a written call, at commas outside brackets and quotation marks."""

    parts, depth, quoted, start = [], 0, False, 0
    for position, letter in enumerate(arguments):
        if letter == '"':
            quoted = not quoted
        elif not quoted and letter in "[{(":
            depth += 1
        elif not quoted and letter in "]})":
            depth -= 1
        elif letter == "," and not quoted and not depth:
            parts.append(arguments[start:position])
            start = position + 1
    return [part.strip() for part in (*parts, arguments[start:]) if part.strip()]


def _path(topic: str) -> str:
    """The numbered way at the head of a guide."""

    text = TEXTS[topic]
    start = text.index("\n## ") + 1
    return text[start : text.index("\n## ", start)]


def test_every_tool_that_is_named_is_registered(tools: dict, pages: dict[str, str]) -> None:
    unknown = {name: sorted(_named(text) - set(tools)) for name, text in pages.items()}
    assert not {name: found for name, found in unknown.items() if found}
    renamed = {name: sorted(_named(text) & set(RENAMED)) for name, text in pages.items()}
    assert not {name: found for name, found in renamed.items() if found}


def test_written_calls_use_arguments_the_tool_takes(tools: dict, pages: dict[str, str]) -> None:
    wrong = []
    for page, text in pages.items():
        for tool, inside in _CALL.findall(" ".join(text.split())):
            properties = tools.get(tool, {}).get("properties") or {}
            for argument in _split(inside):
                name, _, written = argument.partition("=")
                if name not in properties:
                    wrong.append(f"{page}: {tool} has no argument {name!r}")
                elif _VALUE.fullmatch(argument) and not _accepts(properties[name], written):
                    wrong.append(f"{page}: {tool} does not take {argument}")
    assert not wrong, "\n".join(wrong)


def test_written_values_are_valid_for_a_tool_of_the_page(tools: dict, pages: dict) -> None:
    """A value beside a tool, such as `mode="passive"`, is one that a tool named there takes."""

    settings = {
        name: value for section in BUILTIN_DEFAULTS.values() for name, value in section.items()
    }
    wrong = []
    for page, text in pages.items():
        taken: dict[str, list[dict[str, Any]]] = {}
        # A guide names the tool it means. The other pages speak of several at once.
        for tool in _named(text) & set(tools) if page.startswith("guide ") else tools:
            for name, descriptions in _arguments(tools[tool]).items():
                taken.setdefault(name, []).extend(descriptions)
        # Markup and shell lines have attributes of their own.
        prose = re.sub(r"```.*?```|<[^<>\n]*>", "", text, flags=re.DOTALL)
        for name, written in _VALUE.findall(" ".join(prose.split())):
            if name in taken and any(_accepts(item, written) for item in taken[name]):
                continue
            if name in settings and isinstance(json.loads(written), type(settings[name])):
                continue
            wrong.append(f"{page}: nothing named there takes {name}={written}")
    assert not wrong, "\n".join(wrong)


@pytest.mark.parametrize("topic", PATHS)
def test_the_way_to_the_file_names_every_needed_argument(tools: dict, topic: str) -> None:
    path = _path(topic)
    calls = _CALL.findall(" ".join(path.split()))
    assert calls[0][0] == "pandrator_create_session"
    assert calls[-1][0] == "pandrator_download_artifact"
    assert "`idempotency_key`" in path
    for tool, inside in calls:
        given = {argument.partition("=")[0] for argument in _split(inside)}
        needed = set(tools[tool].get("required") or ()) - {"idempotency_key"}
        assert needed <= given, f"{topic}: {tool} also needs {sorted(needed - given)}"
    steps = re.findall(r"^(\d+)\. ", path, flags=re.MULTILINE)
    assert steps == [str(number) for number in range(1, len(steps) + 1)]
    assert _tokens(path) <= LARGEST_PATH


def test_every_tool_for_a_book_a_film_or_subtitles_is_explained() -> None:
    explained = set().union(*(_named(text) for text in TEXTS.values()))
    wanted = {f"pandrator_{tool}" for name in WORK for tool in _short_names(name)}
    # The tool that reads the guides needs no guide.
    assert not sorted(wanted - explained - {"pandrator_explain_system"})


def _short_names(toolset: str) -> set[str]:
    return {name.removeprefix("pandrator_") for name in TOOLSETS[toolset].tools}


@pytest.mark.parametrize("topic", GUIDE_TOPICS)
def test_the_index_says_what_a_guide_is_for(topic: str) -> None:
    entry = ENTRIES[topic]
    assert len(entry.summary) >= 80
    assert entry.summary.rstrip(".").lower() != entry.title.lower()
    assert TEXTS[topic].startswith(f"# {entry.title}\n")
    unused = set(entry.related_tools) - _named(TEXTS[topic])
    assert not unused, f"{topic} lists tools it does not explain: {sorted(unused)}"


def test_the_overview_leads_to_every_topic() -> None:
    named = set(re.findall(r"`([a-z-]+)`", TEXTS["overview"]))
    assert set(GUIDE_TOPICS) - named <= {"overview", "security-boundaries"}


def test_guides_send_the_reader_to_topics_that_exist(pages: dict[str, str]) -> None:
    for page, text in pages.items():
        for topic in re.findall(r'explain_system\(topic="([^"]+)"', text):
            assert topic in GUIDE_TOPICS, f"{page}: {topic}"
        for heading in re.findall(r'"([A-Z][^"\n]+)" in `[a-z-]+`', " ".join(text.split())):
            assert any(f"# {heading}\n" in guide for guide in TEXTS.values()), f"{page}: {heading}"


def test_topics_the_server_names_first_are_found(server: Any) -> None:
    named = re.search(r"topics ([a-z, -]+)\.", str(server.instructions))
    assert named
    for topic in named.group(1).split(", "):
        assert normalize_guide_topic(topic) in GUIDE_TOPICS, topic
    assert normalize_guide_topic("sound effects") == "sounds"
    assert normalize_guide_topic("threat-model") == "security-boundaries"


def test_guides_stay_short() -> None:
    sizes = {topic: _tokens(text) for topic, text in TEXTS.items()}
    assert set(LARGEST) == set(sizes)
    assert not {topic: size for topic, size in sizes.items() if size > LARGEST[topic]}
    assert sum(sizes.values()) <= LARGEST_TOGETHER


def test_the_structured_answer_is_recommended_in_one_place(pages: dict[str, str]) -> None:
    """It hides the data from a client that shows only the text, so its condition goes with it."""

    read = {page: text for page, text in pages.items() if page != "README.md"}
    assert [page for page, text in read.items() if "structuredContent" in text] == [
        "guide overview"
    ]
    assert not [page for page, text in read.items() if 'response_mode="structured"' in text]


def test_texts_for_assistants_use_no_em_dash(pages: dict[str, str]) -> None:
    assert not [page for page, text in pages.items() if "\u2014" in text and page != "README.md"]
