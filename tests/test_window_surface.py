"""Native window lifecycle regression for the first WebEngine reader tab.

Run explicitly with QT_QPA_PLATFORM=wayland (or xcb) on a desktop. The
offscreen/minimal platforms cannot reproduce a native window being replaced.
"""

import json
import os
from pathlib import Path
import threading
import tempfile
import time
import unittest
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QRect, QSettings, QSize, Qt, qVersion
from PySide6.QtGui import QImage, QOpenGLContext
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from markdown_finder.app import FinderWindow, configure_application
from markdown_finder.diagnostics import DiagnosticInterface, query_endpoint
from markdown_finder.reader import DocumentTab


def wait_until(predicate, timeout=10, message="Native reader condition timed out"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return
        QTest.qWait(10)
    raise AssertionError(message)


def javascript(tab, source):
    values = []
    tab.page.runJavaScript(source, values.append)
    wait_until(lambda: bool(values))
    return values[0]


def content_framebuffer(window):
    """Measure Qt's actual EGL content texture, rather than QWidget.grab()."""
    import ctypes

    window.repaint()
    context = QOpenGLContext.currentContext()
    if context is None or context.surface() != window.windowHandle():
        raise AssertionError("Reader repaint did not leave its OpenGL context current")
    egl = ctypes.CDLL("libEGL.so.1")
    egl.eglGetProcAddress.argtypes = [ctypes.c_char_p]
    egl.eglGetProcAddress.restype = ctypes.c_void_p

    def function(name, *arguments):
        address = egl.eglGetProcAddress(name.encode())
        if not address:
            raise AssertionError(f"Missing OpenGL function: {name}")
        return ctypes.CFUNCTYPE(None, *arguments)(address)

    uint, integer = ctypes.c_uint, ctypes.c_int
    pointer = ctypes.POINTER(integer)
    get = function("glGetIntegerv", uint, pointer)
    attachment = function("glGetFramebufferAttachmentParameteriv", uint, uint, uint, pointer)
    bind = function("glBindTexture", uint, uint)
    parameter = function("glGetTexLevelParameteriv", uint, integer, uint, pointer)
    framebuffer, texture, previous, width, height = (integer() for _ in range(5))
    get(0x8CA6, ctypes.byref(framebuffer))  # GL_DRAW_FRAMEBUFFER_BINDING
    if not framebuffer.value:
        raise AssertionError("Expected a decorated Wayland content framebuffer")
    attachment(0x8D40, 0x8CE0, 0x8CD1, ctypes.byref(texture))
    get(0x8069, ctypes.byref(previous))  # GL_TEXTURE_BINDING_2D
    bind(0x0DE1, texture.value)
    try:
        parameter(0x0DE1, 0, 0x1000, ctypes.byref(width))
        parameter(0x0DE1, 0, 0x1001, ctypes.byref(height))
    finally:
        bind(0x0DE1, previous.value)
    return texture.value, QSize(width.value, height.value)


def wayland_backing_store_image(window):
    """Copy this Qt Wayland image store without requesting a new paint.

    This platform-specific regression deliberately observes the existing SHM
    pixels after normal events have settled. QWidget.grab(), render(), and the
    GL helper above would repaint first and erase the failure being tested.
    """
    import shiboken6

    device = window.backingStore().paintDevice()
    if device is None or device.devType() != 3:  # QInternal::Image, Qt 6.11.2
        raise unittest.SkipTest("Requires the Qt Wayland QImage backing store")
    if not isinstance(device, QImage):
        # PySide can expose the paint device through its QPaintDevice base.
        # Verify its actual Qt type above before wrapping the same pointer.
        device = shiboken6.wrapInstance(shiboken6.getCppPointer(device)[0], QImage)
    return device.copy()


def black_or_transparent_ratio(image, window, widget, local_rect=None):
    """Sample a widget's existing raster pixels, independently of Qt visibility."""
    region = local_rect if local_rect is not None else widget.rect()
    mapped = region.translated(widget.mapTo(window, QPoint()))
    ratio = image.devicePixelRatioF()
    physical = QRect(mapped.topLeft() * ratio, mapped.size() * ratio)
    if physical.isEmpty() or not image.rect().contains(physical):
        raise AssertionError(f"Widget pixels {physical} are outside backing image {image.size()}")
    invalid, total = 0, 0
    for y in range(physical.top(), physical.bottom() + 1, 4):
        for x in range(physical.left(), physical.right() + 1, 4):
            color = image.pixelColor(x, y)
            invalid += color.alpha() == 0 or max(color.red(), color.green(), color.blue()) < 8
            total += 1
    return invalid / total


class ObservedFinderWindow(FinderWindow):
    """Observe only the main widget, without reentering native window APIs."""

    def __init__(self, *args, **kwargs):
        self.window_transitions = []
        super().__init__(*args, **kwargs)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.Hide, QEvent.Type.Show, QEvent.Type.WinIdChange):
            self.window_transitions.append(kind.name)
        return super().event(event)


class NativeWindowSurfaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        if cls.app.platformName() not in ("wayland", "wayland-egl", "xcb"):
            raise unittest.SkipTest("Requires a native Wayland or X11 desktop")
        cls.app.setQuitOnLastWindowClosed(False)
        configure_application(cls.app)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="reader-native-surface-")
        self.root = Path(self.tmp.name)
        self.settings_path = self.root / "settings.ini"
        self.first = self.root / "first.md"
        self.second = self.root / "第二份.md"
        for path in (self.first, self.second):
            path.write_text(
                f"# {path.stem}\n\n"
                + "\n\n".join(
                    f"## Section {index}\n\n閱讀進度測試 {index}：本機 Markdown 文件。"
                    for index in range(70)
                ),
                encoding="utf-8",
            )
        self.window = None

    def tearDown(self):
        self.close_window()
        self.tmp.cleanup()

    def show_window(self, *, diagnostics=False):
        settings = QSettings(str(self.settings_path), QSettings.Format.IniFormat)
        self.window = ObservedFinderWindow(self.root, settings=settings, auto_scan=False)
        if diagnostics:
            # Observe initial native paints rather than requesting an extra one.
            self.window._diagnostics = DiagnosticInterface(
                self.window, directory=self.root / "diagnostics")
        self.window.show()
        # Snapshot before pumping events: restored readers begin loading
        # asynchronously and must not replace even the first visible surface.
        self.native_id = int(self.window.winId())
        self.surface_type = self.window.windowHandle().surfaceType()
        self.window.window_transitions.clear()
        # isExposed() may stay false while the desktop is locked or the window
        # is occluded. Native ID/lifecycle changes still occur in those cases,
        # so they remain useful regression evidence without unlocking a screen.
        self.assert_stable_window()
        return self.window

    def close_window(self):
        if self.window is None:
            return
        window, self.window = self.window, None
        window.close()
        wait_until(lambda: not window.isVisible() and not window._background_busy())
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QTest.qWait(40)

    def assert_stable_window(self):
        # loadFinished precedes some compositor work. Also catch a replacement
        # queued after the document has reported that it finished loading.
        QTest.qWait(250)
        self.assertTrue(self.window.isVisible())
        self.assertEqual(
            int(self.window.winId()), self.native_id,
            f"Main-window lifecycle events: {self.window.window_transitions}",
        )
        self.assertEqual(self.window.windowHandle().surfaceType(), self.surface_type)
        self.assertEqual(self.window.window_transitions, [])

    def open_document(self, path):
        tab = self.window.open_document(path)
        self.assertIsNotNone(tab)
        wait_until(lambda: tab.loaded)
        self.assert_stable_window()
        return tab

    def documents(self):
        return [
            widget
            for index in range(self.window.tabs.count())
            if isinstance(widget := self.window.tabs.widget(index), DocumentTab)
        ]

    def scroll_to(self, tab, position):
        # Matching zoom can precede automatic position restoration. Start the
        # simulated navigation after it settles; input cancellation has its own tests.
        wait_until(lambda: not tab.viewport_restore_pending and not tab.session_restore_pending)
        javascript(tab, f"window.scrollTo(0, {position}); true")
        wait_until(lambda: abs(javascript(tab, "window.scrollY") - position) < 3)
        wait_until(
            lambda: abs(tab.page.scrollPosition().y() / tab.view.zoomFactor() - position) < 3
        )

    def diagnostic_snapshot(self):
        responses, errors = [], []

        def query():
            try:
                responses.append(query_endpoint(self.window._diagnostics.path, "snapshot"))
            except Exception as error:
                errors.append(error)

        worker = threading.Thread(target=query)
        worker.start()
        wait_until(lambda: not worker.is_alive())
        worker.join()
        if errors:
            raise errors[0]
        self.assertTrue(responses[0]["ok"], responses[0])
        return responses[0]["data"]

    def test_first_second_and_reopened_reader_preserve_native_window(self):
        self.show_window()
        self.assertEqual(self.window.tabs.count(), 1)
        self.assertIs(self.window.tabs.currentWidget(), self.window.finder_panel)
        self.open_document(self.first)
        self.open_document(self.second)

        for tab in self.documents():
            self.window.close_document_tab(self.window.tabs.indexOf(tab))
        wait_until(lambda: not self.window._closing_documents)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.assertEqual(self.window.tabs.count(), 1)
        self.assert_stable_window()
        self.open_document(self.first)

    def test_restored_session_preserves_layout_and_initial_native_window(self):
        self.show_window()
        first = self.open_document(self.first)
        first._set_zoom(1.3)
        first.splitter.setSizes([280, 760])
        self.scroll_to(first, 900)
        outline_width = first.splitter.sizes()[0]

        second = self.open_document(self.second)
        second.outline_button.setChecked(False)
        second.fit_width_button.setChecked(True)
        wait_until(lambda: abs(second.view.zoomFactor() - second.view.width() / 948) < 0.01)
        self.scroll_to(second, 650)
        self.window.tabs.tabBar().moveTab(self.window.tabs.indexOf(second), 0)
        self.window.tabs.setCurrentWidget(first)
        self.close_window()

        self.show_window()
        restored = self.documents()
        self.assertEqual([tab.path for tab in restored], [self.second, self.first])
        self.assertEqual(self.window.tabs.indexOf(self.window.finder_panel), 1)
        second, first = restored
        self.assertIs(self.window.current_reader(), first)
        wait_until(lambda: all(tab.loaded for tab in restored))
        wait_until(lambda: not first.session_restore_pending)
        self.assertAlmostEqual(first.view.zoomFactor(), 1.3)
        self.assertTrue(first.outline_button.isChecked())
        self.assertAlmostEqual(first.splitter.sizes()[0], outline_width, delta=2)
        wait_until(lambda: abs(javascript(first, "window.scrollY") - 900) < 5)
        self.assert_stable_window()

        self.window.tabs.setCurrentWidget(second)
        wait_until(lambda: not second.session_restore_pending)
        self.assertTrue(second.fit_width_button.isChecked())
        self.assertFalse(second.outline_button.isChecked())
        wait_until(lambda: abs(second.view.zoomFactor() - second.view.width() / 948) < 0.01)
        wait_until(lambda: abs(javascript(second, "window.scrollY") - 650) < 5)
        self.assert_stable_window()

    def test_fullscreen_and_resume_recovery_preserve_reader_and_native_window(self):
        self.show_window()
        tab = self.open_document(self.first)
        tab._set_zoom(1.3)
        self.scroll_to(tab, 900)
        normal_size = self.window.size()
        self.window.showFullScreen()
        wait_until(lambda: not self.window.isFullScreen() and not self.window.isMaximized())
        wait_until(lambda: self.window.size() == normal_size)
        self.window.showMaximized()
        wait_until(lambda: self.window.isMaximized() and not self.window.isFullScreen())
        QTest.qWait(500)
        maximized_size = self.window.size()
        self.window.showFullScreen()
        wait_until(lambda: self.window.isMaximized() and not self.window.isFullScreen())
        wait_until(lambda: self.window.size() == maximized_size)
        self.window._window_geometry_guard._prepare_for_sleep(False)
        QTest.qWait(1700)
        self.assertTrue(self.window.isMaximized())
        self.assertFalse(self.window.isFullScreen())
        self.assertEqual(self.window.size(), maximized_size)
        self.assertEqual(self.window.current_reader(), tab)
        self.assertAlmostEqual(tab.view.zoomFactor(), 1.3)
        self.assertAlmostEqual(javascript(tab, "window.scrollY"), 900, delta=5)
        self.assert_stable_window()
        self.window.showNormal()
        wait_until(lambda: not self.window.isMaximized() and self.window.size() == normal_size)
        self.assert_stable_window()

    def test_activation_and_live_diagnostics_preserve_maximized_reader_without_roundtrip(self):
        self.show_window()
        self.window._diagnostics = DiagnosticInterface(self.window, directory=self.root / "diagnostics")
        reader = self.open_document(self.first)
        reader._set_zoom(1.3)
        self.scroll_to(reader, 900)
        normal_size = self.window.size()
        self.window.showMaximized()
        QTest.qWait(1700)
        size = self.window.size()
        states = []
        self.window.windowHandle().windowStateChanged.connect(states.append)
        for _ in range(2):
            QCoreApplication.sendEvent(self.window, QEvent(QEvent.Type.WindowDeactivate))
            QCoreApplication.sendEvent(self.window, QEvent(QEvent.Type.WindowActivate))
            snapshot = self.diagnostic_snapshot()
            observed_window = snapshot["window"]
            self.assertTrue(observed_window["maximized"])
            self.assertTrue(observed_window["native"]["available"])
            self.assertEqual(observed_window["native"]["size"], {
                "width": self.window.windowHandle().width(),
                "height": self.window.windowHandle().height(),
            })
            self.assertEqual(set(observed_window["native"]["frame_margins"]),
                             {"left", "top", "right", "bottom"})
            self.assertTrue(observed_window["status_bar"]["visible"])
            self.assertTrue(observed_window["status_bar"]["within_window_client"])
            widgets = snapshot["widgets"]
            for name in ("status_bar", "reader_status", "about_button", "reader_view"):
                self.assertIn(name, widgets["items"])
                self.assertTrue(widgets["items"][name]["visible"])
                self.assertTrue(widgets["items"][name]["updates_enabled"])
            self.assertGreater(widgets["items"]["status_bar"]["rect_in_window"]["height"], 0)
            self.assertIn("not desktop occlusion", widgets["visibility_scope"])
            self.assertIsInstance(widgets["paint_events"], dict)
            self.assertEqual(snapshot["render"]["sampling"], "passive_after_paint_event")
            self.assertIn("last_attempt", snapshot["render"])
            self.assertIn("last_observed", snapshot["render"])
        QTest.qWait(1600)
        self.assertEqual(states, [])
        self.assertEqual(self.window.size(), size)
        self.assertAlmostEqual(reader.view.zoomFactor(), 1.3)
        self.assertAlmostEqual(javascript(reader, "window.scrollY"), 900, delta=5)
        self.assert_stable_window()

        self.window.showNormal()
        wait_until(lambda: not self.window.isMaximized() and self.window.size() == normal_size)
        self.assert_stable_window()

    def test_passive_native_render_diagnostics_preserve_reader_and_window(self):
        if self.app.platformName() not in {"wayland", "wayland-egl"}:
            self.skipTest("Native EGL surface observations require Linux Wayland")
        self.show_window(diagnostics=True)
        reader = self.open_document(self.first)
        reader._set_zoom(1.3)
        self.scroll_to(reader, 900)
        QTest.qWait(300)
        handle = self.window.windowHandle()
        native_id = int(self.window.internalWinId())
        state, geometry = self.window.windowState(), self.window.geometry()
        zoom, scroll = reader.view.zoomFactor(), javascript(reader, "window.scrollY")
        states = []
        handle.windowStateChanged.connect(states.append)

        # Snapshot requests only read cached render observations. The initial
        # show/open/scroll above provide normal paints; no test-only render is
        # requested to manufacture a usable current GL context.
        deadline = time.monotonic() + 5
        snapshot = self.diagnostic_snapshot()
        while snapshot["render"]["last_observed"] is None and time.monotonic() < deadline:
            QTest.qWait(50)
            snapshot = self.diagnostic_snapshot()
        observation = snapshot["render"]["last_observed"]
        if observation is None:
            attempt = snapshot["render"]["last_attempt"]
            if attempt is None and not handle.isExposed():
                self.skipTest("Window is not exposed; no natural native paint was observed")
            if attempt is not None and attempt.get("reason") in {
                "requires_linux_wayland", "egl_library_unavailable", "no_current_context",
                "current_context_targets_another_surface", "no_current_egl_display",
                "no_current_egl_draw_surface",
            }:
                self.skipTest(f"Passive native EGL observation unavailable: {attempt['reason']}")
            self.fail(f"Natural paints produced no native EGL observation: {attempt!r}")

        self.assertEqual(observation["status"], "ok")
        self.assertTrue(observation["current_context_present"])
        self.assertTrue(observation["context_surface_matches_window"])
        self.assertGreaterEqual(observation["age_seconds"], 0)
        self.assertIn("does not measure the Qt content framebuffer", observation["scope"])
        margins = handle.frameMargins()
        expected = (handle.size() + QSize(margins.left() + margins.right(),
                                          margins.top() + margins.bottom())) * handle.devicePixelRatio()
        expected_size = {"width": expected.width(), "height": expected.height()}
        self.assertEqual(observation["window"]["expected_surface_size_physical"], expected_size)
        self.assertEqual(observation["egl_surface_size_physical"], expected_size)
        self.assertTrue(observation["matches_expected_surface_size"])
        self.assertGreater(observation["egl_surface_size_physical"]["width"], 0)
        self.assertGreater(observation["egl_surface_size_physical"]["height"], 0)

        for _ in range(2):
            snapshot = self.diagnostic_snapshot()
            self.assertEqual(snapshot["process"]["pid"], os.getpid())
            self.assertEqual(snapshot["window"]["native_id"], native_id)
            self.assertEqual(snapshot["window"]["state"], state.value)
            current = next(item for item in snapshot["readers"] if item["current"])
            self.assertAlmostEqual(current["zoom"], zoom)
            self.assertAlmostEqual(current["css_scroll"]["y"], scroll, delta=5)
        self.assertEqual(states, [])
        self.assertEqual(self.window.windowState(), state)
        self.assertEqual(self.window.geometry(), geometry)
        self.assertAlmostEqual(reader.view.zoomFactor(), zoom)
        self.assertAlmostEqual(javascript(reader, "window.scrollY"), scroll, delta=5)
        self.assert_stable_window()

    def test_confirmed_dock_overflow_repair_preserves_native_reader(self):
        self.show_window()
        reader = self.open_document(self.first)
        reader._set_zoom(1.3)
        self.scroll_to(reader, 900)
        normal_size = self.window.size()
        self.window.showMaximized()
        guard = self.window._window_geometry_guard
        probe = guard._work_area_probe
        if not probe.enabled:
            self.skipTest("Requires Wayland with xprop and xrandr")
        areas = []

        def sample_area():
            probe.request()
            area = probe.area(self.window.screen())
            if area is not None:
                areas.append(area)
                return True
            return False

        QTest.qWait(500)
        wait_until(sample_area)
        area = areas[-1]
        maximized_size = self.window.size()
        states = []
        self.window.windowHandle().windowStateChanged.connect(states.append)
        # Replay the captured frame overflow while preserving maximized state.
        # The repair itself and subsequent configure use the real compositor.
        # Native margins are authoritative now; replay the oversized client
        # geometry rather than the intentionally ignored QWidget frame cache.
        client = self.window.geometry()
        client.setHeight(area.height() + 66 - self.window.windowHandle().frameMargins().top()
                         - self.window.windowHandle().frameMargins().bottom())
        with patch.object(self.window, "geometry", return_value=client):
            guard._recover()
        wait_until(lambda: Qt.WindowState.WindowNoState in states and self.window.isMaximized())
        QTest.qWait(1700)
        self.assertEqual(states, [Qt.WindowState.WindowNoState, Qt.WindowState.WindowMaximized])
        self.assertLessEqual(self.window.frameGeometry().height(), area.height() + 2)
        self.assertEqual(self.window.size(), maximized_size)
        self.assertIs(self.window.current_reader(), reader)
        self.assertAlmostEqual(reader.view.zoomFactor(), 1.3)
        self.assertAlmostEqual(javascript(reader, "window.scrollY"), 900, delta=5)
        self.assert_stable_window()
        self.window.showNormal()
        wait_until(lambda: not self.window.isMaximized() and self.window.size() == normal_size)
        self.assert_stable_window()

    def test_owned_resume_repair_preserves_deep_fit_width_reading_record(self):
        if self.app.platformName() not in {"wayland", "wayland-egl"}:
            self.skipTest("Requires native Wayland configure/maximize acknowledgements")
        paragraph = "Temporary paragraph explains reading position across resize and zoom changes. " * 5
        self.first.write_text(
            "# Deep native resume recovery\n\n" + "\n\n".join(
                f"## Section {index}\n\n{paragraph}" for index in range(650)
            ), encoding="utf-8",
        )
        window = self.show_window()
        reader = self.open_document(self.first)
        window.resize(1715, 828)
        wait_until(lambda: window.size() == QSize(1715, 828))
        QTest.qWait(350)
        normal_size = window.size()
        reader.fit_width_button.setChecked(True)
        window.showMaximized()
        QTest.qWait(1700)
        wait_until(lambda: not reader.viewport_restore_pending)
        wait_until(lambda: abs(reader.view.zoomFactor() - reader.view.width() / 948) < 0.00001)
        self.scroll_to(reader, 90000)
        zoom, page, native_id = reader.view.zoomFactor(), reader.page, int(window.internalWinId())
        maximized_size = window.size()

        def position():
            return json.loads(javascript(reader, """
                JSON.stringify((() => {
                    const heading = [...document.querySelectorAll('h2')]
                        .filter(item => item.getBoundingClientRect().top <= 0).at(-1);
                    return {y: window.scrollY, heading: heading?.id,
                            headingTop: heading?.getBoundingClientRect().top};
                })())
            """))

        expected = position()
        saved = reader.session_state()
        guard = window._window_geometry_guard
        probe = guard._work_area_probe
        if not probe.enabled:
            self.skipTest("Requires a Wayland desktop work-area probe for confirmed overflow repair")
        areas = []

        def work_area_ready():
            probe.request()
            area = probe.area(window.screen())
            if area is not None and not probe.pending:
                areas.append(area)
                return True
            return False

        wait_until(work_area_ready)
        frame, extra = guard._native_frame()
        frame.setHeight(areas[-1].height() + 66)
        states, transactions = [], []
        window.windowHandle().windowStateChanged.connect(states.append)
        guard.recovery_started.connect(lambda: transactions.append("started"))
        guard.recovery_finished.connect(lambda: transactions.append("finished"))
        # Replay confirmed frame overflow, then let real Wayland acknowledgements
        # and configure events carry the owned normal/maximized transaction.
        # No reader recovery method is called by the test: FinderWindow must
        # connect the geometry guard's transaction to every live reader.
        with patch.object(guard, "_native_frame", return_value=(frame, extra)):
            guard._prepare_for_sleep(False)
            wait_until(lambda: Qt.WindowState.WindowNoState in states)
        wait_until(lambda: transactions == ["started", "finished"]
                   and window.isMaximized() and window.size() == maximized_size)
        wait_until(lambda: not reader.viewport_restore_pending)
        actual = position()
        self.assertAlmostEqual(actual["y"], expected["y"], delta=1)
        self.assertEqual(actual["heading"], expected["heading"])
        self.assertAlmostEqual(actual["headingTop"], expected["headingTop"], delta=1)
        self.assertAlmostEqual(reader._css_scroll_position()[1], expected["y"], delta=1)
        self.assertAlmostEqual(reader.session_state()["scroll_y"], saved["scroll_y"], delta=1)
        self.assertAlmostEqual(reader.view.zoomFactor(), zoom)
        self.assertTrue(reader.fit_width_button.isChecked())
        self.assertIs(reader.page, page)
        self.assertEqual(int(window.internalWinId()), native_id)
        self.assert_stable_window()

        window.showNormal()
        wait_until(lambda: not window.isMaximized() and window.size() == normal_size)
        wait_until(lambda: not reader.viewport_restore_pending)
        self.assertIs(reader.page, page)
        self.assertAlmostEqual(position()["y"], expected["y"], delta=1)
        self.assert_stable_window()

    def test_equal_frame_maximize_updates_content_buffer_and_preserves_reader(self):
        if self.app.platformName() not in {"wayland", "wayland-egl"} or qVersion() != "6.11.2":
            self.skipTest("Regression for Qt 6.11.2 Wayland EGL decorations")
        self.show_window()
        reader = self.open_document(self.first)
        reader._set_zoom(1.3)
        self.scroll_to(reader, 900)
        window = self.window
        window.showMaximized()
        QTest.qWait(1700)
        maximized = window.size()
        margins = window.windowHandle().frameMargins()
        frame_size = maximized + QSize(margins.left() + margins.right(),
                                       margins.top() + margins.bottom())

        # Control this probe's normal size without work-area repairs. The real
        # compositor still handles both states and their decoration margins.
        window._window_geometry_guard.stop()
        window.showNormal()
        wait_until(lambda: not window.isMaximized())
        QTest.qWait(500)
        margins = window.windowHandle().frameMargins()
        normal = frame_size - QSize(margins.left() + margins.right(),
                                    margins.top() + margins.bottom())
        self.assertNotEqual(normal, maximized, "Requires changing decoration margins")
        window.resize(normal)
        wait_until(lambda: window.size() == normal)
        QTest.qWait(300)
        ratio = window.devicePixelRatioF()
        _, normal_buffer = content_framebuffer(window)
        self.assertEqual(normal_buffer, normal * ratio)

        window.showMaximized()
        wait_until(lambda: window.isMaximized() and window.size() == maximized)
        QTest.qWait(500)
        margins = window.windowHandle().frameMargins()
        self.assertEqual(window.size() + QSize(margins.left() + margins.right(),
                                              margins.top() + margins.bottom()), frame_size)
        texture, buffer_size = content_framebuffer(window)
        # This fails without the workaround: the texture retains normal's
        # smaller size even though Qt renders using the maximized viewport.
        self.assertEqual(buffer_size, maximized * ratio)
        for _ in range(3):
            window.update()
            QTest.qWait(50)
            self.assertEqual(content_framebuffer(window), (texture, buffer_size))
        self.assertIs(window.current_reader(), reader)
        self.assertAlmostEqual(reader.view.zoomFactor(), 1.3)
        self.assertAlmostEqual(javascript(reader, "window.scrollY"), 900, delta=5)
        self.assert_stable_window()

    def test_same_client_maximize_repaints_margin_reallocated_backing_store(self):
        if self.app.platformName() not in {"wayland", "wayland-egl"} or qVersion() != "6.11.2":
            self.skipTest("Pixel regression for Qt 6.11.2 Wayland decoration-margin changes")
        self.show_window()
        window = self.window
        if not window.windowHandle().isExposed():
            self.skipTest("Requires an exposed Wayland window for natural backing-store paints")
        reader = self.open_document(self.first)
        reader._set_zoom(1.3)
        self.scroll_to(reader, 900)
        page = reader.page
        native_id = int(window.internalWinId())
        guard = window._window_geometry_guard

        # Deliberately make the normal client as large as the maximized client.
        # Suspend only work-area correction so it cannot resize this synthetic
        # normal window. Keep the native Expose observer and visual-repair timer
        # running: those are the production behavior this regression verifies.
        timers = (guard._check_timer, guard._retry_timer)
        previous_blocks = []
        for timer in timers:
            timer.stop()
            previous_blocks.append(timer.blockSignals(True))
        try:
            window.showMaximized()
            wait_until(window.isMaximized)
            QTest.qWait(700)
            maximized_size = window.size()
            maximized_margins = window.windowHandle().frameMargins()
            window.showNormal()
            wait_until(lambda: not window.isMaximized())
            QTest.qWait(300)
            normal_margins = window.windowHandle().frameMargins()
            if normal_margins == maximized_margins:
                self.skipTest("Compositor does not change native margins when maximizing")
            window.resize(maximized_size)
            wait_until(lambda: window.size() == maximized_size)
            # Let the normal-size full paint complete before changing only the
            # native decoration margins; otherwise a pending full paint masks
            # the Qt SHM allocation/damage bug.
            QTest.qWait(450)
            normal_restore_size = window.normalGeometry().size()
            healthy = wayland_backing_store_image(window)
            self.assertLess(black_or_transparent_ratio(healthy, window, window.statusBar()), 0.01)
            viewport = reader.outline.viewport()
            viewport_top = QRect(8, 0, max(1, viewport.width() - 16), min(48, viewport.height()))
            self.assertLess(black_or_transparent_ratio(healthy, window, viewport, viewport_top), 0.01)

            window.showMaximized()
            wait_until(lambda: window.isMaximized()
                       and window.windowHandle().frameMargins() == maximized_margins)
            self.assertEqual(window.size(), maximized_size)
            # Only a small raster update: without the production visual repair,
            # Qt allocates a cleared backing image for the new native margins
            # yet regards the unchanged client-size contents as already valid.
            # The status bar/outline remain transparent even though dimensions,
            # widget visibility, and EGL surface sizes all look correct.
            window.tabs.tabBar().update(window.tabs.tabBar().tabRect(0))
            QTest.qWait(500)
            observed = wayland_backing_store_image(window)
            self.assertEqual(observed.size(), maximized_size * observed.devicePixelRatioF())
            self.assertLess(
                black_or_transparent_ratio(observed, window, window.statusBar()), 0.01,
                "Same-client maximization left the status-bar raster pixels black/transparent",
            )
            self.assertLess(
                black_or_transparent_ratio(observed, window, viewport, viewport_top), 0.01,
                "Same-client maximization left the outline viewport black/transparent",
            )
            self.assertEqual(int(window.internalWinId()), native_id)
            self.assertIs(window.current_reader(), reader)
            self.assertIs(reader.page, page)
            self.assertAlmostEqual(reader.view.zoomFactor(), 1.3)
            self.assertAlmostEqual(javascript(reader, "window.scrollY"), 900, delta=5)
            self.assert_stable_window()

            window.showNormal()
            wait_until(lambda: not window.isMaximized() and window.size() == normal_restore_size)
            self.assertEqual(window.normalGeometry().size(), normal_restore_size)
            self.assertIs(reader.page, page)
            self.assertAlmostEqual(reader.view.zoomFactor(), 1.3)
            self.assertAlmostEqual(javascript(reader, "window.scrollY"), 900, delta=5)
            self.assert_stable_window()
        finally:
            for timer, previous in zip(timers, previous_blocks):
                timer.stop()
                timer.blockSignals(previous)


if __name__ == "__main__":
    unittest.main()
