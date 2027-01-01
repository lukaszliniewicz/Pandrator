"""An open page hears what others change: which routes tell it, to whom, and from where on."""

from __future__ import annotations

import json
import re
from uuid import uuid4

import pytest
from flask import g

from pandrator.web.http.change_feed import ChangeFeed, StreamCursor
from pandrator.web.http.changed_data import CHANGED_DATA
from tests.test_route_access import World
from tests.test_route_access import world as world

PREFIX = "/api/v1"
CHANGING = {"POST", "PUT", "PATCH", "DELETE"}
# What the pages know: INVALIDATION_RESOURCES in web/src/lib/invalidation.ts.
KNOWN = {"jobs", "sessions", "workflow", "generation", "sources", "output", "voices"}

_SESSION = "/sessions/<session_id>"

#: Changing methods that leave nothing for an open page to read again, and why.
QUIET: dict[str, set[str]] = {
    "it starts or stops a job, which announces itself": {
        "POST /agent-runs/<run_id>/resume",
        "POST /artifacts/<artifact_id>/audio-preview",
        "POST /artifacts/<artifact_id>/video-preview",
        "POST /artifacts/<artifact_id>/waveform",
        "POST /generation-runs/<run_id>/repair-timing",
        "POST /jobs",
        "POST /jobs/<job_id>/cancel",
        "POST /projects/<project_id>/copy",
        "POST /running-work/continue",
        "POST /running-work/pause",
        "POST /rvc/convert",
        "POST /rvc/models",
        "POST /services/tts/<service_id>/preview",
        "POST /session-bundles/import",
        f"POST {_SESSION}/agent-runs",
        f"POST {_SESSION}/bundle",
        f"POST {_SESSION}/comparison-exports",
        f"POST {_SESSION}/generation-admissions",
        f"POST {_SESSION}/generation-runs",
        f"POST {_SESSION}/media-edit/propose",
        f"POST {_SESSION}/media-edit/render",
        f"POST {_SESSION}/output-assemblies",
        f"POST {_SESSION}/output-mix-preview",
        f"POST {_SESSION}/pdf/apply",
        f"POST {_SESSION}/performance-plans/<plan_id>/analyse",
        f"POST {_SESSION}/purge-admissions",
        f"POST {_SESSION}/purge-inspections",
        f"POST {_SESSION}/sound-plan/render",
        f"POST {_SESSION}/sound-plan/resolve",
        f"POST {_SESSION}/sources/align-subtitles",
        f"POST {_SESSION}/sources/url",
        f"POST {_SESSION}/stages/<stage_key>/run",
        f"POST {_SESSION}/subtitle-evidence",
        "POST /sounds/generate",
        "POST /transcriptions",
        "POST /transcriptions/<transcription_id>/cancel",
        "POST /transcriptions/<transcription_id>/start",
        "POST /translation-project-operations/<operation_id>/exports/bundle",
        "POST /voices/<voice_id>/providers/<service_id>",
        "DELETE /voices/<voice_id>/providers/<service_id>",
        "POST /voices/<voice_id>/samples/<sample_id>/transcribe",
        "POST /voices/design/google",
        "POST /work/<job_id>/cancel",
        "POST /workflow-plans/<plan_id>/execute",
    },
    "it only answers a question": {
        "POST /dispatch-batches/<batch_id>/split-boundaries",
        "POST /generation-runs/<run_id>/audio-version/undo-preview",
        "POST /projects/<project_id>/copy-preview",
        "POST /services/tts/discover",
        "POST /services/tts/discover/sample",
        f"POST {_SESSION}/audiobook-segmentation-preview",
        f"POST {_SESSION}/generation-recast/preview",
        f"POST {_SESSION}/generation-runs/preview",
        f"POST {_SESSION}/performance-plans/<plan_id>/preview",
        f"POST {_SESSION}/settings/resolve",
        f"POST {_SESSION}/sources/<artifact_id>/passages/preview",
        f"POST {_SESSION}/sources/change-preview",
        f"POST {_SESSION}/speech-plan/preview",
        f"POST {_SESSION}/speech-plan/selection-batch-preview",
        f"POST {_SESSION}/speech-plan/selection-context",
        f"POST {_SESSION}/speech-plan/selection-preview",
        f"POST {_SESSION}/subtitles/split-boundaries",
        f"POST {_SESSION}/transcription-readiness",
        f"POST {_SESSION}/workflow-plans",
        "POST /source-cleaning-dispatch-batches/<batch_id>/inspect",
        "POST /transcription-readiness",
        "POST /translation-project-operations/<operation_id>/retry-preview",
        "POST /translation-projects/<project_id>/operations/preview",
    },
    "an assistant takes work, keeps it or gives it back": {
        "POST /dispatch-batches/<batch_id>/release",
        "POST /dispatch-batches/<batch_id>/renew",
        "POST /dispatch-runs/<run_id>/claim",
        "POST /media-edit-dispatch-batches/<batch_id>/release",
        "POST /media-edit-dispatch-batches/<batch_id>/renew",
        "POST /media-edit-dispatch-runs/<run_id>/claim",
        f"POST {_SESSION}/performance-plans/<plan_id>/batches/<batch_id>/release",
        f"POST {_SESSION}/performance-plans/<plan_id>/batches/<batch_id>/renew",
        f"POST {_SESSION}/performance-plans/<plan_id>/claim",
        "POST /source-cleaning-dispatch-batches/<batch_id>/release",
        "POST /source-cleaning-dispatch-batches/<batch_id>/renew",
        "POST /source-cleaning-dispatch-runs/<run_id>/claim",
        "POST /speech-optimization-dispatch-batches/<batch_id>/release",
        "POST /speech-optimization-dispatch-batches/<batch_id>/renew",
        "POST /speech-optimization-dispatch-runs/<run_id>/claim",
    },
    "a file that is still arriving, or waits to be used": {
        "POST /uploads/init",
        "PUT /uploads/<upload_id>/chunks/<int:index>",
        "DELETE /uploads/<upload_id>",
        "PUT /transcriptions/<transcription_id>/chunks/<int:index>",
        "PUT /voices/reference-audio/import",
    },
    "accounts, sign-in and who may do what": {
        "POST /admin/installation/collaboration",
        "PUT /admin/public-sharing",
        "POST /admin/users",
        "PATCH /admin/users/<user_id>",
        "POST /admin/users/<user_id>/password-reset",
        "POST /admin/users/<user_id>/sign-out",
        "POST /admin/workspace-recovery/<workspace_id>/manager",
        "POST /auth/automation-clients",
        "DELETE /auth/automation-clients/<client_id>",
        "POST /auth/automation/authorize",
        "POST /auth/automation/token",
        "POST /auth/bootstrap",
        "POST /auth/login",
        "POST /auth/logout",
        "POST /auth/manager-bootstrap",
        "POST /auth/manager-browser-bootstrap",
        "POST /auth/password",
        "POST /auth/password-reset",
        "POST /auth/password-reset/check",
        "POST /auth/tokens",
        "DELETE /auth/tokens/<token_id>",
        "POST /projects/<project_id>/viewers/<user_id>/revoke",
        "POST /projects/<project_id>/links",
        "POST /project-links/<link_id>/revoke",
        "POST /link-submissions/<submission_id>/reject",
        "POST /public-links/<link_id>/logout",
        "POST /public-links/<link_id>/redeem",
        "POST /public-links/<link_id>/submissions",
        "POST /workspace-invitations/<invitation_id>/accept",
        "POST /workspace-invitations/<invitation_id>/decline",
        "POST /workspaces",
        "PATCH /workspaces/<workspace_id>",
        "POST /workspaces/<workspace_id>/archive",
        "POST /workspaces/<workspace_id>/invitations",
        "DELETE /workspaces/<workspace_id>/invitations/<invitation_id>",
        "POST /workspaces/<workspace_id>/leave",
        "DELETE /workspaces/<workspace_id>/members/<user_id>",
        "PATCH /workspaces/<workspace_id>/members/<user_id>",
        "POST /workspaces/<workspace_id>/restore",
    },
    "the page that shows it reads it when it is opened": {
        "PUT /automation/local-paths",
        "PUT /credentials/<credential_id>",
        "POST /library-copies/backup",
        "POST /library-copies/look",
        "DELETE /library-copies/replaced/<name>",
        "POST /library-copies/restore",
        "POST /library-copies/stop",
        "PUT /library-file",
        "POST /manager/operations",
        "POST /manager/operations/<operation_id>/cancel",
        "POST /manager/plans",
        "POST /manager/releases/plans",
        "POST /manager/runtime/<action>",
        "POST /pronunciations",
        "PATCH /pronunciations/<entry_id>",
        "DELETE /pronunciations/<entry_id>",
        "POST /providers",
        "PATCH /providers/<provider_id>",
        "DELETE /providers/<provider_id>",
        "POST /providers/<provider_id>/models",
        "PATCH /providers/<provider_id>/models/<model_record_id>",
        "DELETE /providers/<provider_id>/models/<model_record_id>",
        "POST /providers/<provider_id>/models/refresh",
        "POST /providers/<provider_id>/test",
        "POST /services/tts/<service_id>/refresh",
        "POST /services/tts/refresh",
        "PATCH /session-trash-policy",
        f"POST {_SESSION}/reindex",
        "PATCH /sounds/<item_id>",
        "DELETE /sounds/candidates/<candidate_id>",
        "POST /sounds/import",
        "PUT /sounds/import",
        "POST /sounds/save",
        "DELETE /transcriptions/<transcription_id>",
    },
}


