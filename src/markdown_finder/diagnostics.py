"""Read-only local diagnostics for an already running reader.

The socket thread can answer ping/events/threads even when the GUI is blocked.
Qt objects are inspected only through a queued request on the GUI thread.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import socket
import stat
import sys
import tempfile
import threading
import time
import traceback

from PySide6.QtCore import QObject, QEvent, QPoint, QRect, Qt, QTimer, Signal, SLOT, Slot, qVersion
from PySide6.QtWidgets import QApplication, QStatusBar

from .render_diagnostics import capture_native_render_state
from .window_geometry import _SLEEP_SIGNAL


PROTOCOL_VERSION = 1
MAX_REQUEST_BYTES = 4096
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
EVENT_LIMIT = 256


def runtime_directory() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR")
    if base:
        return Path(base) / "markdown-finder"
    return Path(tempfile.gettempdir()) / f"markdown-finder-{os.getuid()}"


def _private_directory(path: Path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077):
        raise PermissionError(f"診斷目錄必須由目前使用者持有，且權限為 0700：{path}")


def _endpoint(directory: Path, pid: int) -> Path:
    return directory / f"debug-{pid}.sock"


def _check_endpoint(path: Path):
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        raise PermissionError(f"診斷入口不是目前使用者的本機 socket：{path}")


def query_endpoint(path: Path, command: str, timeout: float = 3.0) -> dict:
    """Query without creating a GUI, changing focus, or touching QSettings."""
    _check_endpoint(path)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout)
        connection.connect(str(path))
        connection.sendall(json.dumps({"command": command}).encode() + b"\n")
        chunks = bytearray()
        while b"\n" not in chunks:
            block = connection.recv(65536)
            if not block:
                raise ConnectionError("診斷連線在回覆完成前中斷")
            chunks.extend(block)
            if len(chunks) > MAX_RESPONSE_BYTES:
                raise ValueError("診斷回覆超過大小上限")
        response = json.loads(chunks.partition(b"\n")[0])
        if not isinstance(response, dict) or not isinstance(response.get("ok"), bool):
            raise ValueError("診斷回覆格式不正確")
        return response


def running_instances(directory: Path | None = None) -> list[dict]:
    directory = directory or runtime_directory()
    if not directory.exists():
        return []
    _private_directory(directory)
    instances = []
    for path in sorted(directory.glob("debug-*.sock")):
        try:
            response = query_endpoint(path, "ping", timeout=0.5)
            identity = response.get("data", {})
            if (response["ok"] and identity.get("application") == "MarkdownFinder"
                    and identity.get("protocol_version") == PROTOCOL_VERSION
                    and path.name == f"debug-{identity.get('pid')}.sock"):
                instances.append(identity)
        except (OSError, ValueError, ConnectionError):
            continue
    return instances


def query_running(command: str, pid: int | None = None, *, directory: Path | None = None) -> dict:
    directory = directory or runtime_directory()
    if directory.exists():
        _private_directory(directory)
    if pid is None:
        instances = running_instances(directory)
        if not instances:
            raise ConnectionError("找不到已啟用診斷介面的程式；更新後請正常關閉並重新開啟")
        if len(instances) != 1:
            raise ValueError("有多個執行中的程式，請加上 --debug-pid 指定 PID")
        pid = instances[0]["pid"]
    return query_endpoint(_endpoint(directory, pid), command)


def _rect(rect) -> dict:
    return dict(zip(("x", "y", "width", "height"), rect.getRect()))


def _size(size) -> dict:
    return {"width": size.width(), "height": size.height()}


def _margins(margins) -> dict:
    return {name: getattr(margins, name)() for name in ("left", "top", "right", "bottom")}


def _age_render_state(state, elapsed_ms):
    result = dict(state)
    for name in ("last_attempt", "last_observed"):
        sample = state.get(name)
        result[name] = ({**sample, "age_seconds": round(
            max(0, elapsed_ms - sample["elapsed_ms"]) / 1000, 3)} if sample is not None else None)
    return result


def _thread_stacks() -> list[dict]:
    names = {thread.ident: thread.name for thread in threading.enumerate()}
    return [
        {"thread_id": ident, "name": names.get(ident, "Qt/Python thread"),
         "stack": traceback.format_stack(frame, limit=40)}
        for ident, frame in sys._current_frames().items()
    ]


class DiagnosticInterface(QObject):
    _snapshot_requested = Signal(object)

    def __init__(self, window, *, directory: Path | None = None, gui_timeout: float = 2.0):
        super().__init__(window)
        self.window = window
        self.directory = directory or runtime_directory()
        _private_directory(self.directory)
        self.path = _endpoint(self.directory, os.getpid())
        self._started = time.monotonic()
        self._closed = False
        self._stopping = threading.Event()
        self._lock = threading.Lock()
        self._pending = None
        self._connection = None
        self._events = deque(maxlen=EVENT_LIMIT)
        self._sequence = 0
        self._watched_screens = set()
        self._gui_timeout = gui_timeout
        self._sleep_connection = None
        self._status_bar = window.findChild(QStatusBar)
        self._watched_widgets = {}
        self._paint_events = {}
        self._layout_events = {}
        self._widget_changes = {}
        self._render_attempt = None
        self._render_observed = None
        self._last_render_attempt_at = float("-inf")
        self._paint_pending = False
        self._last_visual_state = None
        self._visual_timer = QTimer(self)
        self._visual_timer.setSingleShot(True)
        self._visual_timer.timeout.connect(self._capture_visual_state)
        app = QApplication.instance()
        self.identity = {
            "application": app.applicationName(), "version": app.applicationVersion(),
            "pid": os.getpid(), "protocol_version": PROTOCOL_VERSION,
            "qt_version": qVersion(), "platform": app.platformName(), "socket": str(self.path),
        }
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            if self.path.exists():
                _check_endpoint(self.path)
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                    probe.settimeout(0.2)
                    try:
                        probe.connect(str(self.path))
                    except ConnectionRefusedError:
                        self.path.unlink()
                    else:
                        raise OSError(f"這個程序已有診斷介面：{self.path}")
            self._listener.bind(str(self.path))
            self.path.chmod(0o600)
            self._listener.listen(8)
            self._listener.settimeout(0.2)
        except OSError:
            self._listener.close()
            raise
        self._snapshot_requested.connect(self._answer_snapshot, Qt.ConnectionType.QueuedConnection)
        window.installEventFilter(self)
        window.tabs.currentChanged.connect(self._reader_changed)
        self._sync_widget_watches()
        app.applicationStateChanged.connect(self._application_changed)
        app.screenAdded.connect(self._screen_added)
        app.screenRemoved.connect(self._desktop_changed)
        for screen in app.screens():
            self._watch_screen(screen)
        if sys.platform.startswith("linux") and app.platformName() in {"wayland", "wayland-egl", "xcb"}:
            from PySide6.QtDBus import QDBusConnection

            bus = QDBusConnection.systemBus()
            if bus.connect(*_SLEEP_SIGNAL, self, SLOT("_prepare_for_sleep(bool)")):
                self._sleep_connection = bus
        self.identity["resume_events_connected"] = self._sleep_connection is not None
        self._record("interface_started")
        self._thread = threading.Thread(target=self._serve, name="reader-diagnostics", daemon=True)
        self._thread.start()
        self._schedule_visual_state()

    def _widget_targets(self):
        window = self.window
        targets = {
            "status_bar": self._status_bar,
            "reader_status": window.reader_status,
            "about_button": window.about_button,
            "tabs": window.tabs,
            "tab_bar": window.tabs.tabBar(),
        }
        reader = window.current_reader()
        if reader is not None:
            targets.update(reader=reader, reader_view=reader.view, outline=reader.outline)
        return {name: widget for name, widget in targets.items() if widget is not None}

    def _sync_widget_watches(self):
        targets = self._widget_targets()
        for widget, name in list(self._watched_widgets.items()):
            if targets.get(name) is not widget:
                try:
                    widget.removeEventFilter(self)
                except RuntimeError:  # The previous reader may already have been deleted.
                    pass
                self._watched_widgets.pop(widget, None)
                self._paint_events.pop(name, None)
                self._layout_events.pop(name, None)
        for name, widget in targets.items():
            if widget not in self._watched_widgets:
                self._watched_widgets[widget] = name
                widget.installEventFilter(self)

    def _reader_changed(self, *args):
        if not self._closed:
            self._sync_widget_watches()
            self._widget_changes["current_reader"] = 1
            self._schedule_visual_state()

    def _schedule_visual_state(self):
        if not self._closed and not self._visual_timer.isActive():
            self._visual_timer.start(0)

    def _note_paint(self, name, event):
        previous = self._paint_events.get(name, {})
        self._paint_events[name] = {
            "count": previous.get("count", 0) + 1,
            "last_elapsed_ms": round((time.monotonic() - self._started) * 1000),
            "last_region_bounds": _rect(event.region().boundingRect()),
            "phase": "before_dispatch",
        }
        # Coalesce normal paints and limit native queries to four per second.
        # Do not request another paint or keep a polling timer alive.
        if time.monotonic() - self._last_render_attempt_at >= 0.25:
            self._paint_pending = True
            self._schedule_visual_state()

    def _render_snapshot(self):
        return _age_render_state({
            "sampling": "passive_after_paint_event",
            "last_attempt": self._render_attempt,
            "last_observed": self._render_observed,
            "environment": {name: os.environ.get(name) for name in (
                "QT_WAYLAND_DISABLE_RESIZECHECK", "QT_QPA_PLATFORM", "QT_OPENGL", "QSG_RHI_BACKEND",
            )},
        }, (time.monotonic() - self._started) * 1000)

    def _capture_visual_state(self):
        if self._closed:
            return
        if self._paint_pending:
            self._paint_pending = False
            self._last_render_attempt_at = time.monotonic()
            sample = {
                **capture_native_render_state(self.window),
                "elapsed_ms": round((self._last_render_attempt_at - self._started) * 1000),
                "phase": "after_event_loop",
            }
            self._render_attempt = sample
            if sample.get("status") == "ok":
                self._render_observed = sample
        changes, self._widget_changes = self._widget_changes, {}
        if changes:
            self._record("widget_changes", {"changes": changes, "phase": "after_event_loop"})
        # Replace this plain-data value atomically; the socket thread never reads Qt.
        cached = {
            "elapsed_ms": round((time.monotonic() - self._started) * 1000),
            "window": self._window_snapshot(), "widgets": self._widgets_snapshot(),
            "render": self._render_snapshot(),
        }
        with self._lock:
            self._last_visual_state = cached

    def _watch_screen(self, screen):
        if screen in self._watched_screens:
            return
        self._watched_screens.add(screen)
        screen.geometryChanged.connect(self._desktop_changed)
        screen.availableGeometryChanged.connect(self._desktop_changed)
        screen.logicalDotsPerInchChanged.connect(self._desktop_changed)

    def _screen_added(self, screen):
        self._watch_screen(screen)
        self._desktop_changed()

    def _desktop_changed(self, *args):
        self._record("desktop_changed")
        self._schedule_visual_state()

    def _application_changed(self, state):
        self._record("application_state", {"application_state": state.name})
        self._schedule_visual_state()

    @Slot(bool)
    def _prepare_for_sleep(self, sleeping):
        self._record("prepare_for_sleep", {"sleeping": sleeping})
        self._schedule_visual_state()

    def eventFilter(self, watched, event):
        if self._closed:
            return False
        kind = event.type()
        name = "window" if watched is self.window else self._watched_widgets.get(watched)
        if name is not None and kind == QEvent.Type.Paint:
            self._note_paint(name, event)
        elif name is not None and kind == QEvent.Type.LayoutRequest:
            # Status text can trigger these every frame. Retain counters without
            # displacing the useful resume/hide/resize history in the ring.
            previous = self._layout_events.get(name, {})
            self._layout_events[name] = {
                "count": previous.get("count", 0) + 1,
                "last_elapsed_ms": round((time.monotonic() - self._started) * 1000),
                "phase": "before_dispatch",
            }
            self._schedule_visual_state()
        if watched is self.window and kind in {
            QEvent.Type.Show, QEvent.Type.Hide, QEvent.Type.Move, QEvent.Type.Resize,
            QEvent.Type.WindowActivate, QEvent.Type.WindowDeactivate,
            QEvent.Type.WindowStateChange, QEvent.Type.ScreenChangeInternal, QEvent.Type.Close,
        }:
            extra = {"spontaneous": event.spontaneous()}
            if event.type() == QEvent.Type.WindowStateChange:
                extra["old_state"] = event.oldState().value
            extra["phase"] = "before_dispatch"
            self._record(event.type().name, extra)
            self._schedule_visual_state()
        elif name is not None and watched is not self.window and kind in {
            QEvent.Type.Show, QEvent.Type.Hide, QEvent.Type.Resize, QEvent.Type.Move,
            QEvent.Type.ZOrderChange, QEvent.Type.ParentChange,
        }:
            key = f"{name}.{kind.name}"
            self._widget_changes[key] = self._widget_changes.get(key, 0) + 1
            self._schedule_visual_state()
        return False

    def _native_snapshot(self):
        window = self.window
        handle = window.windowHandle()  # Never call winId(): it can create a surface.
        if handle is None:
            return {"available": False, "reason": "no_native_window"}
        margins = handle.frameMargins()
        derived = window.geometry().marginsAdded(margins)
        return {
            "available": True, "geometry": _rect(handle.geometry()),
            "size": _size(handle.size()), "frame_geometry": _rect(handle.frameGeometry()),
            "frame_margins": _margins(margins), "state": handle.windowStates().value,
            "surface_type": handle.surfaceType().name, "exposed": handle.isExposed(),
            "visible": handle.isVisible(), "device_pixel_ratio": handle.devicePixelRatio(),
            "widget_frame_from_native_margins": _rect(derived),
            "widget_frame_matches_native_margins": window.frameGeometry() == derived,
            "coordinate_scope": "Qt logical coordinates; Wayland global positions may be unavailable",
        }

    def _widget_snapshot(self, widget, *, details=True):
        if widget is None:
            return None
        local = widget.rect()
        mapped = local.translated(widget.mapTo(self.window, QPoint()))
        result = {
            "geometry": _rect(widget.geometry()), "rect_in_window": _rect(mapped),
            "visible": widget.isVisible(), "hidden": widget.isHidden(),
            "visible_to_window": widget.isVisibleTo(self.window),
            "updates_enabled": widget.updatesEnabled(),
            "within_window_client": self.window.rect().contains(mapped),
        }
        if details:
            region = widget.visibleRegion()
            result.update(
                object_name=widget.objectName(), class_name=widget.metaObject().className(),
                contents_rect=_rect(widget.contentsRect()), minimum_size=_size(widget.minimumSize()),
                visible_region={"empty": region.isEmpty(), "bounds": _rect(region.boundingRect())},
            )
            if widget is self.window.reader_status or widget is self.window.about_button:
                # Keep event payloads bounded even for an unusually long document path.
                text = widget.text()
                result.update(text=text[:512], text_truncated=len(text) > 512)
            if widget is self._status_bar:
                message = widget.currentMessage()
                result.update(current_message=message[:512], message_truncated=len(message) > 512)
        return result

    def _widgets_snapshot(self):
        targets = self._widget_targets()
        widgets = {name: self._widget_snapshot(widget) for name, widget in targets.items()}
        view = widgets.get("reader_view")
        status = widgets.get("status_bar")
        overlap = None
        if view is not None and status is not None:
            overlap = _rect(QRect(*view["rect_in_window"].values()).intersected(
                QRect(*status["rect_in_window"].values())))
        return {
            "items": widgets, "reader_view_status_bar_geometric_overlap": overlap,
            "paint_events": {name: dict(data) for name, data in self._paint_events.items()},
            "layout_events": {name: dict(data) for name, data in self._layout_events.items()},
            "visibility_scope": "Qt widget layout and approximate visible regions; not desktop occlusion or displayed pixels",
        }

    def _window_snapshot(self) -> dict:
        window = self.window
        guard = window._window_geometry_guard
        return {
            "geometry": _rect(window.geometry()), "frame_geometry": _rect(window.frameGeometry()),
            "normal_geometry": _rect(window.normalGeometry()), "minimum_size": _size(window.minimumSize()),
            "screen": window.screen().name() if window.screen() else None,
            "state": window.windowState().value, "flags": window.windowFlags().value,
            "active": window.isActiveWindow(), "visible": window.isVisible(),
            "maximized": window.isMaximized(), "fullscreen": window.isFullScreen(),
            "minimized": window.isMinimized(), "native_id": int(window.internalWinId()),
            "native": self._native_snapshot(),
            "status_bar": self._widget_snapshot(self._status_bar, details=False),
            "guard": {
                "stopped": guard._stopped, "remaximizing": guard._remaximizing,
                "maximizing_requested": guard._maximizing_requested,
                "maximize_acknowledged": guard._maximize_acknowledged,
                "normal_acknowledged": guard._normal_acknowledged,
                "reading_recovery_active": guard._recovery_active,
                "sleeping": guard._sleeping,
                "native_reported_state": guard._native_window_state.value
                if guard._native_window_state is not None else None,
                "maximized_intent": guard._maximized, "refresh_maximized": guard._refresh_maximized,
                "retry_refresh": guard._retry_refresh, "restore_normal": guard._restore_normal,
                "normal_geometry": _rect(guard._normal_geometry),
                "resume_signal_connected": guard._sleep_connection is not None,
                "desktop_work_area": guard._work_area_probe.snapshot(window.screen()),
                "last_repair_age_seconds": round(max(0, time.monotonic() - guard._last_repair_at), 3)
                if math.isfinite(guard._last_repair_at) else None,
                "paint_refresh": {
                    "forced": guard._repaint_pending, "count": guard._repaint_count,
                    "age_seconds": round(max(0, time.monotonic() - guard._last_repaint_at), 3)
                    if math.isfinite(guard._last_repaint_at) else None,
                    "native_fingerprint": list(guard._paint_fingerprint)
                    if guard._paint_fingerprint is not None else None,
                },
                "timers": {
                    name: {"active": timer.isActive(), "remaining_ms": timer.remainingTime()}
                    for name, timer in (("check", guard._check_timer), ("retry", guard._retry_timer),
                                        ("maximize", guard._maximize_timer), ("repaint", guard._repaint_timer))
                },
            },
        }

    def _record(self, event, extra=None):
        if self._closed:
            return
        self._sequence += 1
        record = {
            "sequence": self._sequence, "time": datetime.now(timezone.utc).isoformat(),
            "elapsed_ms": round((time.monotonic() - self._started) * 1000),
            "event": event, "window": self._window_snapshot(), **(extra or {}),
        }
        with self._lock:
            self._events.append(record)

    def _snapshot(self) -> dict:
        window = self.window
        app = QApplication.instance()
        readers = []
        for reader in window._documents.values():
            scroll_x, scroll_y = reader._css_scroll_position()
            readers.append({
                "path": str(reader.path), "current": reader is window.current_reader(),
                "loaded": reader.loaded, "busy": reader.is_busy(), "closing": reader._closing,
                "generation": reader._generation, "zoom": reader.view.zoomFactor(),
                "css_scroll": {"x": scroll_x, "y": scroll_y},
                "fit_width": reader.fit_width_button.isChecked(),
                "session_restore_pending": reader.session_restore_pending,
                "viewport_restore": {
                    "pending": reader.viewport_restore_pending,
                    "held_for_window": reader._viewport_recovery_held,
                    "cancelled_by_navigation": reader._viewport_recovery_cancelled,
                    "css_target": reader._scroll_restore_target(),
                    "applied_css_scroll": reader._applied_session_scroll,
                    "token": reader._session_restore_token,
                    "input_revision": reader._restore_input_revision,
                    "restore_timer_active": reader.restore_timer.isActive(),
                    "fit_timer_active": reader.fit_width_timer.isActive(),
                },
                "view_geometry": _rect(reader.view.geometry()),
                "outline_visible": reader.outline_button.isChecked(),
            })
        with self._lock:
            events = list(self._events)
        return {
            "process": self.identity, "time": datetime.now(timezone.utc).isoformat(),
            "uptime_seconds": round(time.monotonic() - self._started, 3),
            "application_state": app.applicationState().name, "window": self._window_snapshot(),
            "widgets": self._widgets_snapshot(), "render": self._render_snapshot(),
            "screens": [{"name": screen.name(), "geometry": _rect(screen.geometry()),
                         "available_geometry": _rect(screen.availableGeometry()),
                         "device_pixel_ratio": screen.devicePixelRatio(),
                         "logical_dpi": screen.logicalDotsPerInch()}
                        for screen in app.screens()],
            "readers": readers,
            "background": {"closing": window._closing, "scanning": window._scanning,
                           "search_running": window.search_worker.isRunning(),
                           "search_inflight": window._search_inflight,
                           "results_current": window._results_current, "entry_count": window._entry_count},
            "events": events,
        }

    @Slot(object)
    def _answer_snapshot(self, request):
        if request["done"].is_set():
            return
        try:
            request["response"] = {"ok": True, "data": self._snapshot()}
        except Exception as error:
            request["response"] = {"ok": False, "error": f"snapshot_failed: {error}"}
        finally:
            request["done"].set()

    def _dispatch(self, request):
        if not isinstance(request, dict) or set(request) != {"command"}:
            return {"ok": False, "error": "invalid_request"}
        command = request["command"]
        if command == "ping":
            return {"ok": True, "data": self.identity}
        if command == "threads":
            return {"ok": True, "data": _thread_stacks()}
        if command == "events":
            with self._lock:
                return {"ok": True, "data": list(self._events)}
        if command != "snapshot":
            return {"ok": False, "error": "unknown_command"}
        pending = {"done": threading.Event()}
        with self._lock:
            if self._closed:
                return {"ok": False, "error": "closing"}
            self._pending = pending
        self._snapshot_requested.emit(pending)
        answered = pending["done"].wait(self._gui_timeout)
        with self._lock:
            self._pending = None
            last_event = self._events[-1] if self._events else None
            last_visual_state = self._last_visual_state
        if not answered:
            pending["done"].set()
            if last_visual_state is not None:
                last_visual_state = {**last_visual_state, "render": _age_render_state(
                    last_visual_state["render"], (time.monotonic() - self._started) * 1000)}
            return {"ok": False, "error": "gui_timeout", "last_event": last_event,
                    "last_visual_state": last_visual_state,
                    "last_visual_state_age_seconds": round(max(0, (time.monotonic() - self._started)
                        - last_visual_state["elapsed_ms"] / 1000), 3) if last_visual_state else None,
                    "threads": _thread_stacks()}
        return pending["response"]

    def _serve(self):
        while not self._stopping.is_set():
            try:
                connection, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._lock:
                self._connection = connection
            try:
                with connection:
                    connection.settimeout(1.0)
                    line = bytearray()
                    while b"\n" not in line and len(line) <= MAX_REQUEST_BYTES:
                        part = connection.recv(min(4096, MAX_REQUEST_BYTES + 1 - len(line)))
                        if not part:
                            break
                        line.extend(part)
                    if len(line) > MAX_REQUEST_BYTES:
                        response = {"ok": False, "error": "request_too_large"}
                    elif b"\n" not in line:
                        response = {"ok": False, "error": "incomplete_request"}
                    else:
                        try:
                            response = self._dispatch(json.loads(line.partition(b"\n")[0]))
                        except (ValueError, UnicodeError):
                            response = {"ok": False, "error": "invalid_json"}
                    payload = json.dumps(response, ensure_ascii=False).encode() + b"\n"
                    if len(payload) > MAX_RESPONSE_BYTES:
                        payload = b'{"ok":false,"error":"response_too_large"}\n'
                    connection.sendall(payload)
            except OSError:
                pass
            finally:
                with self._lock:
                    self._connection = None

    def stop(self):
        if self._closed:
            return
        self._closed = True
        self._visual_timer.stop()
        self._stopping.set()
        self._listener.close()
        with self._lock:
            if self._pending is not None:
                self._pending["response"] = {"ok": False, "error": "closing"}
                self._pending["done"].set()
            if self._connection is not None:
                try:
                    self._connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                self._connection.close()
        self._thread.join(timeout=1.2)
        self.path.unlink(missing_ok=True)
        if self._sleep_connection is not None:
            self._sleep_connection.disconnect(*_SLEEP_SIGNAL, self, SLOT("_prepare_for_sleep(bool)"))
            self._sleep_connection = None
