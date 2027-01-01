"""Native Linux StatusNotifierItem and DBusMenu tray implementation."""

# Wire aliases evaluate to dbus-next signatures at runtime; annotations must
# remain eager so the protocol decorators see those strings.

import asyncio
import contextlib
import logging
import os
from collections.abc import Callable, Mapping
from typing import Protocol, cast

from dbus_next.aio.message_bus import MessageBus
from dbus_next.constants import (
    BusType,
    MessageType,
    PropertyAccess,
    RequestNameReply,
)
from dbus_next.message import Message
from dbus_next.service import ServiceInterface, dbus_property, method
from dbus_next.signature import Variant
from PIL import Image

from .icon import load_tray_icon
from .menu import EngineMenuSnapshot, unavailable_engine_snapshot
from .wire_types import (
    DBusBool,
    DBusGroupProperties,
    DBusIconPixmaps,
    DBusInt32,
    DBusInt32Array,
    DBusItemsUpdate,
    DBusLayoutUpdate,
    DBusMenuEvents,
    DBusMenuLayout,
    DBusObjectPath,
    DBusShowGroups,
    DBusString,
    DBusStringArray,
    DBusToolTip,
    DBusUInt32,
    DBusVariant,
    signal,
)


class _StatusNotifierWatcher(Protocol):
    async def call_register_status_notifier_item(self, service_name: str) -> None: ...


class StatusNotifierUnavailable(RuntimeError):
    """The desktop does not provide a usable StatusNotifier host."""


_WATCHER_NAME = "org.kde.StatusNotifierWatcher"
# How often the menu looks at the engines while nobody uses it.
_ENGINE_REFRESH_SECONDS = 10.0
_WATCHER_PATH = "/StatusNotifierWatcher"
_WATCHER_INTERFACE = "org.kde.StatusNotifierWatcher"


async def _watcher_owner(bus: MessageBus) -> str | None:
    reply = await bus.call(
        Message(
            destination="org.freedesktop.DBus",
            path="/org/freedesktop/DBus",
            interface="org.freedesktop.DBus",
            member="GetNameOwner",
            signature="s",
            body=[_WATCHER_NAME],
        )
    )
    if reply is None or reply.message_type == MessageType.ERROR:
        return None
    return str(reply.body[0]) if reply.body else None


async def _register_with_watcher(bus: MessageBus, service_name: str) -> None:
    introspection = await bus.introspect(_WATCHER_NAME, _WATCHER_PATH)
    watcher = bus.get_proxy_object(
        _WATCHER_NAME,
        _WATCHER_PATH,
        introspection,
    ).get_interface(_WATCHER_INTERFACE)
    await cast(_StatusNotifierWatcher, watcher).call_register_status_notifier_item(service_name)


async def _watch_status_notifier_watcher(
    bus: MessageBus,
    service_name: str,
    watcher_event: asyncio.Event,
    quit_event: asyncio.Event,
    registered: asyncio.Event,
) -> None:
    registered_owner: str | None = None
    last_error: str | None = None
    while not quit_event.is_set():
        watcher_event.clear()
        try:
            owner = await _watcher_owner(bus)
        except Exception:
            owner = None
        if owner is not None and owner != registered_owner:
            try:
                await _register_with_watcher(bus, service_name)
            except Exception as error:
                message = str(error)
                if message != last_error:
                    logging.warning(
                        "Could not register the tray icon with the desktop tray host: %s",
                        message,
                    )
                last_error = message
            else:
                registered_owner = owner
                last_error = None
                registered.set()
        elif owner is None:
            registered_owner = None
        try:
            await asyncio.wait_for(watcher_event.wait(), timeout=1.0)
        except TimeoutError:
            pass


def _argb_bytes(image: Image.Image) -> bytes:
    rgba = image.tobytes()
    argb = bytearray(len(rgba))
    for offset in range(0, len(rgba), 4):
        red, green, blue, alpha = rgba[offset : offset + 4]
        argb[offset : offset + 4] = bytes((alpha, red, green, blue))
    return bytes(argb)


def _icon_pixmaps():
    logo = load_tray_icon()
    pixmaps = []
    for size in (32, 64):
        image = logo.resize((size, size), Image.Resampling.LANCZOS)
        pixmaps.append([size, size, _argb_bytes(image)])
    return pixmaps