def test_every_changing_route_tells_the_pages_or_says_why_not(world: World) -> None:
    routes = {
        f"{method} {rule.rule.removeprefix(PREFIX)}"
        for rule in world.app.url_map.iter_rules()
        if rule.rule.startswith(PREFIX + "/")
        for method in (rule.methods or set()) & CHANGING
    }
    quiet = [route for listed in QUIET.values() for route in listed]
    decided = [*CHANGED_DATA, *quiet]
    assert sorted(routes - set(decided)) == [], (
        "Name what the route changes in pandrator/web/http/changed_data.py, "
        "or put it into QUIET with the reason."
    )
    assert sorted(set(decided) - routes) == [], "These routes are gone."
    assert len(decided) == len(set(decided)), "A route is in both lists."
    assert {entity for entities in CHANGED_DATA.values() for entity in entities} <= KNOWN


class Page:
    """A browser tab or an assistant, with the cursor it has heard up to."""

    def __init__(self, world: World, who: str) -> None:
        self.person = world.people[who]
        self.cursor = ""
        self.text = ""
        self.listen(None)

    def listen(self, cursor: str | None = "") -> list[dict]:
        """The changes that the next answer of the stream tells."""
        after = self.cursor if cursor == "" else cursor
        address = f"{PREFIX}/events" + (f"?after={after}" if after is not None else "")
        answer = self.person.client.get(address, headers=self.person.headers)
        assert answer.status_code == 200, answer.get_json()
        self.text = answer.get_data(as_text=True)
        self.cursor = re.findall(r"^id: (.+)$", self.text, re.M)[-1]
        return [
            json.loads(data)
            for data in re.findall(r"^event: data\.changed\ndata: (.+)$", self.text, re.M)
        ]


