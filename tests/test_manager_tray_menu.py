import unittest
from unittest import mock

from pandrator_manager.tray import TrayApplication
from pandrator_manager.tray.menu import build_engine_menu_snapshot


class FakeMenu:
    SEPARATOR = object()

    def __init__(self, *items):
        self._items = items

    @property
    def items(self):
        if len(self._items) == 1 and callable(self._items[0]):
            return tuple(self._items[0]())
        return self._items


class FakeMenuItem:
    def __init__(self, text, action=None, **options):
        self._text = text
        self.action = action
        self.submenu = action if isinstance(action, FakeMenu) else None
        self.options = options

    @property
    def text(self):
        if callable(self._text):
            return self._text(None)
        return self._text


def component(
    component_id="kokoro",
    *,
    label="Kokoro",
    state="present",
    service_id="tts.kokoro",
):
    return {
        "definition": {
            "id": component_id,
            "label": label,
            "service_key": service_id,
            "supported_actions": [
                "install",
                "remove",
                "start",
                "stop",
            ],
        },
        "inspection": {"state": state},
    }


def service(
    *,
    process=None,
    desired_running=False,
    health="stopped",
):
    return {
        "id": "tts.kokoro",
        "component_id": "kokoro",
        "desired_running": desired_running,
        "process": process,
        "health": {
            "state": health,
            "service_id": "tts.kokoro",
        },
    }


def mcp_service(
    *,
    process=None,
    desired_running=False,
    health="stopped",
):
    return {
        "id": "pandrator.mcp",
        "component_id": "pandrator",
        "desired_running": desired_running,
        "process": process,
        "health": {
            "state": health,
            "service_id": "pandrator.mcp",
        },
    }


class EngineMenuSnapshotTests(unittest.TestCase):
    def test_running_engine_is_counted_and_can_be_stopped(self):
        snapshot = build_engine_menu_snapshot(
            [component()],
            [
                service(
                    process={"pid": 8123},
                    desired_running=True,
                    health="healthy",
                )
            ],
        )

        self.assertEqual("1/1 engine running", snapshot.summary)
        self.assertEqual("Running", snapshot.items[0].state_label)
        self.assertEqual("stop", snapshot.items[0].action)
        self.assertEqual("Stop Kokoro", snapshot.items[0].action_label)
        self.assertTrue(snapshot.items[0].enabled)

    def test_pending_restart_can_be_cancelled_from_the_tray(self):
        snapshot = build_engine_menu_snapshot(
            [component()],
            [service(desired_running=True, health="unhealthy")],
        )

        self.assertEqual("Restarting", snapshot.items[0].state_label)
        self.assertEqual("stop", snapshot.items[0].action)
        self.assertFalse(snapshot.items[0].is_running)

    def test_stopped_engine_can_be_started(self):
        snapshot = build_engine_menu_snapshot(
            [component()],
            [service()],
        )

        self.assertEqual("Stopped", snapshot.items[0].state_label)
        self.assertEqual("start", snapshot.items[0].action)
        self.assertEqual("Start Kokoro", snapshot.items[0].action_label)

    def test_failed_engine_is_not_described_as_stopped(self):
        snapshot = build_engine_menu_snapshot(
            [component()],
            [service(desired_running=True, health="failed")],
        )

        self.assertEqual("Failed", snapshot.items[0].state_label)
        self.assertEqual("stop", snapshot.items[0].action)

    def test_busy_manager_disables_runtime_actions(self):
        snapshot = build_engine_menu_snapshot(
            [component()],
            [service()],
            busy=True,
        )

        self.assertTrue(snapshot.busy)
        self.assertFalse(snapshot.items[0].enabled)
        self.assertEqual("start", snapshot.items[0].action)

    def test_only_installed_optional_engines_are_listed_and_sorted(self):
        snapshot = build_engine_menu_snapshot(
            [
                component(
                    "xtts",
                    label="XTTS v2",
                    state="absent",
                    service_id="tts.xtts",
                ),
                component(
                    "silero",
                    label="Silero",
                    service_id="tts.silero",
                ),
                component(),
            ],
            [
                service(),
                {
                    **service(),
                    "id": "tts.silero",
                    "component_id": "silero",
                },
            ],
        )

        self.assertEqual(
            ["Kokoro", "Silero"],
            [item.label for item in snapshot.items],
        )

    def test_degraded_engine_prompts_for_repair_instead_of_start(self):
        snapshot = build_engine_menu_snapshot(
            [component(state="degraded")],
            [],
        )

        self.assertEqual("Needs repair", snapshot.items[0].state_label)
        self.assertIsNone(snapshot.items[0].action)
        self.assertFalse(snapshot.items[0].enabled)

    def test_stopped_mcp_can_be_started(self):
        snapshot = build_engine_menu_snapshot(
            [component()],
            [service(), mcp_service()],
        )

        self.assertTrue(snapshot.mcp.available)
        self.assertEqual("Stopped", snapshot.mcp.state_label)
        self.assertEqual("start", snapshot.mcp.action)
        self.assertEqual("Start MCP", snapshot.mcp.action_label)
        self.assertTrue(snapshot.mcp.enabled)

    def test_running_mcp_can_be_restarted(self):
        snapshot = build_engine_menu_snapshot(
            [component()],
            [
                service(),
                mcp_service(
                    process={"pid": 8456},
                    desired_running=True,
                    health="healthy",
                ),
            ],
        )

        self.assertEqual("Running", snapshot.mcp.state_label)
        self.assertEqual("restart", snapshot.mcp.action)
        self.assertEqual("Restart MCP", snapshot.mcp.action_label)

    def test_busy_manager_disables_mcp_action(self):
        snapshot = build_engine_menu_snapshot(
            [],
            [mcp_service()],
            busy=True,
        )

        self.assertEqual("start", snapshot.mcp.action)
        self.assertFalse(snapshot.mcp.enabled)


