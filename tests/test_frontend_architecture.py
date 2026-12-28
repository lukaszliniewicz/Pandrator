import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB_SOURCE = ROOT / "web" / "src"
API_CORE = WEB_SOURCE / "lib" / "api.ts"
API_CLIENTS = (
    API_CORE,
    WEB_SOURCE / "lib" / "domain-api.ts",
    WEB_SOURCE / "lib" / "admin-api.ts",
    WEB_SOURCE / "lib" / "voice-library-api.ts",
)
SOURCE_SUFFIXES = {".svelte", ".ts"}


def frontend_sources():
    return sorted(
        path
        for path in WEB_SOURCE.rglob("*")
        if path.is_file() and path.suffix in SOURCE_SUFFIXES
    )


def source(path):
    return path.read_text(encoding="utf-8")


def nested_keys(value, key):
    found = []
    if isinstance(value, dict):
        if key in value:
            found.append(value[key])
        for child in value.values():
            found.extend(nested_keys(child, key))
    elif isinstance(value, list):
        for child in value:
            found.extend(nested_keys(child, key))
    return found


def test_browser_build_inputs_and_outputs_stay_lf_on_every_platform():
    # CI builds on Ubuntu, so it cannot see a Windows checkout producing different bundles.
    # Read the attributes Git resolves per file, so a later override or a nested
    # .gitattributes fails here too. A file Git leaves as -text keeps its LF index bytes.
    roots = ("web", "pandrator/web/static", "pandrator_manager/recovery_ui/static/model-groups.js")
    listing = subprocess.run(
        ["git", "ls-files", "--eol", "--", *roots],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    attributes = {}
    for line in listing.splitlines():
        info, path = line.split("\t", 1)
        attributes[path] = info.split("attr/", 1)[1].split()

    for root in roots:
        assert any(path == root or path.startswith(f"{root}/") for path in attributes), root
    not_lf = [
        path
        for path, attrs in attributes.items()
        if "eol=lf" not in attrs and "-text" not in attrs
    ]
    assert not_lf == []
    # A pre-.gitattributes Windows checkout can retain CRLF or mixed bytes
    # even when the index and resolved attribute correctly specify LF.
    bad_working_tree = [
        line.split("\t", 1)[1]
        for line in listing.splitlines()
        if re.search(r"(?:^|\s)w/(?:crlf|mixed)(?=\s|$)", line.split("\t", 1)[0])
    ]
    assert bad_working_tree == []


def test_api_core_is_the_only_direct_network_gateway():
    offenders = []
    for path in frontend_sources():
        if path == API_CORE:
            continue
        text = source(path)
        if re.search(r"\bfetch\s*\(", text) or "XMLHttpRequest" in text:
            offenders.append(path.relative_to(ROOT).as_posix())
    assert offenders == []
    # Safe-read recovery may have another call site in this same gateway.
    assert re.search(r"\bfetch\s*\(", source(API_CORE))


def test_api_core_assigns_idempotency_keys_to_mutations():
    core = source(API_CORE)
    assert "headers.has('Idempotency-Key')" in core
    assert "headers.set('Idempotency-Key', createId())" in core
    assert "globalThis.crypto.randomUUID()" in core
    # createId also names draft characters and explicit retries. The adapters
    # leave key creation to the core, and nothing calls randomUUID itself: a
    # browser that opens Pandrator over plain HTTP does not have it.
    assert all("createId(" not in source(path) for path in API_CLIENTS if path != API_CORE)
    offenders = [
        path.relative_to(ROOT).as_posix()
        for path in frontend_sources()
        if path != API_CORE and "randomUUID(" in source(path)
    ]
    assert offenders == []


def test_legacy_catch_all_api_client_cannot_return():
    call = re.compile(r"\bapi\s*(?:<[^>]+>)?\s*\(")
    offenders = [
        path.relative_to(ROOT).as_posix()
        for path in frontend_sources()
        if call.search(source(path))
    ]
    assert offenders == []
    assert not re.search(r"export async function api\b", source(API_CORE))


def uses_window_custom_events(text):
    # Native layout and lifecycle events implement popovers, identity refresh,
    # reset-link consumption and unsaved-draft protection; the bar for failed
    # actions listens for what nothing else caught. Custom application
    # invalidation events and dynamic event names remain forbidden.
    if re.search(r"\bnew\s+CustomEvent\s*\(|\bwindow\s*\.\s*dispatchEvent\s*\(", text):
        return True
    remaining = re.sub(
        r"window\s*\.\s*addEventListener\s*\(\s*(['\"])"
        r"(?:scroll|resize|focus|hashchange|beforeunload|unhandledrejection|vite:preloadError)\1",
        "",
        text,
    )
    return re.search(r"\bwindow\s*\.\s*addEventListener\s*\(", remaining) is not None


def test_window_event_rule_allows_native_layout_and_lifecycle_listeners():
    assert not uses_window_custom_events("window.addEventListener('scroll', hide, true)")
    assert not uses_window_custom_events('window.addEventListener("resize", hide)')
    assert not uses_window_custom_events("window . addEventListener ( 'resize', hide)")
    for event_name in ("focus", "hashchange", "beforeunload"):
        assert not uses_window_custom_events(
            f"window.addEventListener('{event_name}', nativeHandler)"
        )
    for text in (
        "window.addEventListener('session-changed', reload)",
        "window.addEventListener(eventName, reload)",
        "window.addEventListener('scroll-extra', reload)",
        "window.addEventListener('beforeunload-extra', reload)",
        "window . dispatchEvent (event)",
        "new CustomEvent ('session-changed')",
    ):
        assert uses_window_custom_events(text), text


def test_application_invalidation_does_not_use_window_custom_events():
    offenders = [
        path.relative_to(ROOT).as_posix()
        for path in frontend_sources()
        if uses_window_custom_events(source(path))
    ]
    assert offenders == []


def test_typed_client_paths_exist_in_openapi():
    document = json.loads((ROOT / "openapi.json").read_text(encoding="utf-8"))
    declared = set(document["paths"])
    literal_path = re.compile(r"""['"](/api/v1/[^'"]+)['"]""")
    requested = {
        match
        for client in API_CLIENTS
        for match in literal_path.findall(source(client))
    }
    assert requested
    assert requested - declared == set()


def test_openapi_templates_declare_path_parameters_without_nested_defs():
    document = json.loads((ROOT / "openapi.json").read_text(encoding="utf-8"))
    assert nested_keys(document, "$defs") == []
    for path, path_item in document["paths"].items():
        expected = set(re.findall(r"{([^}]+)}", path))
        for method, operation in path_item.items():
            if method not in {"get", "put", "post", "delete", "patch"}:
                continue
            inherited = path_item.get("parameters", [])
            parameters = inherited + operation.get("parameters", [])
            actual = {
                item["name"]
                for item in parameters
                if item.get("in") == "path" and item.get("required") is True
            }
            assert expected <= actual, f"{method.upper()} {path}"


def test_core_workflows_have_no_any_escape_hatches():
    core = (
        "lib/AddSourceDialog.svelte",
        "lib/GenerationWorkspace.svelte",
        "lib/GlobalSettingsPanel.svelte",
        "lib/NewSessionWizard.svelte",
        "lib/OutputSettingsPanel.svelte",
        "lib/SessionWorkspace.svelte",
        "lib/SettingsPanel.svelte",
        "lib/SubtitleReview.svelte",
        "lib/TextOptimizationReview.svelte",
        "lib/WorkflowCustomizer.svelte",
        "lib/admin-api.ts",
        "lib/api-models.ts",
        "lib/app-state.svelte.ts",
        "lib/domain-api.ts",
        "lib/generation-store.svelte.ts",
        "lib/session-store.svelte.ts",
        "lib/workflow-store.svelte.ts",
        "routes/sessions/[id]/+layout.svelte",
        "routes/sessions/[id]/+page.svelte",
    )
    escape = re.compile(
        r"\bas\s+any\b|:\s*any\b|<\s*any\s*>|\bany\[\]|"
        r"Record<[^>]*\bany\b"
    )
    offenders = [
        relative
        for relative in core
        if escape.search(source(WEB_SOURCE / relative))
    ]
    assert offenders == []


def test_large_coordinators_delegate_presentation_and_avoid_transport():
    session_workspace = source(WEB_SOURCE / "lib" / "SessionWorkspace.svelte")
    generation_workspace = source(WEB_SOURCE / "lib" / "GenerationWorkspace.svelte")
    for component in ("WorkflowStageCard", "WorkflowRunDialogs"):
        assert component in session_workspace
    for component in (
        "GenerationSegmentTable",
        "GenerationReadingView",
        "SpeechPlanReviewDialog",
    ):
        assert component in generation_workspace
    transport_import = re.compile(r"from\s+['\"](?:\$lib/|\./)api['\"]")
    assert not transport_import.search(session_workspace)
    assert not transport_import.search(generation_workspace)


def test_xtts_model_upload_is_exposed_by_source_and_compiled_shell():
    workspace = source(WEB_SOURCE / "lib" / "SessionWorkspace.svelte")
    settings = source(WEB_SOURCE / "lib" / "StageSettingsDialog.svelte")
    generation = source(WEB_SOURCE / "lib" / "GenerationStageSettings.svelte")
    api_client = source(WEB_SOURCE / "lib" / "domain-api.ts")
    static_root = ROOT / "pandrator" / "web" / "static"
    compiled = "\n".join(path.read_text(encoding="utf-8") for path in static_root.rglob("*.js"))

    assert "StageSettingsDialog" in workspace
    assert "GenerationStageSettings" in settings
    assert "XTTS model management" in generation
    assert "config.json" in generation
    assert "uploadXttsModel" in settings
    assert "/api/v1/services/tts/xtts/models" in api_client
    assert "/api/v1/services/tts/xtts/models" in compiled
    assert "XTTS model management" in compiled
    assert re.search(r"Upload and\s+select", compiled)
    assert "draft.ttsModel = uploaded.id" in settings
    assert "xtts_model: draft.ttsModel" in settings