def _settings(world: World, who: str, value: dict, *, tab: str | None = None, key: str = "") -> int:
    """Change a setting of the project, as a save on the page and one over MCP both do."""
    person = world.people[who]
    address = f"{PREFIX}{_SESSION}/settings/text".replace("<session_id>", world.ids["session_id"])
    stored = person.client.get(address, headers=person.headers).get_json()
    answer = person.client.patch(
        address,
        json={"value": value},
        headers={
            **person.headers,
            "If-Match": f'"{stored["revision"]}"',
            "Idempotency-Key": key or f"feed-{uuid4()}",
            **({"X-Pandrator-Tab": tab} if tab else {}),
        },
    )
    assert answer.status_code == 200, answer.get_json()
    return stored["revision"]


def test_a_change_reaches_those_who_may_read_the_project(world: World) -> None:
    everybody = ("owner", "member", "viewer", "guest", "stranger", "former", "limited")
    pages = {who: Page(world, who) for who in everybody}
    # What an assistant does over MCP is the same request with a token.
    _settings(world, "automation", {"max_sentence_length": 211})
    told = {who: page.listen() for who, page in pages.items()}
    change = {
        "session_id": world.ids["session_id"],
        "changed_entities": ["workflow"],
        "from": None,
    }
    assert {who for who, changes in told.items() if changes} == {
        "owner",
        "member",
        "viewer",
        "guest",
    }
    assert all(changes == [change] for changes in told.values() if changes)
    assert all(page.listen() == [] for page in pages.values())