class TrayApplicationEngineTests(unittest.TestCase):
    def test_pystray_backend_uses_the_packaged_pandrator_mark(self):
        image = TrayApplication(mock.Mock())._image()

        self.assertEqual((64, 64), image.size)
        self.assertEqual(0, image.getpixel((0, 0))[3])

    def test_tray_reads_components_services_and_operation_state(self):
        client = mock.Mock()
        client.status.return_value = {"active_operation_id": None}
        client.components.return_value = [component()]
        client.services.return_value = [service()]
        application = TrayApplication(client)

        snapshot = application.engine_snapshot()

        self.assertEqual("0/1 engine running", snapshot.summary)
        self.assertEqual(
            "Pandrator Manager: 0/1 engine running",
            application._status_label(),
        )

    def test_the_menu_asks_for_components_in_short(self):
        client = mock.Mock()
        client.status.return_value = {"active_operation_id": None}
        client.components.return_value = [component()]
        client.services.return_value = [service()]

        TrayApplication(client).engine_snapshot()

        client.components.assert_called_once_with(summary=True)

    def test_the_menu_looks_again_as_soon_as_an_action_has_ended(self):
        import threading

        client = mock.Mock()
        client.status.return_value = {"active_operation_id": None}
        client.components.return_value = [component()]
        client.services.return_value = [service()]
        application = TrayApplication(client)
        heard = threading.Event()
        application.hears_actions(heard.set)

        application.start_pandrator()

        self.assertTrue(heard.wait(30))

    def test_tray_engine_action_uses_manager_runtime_api(self):
        import threading

        client = mock.Mock()
        client.status.return_value = {"active_operation_id": None}
        client.components.return_value = [component()]
        client.services.return_value = [service()]
        called = threading.Event()
        client.runtime.side_effect = lambda *_args, **_kwargs: called.set()
        application = TrayApplication(client)

        application.control_engine("tts.kokoro", "start")

        self.assertTrue(called.wait(30))
        client.runtime.assert_called_once_with(
            "start",
            ("tts.kokoro",),
            idempotency_key=mock.ANY,
        )

    def test_pystray_menu_exposes_engine_state_and_action(self):
        client = mock.Mock()
        client.status.return_value = {"active_operation_id": None}
        client.components.return_value = [component()]
        client.services.return_value = [service()]
        application = TrayApplication(client)
        application.engine_snapshot()

        fake_pystray = mock.Mock(Menu=FakeMenu, MenuItem=FakeMenuItem)
        with mock.patch.dict("sys.modules", {"pystray": fake_pystray}):
            top_level = application._pystray_menu_items()
            engine_group = next(
                item for item in top_level if getattr(item, "text", "").startswith("Speech engines")
            )
            engine = engine_group.submenu.items[0]

        self.assertEqual("Speech engines — 0/1 running", engine_group.text)
        self.assertEqual("Kokoro — Stopped", engine.text)
        self.assertEqual("Start Kokoro", engine.submenu.items[0].text)

    def test_pystray_menu_exposes_mcp_state_and_action(self):
        import threading

        client = mock.Mock()
        client.status.return_value = {"active_operation_id": None}
        client.components.return_value = [component()]
        client.services.return_value = [service(), mcp_service()]
        called = threading.Event()
        client.runtime.side_effect = lambda *_args, **_kwargs: called.set()
        application = TrayApplication(client)
        application.engine_snapshot()

        fake_pystray = mock.Mock(Menu=FakeMenu, MenuItem=FakeMenuItem)
        with mock.patch.dict("sys.modules", {"pystray": fake_pystray}):
            top_level = application._pystray_menu_items()
            mcp_group = next(
                item for item in top_level if getattr(item, "text", "").startswith("MCP server")
            )
            self.assertEqual("MCP server — Stopped", mcp_group.text)
            self.assertEqual("Start MCP", mcp_group.submenu.items[0].text)
            mcp_group.submenu.items[0].action()
        self.assertTrue(called.wait(30))
        client.runtime.assert_called_once_with(
            "start",
            ("pandrator.mcp",),
            idempotency_key=mock.ANY,
        )


if __name__ == "__main__":
    unittest.main()