class _ActionDispatcher:
    def __init__(
        self,
        actions: Mapping[str, Callable[[], None]],
        quit_event: asyncio.Event,
        engine_action: Callable[[str, str], None] | None = None,
    ):
        self.actions = dict(actions)
        self.quit_event = quit_event
        self.engine_action = engine_action
        self._tasks: set[asyncio.Task] = set()

    async def _invoke(self, action: str | tuple[str, str]) -> None:
        try:
            if isinstance(action, tuple):
                if self.engine_action is not None:
                    await asyncio.to_thread(
                        self.engine_action,
                        action[0],
                        action[1],
                    )
            else:
                await asyncio.to_thread(self.actions[action])
        except Exception as error:
            logging.warning("Desktop tray action %s failed: %s", action, error)

    def dispatch(self, action: str | tuple[str, str]) -> None:
        if action == "quit":
            self.quit_event.set()
            return
        if (isinstance(action, tuple) and self.engine_action is not None) or action in self.actions:
            task = asyncio.create_task(self._invoke(action))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)


class StatusNotifierItem(ServiceInterface):
    def __init__(self, dispatcher: _ActionDispatcher):
        super().__init__("org.kde.StatusNotifierItem")
        self.dispatcher = dispatcher
        self.pixmaps = _icon_pixmaps()
        self.tooltip_description = "Open Pandrator or installation and recovery."

    def update_engine_snapshot(
        self,
        snapshot: EngineMenuSnapshot,
        *,
        emit: bool = True,
    ) -> None:
        description = snapshot.summary
        if description == self.tooltip_description:
            return
        self.tooltip_description = description
        if emit:
            self.NewToolTip()

    @dbus_property(access=PropertyAccess.READ)
    def Category(self) -> DBusString:
        return "ApplicationStatus"

    @dbus_property(access=PropertyAccess.READ)
    def Id(self) -> DBusString:
        return "Pandrator"

    @dbus_property(access=PropertyAccess.READ)
    def Title(self) -> DBusString:
        return "Pandrator Manager"

    @dbus_property(access=PropertyAccess.READ)
    def Status(self) -> DBusString:
        return "Active"

    @dbus_property(access=PropertyAccess.READ)
    def WindowId(self) -> DBusUInt32:
        return 0

    @dbus_property(access=PropertyAccess.READ)
    def IconName(self) -> DBusString:
        return ""

    @dbus_property(access=PropertyAccess.READ)
    def IconPixmap(self) -> DBusIconPixmaps:
        return self.pixmaps

    @dbus_property(access=PropertyAccess.READ)
    def OverlayIconName(self) -> DBusString:
        return ""

    @dbus_property(access=PropertyAccess.READ)
    def OverlayIconPixmap(self) -> DBusIconPixmaps:
        return []

    @dbus_property(access=PropertyAccess.READ)
    def AttentionIconName(self) -> DBusString:
        return ""

    @dbus_property(access=PropertyAccess.READ)
    def AttentionIconPixmap(self) -> DBusIconPixmaps:
        return []

    @dbus_property(access=PropertyAccess.READ)
    def AttentionMovieName(self) -> DBusString:
        return ""

    @dbus_property(access=PropertyAccess.READ)
    def ToolTip(self) -> DBusToolTip:
        return [
            "",
            self.pixmaps,
            "Pandrator Manager",
            self.tooltip_description,
        ]

    @dbus_property(access=PropertyAccess.READ)
    def ItemIsMenu(self) -> DBusBool:
        return False

    @dbus_property(access=PropertyAccess.READ)
    def Menu(self) -> DBusObjectPath:
        return "/MenuBar"

    @method()
    def ContextMenu(self, _x: DBusInt32, _y: DBusInt32):
        return None

    @method()
    def Activate(self, _x: DBusInt32, _y: DBusInt32):
        self.dispatcher.dispatch("open_pandrator")

    @method()
    def SecondaryActivate(self, _x: DBusInt32, _y: DBusInt32):
        self.dispatcher.dispatch("open_recovery")

    @method()
    def Scroll(self, _delta: DBusInt32, _orientation: DBusString):
        return None

    @signal()
    def NewTitle(self):
        return None

    @signal()
    def NewIcon(self):
        return None

    @signal()
    def NewAttentionIcon(self):
        return None

    @signal()
    def NewOverlayIcon(self):
        return None

    @signal()
    def NewToolTip(self):
        return None

    @signal()
    def NewStatus(self, status) -> DBusString:
        return status


