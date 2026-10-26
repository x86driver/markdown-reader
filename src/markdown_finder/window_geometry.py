"""Recover desktop window bounds without replacing the native surface."""

import sys
import time

from PySide6.QtCore import QObject, QEvent, QSize, QTimer, Qt, Signal, SLOT, Slot
from PySide6.QtWidgets import QApplication, QWidget

from .desktop_workarea import DesktopWorkAreaProbe


_SLEEP_SIGNAL = (
    "org.freedesktop.login1", "/org/freedesktop/login1",
    "org.freedesktop.login1.Manager", "PrepareForSleep",
)


class WindowGeometryGuard(QObject):
    """Keep the reader windowed and reapply desktop bounds after resume.

    Wayland does not expose reliable global positions or dock work areas;
    GNOME's optional XWayland work-area hints supplement QScreen's bounds.
    Maximized windows must be sized by the compositor, rather than by setting
    their geometry to QScreen.availableGeometry().
    """

    recovery_started = Signal()
    recovery_finished = Signal()

    def __init__(self, window: QWidget):
        super().__init__(window)
        self.window = window
        self._stopped = False
        self._recovery_active = False
        self._sleeping = False
        self._remaximizing = False
        self._maximizing_requested = False
        self._maximize_acknowledged = False
        self._normal_acknowledged = False
        self._setting_window_state = False
        self._native_window_state = None
        self._refresh_maximized = False
        self._retry_refresh = False
        self._maximized = window.isMaximized()
        self._normal_geometry = window.normalGeometry()
        self._restore_normal = False
        self._minimum_size = window.minimumSize()
        self._screen = None
        self._handle = None
        self._sleep_connection = None
        self._last_repair_key = None
        self._last_repair_at = float("-inf")
        self._repaint_pending = False
        self._paint_fingerprint = None
        self._last_repaint_at = float("-inf")
        self._repaint_count = 0
        self._repaint_timer = QTimer(self)
        self._repaint_timer.setSingleShot(True)
        self._repaint_timer.setInterval(50)
        self._repaint_timer.timeout.connect(self._refresh_backing_store)
        self._work_area_probe = DesktopWorkAreaProbe(self)
        self._work_area_probe.ready.connect(self._schedule_check)
        self._check_timer = QTimer(self)
        self._check_timer.setSingleShot(True)
        self._check_timer.setInterval(200)
        self._check_timer.timeout.connect(self._recover)
        # Outputs and their scale/work area can settle after the first check.
        self._retry_timer = QTimer(self)
        self._retry_timer.setSingleShot(True)
        self._retry_timer.setInterval(1200)
        self._retry_timer.timeout.connect(self._retry_check)
        self._maximize_timer = QTimer(self)
        self._maximize_timer.setSingleShot(True)
        self._maximize_timer.setInterval(100)
        self._maximize_timer.timeout.connect(self._finish_maximize)

        # Old settings may already contain the unsupported fullscreen state.
        self._leave_fullscreen()
        window.installEventFilter(self)
        app = QApplication.instance()
        app.applicationStateChanged.connect(self._application_state_changed)
        app.screenAdded.connect(self._desktop_changed)
        app.screenRemoved.connect(self._desktop_changed)
        app.primaryScreenChanged.connect(self._desktop_changed)
        self._watch_screen(window.screen())
        if sys.platform.startswith("linux") and app.platformName() in {
            "wayland", "wayland-egl", "xcb",
        }:
            from PySide6.QtDBus import QDBusConnection

            bus = QDBusConnection.systemBus()
            if bus.connect(*_SLEEP_SIGNAL, self, SLOT("_prepare_for_sleep(bool)")):
                self._sleep_connection = bus

    def eventFilter(self, watched, event):
        if self._stopped:
            return False
        kind = event.type()
        if watched is self._handle:
            if kind == QEvent.Type.WindowStateChange and event.spontaneous():
                # QWindow's signal also fires synchronously on setWindowState.
                # This spontaneous native event is the compositor's report.
                state = self._handle.windowStates()
                self._native_window_state = state
                self._schedule_check()
                if not self._remaximizing:
                    return False
                if state & Qt.WindowState.WindowMinimized:
                    self._cancel_maximize_request()
                    return False
                if self._maximizing_requested:
                    self._maximize_acknowledged = bool(state & Qt.WindowState.WindowMaximized
                        and not state & Qt.WindowState.WindowFullScreen)
                    if self._maximize_acknowledged:
                        self._schedule_repaint(force=True)
                elif not state & (Qt.WindowState.WindowMaximized | Qt.WindowState.WindowFullScreen):
                    self._normal_acknowledged = True
                    self._maximize_timer.start()
            elif kind == QEvent.Type.Expose:
                # This filter runs before native configure/expose processing.
                # Read the resulting margins and refresh only after it returns.
                self._schedule_repaint()
            return False
        if watched is not self.window:
            return False
        if kind == QEvent.Type.Show:
            self._bind_native_handle()
            self._schedule_check()
            self._schedule_repaint()
        elif kind == QEvent.Type.WindowActivate:
            self._schedule_check()
            self._retry_timer.start()
        elif kind == QEvent.Type.WindowStateChange:
            if (self._remaximizing and not self._setting_window_state
                    and not event.spontaneous()
                    and self.window.windowState() & (
                        Qt.WindowState.WindowMaximized | Qt.WindowState.WindowMinimized
                        | Qt.WindowState.WindowFullScreen) != Qt.WindowState.WindowMaximized):
                # Respect an explicit state change made while the compositor
                # is still acknowledging our maximize request.
                self._cancel_maximize_request()
            if not self._remaximizing:
                state = self.window.windowState()
                if not state & (Qt.WindowState.WindowFullScreen | Qt.WindowState.WindowMinimized):
                    self._maximized = bool(state & Qt.WindowState.WindowMaximized)
                    if not self._maximized and event.oldState() & Qt.WindowState.WindowMaximized:
                        self._restore_normal = True
                    elif self._maximized and not event.oldState() & (
                        Qt.WindowState.WindowMaximized | Qt.WindowState.WindowFullScreen
                    ):
                        self._normal_geometry = self.window.normalGeometry()
                self._schedule_check()
        elif kind in (QEvent.Type.Resize, QEvent.Type.ScreenChangeInternal):
            self._remember_normal_geometry()
            if self._remaximizing and self._maximize_timer.isActive():
                self._maximize_timer.start()
            else:
                self._schedule_check()
        elif kind == QEvent.Type.Move:
            self._remember_normal_geometry()
        return False

    def _bind_native_handle(self):
        handle = self.window.windowHandle()  # Do not create a surface with winId().
        if handle is self._handle:
            return
        if self._handle is not None:
            try:
                self._handle.removeEventFilter(self)
                self._handle.screenChanged.disconnect(self._desktop_changed)
            except (RuntimeError, TypeError):
                pass  # An earlier native window may already have been deleted.
        self._handle = handle
        self._native_window_state = None
        if handle is not None:
            handle.installEventFilter(self)
            handle.screenChanged.connect(self._desktop_changed)

    def _native_frame(self):
        handle = self.window.windowHandle()
        if handle is not None:
            # QWidget's cached frame strut can retain normal-window margins
            # after a same-client-size maximize. Zero native margins are valid.
            margins = handle.frameMargins()
            return self.window.geometry().marginsAdded(margins), (
                max(0, margins.left() + margins.right()),
                max(0, margins.top() + margins.bottom()),
            )
        frame = self.window.frameGeometry()
        return frame, (max(0, frame.width() - self.window.width()),
                       max(0, frame.height() - self.window.height()))

    def _native_paint_fingerprint(self):
        handle = self.window.windowHandle()
        if handle is None:
            return None
        margins = handle.frameMargins()
        return (self.window.width(), self.window.height(), margins.left(), margins.top(),
                margins.right(), margins.bottom(), handle.devicePixelRatio())

    def _schedule_repaint(self, *, force=False):
        if self._stopped:
            return
        self._repaint_pending |= force
        if not self._repaint_timer.isActive():
            self._repaint_timer.start()

    def _cancel_maximize_request(self):
        self._maximize_timer.stop()
        self._maximizing_requested = False
        self._maximize_acknowledged = False
        self._normal_acknowledged = False
        self._remaximizing = False
        self._schedule_check()

    def _set_owned_window_state(self, state):
        self._setting_window_state = True
        try:
            self.window.setWindowState(state)
        finally:
            self._setting_window_state = False

    def _refresh_backing_store(self):
        try:
            self._refresh_window_backing_store()
        finally:
            self._maybe_finish_recovery()

    def _refresh_window_backing_store(self):
        if self._stopped:
            return
        if self._maximizing_requested and self._maximize_acknowledged:
            # Finish only after QWidget has handled the native state event and
            # its following configure. Late normal acknowledgements/resizes
            # must not overwrite the user's saved normal geometry meanwhile.
            if self.window.isMaximized() and not self.window.isMinimized():
                self._maximizing_requested = False
                self._maximize_acknowledged = False
                self._normal_acknowledged = False
                self._remaximizing = False
                self._maximized = True
                self._schedule_check()
        fingerprint = self._native_paint_fingerprint()
        changed = fingerprint is not None and fingerprint != self._paint_fingerprint
        self._paint_fingerprint = fingerprint
        if not self._repaint_pending and not changed:
            return
        window = self.window
        handle = window.windowHandle()
        if (not window.isVisible() or window.isMinimized() or not window.updatesEnabled()
                or self._remaximizing or (handle is not None and not handle.isExposed())):
            # The next expose/show or the end of a repair can retry, without a
            # polling timer or reopening/minimization changes.
            self._repaint_pending = True
            return
        self._repaint_pending = False
        # A top-level update alone can subtract opaque children from its dirty
        # region. Include viewports and controls to refill a reallocated raster
        # backing store without resizing, toggling updates, or reloading pages.
        for widget in (window, *window.findChildren(QWidget)):
            if (widget.window() is window and widget.isVisible()
                    and widget.updatesEnabled()):
                widget.update()
        self._last_repaint_at = time.monotonic()
        self._repaint_count += 1

    def _remember_normal_geometry(self):
        if not self._remaximizing and not self._restore_normal and not self.window.windowState() & (
            Qt.WindowState.WindowFullScreen | Qt.WindowState.WindowMaximized | Qt.WindowState.WindowMinimized
        ):
            self._normal_geometry = self.window.geometry()

    def _restore_normal_geometry(self):
        if self._normal_geometry.isValid():
            if QApplication.platformName().startswith("wayland"):
                self.window.resize(self._normal_geometry.size())
            else:
                self.window.setGeometry(self._normal_geometry)
        self._restore_normal = False

    def _watch_screen(self, screen):
        if screen is self._screen:
            return
        if self._screen is not None:
            self._screen.geometryChanged.disconnect(self._desktop_changed)
            self._screen.availableGeometryChanged.disconnect(self._desktop_changed)
            self._screen.logicalDotsPerInchChanged.disconnect(self._desktop_changed)
            self._screen.destroyed.disconnect(self._screen_destroyed)
        self._screen = screen
        if screen is not None:
            screen.geometryChanged.connect(self._desktop_changed)
            screen.availableGeometryChanged.connect(self._desktop_changed)
            screen.logicalDotsPerInchChanged.connect(self._desktop_changed)
            screen.destroyed.connect(self._screen_destroyed)

    def _screen_destroyed(self):
        self._screen = None
        self._desktop_changed()

    def _desktop_changed(self, *args):
        if self._stopped:
            return
        self._begin_recovery()
        # screenRemoved is emitted before Qt moves windows to another output.
        # Rebind on the deferred check, after that transition has completed.
        self._refresh_maximized = True
        self._retry_refresh = True
        self._schedule_repaint(force=True)
        self._schedule_check()
        self._retry_timer.start()

    def _application_state_changed(self, state):
        if state == Qt.ApplicationState.ApplicationActive:
            self._schedule_check()
            if not self._stopped:
                self._retry_timer.start()

    @Slot(bool)
    def _prepare_for_sleep(self, sleeping):
        if self._stopped:
            return
        self._sleeping = sleeping
        if sleeping:
            self._begin_recovery()
        else:
            self._desktop_changed()

    def _begin_recovery(self):
        if not self._stopped and not self._recovery_active:
            self._recovery_active = True
            self.recovery_started.emit()

    def _maybe_finish_recovery(self):
        if not self._recovery_active:
            return
        if not self._stopped:
            if (self._sleeping or self._remaximizing or self._maximizing_requested
                    or self._maximize_acknowledged or self._normal_acknowledged
                    or self._work_area_probe.pending
                    or any(timer.isActive() for timer in (
                        self._check_timer, self._retry_timer, self._maximize_timer,
                        self._repaint_timer))):
                return
            if (self.window.isVisible() and not self.window.isMinimized()
                    and QApplication.platformName().startswith("wayland")
                    and self.window.windowHandle() is not None):
                wanted = (Qt.WindowState.WindowFullScreen if self.window.isFullScreen()
                          else Qt.WindowState.WindowMaximized if self.window.isMaximized() else None)
                if wanted is not None and (self._native_window_state is None
                                          or not self._native_window_state & wanted):
                    return  # The pending native report will schedule a check.
        self._recovery_active = False
        self.recovery_finished.emit()

    def _schedule_check(self):
        if not self._stopped and not self._remaximizing:
            self._check_timer.start()

    def _retry_check(self):
        if self._retry_refresh:
            self._schedule_repaint(force=True)
        self._refresh_maximized |= self._retry_refresh
        self._retry_refresh = False
        self._schedule_check()

    def _leave_fullscreen(self):
        state = self.window.windowState()
        if state & Qt.WindowState.WindowFullScreen:
            self._begin_recovery()
            # Passing directly from fullscreen to maximized makes Qt replace
            # normalGeometry with the fullscreen size. Restore normal first.
            self._remaximizing = self._maximized
            self._normal_acknowledged = False
            self._restore_normal = True
            state &= ~(Qt.WindowState.WindowFullScreen | Qt.WindowState.WindowMaximized)
            self._set_owned_window_state(state)
            if self._maximized:
                if self._stopped or not self.window.isVisible():
                    self._restore_normal_geometry()
                    self._set_owned_window_state(state | Qt.WindowState.WindowMaximized)
                    self._remaximizing = False
                else:
                    self._maximize_timer.start()
            return True
        return False

    def _recover(self):
        try:
            self._recover_window()
        finally:
            self._maybe_finish_recovery()

    def _recover_window(self):
        window = self.window
        if self._stopped or self._remaximizing or not window.isVisible() or window.isMinimized():
            return
        self._watch_screen(window.screen())
        if QApplication.platformName().startswith("wayland") and window.windowHandle() is not None:
            wanted = (Qt.WindowState.WindowFullScreen if window.isFullScreen()
                      else Qt.WindowState.WindowMaximized if window.isMaximized() else None)
            if wanted is not None and (self._native_window_state is None
                                      or not self._native_window_state & wanted):
                # Qt reports requested states optimistically. Starting an
                # inverse request before xdg-shell applied the first one can
                # be discarded as a no-op. Its native report schedules a check.
                return
        if self._leave_fullscreen():
            # Let the native configure restore the windowed size before
            # checking it against the current screen.
            self._schedule_check()
            return
        screen = window.screen()
        if screen is None:
            return
        available = screen.availableGeometry()
        if not available.isValid():
            return
        self._work_area_probe.request()
        if self._work_area_probe.pending:
            # Do not force a resume round trip before the desktop query can
            # confirm whether this maximized window actually needs one.
            return
        desktop_area = self._work_area_probe.area(screen)
        if desktop_area is not None:
            available = desktop_area
        if not window.isMaximized() and self._restore_normal:
            self._begin_recovery()
            self._restore_normal_geometry()
        frame, (extra_width, extra_height) = self._native_frame()
        client_space = QSize(
            max(1, available.width() - extra_width),
            max(1, available.height() - extra_height),
        )
        minimum = self._minimum_size.boundedTo(client_space)
        if minimum != window.minimumSize():
            self._begin_recovery()
            window.setMinimumSize(minimum)
        refresh, self._refresh_maximized = self._refresh_maximized, False
        if window.isMaximized():
            # Compare the whole frame, including Qt's client-side decoration.
            # A couple of logical pixels tolerate fractional-scale rounding.
            oversized = (frame.width() > available.width() + 2
                         or frame.height() > available.height() + 2)
            if desktop_area is None and QApplication.platformName().startswith("wayland"):
                oversized |= window.height() >= screen.geometry().height()
            if oversized or (refresh and desktop_area is None):
                key = (id(screen), available.getRect())
                now = time.monotonic()
                # A compositor still settling after unlock may resend the bad
                # size. Do not enter an endless maximize/resize flash loop.
                if key == self._last_repair_key and now - self._last_repair_at < 2.0:
                    return
                self._begin_recovery()
                self._last_repair_key, self._last_repair_at = key, now
                self._remaximizing = True
                self._normal_acknowledged = False
                self._set_owned_window_state(window.windowState() & ~Qt.WindowState.WindowMaximized)
                self._maximize_timer.start()
            return

        size = window.size().boundedTo(client_space)
        oversized = size != window.size()
        if oversized:
            self._begin_recovery()
            window.resize(size)
        if QApplication.platformName().startswith("wayland"):
            if oversized:
                # Let the compositor reserve dock/panel space and place the
                # window on this output. Global move() is unavailable here.
                window.setWindowState(window.windowState() | Qt.WindowState.WindowMaximized)
                self._schedule_repaint(force=True)
            else:
                self._remember_normal_geometry()
            return
        frame = window.frameGeometry()
        left = min(max(frame.left(), available.left()), available.right() - frame.width() + 1)
        top = min(max(frame.top(), available.top()), available.bottom() - frame.height() + 1)
        if (left, top) != (frame.left(), frame.top()):
            self._begin_recovery()
            window.move(left, top)
        self._remember_normal_geometry()

    def _finish_maximize(self):
        if not self._remaximizing:
            return
        if (QApplication.platformName().startswith("wayland")
                and self.window.windowHandle() is not None and not self._normal_acknowledged):
            # xdg-shell compares requests with its last applied state. Sending
            # maximize before the normal configure is applied can be discarded
            # as already maximized. Its native acknowledgement restarts this
            # timer after dispatch, without polling or guessing an ack delay.
            return
        if not self._stopped and self.window.isVisible() and not self.window.isMinimized():
            # A Wayland configure may suggest a different normal size during
            # the round trip. Keep the user's size for later unmaximizing.
            self._restore_normal_geometry()
            self._maximizing_requested = (QApplication.platformName().startswith("wayland")
                                          and self.window.windowHandle() is not None)
            self._maximize_acknowledged = False
            self._set_owned_window_state(self.window.windowState() | Qt.WindowState.WindowMaximized)
        if not self._maximizing_requested:
            self._remaximizing = False
            self._normal_acknowledged = False
        self._schedule_repaint(force=True)
        self._schedule_check()

    def stop(self):
        """Cancel pending repairs before close and sanitize saved geometry."""
        self._stopped = True
        self._check_timer.stop()
        self._retry_timer.stop()
        self._maximize_timer.stop()
        self._repaint_timer.stop()
        self._repaint_pending = False
        self._maximizing_requested = False
        self._maximize_acknowledged = False
        self._normal_acknowledged = False
        self._work_area_probe.stop()
        self._leave_fullscreen()
        if self._remaximizing:
            self._restore_normal_geometry()
            self.window.setWindowState(self.window.windowState() | Qt.WindowState.WindowMaximized)
        elif self._restore_normal and not self.window.isMaximized():
            self._restore_normal_geometry()
        if self._sleep_connection is not None:
            self._sleep_connection.disconnect(*_SLEEP_SIGNAL, self, SLOT("_prepare_for_sleep(bool)"))
            self._sleep_connection = None
        self._sleeping = False
        self._maybe_finish_recovery()
