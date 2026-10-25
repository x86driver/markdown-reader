"""Inspect a live fixture through local IPC without ptrace or user settings."""

import json
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from contextlib import ExitStack
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication, QEvent, QRect, QSettings, Qt
from PySide6.QtGui import QPaintEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from markdown_finder import __version__
from markdown_finder.app import FinderWindow, configure_application
from markdown_finder.diagnostics import (
    DiagnosticInterface, EVENT_LIMIT, MAX_REQUEST_BYTES, MAX_RESPONSE_BYTES,
    query_endpoint, query_running, running_instances,
)


def wait_until(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return
        QTest.qWait(10)
    raise AssertionError("Diagnostic condition timed out")


class DiagnosticTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)
        configure_application(cls.app)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.settings = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        self.window = FinderWindow(self.root, settings=self.settings, auto_scan=False)
        self.interface = DiagnosticInterface(self.window, directory=self.root / "diagnostics")
        self.window._diagnostics = self.interface
        self.window.show()
        QTest.qWait(250)

    def tearDown(self):
        self.interface.stop()
        self.window.close()
        wait_until(lambda: not self.window.isVisible() and not self.window._background_busy())
        self.window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.tmp.cleanup()

    def request(self, command):
        responses = []
        errors = []
        def query():
            try:
                responses.append(query_endpoint(self.interface.path, command))
            except Exception as error:
                errors.append(error)
        worker = threading.Thread(target=query)
        worker.start()
        wait_until(lambda: not worker.is_alive())
        worker.join()
        if errors:
            raise errors[0]
        return responses[0]

    def raw_request(self, payload):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(3)
            connection.connect(str(self.interface.path))
            connection.sendall(payload)
            connection.shutdown(socket.SHUT_WR)
            reply = bytearray()
            while b"\n" not in reply:
                reply.extend(connection.recv(65536))
            return json.loads(reply.partition(b"\n")[0])

    def test_snapshot_reads_live_gui_guard_and_reader_without_mutation(self):
        path = self.root / "fixture.md"
        path.write_text("# Fixture\n\n" + "Text\n\n" * 350, encoding="utf-8")
        reader = self.window.open_document(path)
        wait_until(lambda: reader.loaded)
        reader._set_zoom(1.3)
        scrolled = []
        reader.page.runJavaScript("window.scrollTo(0, 600); true", scrolled.append)
        wait_until(lambda: scrolled and reader._css_scroll_position()[1] > 590)
        geometry = self.window.geometry()
        native_id = self.window.internalWinId()
        settings = {key: self.settings.value(key) for key in self.settings.allKeys()}
        main_thread = threading.get_ident()
        original = self.interface._snapshot
        def checked_snapshot():
            self.assertEqual(threading.get_ident(), main_thread)
            return original()
        with patch.object(self.interface, "_snapshot", side_effect=checked_snapshot):
            response = self.request("snapshot")
        self.assertTrue(response["ok"])
        data = response["data"]
        self.assertEqual(data["process"]["version"], __version__)
        self.assertEqual(data["process"]["pid"], os.getpid())
        self.assertEqual(data["window"]["native_id"], int(native_id))
        self.assertEqual(data["window"]["guard"]["maximized_intent"], self.window.isMaximized())
        self.assertIn("count", data["window"]["guard"]["paint_refresh"])
        self.assertIn("repaint", data["window"]["guard"]["timers"])
        self.assertTrue(data["screens"])
        self.assertAlmostEqual(data["readers"][0]["zoom"], 1.3)
        self.assertAlmostEqual(data["readers"][0]["css_scroll"]["y"], 600, delta=5)
        self.assertEqual(self.window.geometry(), geometry)
        self.assertEqual(self.window.internalWinId(), native_id)
        self.assertEqual({key: self.settings.value(key) for key in self.settings.allKeys()}, settings)

    def test_activation_and_diagnostic_queries_preserve_maximized_size(self):
        self.window.showMaximized()
        QTest.qWait(450)
        size = self.window.size()
        states = []
        self.window.windowHandle().windowStateChanged.connect(states.append)
        for _ in range(2):
            QCoreApplication.sendEvent(self.window, QEvent(QEvent.Type.WindowDeactivate))
            QCoreApplication.sendEvent(self.window, QEvent(QEvent.Type.WindowActivate))
            self.app.applicationStateChanged.emit(Qt.ApplicationState.ApplicationActive)
            self.assertTrue(self.request("snapshot")["data"]["window"]["maximized"])
        QTest.qWait(1600)
        self.assertEqual(states, [])
        self.assertEqual(self.window.size(), size)

    def test_snapshot_distinguishes_hidden_status_bar_from_visible_layout(self):
        bar = self.window.statusBar()
        shown = self.request("snapshot")["data"]
        self.assertTrue(shown["window"]["status_bar"]["visible"])
        self.assertFalse(shown["widgets"]["items"]["status_bar"]["hidden"])
        bar.hide()
        hidden = self.request("snapshot")["data"]
        state = hidden["widgets"]["items"]["status_bar"]
        self.assertTrue(state["hidden"])
        self.assertFalse(state["visible"])
        self.assertFalse(state["visible_to_window"])
        self.assertTrue(state["visible_region"]["empty"])
        wait_until(lambda: any("status_bar.Hide" in event.get("changes", {})
                              for event in self.request("events")["data"]))
        bar.show()
        bar.showMessage("暫時狀態")
        restored = self.request("snapshot")["data"]
        self.assertTrue(restored["widgets"]["items"]["status_bar"]["visible"])
        self.assertEqual(restored["widgets"]["items"]["status_bar"]["current_message"], "暫時狀態")

    def test_native_margins_are_independent_of_widget_frame_cache(self):
        geometry = self.window.geometry()
        stale_frame = geometry.adjusted(-11, -49, 11, 11)
        handle = self.window.windowHandle()
        with patch.object(self.window, "frameGeometry", return_value=stale_frame):
            data = self.interface._snapshot()
        native = data["window"]["native"]
        self.assertTrue(native["available"])
        self.assertEqual(native["frame_margins"]["top"], handle.frameMargins().top())
        self.assertFalse(native["widget_frame_matches_native_margins"])
        self.assertEqual(data["window"]["frame_geometry"]["height"], stale_frame.height())
        self.assertEqual(native["widget_frame_from_native_margins"]["height"],
                         geometry.height() + handle.frameMargins().top() + handle.frameMargins().bottom())

    def test_snapshot_never_creates_or_repaints_a_native_window(self):
        forbidden = ("winId", "repaint", "update", "grab", "activateWindow", "raise_")
        with patch.object(self.window, "windowHandle", return_value=None), \
                patch("markdown_finder.diagnostics.capture_native_render_state") as render:
            patches = [patch.object(self.window, name, side_effect=AssertionError(name))
                       for name in forbidden]
            with ExitStack() as stack:
                methods = [stack.enter_context(item) for item in patches]
                data = self.interface._snapshot()
                self.assertFalse(data["window"]["native"]["available"])
                self.assertEqual(data["window"]["native"]["reason"], "no_native_window")
                render.assert_not_called()
                for method in methods:
                    method.assert_not_called()

    def test_paint_storm_is_coalesced_and_does_not_fill_event_history(self):
        QApplication.processEvents()
        events = len(self.request("events")["data"])
        count = self.interface._paint_events.get("window", {}).get("count", 0)
        self.interface._last_render_attempt_at = float("-inf")
        event = QPaintEvent(QRect(0, 0, 80, 30))
        with patch("markdown_finder.diagnostics.capture_native_render_state",
                   return_value={"status": "unavailable", "reason": "no_current_context"}) as render:
            for _ in range(1000):
                self.interface.eventFilter(self.window, event)
            self.assertEqual(len(query_endpoint(self.interface.path, "events")["data"]), events)
            self.assertEqual(self.interface._paint_events["window"]["count"], count + 1000)
            self.interface._visual_timer.stop()
            self.interface._capture_visual_state()
            render.assert_called_once_with(self.window)
        self.assertEqual(self.interface._render_snapshot()["last_attempt"]["reason"], "no_current_context")
        self.assertEqual(self.interface._paint_events["window"]["phase"], "before_dispatch")

    def test_layout_requests_keep_counters_without_displacing_resume_history(self):
        QApplication.processEvents()
        before = query_endpoint(self.interface.path, "events")["data"]
        count = self.interface._layout_events.get("status_bar", {}).get("count", 0)
        event = QEvent(QEvent.Type.LayoutRequest)
        for _ in range(60):
            self.interface.eventFilter(self.window.statusBar(), event)
            self.interface._visual_timer.stop()
            self.interface._capture_visual_state()
        after = query_endpoint(self.interface.path, "events")["data"]
        self.assertEqual(before, after)
        self.assertEqual(self.interface._layout_events["status_bar"]["count"], count + 60)

    def test_unavailable_render_attempt_retains_timestamped_last_observation(self):
        observed = {"status": "ok", "egl_surface_size_physical": {"width": 100, "height": 100}}
        unavailable = {"status": "unavailable", "reason": "no_current_context"}
        with patch("markdown_finder.diagnostics.capture_native_render_state",
                   side_effect=[observed, unavailable]):
            for _ in range(2):
                self.interface._paint_pending = True
                self.interface._capture_visual_state()
        render = self.interface._render_snapshot()
        self.assertEqual(render["last_attempt"]["reason"], "no_current_context")
        self.assertEqual(render["last_observed"]["egl_surface_size_physical"]["height"], 100)
        self.assertIn("elapsed_ms", render["last_observed"])
        self.assertIn("age_seconds", render["last_observed"])
        self.interface._gui_timeout = 0.05
        cached_age = self.interface._last_visual_state["render"]["last_observed"]["age_seconds"]
        timeout = query_endpoint(self.interface.path, "snapshot")
        self.assertEqual(timeout["error"], "gui_timeout")
        self.assertGreaterEqual(timeout["last_visual_state"]["render"]["last_observed"]["age_seconds"], 0.04)
        self.assertEqual(self.interface._last_visual_state["render"]["last_observed"]["age_seconds"], cached_age)

    def test_widget_watches_follow_reader_switch_and_close(self):
        paths = [self.root / f"fixture-{index}.md" for index in range(2)]
        for path in paths:
            path.write_text("# Fixture\n\nText", encoding="utf-8")
        first = self.window.open_document(paths[0])
        wait_until(lambda: first.loaded)
        second = self.window.open_document(paths[1])
        wait_until(lambda: second.loaded)
        self.assertNotIn(first.view, self.interface._watched_widgets)
        self.assertEqual(self.interface._watched_widgets[second.view], "reader_view")
        self.window.close_document_tab(self.window.tabs.indexOf(second))
        wait_until(lambda: self.window.current_reader() is first)
        self.assertNotIn(second.view, self.interface._watched_widgets)
        data = self.request("snapshot")["data"]
        self.assertIn("reader_view", data["widgets"]["items"])
        self.assertTrue(data["widgets"]["items"]["status_bar"]["within_window_client"])
        self.assertEqual(data["widgets"]["reader_view_status_bar_geometric_overlap"]["height"], 0)

    def test_owner_permissions_discovery_and_stale_endpoint(self):
        self.assertEqual(stat.S_IMODE(self.interface.directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.interface.path.stat().st_mode), 0o600)
        stale = self.interface.directory / "debug-99999999.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.bind(str(stale))
        instances = running_instances(self.interface.directory)
        self.assertEqual([item["pid"] for item in instances], [os.getpid()])
        response = query_running("ping", directory=self.interface.directory)
        self.assertTrue(response["ok"])
        self.assertTrue(stale.exists())

    def test_unknown_malformed_and_oversized_commands_are_rejected(self):
        geometry = self.window.geometry()
        for payload, error in [
            (b'{"command":"recover"}\n', "unknown_command"),
            (b'{"command":"snapshot","code":"x"}\n', "invalid_request"),
            (b'[]\n', "invalid_request"),
            (b'not-json\n', "invalid_json"),
            (b'{"command":"ping"}', "incomplete_request"),
            (b'x' * (MAX_REQUEST_BYTES + 1) + b'\n', "request_too_large"),
        ]:
            with self.subTest(error=error):
                response = self.raw_request(payload)
                self.assertFalse(response["ok"])
                self.assertEqual(response["error"], error)
        self.assertEqual(self.window.geometry(), geometry)
        self.assertTrue(query_endpoint(self.interface.path, "ping")["ok"])

    def test_threads_events_and_gui_timeout_work_without_gui_event_pumping(self):
        self.interface._gui_timeout = 0.15
        threads = query_endpoint(self.interface.path, "threads")
        self.assertTrue(threads["ok"])
        self.assertTrue(any(item["name"] == "MainThread" and item["stack"] for item in threads["data"]))
        events = query_endpoint(self.interface.path, "events")
        self.assertTrue(events["ok"])
        self.assertTrue(events["data"])
        response = query_endpoint(self.interface.path, "snapshot")
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"], "gui_timeout")
        self.assertTrue(response["threads"])
        self.assertIn("window", response["last_event"])
        self.assertIn("widgets", response["last_visual_state"])
        self.assertIn("native", response["last_visual_state"]["window"])
        self.assertIn("render", response["last_visual_state"])
        self.assertGreaterEqual(response["last_visual_state_age_seconds"], 0)
        # An expired queued request is discarded when the event loop resumes.
        with patch.object(self.interface, "_snapshot", wraps=self.interface._snapshot) as snapshot:
            QApplication.processEvents()
            snapshot.assert_not_called()

    def test_recent_event_history_is_bounded_and_records_state(self):
        for _ in range(EVENT_LIMIT + 10):
            QCoreApplication.sendEvent(self.window, QEvent(QEvent.Type.WindowActivate))
        events = query_endpoint(self.interface.path, "events")["data"]
        self.assertEqual(len(events), EVENT_LIMIT)
        self.assertEqual(events[-1]["event"], "WindowActivate")
        self.assertGreater(events[0]["sequence"], 1)
        self.assertEqual(events[-1]["window"]["state"], self.window.windowState().value)
        response = self.request("snapshot")
        self.assertTrue(response["ok"])
        self.assertLess(len(json.dumps(response, ensure_ascii=False).encode()), MAX_RESPONSE_BYTES)

    def test_close_removes_endpoint_and_stops_diagnostic_thread(self):
        self.window.close()
        wait_until(lambda: not self.window.isVisible())
        self.assertFalse(self.interface.path.exists())
        self.assertFalse(self.interface._thread.is_alive())
        self.assertEqual(running_instances(self.interface.directory), [])

    def test_existing_service_and_unsafe_directory_are_not_overwritten(self):
        with self.assertRaises(OSError):
            DiagnosticInterface(self.window, directory=self.interface.directory)
        self.assertTrue(query_endpoint(self.interface.path, "ping")["ok"])
        unsafe = self.root / "unsafe"
        unsafe.mkdir(mode=0o777)
        unsafe.chmod(0o777)
        with self.assertRaises(PermissionError):
            DiagnosticInterface(self.window, directory=unsafe)
        link = self.root / "link"
        link.symlink_to(self.interface.directory)
        with self.assertRaises(PermissionError):
            DiagnosticInterface(self.window, directory=link)

    def test_cli_queries_running_instance_without_display_or_new_gui(self):
        env = dict(os.environ, XDG_RUNTIME_DIR=str(self.root))
        self.assertEqual(self.interface.directory, self.root / "diagnostics")
        # Use the standard discoverable name for the standalone CLI client.
        self.interface.stop()
        self.interface = DiagnosticInterface(self.window, directory=self.root / "markdown-finder")
        self.window._diagnostics = self.interface
        env.pop("DISPLAY", None)
        env.pop("WAYLAND_DISPLAY", None)
        result = subprocess.run([sys.executable, "-m", "markdown_finder", "--debug", "list",
                                 "--root", str(self.root / "missing")],
                                env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)["data"]
        self.assertEqual(data[0]["version"], __version__)
        self.assertEqual(data[0]["pid"], os.getpid())

    def test_main_starts_interface_for_external_cli_with_isolated_settings(self):
        runtime = self.root / "runtime"
        runtime.mkdir(mode=0o700)
        env = dict(os.environ, XDG_RUNTIME_DIR=str(runtime), XDG_CONFIG_HOME=str(self.root / "config"),
                   XDG_CACHE_HOME=str(self.root / "cache"), XDG_DATA_HOME=str(self.root / "data"),
                   QT_QPA_PLATFORM="offscreen")
        source = (
            "import sys\n"
            "from PySide6.QtCore import QTimer\n"
            "from markdown_finder import app\n"
            "OriginalWindow = app.FinderWindow\n"
            "class FixtureWindow(OriginalWindow):\n"
            "    def __init__(self, *args, **kwargs):\n"
            "        super().__init__(*args, **kwargs)\n"
            "        QTimer.singleShot(6000, self.close)\n"
            "app.FinderWindow = FixtureWindow\n"
            "raise SystemExit(app.main(['--root', sys.argv[1]]))\n"
        )
        process = subprocess.Popen([sys.executable, "-c", source, str(self.root)], env=env,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            endpoint = runtime / "markdown-finder" / f"debug-{process.pid}.sock"
            wait_until(lambda: endpoint.exists() or process.poll() is not None)
            result = subprocess.run([sys.executable, "-m", "markdown_finder", "--debug", "snapshot",
                                     "--debug-pid", str(process.pid)],
                                    env=env, capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)["data"]
            self.assertEqual(data["process"]["pid"], process.pid)
            self.assertEqual(data["process"]["version"], __version__)
            self.assertTrue(data["window"]["visible"])
            _, stderr = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, stderr)
            self.assertFalse(endpoint.exists())
            self.assertTrue(list((self.root / "config").rglob("*.conf")))
        finally:
            if process.poll() is None:
                process.terminate()  # Only the isolated test fixture, never the user's reader.
                process.communicate(timeout=5)


if __name__ == "__main__":
    unittest.main()
