"""Minimal isolated X11 EWMH dock-strut helper for Chrome virtual displays.

Runs in a dedicated lightweight subprocess (`python3 -S`) so the main sandbox
FastAPI process never holds a long-lived libX11 Display* handle across Xvfb
restarts. Maps a dark backdrop-matched `_NET_WM_WINDOW_TYPE_DOCK` window with
`_NET_WM_STRUT_PARTIAL` so Fluxbox natively computes `_NET_WORKAREA` with a
realistic OS taskbar/menu-bar inset (`screen.availHeight < screen.height`)
without injecting any JavaScript into the browser.

Exits cleanly on SIGTERM, SIGINT, or stdin EOF (parent process death), letting
X11 destroy the dock window immediately so Fluxbox restores full workarea for
subsequent sessions.
"""

from __future__ import annotations

import ctypes
import os
import select
import signal
import sys


def _main() -> int:
    if len(sys.argv) != 6:
        return 2
    disp_str = sys.argv[1]
    width = int(sys.argv[2])
    height = int(sys.argv[3])
    top = max(0, int(sys.argv[4]))
    bottom = max(0, int(sys.argv[5]))
    if not disp_str or width < 320 or height < 240 or (top == 0 and bottom == 0):
        return 2
    if top > 0 and bottom > 0:
        return 2
    if top + bottom >= height - 200:
        return 2

    x11 = ctypes.CDLL("libX11.so.6")
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    x11.XDefaultRootWindow.restype = ctypes.c_ulong
    x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    x11.XInternAtom.restype = ctypes.c_ulong
    x11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    x11.XCreateSimpleWindow.restype = ctypes.c_ulong
    x11.XCreateSimpleWindow.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint,
        ctypes.c_uint,
        ctypes.c_uint,
        ctypes.c_ulong,
        ctypes.c_ulong,
    ]
    x11.XChangeProperty.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_int,
    ]
    x11.XMapWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
    x11.XLowerWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    x11.XConnectionNumber.argtypes = [ctypes.c_void_p]
    x11.XConnectionNumber.restype = ctypes.c_int
    x11.XPending.argtypes = [ctypes.c_void_p]
    x11.XPending.restype = ctypes.c_int
    x11.XNextEvent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    x11.XNextEvent.restype = ctypes.c_int

    class _XSizeHints(ctypes.Structure):
        _fields_ = [
            ("flags", ctypes.c_long),
            ("x", ctypes.c_int),
            ("y", ctypes.c_int),
            ("width", ctypes.c_int),
            ("height", ctypes.c_int),
            ("min_width", ctypes.c_int),
            ("min_height", ctypes.c_int),
            ("max_width", ctypes.c_int),
            ("max_height", ctypes.c_int),
            ("width_inc", ctypes.c_int),
            ("height_inc", ctypes.c_int),
            ("min_aspect_x", ctypes.c_int),
            ("min_aspect_y", ctypes.c_int),
            ("max_aspect_x", ctypes.c_int),
            ("max_aspect_y", ctypes.c_int),
            ("base_width", ctypes.c_int),
            ("base_height", ctypes.c_int),
            ("win_gravity", ctypes.c_int),
        ]

    x11.XSetWMNormalHints.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_XSizeHints)]

    dpy = x11.XOpenDisplay(disp_str.encode("utf-8"))
    if not dpy:
        return 1

    try:
        root = x11.XDefaultRootWindow(dpy)
        dock_y = (height - bottom) if bottom > 0 else 0
        dock_h = bottom if bottom > 0 else top
        # Match Fluxbox studio backdrop (#0f0f12) so the strut band blends seamlessly in noVNC.
        win = x11.XCreateSimpleWindow(dpy, root, 0, dock_y, width, dock_h, 0, 0x0F0F12, 0x0F0F12)

        a_atom = x11.XInternAtom(dpy, b"ATOM", 0)
        a_card = x11.XInternAtom(dpy, b"CARDINAL", 0)
        a_string = x11.XInternAtom(dpy, b"STRING", 0)

        a_wm_class = x11.XInternAtom(dpy, b"WM_CLASS", 0)
        cls_buf = ctypes.create_string_buffer(b"jh-taskbar-strut\x00jh-taskbar-strut\x00")
        x11.XChangeProperty(dpy, win, a_wm_class, a_string, 8, 0, cls_buf, len(cls_buf.raw) - 1)

        a_type = x11.XInternAtom(dpy, b"_NET_WM_WINDOW_TYPE", 0)
        a_dock = x11.XInternAtom(dpy, b"_NET_WM_WINDOW_TYPE_DOCK", 0)
        dock_arr = (ctypes.c_ulong * 1)(a_dock)
        x11.XChangeProperty(dpy, win, a_type, a_atom, 32, 0, ctypes.byref(dock_arr), 1)

        a_state = x11.XInternAtom(dpy, b"_NET_WM_STATE", 0)
        state_arr = (ctypes.c_ulong * 4)(
            x11.XInternAtom(dpy, b"_NET_WM_STATE_SKIP_TASKBAR", 0),
            x11.XInternAtom(dpy, b"_NET_WM_STATE_SKIP_PAGER", 0),
            x11.XInternAtom(dpy, b"_NET_WM_STATE_STICKY", 0),
            x11.XInternAtom(dpy, b"_NET_WM_STATE_BELOW", 0),
        )
        x11.XChangeProperty(dpy, win, a_state, a_atom, 32, 0, ctypes.byref(state_arr), 4)

        # Lock exact min/max geometry via WM_NORMAL_HINTS so the WM can never maximize the strut.
        hints = _XSizeHints()
        # USPosition(1) | USSize(2) | PPosition(4) | PSize(8) | PMinSize(16) | PMaxSize(32)
        hints.flags = 1 | 2 | 4 | 8 | 16 | 32
        hints.x = 0
        hints.y = dock_y
        hints.width = width
        hints.height = dock_h
        hints.min_width = width
        hints.min_height = dock_h
        hints.max_width = width
        hints.max_height = dock_h
        x11.XSetWMNormalHints(dpy, win, ctypes.byref(hints))

        a_strut_partial = x11.XInternAtom(dpy, b"_NET_WM_STRUT_PARTIAL", 0)
        strut_partial = (ctypes.c_ulong * 12)(
            0,
            0,
            top,
            bottom,
            0,
            0,
            0,
            0,
            0,
            (width - 1) if top > 0 else 0,
            0,
            (width - 1) if bottom > 0 else 0,
        )
        x11.XChangeProperty(dpy, win, a_strut_partial, a_card, 32, 0, ctypes.byref(strut_partial), 12)

        a_strut = x11.XInternAtom(dpy, b"_NET_WM_STRUT", 0)
        strut4 = (ctypes.c_ulong * 4)(0, 0, top, bottom)
        x11.XChangeProperty(dpy, win, a_strut, a_card, 32, 0, ctypes.byref(strut4), 4)

        x11.XMapWindow(dpy, win)
        x11.XLowerWindow(dpy, win)
        x11.XSync(dpy, 0)

        sys.stdout.write("ready\n")
        sys.stdout.flush()

        stop = False
        wake_r, wake_w = os.pipe()
        os.set_blocking(wake_r, False)
        os.set_blocking(wake_w, False)
        prev_wakeup = signal.set_wakeup_fd(wake_w, warn_on_full_buffer=False)

        def _handle_stop(*_args: object) -> None:
            nonlocal stop
            stop = True

        signal.signal(signal.SIGTERM, _handle_stop)
        signal.signal(signal.SIGINT, _handle_stop)

        stdin_fd = sys.stdin.fileno()
        x11_fd = int(x11.XConnectionNumber(dpy))
        ev_buf = ctypes.create_string_buffer(256)
        watch_fds = [stdin_fd, wake_r]
        if x11_fd >= 0:
            watch_fds.append(x11_fd)
        try:
            while not stop:
                try:
                    readable, _, errored = select.select(watch_fds, [], watch_fds, 0.5)
                except InterruptedError:
                    continue
                except OSError:
                    break
                if wake_r in readable or wake_r in errored or stop:
                    break
                if stdin_fd in readable or stdin_fd in errored:
                    try:
                        chunk = os.read(stdin_fd, 64)
                    except OSError:
                        break
                    if not chunk:
                        break
                if x11_fd >= 0 and (x11_fd in readable or x11_fd in errored):
                    if x11_fd in errored:
                        break
                    pending = int(x11.XPending(dpy))
                    if pending <= 0:
                        # Readable X11 socket with 0 pending events indicates EOF/display disconnect.
                        break
                    for _ in range(pending):
                        x11.XNextEvent(dpy, ev_buf)
        finally:
            signal.set_wakeup_fd(prev_wakeup)
            for fd in (wake_r, wake_w):
                try:
                    os.close(fd)
                except OSError:
                    pass
        return 0
    finally:
        try:
            x11.XCloseDisplay(dpy)
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(_main())