class DBusMenu(ServiceInterface):
    _BASE_ITEMS = {
        0: {},
        1: {"label": "Open Pandrator"},
        2: {"label": "Open setup / recovery"},
        3: {"type": "separator"},
        4: {"label": "Start Pandrator"},
        5: {"label": "Stop Pandrator"},
        6: {"type": "separator"},
        7: {
            "label": "MCP server",
            "children-display": "submenu",
        },
        8: {
            "label": "Speech engines",
            "children-display": "submenu",
        },
        9: {"type": "separator"},
        10: {"label": "Quit tray"},
    }
    _BASE_ACTIONS = {
        1: "open_pandrator",
        2: "open_recovery",
        4: "start_pandrator",
        5: "stop_pandrator",
        10: "quit",
    }

    def __init__(
        self,
        dispatcher: _ActionDispatcher,
        snapshot: EngineMenuSnapshot | None = None,
    ):
        super().__init__("com.canonical.dbusmenu")
        self.dispatcher = dispatcher
        self.revision = 1
        self._snapshot = snapshot or EngineMenuSnapshot()
        self._items: dict[int, dict[str, str | bool]] = {}
        self._actions: dict[int, str | tuple[str, str]] = {}
        self._children: dict[int, list[int]] = {}
        self._rebuild()

    def _rebuild(self) -> None:
        self._items = {
            item_id: dict(properties) for item_id, properties in self._BASE_ITEMS.items()
        }
        self._actions = dict(self._BASE_ACTIONS)
        self._children = {
            0: list(range(1, 11)),
            7: [],
            8: [],
        }

        mcp = self._snapshot.mcp
        self._items[7]["label"] = f"MCP server — {mcp.state_label}"
        self._items[90] = {
            "label": mcp.action_label,
            "enabled": mcp.enabled,
        }
        self._children[7].append(90)
        if mcp.action is not None:
            self._actions[90] = (mcp.service_id, mcp.action)

        if not self._snapshot.available:
            self._items[100] = {
                "label": (self._snapshot.message or "Engine status unavailable"),
                "enabled": False,
            }
            self._children[8].append(100)
            return
        if not self._snapshot.items:
            self._items[100] = {
                "label": "No optional engines installed",
                "enabled": False,
            }
            self._children[8].append(100)
            return

        next_id = 100
        for engine in self._snapshot.items:
            parent_id = next_id
            action_id = next_id + 1
            next_id += 2
            self._items[parent_id] = {
                "label": f"{engine.label} — {engine.state_label}",
                "children-display": "submenu",
            }
            self._children[8].append(parent_id)
            self._children[parent_id] = [action_id]
            self._items[action_id] = {
                "label": engine.action_label,
                "enabled": engine.enabled,
            }
            if engine.action is not None:
                self._actions[action_id] = (
                    engine.service_id,
                    engine.action,
                )

    def update_engine_snapshot(
        self,
        snapshot: EngineMenuSnapshot,
        *,
        emit: bool = True,
    ) -> bool:
        if snapshot == self._snapshot:
            return False
        self._snapshot = snapshot
        self._rebuild()
        self.revision += 1
        if emit:
            self.LayoutUpdated(self.revision, 0)
        return True

    @dbus_property(access=PropertyAccess.READ)
    def Version(self) -> DBusUInt32:
        return 3

    @dbus_property(access=PropertyAccess.READ)
    def Status(self) -> DBusString:
        return "normal"

    @dbus_property(access=PropertyAccess.READ)
    def TextDirection(self) -> DBusString:
        return "ltr"

    @dbus_property(access=PropertyAccess.READ)
    def IconThemePath(self) -> DBusStringArray:
        return []

    def _properties(self, item_id: int, names: list[str]):
        raw = self._items.get(item_id, {})
        selected = raw if not names else {key: value for key, value in raw.items() if key in names}
        properties = {}
        for key, value in selected.items():
            signature = "b" if isinstance(value, bool) else "s"
            properties[key] = Variant(signature, value)
        if (
            item_id not in {0, 3, 6, 9}
            and "enabled" not in raw
            and (not names or "enabled" in names)
        ):
            properties["enabled"] = Variant("b", True)
        return properties

    def _layout(self, item_id: int, depth: int, names: list[str]):
        children = []
        if item_id in self._children and depth != 0:
            child_depth = depth - 1 if depth > 0 else depth
            children = [
                Variant(
                    "(ia{sv}av)",
                    self._layout(child_id, child_depth, names),
                )
                for child_id in self._children[item_id]
            ]
        return [item_id, self._properties(item_id, names), children]

    @method()
    def GetLayout(
        self,
        parent_id: DBusInt32,
        recursion_depth: DBusInt32,
        property_names: DBusStringArray,
    ) -> DBusMenuLayout:
        return [
            self.revision,
            self._layout(parent_id, recursion_depth, property_names),
        ]

    @method()
    def GetGroupProperties(
        self,
        item_ids: DBusInt32Array,
        property_names: DBusStringArray,
    ) -> DBusGroupProperties:
        selected = item_ids or list(self._items)
        return [
            [item_id, self._properties(item_id, property_names)]
            for item_id in selected
            if item_id in self._items
        ]

    @method()
    def GetProperty(self, item_id: DBusInt32, name: DBusString) -> DBusVariant:
        return self._properties(item_id, [name]).get(name, Variant("s", ""))

    @method()
    def Event(
        self,
        item_id: DBusInt32,
        event_id: DBusString,
        _data: DBusVariant,
        _timestamp: DBusUInt32,
    ):
        enabled = self._items.get(item_id, {}).get("enabled", True)
        if event_id == "clicked" and item_id in self._actions and enabled:
            self.dispatcher.dispatch(self._actions[item_id])

    @method()
    def EventGroup(self, events: DBusMenuEvents) -> DBusInt32Array:
        invalid = []
        for item_id, event_id, _data, _timestamp in events:
            action = self._actions.get(item_id)
            enabled = self._items.get(item_id, {}).get(
                "enabled",
                True,
            )
            if action is None or not enabled:
                invalid.append(item_id)
            elif event_id == "clicked":
                self.dispatcher.dispatch(action)
        return invalid

    @method()
    def AboutToShow(self, _item_id: DBusInt32) -> DBusBool:
        return False

    @method()
    def AboutToShowGroup(self, _item_ids: DBusInt32Array) -> DBusShowGroups:
        return [[], []]

    @signal()
    def LayoutUpdated(self, revision, parent) -> DBusLayoutUpdate:
        return [revision, parent]

    @signal()
    def ItemsPropertiesUpdated(self, updated, removed) -> DBusItemsUpdate:
        return [updated, removed]


