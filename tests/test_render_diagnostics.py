"""Passive native-render observations without a GUI, context, or native window."""

import ctypes
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from markdown_finder import render_diagnostics as diagnostics


class RenderDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.gui_thread = object()
        self.application = SimpleNamespace(
            thread=lambda: self.gui_thread, platformName=lambda: "wayland",
        )
        margins = SimpleNamespace(left=lambda: 4, top=lambda: 30,
                                  right=lambda: 4, bottom=lambda: 6)
        self.handle = SimpleNamespace(
            width=lambda: 800, height=lambda: 600, frameMargins=lambda: margins,
            devicePixelRatio=lambda: 1.25,
        )
        # These fakes expose no native-window creation or render mutation APIs.
        self.window = SimpleNamespace(windowHandle=lambda: self.handle)
        self.context = SimpleNamespace(surface=lambda: self.handle)
        self.calls = []
        self.egl = SimpleNamespace(
            eglGetCurrentDisplay=self.native_call("display", lambda: 123),
            eglGetCurrentSurface=self.native_call("surface", lambda kind: 456),
            eglQuerySurface=self.native_call("query", self.query_surface),
        )
        self.native_size = {diagnostics._EGL_WIDTH: 1010, diagnostics._EGL_HEIGHT: 795}
        patches = (
            patch.object(diagnostics.sys, "platform", "linux"),
            patch.object(diagnostics.QGuiApplication, "instance", return_value=self.application),
            patch.object(diagnostics.QThread, "currentThread", return_value=self.gui_thread),
            patch.object(diagnostics.QOpenGLContext, "currentContext", return_value=self.context),
            patch.object(diagnostics, "_egl_library", return_value=(self.egl, None)),
        )
        self.mocks = [self.enterContext(item) for item in patches]
        self.loader = self.mocks[-1]

    def native_call(self, name, implementation):
        def call(*arguments):
            self.calls.append((name, arguments))
            return implementation(*arguments)
        return call

    def query_surface(self, display, surface, attribute, output):
        self.assertEqual((display, surface), (123, 456))
        ctypes.cast(output, ctypes.POINTER(ctypes.c_int))[0] = self.native_size[attribute]
        return 1

    def capture(self):
        result = diagnostics.capture_native_render_state(self.window)
        json.dumps(result)  # All branches must remain usable by the socket.
        return result

    def test_matching_context_measures_native_surface_and_margins_without_gl(self):
        result = self.capture()
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["context_surface_matches_window"])
        self.assertEqual(result["window"]["expected_surface_size_physical"], {
            "width": 1010, "height": 795,
        })
        self.assertTrue(result["matches_expected_surface_size"])
        self.assertEqual(result["size_difference_physical"], {"width": 0, "height": 0})
        self.assertEqual([name for name, _ in self.calls], ["display", "surface", "query", "query"])
        self.assertEqual(self.calls[1][1], (diagnostics._EGL_DRAW,))
        self.assertIn("does not measure the Qt content framebuffer", result["scope"])

    def test_surface_mismatch_is_reported_without_repairing_it(self):
        self.native_size[diagnostics._EGL_HEIGHT] = 730
        result = self.capture()
        self.assertEqual(result["status"], "ok")
        self.assertFalse(result["matches_expected_surface_size"])
        self.assertEqual(result["size_difference_physical"]["height"], -65)

    def test_other_context_never_loads_or_calls_egl(self):
        self.context.surface = lambda: object()
        result = self.capture()
        self.assertEqual(result["reason"], "current_context_targets_another_surface")
        self.assertFalse(result["context_surface_matches_window"])
        self.loader.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_no_current_context_never_loads_egl(self):
        self.mocks[3].return_value = None
        self.assertEqual(self.capture()["reason"], "no_current_context")
        self.loader.assert_not_called()

    def test_wrong_thread_does_not_access_window_or_current_context(self):
        self.mocks[2].return_value = object()
        self.window.windowHandle = Mock(side_effect=AssertionError("window inspected off thread"))
        self.assertEqual(self.capture()["reason"], "not_gui_thread")
        self.window.windowHandle.assert_not_called()
        self.mocks[3].assert_not_called()
        self.loader.assert_not_called()

    def test_unsupported_platform_never_inspects_context(self):
        for platform, backend in (("darwin", "cocoa"), ("linux", "xcb"), ("linux", "offscreen")):
            with self.subTest(platform=platform, backend=backend), \
                    patch.object(diagnostics.sys, "platform", platform):
                self.application.platformName = lambda: backend
                result = self.capture()
                self.assertEqual(result["status"], "unsupported")
                self.assertEqual(result["reason"], "requires_linux_wayland")
        self.mocks[3].assert_not_called()
        self.loader.assert_not_called()

    def test_uncreated_window_is_not_created_by_capture(self):
        self.window.windowHandle = lambda: None
        self.assertEqual(self.capture()["reason"], "no_native_window")
        self.loader.assert_not_called()

    def test_missing_egl_library_is_normal_unavailable_result(self):
        self.loader.return_value = (None, "libEGL.so.1 is unavailable")
        result = self.capture()
        self.assertEqual(result["reason"], "egl_library_unavailable")
        self.assertEqual(result["error"], "libEGL.so.1 is unavailable")

    def test_missing_display_or_surface_does_not_query_egl(self):
        for name, reason in (("eglGetCurrentDisplay", "no_current_egl_display"),
                             ("eglGetCurrentSurface", "no_current_egl_draw_surface")):
            with self.subTest(name=name), patch.object(self.egl, name, return_value=None):
                self.calls.clear()
                self.assertEqual(self.capture()["reason"], reason)
                self.assertNotIn("query", [name for name, _ in self.calls])

    def test_failed_query_returns_partial_window_information(self):
        self.egl.eglQuerySurface = lambda *args: 0
        result = self.capture()
        self.assertEqual(result["reason"], "egl_surface_query_failed")
        self.assertIn("window", result)
        self.assertNotIn("egl_surface_size_physical", result)

    def test_unexpected_qt_failure_cannot_break_snapshot(self):
        self.window.windowHandle = Mock(side_effect=RuntimeError("Qt wrapper already deleted"))
        result = self.capture()
        self.assertEqual(result["reason"], "capture_failed")
        self.assertIn("Qt wrapper already deleted", result["error"])
        self.loader.assert_not_called()


