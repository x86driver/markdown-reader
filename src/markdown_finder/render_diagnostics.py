"""Passive observations of the main window's current native render surface.

Call on the GUI thread after a natural paint. No context is made current and no
window, framebuffer, or pixel capture is created. In particular, a current GL
framebuffer may belong to WebEngine/Qt Quick; its dimensions cannot establish
the size of the top-level content buffer, so this module does not inspect it.
"""

from __future__ import annotations

import ctypes
from functools import lru_cache
import math
import sys

from PySide6.QtCore import QThread
from PySide6.QtGui import QGuiApplication, QOpenGLContext


_EGL_DRAW = 0x3059
_EGL_WIDTH = 0x3057
_EGL_HEIGHT = 0x3056
_SCOPE = (
    "Current native EGL draw surface, including native frame margins; "
    "does not measure the Qt content framebuffer, rendered status-bar pixels, "
    "or compositor presentation."
)


@lru_cache(maxsize=1)
def _egl_library():
    """Load once, including failed loads, without resolving or calling GL APIs."""
    try:
        library = ctypes.CDLL("libEGL.so.1")
        library.eglGetCurrentDisplay.argtypes = []
        library.eglGetCurrentDisplay.restype = ctypes.c_void_p
        library.eglGetCurrentSurface.argtypes = [ctypes.c_uint]
        library.eglGetCurrentSurface.restype = ctypes.c_void_p
        library.eglQuerySurface.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int,
            ctypes.POINTER(ctypes.c_int),
        ]
        library.eglQuerySurface.restype = ctypes.c_uint
        return library, None
    except (OSError, AttributeError) as error:
        return None, str(error)


def capture_native_render_state(window) -> dict:
    """Return a JSON-compatible, best-effort observation without repairing state.

    The Qt current context must target this already-created QWindow. This check
    precedes loading/calling EGL, so a different WebEngine/Qt Quick context is
    never reported as the main window's surface. Unsupported platforms, a lack
    of a current context, and failed native queries are normal result states.
    """
    result = {"status": "unavailable", "scope": _SCOPE}

    def unavailable(reason, *, status="unavailable", error=None):
        result.update(status=status, reason=reason)
        if error is not None:
            result["error"] = str(error)
        return result

    try:
        application = QGuiApplication.instance()
        if application is None:
            return unavailable("no_gui_application")
        # Do not query a QWidget/QWindow or its context from the socket thread.
        if QThread.currentThread() != application.thread():
            return unavailable("not_gui_thread")
        platform = application.platformName()
        result["platform"] = platform
        if not sys.platform.startswith("linux") or platform not in {"wayland", "wayland-egl"}:
            return unavailable("requires_linux_wayland", status="unsupported")

        # Unlike winId(), windowHandle() does not create a native window.
        handle = window.windowHandle()
        if handle is None:
            return unavailable("no_native_window")
        context = QOpenGLContext.currentContext()
        result["current_context_present"] = context is not None
        if context is None:
            return unavailable("no_current_context")
        matches = context.surface() == handle
        result["context_surface_matches_window"] = matches
        if not matches:
            return unavailable("current_context_targets_another_surface")

        margins = handle.frameMargins()
        ratio = float(handle.devicePixelRatio())
        width, height = handle.width(), handle.height()
        if not math.isfinite(ratio) or ratio <= 0:
            return unavailable("invalid_device_pixel_ratio")
        frame_width = width + margins.left() + margins.right()
        frame_height = height + margins.top() + margins.bottom()
        # QSize scaling rounds positive half-pixels upward, rather than using
        # Python's round-to-even behavior at fractional display scales.
        expected = {
            "width": math.floor(frame_width * ratio + 0.5),
            "height": math.floor(frame_height * ratio + 0.5),
        }
        result["window"] = {
            "client_size_logical": {"width": width, "height": height},
            "native_frame_margins_logical": {
                name: getattr(margins, name)()
                for name in ("left", "top", "right", "bottom")
            },
            "device_pixel_ratio": ratio,
            "expected_surface_size_physical": expected,
        }

        library, error = _egl_library()
        if library is None:
            return unavailable("egl_library_unavailable", error=error)
        display = library.eglGetCurrentDisplay()
        surface = library.eglGetCurrentSurface(_EGL_DRAW)
        if not display:
            return unavailable("no_current_egl_display")
        if not surface:
            return unavailable("no_current_egl_draw_surface")
        egl_width, egl_height = ctypes.c_int(), ctypes.c_int()
        for attribute, output in ((_EGL_WIDTH, egl_width), (_EGL_HEIGHT, egl_height)):
            if not library.eglQuerySurface(display, surface, attribute, ctypes.byref(output)):
                # eglGetError() clears native error state; leave it untouched.
                return unavailable("egl_surface_query_failed")
        actual = {"width": egl_width.value, "height": egl_height.value}
        if actual["width"] <= 0 or actual["height"] <= 0:
            return unavailable("invalid_egl_surface_size")
        result["egl_surface_size_physical"] = actual
        result["size_difference_physical"] = {
            name: actual[name] - expected[name] for name in ("width", "height")
        }
        result["matches_expected_surface_size"] = actual == expected
        result["status"] = "ok"
        return result
    except Exception as error:
        # Deleted Qt wrappers or unavailable EGL symbols must not break the
        # diagnostics socket's otherwise useful snapshot.
        return unavailable("capture_failed", error=error)