async def _poll_engine_status(
    provider: Callable[[], EngineMenuSnapshot],
    menu: DBusMenu,
    notifier: StatusNotifierItem,
    quit_event: asyncio.Event,
    refresh_now: asyncio.Event,
    finished: Callable[[], bool] | None = None,
) -> None:
    last_error: str | None = None
    while not quit_event.is_set():
        refresh_now.clear()
        try:
            snapshot = await asyncio.to_thread(provider)
            if not isinstance(snapshot, EngineMenuSnapshot):
                raise TypeError("Engine provider returned an invalid snapshot.")
        except Exception as error:
            message = str(error)
            if message != last_error:
                logging.warning("Could not refresh native tray engine status: %s", error)
            last_error = message
            snapshot = unavailable_engine_snapshot()
        else:
            last_error = None
        try:
            menu.update_engine_snapshot(snapshot)
            notifier.update_engine_snapshot(snapshot)
        except Exception as error:
            message = str(error)
            if message != last_error:
                logging.warning("Could not update the native tray icon: %s", error)
            last_error = message
        if finished is not None and finished():
            quit_event.set()
            return
        # Quitting cancels this task; an action that ended sets the event.
        try:
            await asyncio.wait_for(refresh_now.wait(), timeout=_ENGINE_REFRESH_SECONDS)
        except TimeoutError:
            pass


