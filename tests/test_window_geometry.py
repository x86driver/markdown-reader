"""Window state and work-area recovery with isolated widgets/settings."""

import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, PropertyMock, patch

from PySide6.QtCore import QCoreApplication, QEvent, QMargins, QObject, QRect, QSettings, QSize, Qt, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QMainWindow, QTreeWidget

from markdown_finder.app import FinderWindow, configure_application
from markdown_finder.window_geometry import WindowGeometryGuard


def wait_until(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return
        QTest.qWait(10)
    raise AssertionError("Window bounds did not recover")


class DesktopScreen(QObject):
    geometryChanged = Signal(QRect)
    availableGeometryChanged = Signal(QRect)
    logicalDotsPerInchChanged = Signal(float)

    def __init__(self, area=QRect(0, 30, 1920, 970)):
        super().__init__()
        self.area = QRect(area)

    def geometry(self):
        return QRect(self.area)

    def availableGeometry(self):
        return QRect(self.area)


class WindowGeometryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)
        configure_application(cls.app)

    def setUp(self):
        self.window = QMainWindow()
        self.window.setMinimumSize(760, 540)
        self.window.setGeometry(130, 120, 900, 620)
        self.screen = DesktopScreen()
        self.screen_patch = patch.object(self.window, "screen", return_value=self.screen)
        self.screen_mock = self.screen_patch.start()
        self.guard = WindowGeometryGuard(self.window)
        self.window.show()
        QTest.qWait(250)

    def tearDown(self):
        self.guard.stop()
        self.window.close()
        self.screen_patch.stop()
        self.window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_unexpected_fullscreen_returns_to_normal_size(self):
        geometry = self.window.geometry()
        self.window.showFullScreen()
        self.assertTrue(self.window.isFullScreen())
        wait_until(lambda: not self.window.isFullScreen())
        QTest.qWait(250)
        self.assertFalse(self.window.isMaximized())
        self.assertEqual(self.window.geometry(), geometry)

    def test_fullscreen_from_maximized_restores_maximized_state(self):
        self.window.showMaximized()
        QTest.qWait(250)
        normal = self.window.normalGeometry()
        self.window.showFullScreen()
        wait_until(lambda: not self.window.isFullScreen() and self.window.isMaximized())
        self.window.showNormal()
        self.assertEqual(self.window.geometry(), normal)

    def test_work_area_change_fits_frame_and_keeps_negative_screen_origin(self):
        self.screen.area = QRect(-1920, 30, 1920, 970)
        self.window.setGeometry(-1400, 100, 900, 620)
        QApplication.processEvents()
        original = self.window.geometry()
        self.screen.availableGeometryChanged.emit(self.screen.area)
        QTest.qWait(350)
        self.assertEqual(self.window.geometry(), original)

        self.screen.area = QRect(-1280, 40, 1280, 760)
        self.window.setGeometry(-400, 600, 1200, 900)
        self.screen.availableGeometryChanged.emit(self.screen.area)
        wait_until(lambda: self.screen.area.contains(self.window.frameGeometry()))
        self.assertFalse(self.window.isMaximized())

    def test_small_work_area_temporarily_lowers_minimum_size(self):
        self.screen.area = QRect(0, 30, 640, 450)
        self.screen.geometryChanged.emit(self.screen.area)
        wait_until(lambda: self.screen.area.contains(self.window.frameGeometry()))
        self.assertLess(self.window.minimumWidth(), 760)
        self.assertLess(self.window.minimumHeight(), 540)
        self.screen.area = QRect(0, 30, 1920, 970)
        self.screen.geometryChanged.emit(self.screen.area)
        wait_until(lambda: self.window.minimumSize() == QSize(760, 540))

    def test_resume_reconfigures_maximized_window_without_hiding_it(self):
        self.window.showMaximized()
        QTest.qWait(250)
        native_id = int(self.window.winId())
        states = []
        self.window.windowHandle().windowStateChanged.connect(states.append)
        self.guard._prepare_for_sleep(True)
        QTest.qWait(250)
        self.assertEqual(states, [])
        self.guard._prepare_for_sleep(False)
        wait_until(lambda: Qt.WindowState.WindowNoState in states and self.window.isMaximized())
        self.assertEqual(int(self.window.winId()), native_id)
        self.assertTrue(self.window.isVisible())
        self.assertFalse(self.window.isFullScreen())

    def test_activation_and_resume_preserve_healthy_normal_window(self):
        geometry = self.window.geometry()
        with patch.object(self.window, "setWindowState", wraps=self.window.setWindowState) as change:
            self.app.applicationStateChanged.emit(Qt.ApplicationState.ApplicationActive)
            self.guard._prepare_for_sleep(False)
            QTest.qWait(1600)
            change.assert_not_called()
        self.assertEqual(self.window.geometry(), geometry)

    def test_sleep_and_desktop_recovery_hold_until_existing_retry_and_check_settle(self):
        transitions = []
        self.guard.recovery_started.connect(lambda: transitions.append("started"))
        self.guard.recovery_finished.connect(lambda: transitions.append("finished"))
        self.guard._prepare_for_sleep(True)
        self.guard._prepare_for_sleep(True)
        self.guard._maybe_finish_recovery()
        self.assertEqual(transitions, ["started"])
        self.assertTrue(self.guard._recovery_active)
        self.guard._prepare_for_sleep(False)
        self.guard._desktop_changed()
        QTest.qWait(400)
        self.assertTrue(self.guard._recovery_active)
        self.assertEqual(transitions, ["started"])
        wait_until(lambda: not self.guard._recovery_active)
        self.assertEqual(transitions, ["started", "finished"])
        self.assertFalse(self.guard._retry_timer.isActive())
        self.assertFalse(self.guard._check_timer.isActive())
        self.assertFalse(self.guard._repaint_timer.isActive())

    def test_recovery_cannot_finish_while_native_ack_or_work_area_query_is_pending(self):
        transitions = []
        self.guard.recovery_started.connect(lambda: transitions.append("started"))
        self.guard.recovery_finished.connect(lambda: transitions.append("finished"))
        self.guard._retry_timer.stop()
        self.guard._check_timer.stop()
        self.guard._repaint_timer.stop()
        self.guard._begin_recovery()
        self.guard._remaximizing = True
        self.guard._maximizing_requested = True
        self.guard._maybe_finish_recovery()
        self.assertTrue(self.guard._recovery_active)
        self.guard._remaximizing = False
        self.guard._maximizing_requested = False
        with patch.object(type(self.guard._work_area_probe), "pending", new_callable=PropertyMock) as pending:
            pending.return_value = True
            self.guard._maybe_finish_recovery()
            self.assertTrue(self.guard._recovery_active)
            pending.return_value = False
            self.guard._maybe_finish_recovery()
        self.assertFalse(self.guard._recovery_active)
        self.assertEqual(transitions, ["started", "finished"])

    def test_stop_releases_recovery_even_while_sleeping_and_awaiting_ack(self):
        transitions = []
        self.guard.recovery_started.connect(lambda: transitions.append("started"))
        self.guard.recovery_finished.connect(lambda: transitions.append("finished"))
        self.guard._prepare_for_sleep(True)
        self.guard._remaximizing = True
        self.guard._maximizing_requested = True
        self.guard.stop()
        self.assertFalse(self.guard._recovery_active)
        self.assertEqual(transitions, ["started", "finished"])
        self.guard._maybe_finish_recovery()
        self.assertEqual(transitions, ["started", "finished"])

    def test_reactivation_preserves_healthy_maximized_window_without_roundtrip(self):
        self.window.showMaximized()
        QTest.qWait(450)
        size = self.window.size()
        with patch.object(self.window, "setWindowState", wraps=self.window.setWindowState) as change:
            for _ in range(2):
                QCoreApplication.sendEvent(self.window, QEvent(QEvent.Type.WindowDeactivate))
                QCoreApplication.sendEvent(self.window, QEvent(QEvent.Type.WindowActivate))
                self.app.applicationStateChanged.emit(Qt.ApplicationState.ApplicationActive)
            QTest.qWait(1600)
            change.assert_not_called()
        self.assertTrue(self.window.isMaximized())
        self.assertEqual(self.window.size(), size)

    def test_recorded_dock_overflow_recovers_on_window_activation(self):
        # Qt's availableGeometry stays at 1080, exactly as in the live incident.
        self.screen.area = QRect(0, 0, 1920, 1080)
        self.window.showMaximized()
        QTest.qWait(450)
        native_id = int(self.window.winId())
        with patch.object(self.guard._work_area_probe, "area", return_value=QRect(0, 32, 1920, 982)), \
                patch.object(self.window, "geometry", return_value=QRect(0, 0, 1920, 1010)), \
                patch.object(self.window.windowHandle(), "frameMargins", return_value=QMargins(0, 38, 0, 0)), \
                patch.object(self.window, "setWindowState", wraps=self.window.setWindowState) as change:
            QCoreApplication.sendEvent(self.window, QEvent(QEvent.Type.WindowActivate))
            QTest.qWait(650)
            # Includes a second bad configure: the cooldown prevents a loop.
            self.assertEqual(change.call_count, 2)
            self.assertFalse(change.call_args_list[0].args[0] & Qt.WindowState.WindowMaximized)
            self.assertTrue(change.call_args_list[1].args[0] & Qt.WindowState.WindowMaximized)
        self.assertEqual(int(self.window.winId()), native_id)
        self.assertTrue(self.window.isVisible())

    def test_confirmed_healthy_work_area_avoids_activation_and_resume_roundtrip(self):
        self.screen.area = QRect(0, 0, 1920, 1080)
        self.window.showMaximized()
        QTest.qWait(450)
        with patch.object(self.guard._work_area_probe, "area", return_value=QRect(0, 32, 1920, 982)), \
                patch.object(self.window, "geometry", return_value=QRect(0, 0, 1920, 944)), \
                patch.object(self.window, "frameGeometry", return_value=QRect(-11, -49, 1942, 1004)), \
                patch.object(self.window.windowHandle(), "frameMargins", return_value=QMargins(0, 38, 0, 0)), \
                patch.object(self.window, "setWindowState", wraps=self.window.setWindowState) as change:
            self.guard._prepare_for_sleep(False)
            QCoreApplication.sendEvent(self.window, QEvent(QEvent.Type.WindowActivate))
            self.app.applicationStateChanged.emit(Qt.ApplicationState.ApplicationActive)
            QTest.qWait(1600)
            change.assert_not_called()

    def test_native_zero_margins_are_valid_and_absent_handle_falls_back_without_creation(self):
        geometry = self.window.geometry()
        cached_frame = geometry.adjusted(-11, -49, 11, 11)
        with patch.object(self.window, "frameGeometry", return_value=cached_frame), \
                patch.object(self.window.windowHandle(), "frameMargins", return_value=QMargins()):
            self.assertEqual(self.guard._native_frame(), (geometry, (0, 0)))
        with patch.object(self.window, "windowHandle", return_value=None), \
                patch.object(self.window, "frameGeometry", return_value=cached_frame), \
                patch.object(self.window, "winId", side_effect=AssertionError("Created native window")):
            self.assertEqual(self.guard._native_frame(), (cached_frame, (22, 60)))

    def test_late_normal_configure_preserves_geometry_until_native_maximize_ack(self):
        saved = self.guard._normal_geometry
        handle = self.window.windowHandle()
        # Feed native acknowledgements explicitly, without the offscreen QPA's
        # automatically queued state report racing the controlled sequence.
        handle.removeEventFilter(self.guard)
        self.guard._maximized = True
        self.guard._remaximizing = True
        self.guard._normal_acknowledged = True
        with patch.object(QApplication, "platformName", return_value="wayland"):
            self.guard._finish_maximize()
        self.assertTrue(self.window.isMaximized())
        self.assertTrue(self.guard._remaximizing)
        self.assertTrue(self.guard._maximizing_requested)

        # An older fullscreen -> normal configure can arrive after the app
        # has already requested maximize. Neither it nor its resize is user
        # intent, and both must remain inside the owned repair.
        late_normal = Mock()
        late_normal.type.return_value = QEvent.Type.WindowStateChange
        late_normal.spontaneous.return_value = True
        late_normal.oldState.return_value = Qt.WindowState.WindowFullScreen
        with patch.object(self.window, "windowState", return_value=Qt.WindowState.WindowNoState), \
                patch.object(self.window, "geometry", return_value=QRect(0, 0, 1920, 1042)):
            self.guard.eventFilter(self.window, late_normal)
            self.guard._remember_normal_geometry()
        self.assertEqual(self.guard._normal_geometry, saved)
        self.assertTrue(self.guard._maximized)

        event = Mock()
        event.type.return_value = QEvent.Type.WindowStateChange
        event.spontaneous.return_value = True
        with patch.object(handle, "windowStates", return_value=Qt.WindowState.WindowNoState):
            self.guard.eventFilter(handle, event)
        self.assertFalse(self.guard._maximize_acknowledged)
        QTest.qWait(100)
        self.assertTrue(self.guard._remaximizing)

        with patch.object(handle, "windowStates", return_value=Qt.WindowState.WindowMaximized):
            event.spontaneous.return_value = False
            self.guard.eventFilter(handle, event)
            self.assertFalse(self.guard._maximize_acknowledged)
            event.spontaneous.return_value = True
            self.guard.eventFilter(handle, event)
        self.assertTrue(self.guard._remaximizing)  # Native dispatch is not finished yet.
        QTest.qWait(100)
        self.assertFalse(self.guard._remaximizing)
        self.assertFalse(self.guard._maximizing_requested)
        self.assertEqual(self.guard._normal_geometry, saved)
        handle.installEventFilter(self.guard)
        self.window.showNormal()
        wait_until(lambda: self.window.geometry().size() == saved.size())

    def test_explicit_normal_or_minimize_cancels_owned_maximize_without_reopening(self):
        saved = self.guard._normal_geometry
        for minimize in (False, True):
            with self.subTest(minimize=minimize):
                self.guard._maximized = True
                self.guard._remaximizing = True
                self.guard._normal_acknowledged = True
                with patch.object(QApplication, "platformName", return_value="wayland"):
                    self.guard._finish_maximize()
                self.assertTrue(self.guard._maximizing_requested)
                if minimize:
                    self.window.showMinimized()
                else:
                    self.window.showNormal()
                self.assertFalse(self.guard._maximizing_requested)
                self.assertFalse(self.guard._remaximizing)
                QTest.qWait(250)
                self.assertEqual(self.window.isMinimized(), minimize)
                if not minimize:
                    self.assertFalse(self.window.isMaximized())
                self.assertEqual(self.guard._normal_geometry, saved)
                self.window.showNormal()
                wait_until(lambda: self.window.size() == saved.size())

    def test_slow_normal_ack_restarts_maximize_only_after_native_normal_applies(self):
        saved = self.guard._normal_geometry
        handle = self.window.windowHandle()
        handle.removeEventFilter(self.guard)
        self.guard._maximized = True
        self.guard._remaximizing = True
        self.guard._normal_acknowledged = False
        self.guard._maximize_timer.start()
        event = Mock()
        event.type.return_value = QEvent.Type.WindowStateChange
        event.spontaneous.return_value = True
        with patch.object(QApplication, "platformName", return_value="wayland"), \
                patch.object(self.window, "setWindowState", wraps=self.window.setWindowState) as state:
            # The original 100 ms expires before the normal configure. A
            # premature maximize could otherwise be discarded by xdg-shell.
            QTest.qWait(180)
            state.assert_not_called()
            self.assertTrue(self.guard._remaximizing)
            self.assertFalse(self.guard._maximizing_requested)
            self.assertFalse(self.guard._maximize_timer.isActive())
            with patch.object(handle, "windowStates", return_value=Qt.WindowState.WindowNoState):
                self.guard.eventFilter(handle, event)
            state.assert_not_called()  # Do not reenter native configure dispatch.
            QTest.qWait(180)
            state.assert_called_once()
            self.assertTrue(state.call_args.args[0] & Qt.WindowState.WindowMaximized)
            self.assertTrue(self.guard._maximizing_requested)
            self.assertEqual(self.guard._normal_geometry, saved)
            with patch.object(handle, "windowStates", return_value=Qt.WindowState.WindowMaximized):
                self.guard.eventFilter(handle, event)
            QTest.qWait(100)
        self.assertFalse(self.guard._remaximizing)
        self.assertFalse(self.guard._maximizing_requested)
        self.assertEqual(self.guard._normal_geometry, saved)
        handle.installEventFilter(self.guard)

    def test_optimistic_maximize_waits_for_native_state_before_bounds_repair(self):
        handle = self.window.windowHandle()
        handle.removeEventFilter(self.guard)
        self.guard._native_window_state = Qt.WindowState.WindowNoState
        self.window.showMaximized()
        event = Mock()
        event.type.return_value = QEvent.Type.WindowStateChange
        event.spontaneous.return_value = True
        with patch.object(QApplication, "platformName", return_value="wayland"), \
                patch.object(self.guard._work_area_probe, "area", return_value=QRect(0, 32, 1920, 982)), \
                patch.object(self.window, "geometry", return_value=QRect(0, 0, 1920, 1010)), \
                patch.object(handle, "frameMargins", return_value=QMargins(0, 38, 0, 0)), \
                patch.object(self.window, "setWindowState", wraps=self.window.setWindowState) as state:
            self.guard._recover()
            state.assert_not_called()
            self.assertFalse(self.guard._remaximizing)
            with patch.object(handle, "windowStates", return_value=Qt.WindowState.WindowMaximized):
                self.guard.eventFilter(handle, event)
            self.guard._recover()
            state.assert_called_once()
            self.assertFalse(state.call_args.args[0] & Qt.WindowState.WindowMaximized)
            self.assertTrue(self.guard._remaximizing)
        handle.installEventFilter(self.guard)

    def _raster_widgets(self):
        tree = QTreeWidget(self.window)
        self.window.setCentralWidget(tree)
        status = self.window.statusBar()
        label = QLabel("Reading information", status)
        status.addPermanentWidget(label)
        hidden = QLabel("Hidden", self.window)
        hidden.hide()
        disabled = QLabel("Updates disabled", status)
        status.addPermanentWidget(disabled)
        disabled.setUpdatesEnabled(False)
        QTest.qWait(150)
        return tree.viewport(), status, label, hidden, disabled

    def test_same_client_margin_change_refreshes_visible_tree_after_native_dispatch(self):
        viewport, status, label, hidden, disabled = self._raster_widgets()
        handle = self.window.windowHandle()
        geometry = self.window.geometry()
        normal_geometry = self.guard._normal_geometry
        with patch.object(handle, "frameMargins", return_value=QMargins(11, 49, 11, 11)) as margins, \
                patch.object(self.window, "update", wraps=self.window.update) as top_update, \
                patch.object(viewport, "update", wraps=viewport.update) as viewport_update, \
                patch.object(status, "update", wraps=status.update) as status_update, \
                patch.object(label, "update", wraps=label.update) as label_update, \
                patch.object(hidden, "update", wraps=hidden.update) as hidden_update, \
                patch.object(disabled, "update", wraps=disabled.update) as disabled_update:
            self.guard._paint_fingerprint = self.guard._native_paint_fingerprint()
            self.guard.eventFilter(handle, QEvent(QEvent.Type.Expose))
            top_update.assert_not_called()
            # A native configure changes decoration margins after the filter.
            margins.return_value = QMargins(0, 38, 0, 0)
            QTest.qWait(100)
            top_update.assert_called_once_with()
            viewport_update.assert_called_once_with()
            status_update.assert_called_once_with()
            label_update.assert_called_once_with()
            hidden_update.assert_not_called()
            disabled_update.assert_not_called()
            count = self.guard._repaint_count
            for _ in range(100):
                self.guard.eventFilter(handle, QEvent(QEvent.Type.Expose))
            QTest.qWait(100)
            self.assertEqual(self.guard._repaint_count, count)
            self.assertFalse(self.guard._repaint_timer.isActive())
        self.assertEqual(self.window.geometry(), geometry)
        self.assertEqual(self.guard._normal_geometry, normal_geometry)
        self.assertFalse(disabled.updatesEnabled())

    def test_resume_and_retry_refresh_same_size_raster_widgets_without_state_changes(self):
        viewport, status, _, _, _ = self._raster_widgets()
        geometry = self.window.geometry()
        normal_geometry = self.guard._normal_geometry
        with patch.object(self.window, "setWindowState", wraps=self.window.setWindowState) as state, \
                patch.object(viewport, "update", wraps=viewport.update) as viewport_update, \
                patch.object(status, "update", wraps=status.update) as status_update:
            self.guard._prepare_for_sleep(False)
            viewport_update.assert_not_called()
            QTest.qWait(1500)
            self.assertGreaterEqual(viewport_update.call_count, 2)
            self.assertGreaterEqual(status_update.call_count, 2)
            state.assert_not_called()
        self.assertEqual(self.window.geometry(), geometry)
        self.assertEqual(self.guard._normal_geometry, normal_geometry)

    def test_healthy_activation_does_not_refresh_entire_widget_tree(self):
        self._raster_widgets()
        count = self.guard._repaint_count
        for _ in range(3):
            QCoreApplication.sendEvent(self.window, QEvent(QEvent.Type.WindowActivate))
            self.app.applicationStateChanged.emit(Qt.ApplicationState.ApplicationActive)
        QTest.qWait(1500)
        self.assertEqual(self.guard._repaint_count, count)

    def test_minimized_and_disabled_updates_defer_refresh_without_reopening(self):
        self.window.showMinimized()
        QTest.qWait(100)
        count = self.guard._repaint_count
        self.guard._prepare_for_sleep(False)
        QTest.qWait(150)
        self.assertEqual(self.guard._repaint_count, count)
        self.assertTrue(self.window.isMinimized())
        self.assertTrue(self.guard._repaint_pending)
        self.window.showNormal()
        QTest.qWait(150)
        self.window.setUpdatesEnabled(False)
        count = self.guard._repaint_count
        self.guard._schedule_repaint(force=True)
        QTest.qWait(100)
        self.assertEqual(self.guard._repaint_count, count)
        self.assertFalse(self.window.updatesEnabled())
        self.window.setUpdatesEnabled(True)
        self.guard.eventFilter(self.window.windowHandle(), QEvent(QEvent.Type.Expose))
        QTest.qWait(100)
        self.assertGreater(self.guard._repaint_count, count)

    def test_close_and_stop_cancel_pending_repaint_without_reopening(self):
        count = self.guard._repaint_count
        self.window.close()
        self.guard._schedule_repaint(force=True)
        QTest.qWait(100)
        self.assertEqual(self.guard._repaint_count, count)
        self.assertFalse(self.window.isVisible())
        self.guard._schedule_repaint(force=True)
        self.guard.stop()
        QTest.qWait(100)
        self.assertEqual(self.guard._repaint_count, count)
        self.assertFalse(self.guard._repaint_timer.isActive())
        self.assertFalse(self.guard._repaint_pending)

    def test_resume_waits_for_work_area_query_before_changing_window_state(self):
        self.window.showMaximized()
        QTest.qWait(450)
        with patch.object(type(self.guard._work_area_probe), "pending", new_callable=PropertyMock) as pending, \
                patch.object(self.window, "setWindowState", wraps=self.window.setWindowState) as change:
            pending.return_value = True
            self.guard._prepare_for_sleep(False)
            self.guard._recover()
            change.assert_not_called()
            self.assertTrue(self.guard._refresh_maximized)
            pending.return_value = False
            with patch.object(self.guard._work_area_probe, "area", return_value=self.screen.area):
                self.guard._recover()
                change.assert_not_called()
            self.assertFalse(self.guard._refresh_maximized)

    def test_resume_does_not_unminimize_or_reopen_closed_window(self):
        self.window.showMinimized()
        self.guard._prepare_for_sleep(False)
        QTest.qWait(1600)
        self.assertTrue(self.window.isMinimized())
        self.assertFalse(self.guard._recovery_active)
        self.guard.stop()
        self.window.close()
        self.guard._prepare_for_sleep(False)
        self.app.applicationStateChanged.emit(Qt.ApplicationState.ApplicationActive)
        QTest.qWait(300)
        self.assertFalse(self.window.isVisible())

    def test_destroyed_screen_can_be_replaced_before_deferred_recovery(self):
        replacement = DesktopScreen(QRect(0, 30, 1280, 750))
        self.screen_mock.return_value = replacement
        self.screen.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        wait_until(lambda: self.guard._screen is replacement)
        self.assertTrue(replacement.area.contains(self.window.frameGeometry()))
        self.guard.stop()

    def test_wayland_oversized_normal_window_uses_compositor_maximization(self):
        self.window.resize(2200, 1200)
        with patch.object(QApplication, "platformName", return_value="wayland"):
            self.screen.geometryChanged.emit(self.screen.area)
            wait_until(self.window.isMaximized)
        self.assertFalse(self.window.isFullScreen())


class SavedWindowGeometryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)
        configure_application(cls.app)

    def test_legacy_fullscreen_settings_and_immediate_close_are_sanitized(self):
        with tempfile.TemporaryDirectory(prefix="reader-window-state-") as temporary:
            root = Path(temporary)
            settings = QSettings(str(root / "settings.ini"), QSettings.Format.IniFormat)
            legacy = QMainWindow()
            legacy.resize(780, 600)
            legacy.showFullScreen()
            settings.setValue("window_geometry", legacy.saveGeometry())
            legacy.close()
            legacy.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

            for attempt in range(2):
                window = FinderWindow(root, settings=settings, auto_scan=False)
                try:
                    self.assertFalse(window.isFullScreen())
                    window.show()
                    if attempt == 0:
                        # Close before the deferred fullscreen repair runs.
                        window.showFullScreen()
                    window.close()
                    wait_until(lambda: not window.isVisible() and not window._background_busy())
                    self.assertFalse(window.isFullScreen())
                finally:
                    window.close()
                    wait_until(lambda: not window._background_busy())
                    window.deleteLater()
                    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


if __name__ == "__main__":
    unittest.main()