def test_a_folder_is_told_to_everybody_in_its_workspace(world: World) -> None:
    pages = {who: Page(world, who) for who in ("owner", "member", "viewer", "guest", "stranger")}
    made = world.people["owner"].call(
        "POST",
        f"{PREFIX}/project-folders?workspace_id={world.ids['workspace_id']}",
        body={"name": f"Folder {uuid4()}"},
    )
    assert made.status_code == 201, made.get_json()
    told = {who: page.listen() for who, page in pages.items()}
    # A guest acts for the owner of the link, but does not hear about the owner's work.
    assert told["viewer"] == told["guest"] == told["stranger"] == []
    change = {"session_id": None, "changed_entities": ["sessions"], "from": None}
    assert told["owner"] == told["member"] == [change]


def test_the_workspace_of_one_request_is_not_taken_for_that_of_the_next(world: World) -> None:
    owner = world.people["owner"]
    # One context around both, as a request that makes another one has it.
    with owner.client.application.app_context():
        for body, address in (
            (
                {"name": f"Folder {uuid4()}"},
                f"{PREFIX}/project-folders?workspace_id={world.ids['workspace_id']}",
            ),
            ({"name": f"Voice {uuid4()}", "language": "en"}, f"{PREFIX}/voices"),
        ):
            made = owner.call("POST", address, body=body)
            assert made.status_code in {200, 201}, made.get_json()
            assert not g.get("changed_workspace_id")


def test_a_deleted_project_goes_from_the_lists_of_the_others(world: World) -> None:
    owner = world.people["owner"]
    made = owner.call(
        "POST",
        f"{PREFIX}/sessions",
        body={"name": f"Gone {uuid4()}", "workspace_id": world.ids["workspace_id"]},
    ).get_json()
    address = f"{PREFIX}/sessions/{made['id']}"
    trashed = owner.client.delete(
        address,
        headers={
            **owner.headers,
            "If-Match": f'"{made["revision"]}"',
            "Idempotency-Key": f"feed-{uuid4()}",
        },
    )
    assert trashed.status_code < 300, trashed.get_json()
    preview = owner.client.get(f"{address}/purge-preview", headers=owner.headers).get_json()
    pages = {who: Page(world, who) for who in ("member", "viewer", "guest")}
    purged = owner.call(
        "POST",
        f"{address}/purge",
        body={
            "expected_revision": preview["revision"],
            "impact_token": preview["impact_token"],
        },
    )
    assert purged.status_code == 200, purged.get_json()
    told = {who: page.listen() for who, page in pages.items()}
    assert told["viewer"] == told["guest"] == []
    assert told["member"] == [{"session_id": None, "changed_entities": ["sessions"], "from": None}]


def test_a_new_project_appears_for_the_others_of_its_workspace(world: World) -> None:
    pages = {who: Page(world, who) for who in ("member", "viewer")}
    made = world.people["owner"].call(
        "POST",
        f"{PREFIX}/sessions",
        body={
            "name": f"New {uuid4()}",
            "workflow_kind": "audiobook",
            "source_language": "en",
            "workspace_id": world.ids["workspace_id"],
        },
    )
    assert made.status_code == 201, made.get_json()
    assert [change["session_id"] for change in pages["member"].listen()] == [made.get_json()["id"]]
    assert pages["viewer"].listen() == []