class EglLibraryTests(unittest.TestCase):
    def tearDown(self):
        diagnostics._egl_library.cache_clear()

    def test_load_failure_is_cached(self):
        diagnostics._egl_library.cache_clear()
        with patch.object(diagnostics.ctypes, "CDLL", side_effect=OSError("not installed")) as load:
            self.assertEqual(diagnostics._egl_library(), (None, "not installed"))
            self.assertEqual(diagnostics._egl_library(), (None, "not installed"))
            load.assert_called_once_with("libEGL.so.1")

    def test_loader_resolves_only_three_read_only_egl_functions(self):
        diagnostics._egl_library.cache_clear()
        library = SimpleNamespace(
            eglGetCurrentDisplay=Mock(), eglGetCurrentSurface=Mock(), eglQuerySurface=Mock(),
        )
        with patch.object(diagnostics.ctypes, "CDLL", return_value=library):
            self.assertEqual(diagnostics._egl_library(), (library, None))
        self.assertIs(library.eglGetCurrentDisplay.restype, ctypes.c_void_p)
        self.assertIs(library.eglGetCurrentSurface.restype, ctypes.c_void_p)
        self.assertEqual(library.eglQuerySurface.argtypes[-1], ctypes.POINTER(ctypes.c_int))
        for function in vars(library).values():
            function.assert_not_called()


if __name__ == "__main__":
    unittest.main()