async def _serve(
    actions: Mapping[str, Callable[[], None]],
    *,
    engine_provider: Callable[[], EngineMenuSnapshot] | None = None,
    engine_action: Callable[[str, str], None] | None = None,
    engine_wake: Callable[[Callable[[], None]], None] | None = None,
    finished: Callable[[], bool] | None = None,
    host_wait_seconds: float | None = None,
) -> None:
    try:
        bus = await MessageBus(bus_type=BusType.SESSION).connect()
    except Exception as error:
        raise StatusNotifierUnavailable(
            f"The desktop session bus is unavailable: {error}"
        ) from error
    quit_event = asyncio.Event()
    dispatcher = _ActionDispatcher(
        actions,
        quit_event,
        engine_action=engine_action,
    )
    notifier = StatusNotifierItem(dispatcher)
    initial_snapshot = (
        unavailable_engine_snapshot("Loading engine status")
        if engine_provider is not None
        else EngineMenuSnapshot()
    )
    menu = DBusMenu(dispatcher, initial_snapshot)
    notifier.update_engine_snapshot(initial_snapshot, emit=False)
    service_name = f"org.freedesktop.StatusNotifierItem-{os.getpid()}-1"
    poll_task = None
    watcher_task = None
    watcher_event = asyncio.Event()
    registered = asyncio.Event()
    watcher_handler = None
    try:
        bus.export("/StatusNotifierItem", notifier)
        bus.export("/MenuBar", menu)
        reply = await bus.request_name(service_name)
        if reply not in {
            RequestNameReply.PRIMARY_OWNER,
            RequestNameReply.ALREADY_OWNER,
        }:
            raise StatusNotifierUnavailable("The desktop tray service name is already in use.")

        def watcher_name_changed(message) -> bool:
            if (
                message.message_type == MessageType.SIGNAL
                and message.interface == "org.freedesktop.DBus"
                and message.member == "NameOwnerChanged"
                and len(message.body) == 3
                and message.body[0] == _WATCHER_NAME
            ):
                watcher_event.set()
            return False

        watcher_handler = watcher_name_changed
        bus.add_message_handler(watcher_handler)
        with contextlib.suppress(Exception):
            await bus.call(
                Message(
                    destination="org.freedesktop.DBus",
                    path="/org/freedesktop/DBus",
                    interface="org.freedesktop.DBus",
                    member="AddMatch",
                    signature="s",
                    body=[
                        "type='signal',sender='org.freedesktop.DBus',"
                        "interface='org.freedesktop.DBus',"
                        "path='/org/freedesktop/DBus',"
                        "member='NameOwnerChanged'"
                    ],
                )
            )
        watcher_task = asyncio.create_task(
            _watch_status_notifier_watcher(
                bus,
                service_name,
                watcher_event,
                quit_event,
                registered,
            )
        )
        if host_wait_seconds is not None:
            try:
                await asyncio.wait_for(registered.wait(), host_wait_seconds)
            except TimeoutError:
                raise StatusNotifierUnavailable(
                    "This desktop has no place for StatusNotifier icons."
                ) from None
        if engine_provider is not None or finished is not None:
            refresh_now = asyncio.Event()
            if engine_wake is not None:
                loop = asyncio.get_running_loop()

                def wake() -> None:
                    # Actions end on threads of their own.
                    with contextlib.suppress(RuntimeError):
                        # The icon may have gone meanwhile, and its loop with it.
                        loop.call_soon_threadsafe(refresh_now.set)

                engine_wake(wake)
            poll_task = asyncio.create_task(
                _poll_engine_status(
                    engine_provider or EngineMenuSnapshot,
                    menu,
                    notifier,
                    quit_event,
                    refresh_now,
                    finished,
                )
            )
        await quit_event.wait()
    except StatusNotifierUnavailable:
        raise
    except asyncio.CancelledError:
        raise
    except Exception as error:
        raise StatusNotifierUnavailable(
            f"The desktop StatusNotifier host is unavailable: {error}"
        ) from error
    finally:
        for task in (poll_task, watcher_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        if watcher_handler is not None:
            with contextlib.suppress(Exception):
                bus.remove_message_handler(watcher_handler)
        bus.disconnect()


def run_status_notifier(
    actions: Mapping[str, Callable[[], None]],
    *,
    engine_provider: Callable[[], EngineMenuSnapshot] | None = None,
    engine_action: Callable[[str, str], None] | None = None,
    engine_wake: Callable[[Callable[[], None]], None] | None = None,
    finished: Callable[[], bool] | None = None,
    host_wait_seconds: float | None = None,
) -> None:
    """Show the icon until somebody quits it, or ``finished`` says so.

    Without ``host_wait_seconds`` it waits for a tray host as long as it
    takes; with it, StatusNotifierUnavailable says that none came in time.
    """

    asyncio.run(
        _serve(
            actions,
            engine_provider=engine_provider,
            engine_action=engine_action,
            engine_wake=engine_wake,
            finished=finished,
            host_wait_seconds=host_wait_seconds,
        )
    )
