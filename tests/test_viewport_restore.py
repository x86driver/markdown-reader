"""Preserve real WebEngine reading positions through transient viewport changes."""

import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from contextlib import contextmanager
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, QSettings, Qt
from PySide6.QtGui import QKeyEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from markdown_finder.app import FinderWindow, configure_application


def wait_until(predicate, timeout=12, message="Viewport recovery condition timed out"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return
        QTest.qWait(10)
    raise AssertionError(message)


def javascript(reader, source):
    result = []
    reader.page.runJavaScript(source, result.append)
    wait_until(lambda: bool(result))
    return result[0]


def viewport(reader):
    return json.loads(javascript(reader, """
        JSON.stringify((() => {
            const headings = [...document.querySelectorAll('h2')];
            const heading = headings.filter(item => item.getBoundingClientRect().top <= 0).at(-1);
            return {x: window.scrollX, y: window.scrollY, width: window.innerWidth,
                    height: window.innerHeight, documentHeight: document.documentElement.scrollHeight,
                    heading: heading?.id, headingTop: heading?.getBoundingClientRect().top};
        })())
    """))


@contextmanager
def deferred_javascript_results(reader):
    """Run genuine renderer requests while holding their asynchronous replies."""
    pending = []
    run = reader.page.runJavaScript

    def defer(source, *arguments):
        # Let input-listener setup and outline tracking finish. Delay only a
        # genuine viewport query/apply reply; otherwise stopping the setup
        # callback would prevent a measurement from ever being issued.
        if arguments and callable(arguments[-1]) and "innerWidth" in source:
            callback = arguments[-1]
            run(source, *arguments[:-1], lambda result: pending.append((source, callback, result)))
        else:
            run(source, *arguments)

    with patch.object(reader.page, "runJavaScript", side_effect=defer):
        yield pending


class ViewportRestoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)
        configure_application(cls.app)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="reader-viewport-")
        self.root = Path(self.tmp.name)
        self.document = self.root / "deep.md"
        # Wrapping paragraphs are essential: a narrow transient viewport first
        # changes scroll anchoring, then fit width changes the CSS layout again.
        paragraph = "Temporary paragraph explains reading position across resize and zoom changes. " * 5
        self.document.write_text(
            "# Deep viewport recovery\n\n" + "\n\n".join(
                f"## Section {index}\n\n{paragraph}" for index in range(650)
            ), encoding="utf-8",
        )
        settings = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        self.window = FinderWindow(self.root, settings=settings, auto_scan=False)
        # Reproduce captured client sizes even on an 800x800 offscreen desktop;
        # these tests exercise reader recovery independently of work-area policy.
        self.window._window_geometry_guard.stop()
        self.window.resize(1920, 944)
        self.window.show()
        self.reader = self.window.open_document(self.document)
        wait_until(lambda: self.reader.loaded)

    def tearDown(self):
        self.window.close()
        wait_until(lambda: not self.window.isVisible() and not self.window._background_busy())
        self.window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QTest.qWait(40)
        self.tmp.cleanup()

    def settle(self):
        reader = self.reader
        wait_until(lambda: not reader.viewport_restore_pending and not reader.session_restore_pending)
        wait_until(lambda: not reader.fit_width_timer.isActive())
        wait_until(lambda: abs(viewport(reader)["width"] - reader.view.width() / reader.view.zoomFactor()) < 2)
        wait_until(lambda: abs(reader._css_scroll_position()[1] - viewport(reader)["y"]) < 1)

    def position(self, y=90000, *, fit=True):
        reader = self.reader
        self.window.tabs.setCurrentWidget(reader)
        self.window.resize(1920, 944)
        reader.fit_width_button.setChecked(fit)
        if fit:
            wait_until(lambda: abs(reader.view.zoomFactor() - reader.view.width() / 948) < 0.00001)
        else:
            reader._set_zoom(1686 / 948, automatic=True)
        self.settle()
        javascript(reader, f"window.scrollTo(0, {y}); true")
        wait_until(lambda: abs(viewport(reader)["y"] - y) < 1)
        wait_until(lambda: abs(reader._css_scroll_position()[1] - y) < 1)
        return viewport(reader)

    def resize_cycle(self):
        for width, height in ((1715, 828), (1898, 922), (1920, 944)):
            self.window.resize(width, height)
            # Allow real renderer reflow and the 60ms fit-width debounce at each
            # stage; issuing all resizes in one turn would hide the regression.
            QTest.qWait(110)

    def assert_position(self, expected):
        self.settle()
        actual = viewport(self.reader)
        self.assertAlmostEqual(actual["y"], expected["y"], delta=1)
        self.assertAlmostEqual(self.reader._css_scroll_position()[1], expected["y"], delta=1)
        self.assertEqual(actual["heading"], expected["heading"])
        self.assertAlmostEqual(actual["headingTop"], expected["headingTop"], delta=1)

    def test_deep_fit_width_survives_repeated_viewport_cycles(self):
        expected = self.position()
        zoom = self.reader.view.zoomFactor()
        for _ in range(2):
            self.resize_cycle()
            self.assert_position(expected)
            self.assertTrue(self.reader.fit_width_button.isChecked())
            self.assertAlmostEqual(self.reader.view.zoomFactor(), zoom)

    def test_owned_recovery_preserves_manual_zoom_and_reading_position(self):
        expected = self.position(fit=False)
        zoom = self.reader.view.zoomFactor()
        self.reader.begin_viewport_recovery()
        self.resize_cycle()
        self.reader.end_viewport_recovery()
        self.assert_position(expected)
        self.assertFalse(self.reader.fit_width_button.isChecked())
        self.assertAlmostEqual(self.reader.view.zoomFactor(), zoom)

    def near_bottom(self):
        self.position()
        current = viewport(self.reader)
        return self.position(current["documentHeight"] - current["height"] - 8)

    def test_height_clamp_during_owned_recovery_keeps_original_target(self):
        expected = self.near_bottom()
        self.reader.begin_viewport_recovery()
        self.window.resize(1920, 2444)
        wait_until(lambda: viewport(self.reader)["y"] < expected["y"] - 100)
        self.assertTrue(self.reader.viewport_restore_pending)
        self.assertAlmostEqual(self.reader.session_state()["scroll_y"], expected["y"], delta=1)
        self.window.resize(1920, 944)
        self.reader.end_viewport_recovery()
        self.assert_position(expected)

    def test_final_viewport_clamp_completes_recovery_at_reachable_position(self):
        expected = self.near_bottom()
        self.reader.begin_viewport_recovery()
        self.window.resize(1920, 2444)
        wait_until(lambda: viewport(self.reader)["y"] < expected["y"] - 100)
        self.reader.end_viewport_recovery()
        self.settle()
        actual = viewport(self.reader)
        maximum = actual["documentHeight"] - actual["height"]
        self.assertAlmostEqual(actual["y"], maximum, delta=2)
        self.assertAlmostEqual(self.reader.session_state()["scroll_y"], actual["y"], delta=1)
        self.assertFalse(self.reader.viewport_restore_pending)

    def test_hidden_reader_keeps_target_until_its_viewport_is_visible(self):
        expected = self.position()
        self.reader.begin_viewport_recovery()
        self.window.tabs.setCurrentWidget(self.window.finder_panel)
        self.resize_cycle()
        self.reader.end_viewport_recovery()
        QTest.qWait(150)
        self.assertTrue(self.reader.viewport_restore_pending)
        self.assertAlmostEqual(self.reader.session_state()["scroll_y"], expected["y"], delta=1)
        self.window.tabs.setCurrentWidget(self.reader)
        self.assert_position(expected)

    def test_session_snapshot_uses_pinned_css_target_during_zoom_transition(self):
        expected = self.position()
        self.reader.begin_viewport_recovery()
        for width, height in ((1715, 828), (1898, 922), (1920, 944)):
            self.window.resize(width, height)
            QTest.qWait(75)
            saved = self.reader.session_state()
            self.assertAlmostEqual(saved["scroll_y"], expected["y"], delta=1)
            self.assertTrue(saved["fit_width"])
        self.reader.end_viewport_recovery()
        self.assert_position(expected)

    def test_window_recovery_persists_each_tabs_pinned_position_to_qsettings(self):
        first = self.reader
        first_position = self.position()
        second_path = self.root / "second.md"
        second_path.write_text(self.document.read_text(encoding="utf-8"), encoding="utf-8")
        second = self.window.open_document(second_path)
        wait_until(lambda: second.loaded)
        second.fit_width_button.setChecked(True)
        wait_until(lambda: abs(second.view.zoomFactor() - second.view.width() / 948) < 0.00001)
        wait_until(lambda: not second.viewport_restore_pending)
        javascript(second, "window.scrollTo(0, 5000); true")
        wait_until(lambda: abs(viewport(second)["y"] - 5000) < 1)
        wait_until(lambda: abs(second._css_scroll_position()[1] - 5000) < 1)
        second_position = viewport(second)
        self.window.tabs.setCurrentWidget(first)
        self.settle()

        def saved_positions():
            self.window.save_session()
            # Re-open the INI rather than inspect a Python session dict: this
            # verifies the records delivered to the actual persistence layer.
            settings = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
            settings.sync()
            saved = json.loads(settings.value("reader_session"))
            return {item["path"]: item["scroll_y"] for item in saved["tabs"]}

        # Exercise FinderWindow's real fan-out to all live tabs. The fixture's
        # geometry guard is stopped only to allow captured native viewport sizes
        # on an offscreen desktop; reader begin/end methods are not called here.
        self.window._begin_viewport_recovery()
        self.window.resize(1715, 828)
        QTest.qWait(75)
        during = saved_positions()
        self.assertAlmostEqual(during[str(self.document)], first_position["y"], delta=1)
        self.assertAlmostEqual(during[str(second_path)], second_position["y"], delta=1)
        for width, height in ((1898, 922), (1920, 944)):
            self.window.resize(width, height)
            QTest.qWait(110)
        self.window._end_viewport_recovery()
        self.assert_position(first_position)
        self.assertTrue(second.viewport_restore_pending)
        after = saved_positions()
        self.assertAlmostEqual(after[str(self.document)], first_position["y"], delta=1)
        self.assertAlmostEqual(after[str(second_path)], second_position["y"], delta=1)

        self.window.tabs.setCurrentWidget(second)
        wait_until(lambda: not second.viewport_restore_pending)
        self.assertAlmostEqual(viewport(second)["y"], second_position["y"], delta=1)
        self.assertAlmostEqual(second._css_scroll_position()[1], second_position["y"], delta=1)
        self.assertEqual(viewport(second)["heading"], second_position["heading"])

    def issued_recovery_results(self, pending):
        return any("innerWidth" in source for source, _, _ in pending)

    def start_deferred_recovery(self, pending):
        self.reader.begin_viewport_recovery()
        self.reader.end_viewport_recovery()
        wait_until(lambda: self.issued_recovery_results(pending),
                   message="Recovery did not issue a real viewport measurement")

    def test_user_navigation_invalidates_already_issued_recovery_callbacks(self):
        for action in ("wheel", "key", "anchor", "manual_zoom"):
            with self.subTest(action=action):
                self.position()
                with deferred_javascript_results(self.reader) as pending:
                    self.start_deferred_recovery(pending)
                if action == "wheel":
                    event = QWheelEvent(QPointF(30, 30), QPointF(30, 30), QPoint(), QPoint(0, -120),
                                        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                                        Qt.ScrollPhase.ScrollUpdate, False)
                    QCoreApplication.sendEvent(self.reader.view, event)
                elif action == "key":
                    event = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_PageDown,
                                      Qt.KeyboardModifier.NoModifier)
                    QCoreApplication.sendEvent(self.reader.view, event)
                elif action == "anchor":
                    self.reader.scroll_to_anchor("")
                else:
                    self.reader.zoom_in()
                self.assertFalse(self.reader.viewport_restore_pending)
                javascript(self.reader, "window.scrollTo(0, 5000); true")
                wait_until(lambda: abs(viewport(self.reader)["y"] - 5000) < 1)
                for _, callback, value in pending:
                    callback(value)
                QTest.qWait(250)
                self.assertFalse(self.reader.viewport_restore_pending)
                self.assertAlmostEqual(viewport(self.reader)["y"], 5000, delta=1)

    def test_renderer_input_revision_cancels_recovery_without_a_qt_input_event(self):
        self.position()
        with deferred_javascript_results(self.reader) as pending:
            self.start_deferred_recovery(pending)
        # Deliver input inside the renderer after measurement was issued. This
        # does not traverse DocumentTab's Qt event filter or change its Python
        # cancellation token, so the renderer-side input revision must prevent
        # the pending restore from issuing a stale scrollTo.
        javascript(self.reader, """
            window.dispatchEvent(new WheelEvent('wheel', {deltaY: 120, bubbles: true}));
            window.scrollTo(0, 5000); true
        """)
        self.assertTrue(self.reader.viewport_restore_pending)
        wait_until(lambda: abs(viewport(self.reader)["y"] - 5000) < 1)
        for _, callback, value in pending:
            callback(value)
        wait_until(lambda: not self.reader.viewport_restore_pending)
        QTest.qWait(250)
        self.assertAlmostEqual(viewport(self.reader)["y"], 5000, delta=1)

    def test_reload_and_close_invalidate_outstanding_recovery_results(self):
        self.position()
        with deferred_javascript_results(self.reader) as pending:
            self.start_deferred_recovery(pending)
        generation = self.reader._generation
        self.reader.reload_document()
        self.assertGreater(self.reader._generation, generation)
        with patch.object(self.reader.page, "runJavaScript", wraps=self.reader.page.runJavaScript) as run:
            for _, callback, value in pending:
                callback(value)
            run.assert_not_called()
        wait_until(lambda: self.reader.loaded)
        self.settle()
        javascript(self.reader, "window.scrollTo(0, 5000); true")
        wait_until(lambda: abs(viewport(self.reader)["y"] - 5000) < 1)
        QTest.qWait(200)
        self.assertAlmostEqual(viewport(self.reader)["y"], 5000, delta=1)

        with deferred_javascript_results(self.reader) as pending:
            self.start_deferred_recovery(pending)
        self.reader.begin_close()
        with patch.object(self.reader.page, "runJavaScript", wraps=self.reader.page.runJavaScript) as run:
            for _, callback, value in pending:
                callback(value)
            run.assert_not_called()
        # Closing keeps the pinned target available to synchronous snapshots;
        # invalidating callbacks and stopping all further JS is the contract.
        self.assertTrue(self.reader._closing)


if __name__ == "__main__":
    unittest.main()