def test_a_project_made_while_the_answer_is_put_together_is_told_in_the_next(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = Page(world, "member")
    bounds = world.services.work.event_bounds_in_session
    made = []

    def create_meanwhile(session):
        monkeypatch.undo()
        name = f"Meanwhile {uuid4()}"
        body = {"name": name, "workspace_id": world.ids["workspace_id"]}
        made.append(world.people["owner"].call("POST", f"{PREFIX}/sessions", body=body))
        return bounds(session)

    monkeypatch.setattr(world.services.work, "event_bounds_in_session", create_meanwhile)
    # The database of this answer does not have the project yet.
    assert page.listen() == []
    assert made[0].status_code == 201, made[0].get_json()
    assert [change["session_id"] for change in page.listen()] == [made[0].get_json()["id"]]


def test_a_tab_is_named_and_the_changes_of_one_project_are_joined(world: World) -> None:
    page = Page(world, "owner")
    _settings(world, "owner", {"max_sentence_length": 212}, tab="tab-a")
    assert [change["from"] for change in page.listen()] == ["tab-a"]
    _settings(world, "owner", {"max_sentence_length": 213}, tab="tab-a")
    renamed = world.people["owner"].call(
        "PATCH",
        f"{PREFIX}/sessions/{world.ids['session_id']}",
        body={"name": f"Renamed {uuid4()}"},
        headers={"If-Match": f'"{_revision(world)}"', "X-Pandrator-Tab": "tab-b"},
    )
    assert renamed.status_code == 200, renamed.get_json()
    # Two tabs wrote: each has to read what the other one did.
    assert page.listen() == [
        {
            "session_id": world.ids["session_id"],
            "changed_entities": ["sessions", "workflow"],
            "from": None,
        }
    ]
    _settings(world, "owner", {"max_sentence_length": 214}, tab="no tab <script>")
    assert [change["from"] for change in page.listen()] == [None]


def _revision(world: World) -> int:
    return world.services.sessions.get(world.ids["session_id"]).revision


def test_refused_repeated_and_quiet_requests_tell_nothing(world: World) -> None:
    key = f"feed-{uuid4()}"
    revision = _settings(world, "owner", {"max_sentence_length": 215}, key=key)
    owner = world.people["owner"]
    address = f"{PREFIX}/sessions/{world.ids['session_id']}/settings/text"
    page = Page(world, "owner")
    # The same request again gets the answer that is kept, whatever it says of itself.
    again = owner.client.patch(
        address,
        json={"value": {"max_sentence_length": 215}},
        headers={**owner.headers, "If-Match": f'"{revision}"', "Idempotency-Key": key},
    )
    assert again.status_code == 200, again.get_json()
    refused = owner.call(
        "PATCH", address, body={"value": {}}, headers={"If-Match": f'"{revision}"'}
    )
    assert refused.status_code == 409, refused.get_json()
    resolved = owner.call("POST", f"{address.removesuffix('/text')}/resolve", body={})
    assert resolved.status_code == 200, resolved.get_json()
    assert page.listen() == []
    assert "retry: 2000\n" in page.text


def test_a_page_that_missed_changes_reads_everything_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = Page(world, "owner")
    # A page of an earlier version knows the number of a job event only.
    plain = page.cursor.split(".")[0]
    assert page.listen(plain) == []
    assert "stream.reset" not in page.text
    _settings(world, "owner", {"max_sentence_length": 216})
    assert len(page.listen()) == 1

    before = page.cursor
    event, _name, number = before.split(".")
    for cursor, reason in (
        (f"{event}.another.{number}", "server_restarted"),
        (f"{event}.{world.services.changes.name}.{int(number) + 1}", "cursor_expired"),
        ("NaN", "invalid_cursor"),
        ("1.2", "invalid_cursor"),
    ):
        assert page.listen(cursor) == []
        assert f'"reason": "{reason}"' in page.text
        assert page.cursor == before
    # Only so many changes are kept.
    monkeypatch.setattr(world.services.changes, "_changes", type(world.services.changes._changes)())
    assert page.listen() == [] and "stream.reset" not in page.text
    page.listen(f"{event}.{world.services.changes.name}.{int(number) - 1}")
    assert '"reason": "cursor_expired"' in page.text


def test_the_snapshot_gives_the_first_cursor(world: World) -> None:
    owner = world.people["owner"]
    snapshot = owner.client.get(
        f"{PREFIX}/events/snapshot?view=compact", headers=owner.headers
    ).get_json()
    # A page from before an update reads the plain number and goes on with it.
    assert snapshot["event_cursor"].split(".")[0] == str(snapshot["cursor"])
    page = Page(world, "owner")
    _settings(world, "owner", {"max_sentence_length": 217})
    assert len(page.listen(snapshot["event_cursor"])) == 1


def test_the_list_keeps_the_latest_changes() -> None:
    feed = ChangeFeed(kept=3)
    for index in range(5):
        feed.add(session_id=str(index), user_id="someone", entities=("workflow",))
    kept = feed.after(2)
    assert kept is not None and [change.session_id for change in kept] == ["2", "3", "4"]
    assert feed.after(5) == []
    assert feed.after(1) is None
    assert feed.after(6) is None


@pytest.mark.parametrize(
    ("text", "cursor"),
    [
        ("7", StreamCursor(7)),
        ("-3", StreamCursor(0)),
        ("7.name.9", StreamCursor(7, "name", 9)),
        ("7..9", None),
        ("7.name", None),
        ("7.name.x", None),
        ("", None),
    ],
)
def test_cursors_are_read_as_they_are_written(text: str, cursor: StreamCursor | None) -> None:
    assert StreamCursor.parse(text) == cursor
    if cursor is not None and cursor.feed:
        assert str(cursor) == text
