"""Low-level X11/EWMH window geometry, workarea, and tab-activation helpers for Xvfb."""

from __future__ import annotations

import ctypes
import re
import sys
from typing import Any


def _parse_screen_res(raw: str) -> tuple[int, int, int]:
    m = re.match(r"^\s*(\d+)x(\d+)(?:x(\d+))?\s*$", str(raw or ""))
    if not m:
        return 1440, 900, 24
    return int(m.group(1)), int(m.group(2)), int(m.group(3) or 24)


class _XWindowAttributes(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("border_width", ctypes.c_int),
        ("depth", ctypes.c_int),
        ("visual", ctypes.c_void_p),
        ("root", ctypes.c_ulong),
        ("c_class", ctypes.c_int),
        ("bit_gravity", ctypes.c_int),
        ("win_gravity", ctypes.c_int),
        ("backing_store", ctypes.c_int),
        ("backing_planes", ctypes.c_ulong),
        ("backing_pixel", ctypes.c_ulong),
        ("save_under", ctypes.c_int),
        ("colormap", ctypes.c_ulong),
        ("map_installed", ctypes.c_int),
        ("map_state", ctypes.c_int),
        ("all_event_masks", ctypes.c_long),
        ("your_event_mask", ctypes.c_long),
        ("do_not_propagate_mask", ctypes.c_long),
        ("override_redirect", ctypes.c_int),
        ("screen", ctypes.c_void_p),
    ]


class _XClientMessageEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("message_type", ctypes.c_ulong),
        ("format", ctypes.c_int),
        ("data", ctypes.c_long * 5),
    ]




_LIBX11_CACHE: Any = None
_LIBX11_LOADED: bool = False
_X11_ERROR_HANDLER_TYPE = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
_X11_ERROR_HANDLER_CB = _X11_ERROR_HANDLER_TYPE(lambda _dpy, _err: 0)


def _get_libx11() -> Any:
    global _LIBX11_CACHE, _LIBX11_LOADED
    if _LIBX11_LOADED:
        return _LIBX11_CACHE
    _LIBX11_LOADED = True
    try:
        libx11 = ctypes.CDLL("libX11.so.6")
        if hasattr(libx11, "XInitThreads"):
            libx11.XInitThreads.restype = ctypes.c_int
            libx11.XInitThreads()
        if hasattr(libx11, "XSetErrorHandler"):
            libx11.XSetErrorHandler.argtypes = [_X11_ERROR_HANDLER_TYPE]
            libx11.XSetErrorHandler.restype = ctypes.c_void_p
            libx11.XSetErrorHandler(_X11_ERROR_HANDLER_CB)
        libx11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        libx11.XOpenDisplay.restype = ctypes.c_void_p
        libx11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        libx11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        libx11.XDefaultRootWindow.restype = ctypes.c_ulong
        libx11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        libx11.XInternAtom.restype = ctypes.c_ulong
        libx11.XSendEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_long,
            ctypes.c_void_p,
        ]
        libx11.XGetWindowProperty.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_long,
            ctypes.c_long,
            ctypes.c_int,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        libx11.XGetWindowProperty.restype = ctypes.c_int
        libx11.XRaiseWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        libx11.XGetWindowAttributes.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(_XWindowAttributes),
        ]
        libx11.XQueryTree.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)),
            ctypes.POINTER(ctypes.c_uint),
        ]
        libx11.XMoveResizeWindow.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
            ctypes.c_uint,
        ]
        libx11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        libx11.XFree.argtypes = [ctypes.c_void_p]
        _LIBX11_CACHE = libx11
    except Exception:
        _LIBX11_CACHE = None
    return _LIBX11_CACHE


def _query_display_resolution(display_str: str) -> tuple[int, int] | None:
    """Query actual `(width, height)` of a running X11 display root window, or return None."""
    if sys.platform != "linux" or not display_str:
        return None
    try:
        libx11 = _get_libx11()
        if libx11 is None:
            return None
        dpy = libx11.XOpenDisplay(display_str.encode("utf-8"))
        if not dpy:
            return None
        try:
            root = libx11.XDefaultRootWindow(dpy)
            rattr = _XWindowAttributes()
            if not libx11.XGetWindowAttributes(dpy, root, ctypes.byref(rattr)):
                return None
            w, h = int(rattr.width), int(rattr.height)
            if w >= 320 and h >= 240:
                return (w, h)
            return None
        finally:
            libx11.XCloseDisplay(dpy)
    except Exception:
        return None


def _query_display_workarea(display_str: str) -> tuple[int, int, int, int] | None:
    """Query EWMH `_NET_WORKAREA` `(x, y, width, height)` on `display_str`, or return None."""
    if sys.platform != "linux" or not display_str:
        return None
    try:
        libx11 = _get_libx11()
        if libx11 is None:
            return None
        dpy = libx11.XOpenDisplay(display_str.encode("utf-8"))
        if not dpy:
            return None
        try:
            root = libx11.XDefaultRootWindow(dpy)
            rattr = _XWindowAttributes()
            if not libx11.XGetWindowAttributes(dpy, root, ctypes.byref(rattr)):
                return None
            root_w, root_h = int(rattr.width), int(rattr.height)
            if root_w < 320 or root_h < 240:
                return None
            wa = _x11_get_ulongs_prop(libx11, dpy, root, b"_NET_WORKAREA")
            if len(wa) >= 4:
                wx, wy, ww, wh = int(wa[0]), int(wa[1]), int(wa[2]), int(wa[3])
                if ww >= 320 and wh >= 240 and wx >= 0 and wy >= 0 and wx + ww <= root_w and wy + wh <= root_h:
                    return (wx, wy, ww, wh)
            return None
        finally:
            libx11.XCloseDisplay(dpy)
    except Exception:
        return None


def _snap_browser_window_to_display(display_str: str) -> int:
    """Ensure mapped top-level browser windows on `display_str` sit flush in the active workarea.

    Honors EWMH `_NET_WORKAREA` when a taskbar strut is present (falling back to `(0, 0, root_w, root_h)`).
    Sends EWMH `_NET_MOVERESIZE_WINDOW` to the window manager (Fluxbox) for managed client windows
    and aligns their frame so initial `screenX`/`screenY` or post-map resize can never push borders
    off the virtual display. Returns count of aligned viewable windows (>0 if snapped or already flush).
    Best-effort and silent on non-Linux hosts.
    """
    if sys.platform != "linux" or not display_str:
        return 0
    try:
        libx11 = _get_libx11()
        if libx11 is None:
            return 0
        dpy = libx11.XOpenDisplay(display_str.encode("utf-8"))
        if not dpy:
            return 0
        snapped = 0
        aligned = 0
        try:
            root = libx11.XDefaultRootWindow(dpy)
            rattr = _XWindowAttributes()
            if not libx11.XGetWindowAttributes(dpy, root, ctypes.byref(rattr)):
                return 0
            root_w, root_h = int(rattr.width), int(rattr.height)
            if root_w < 320 or root_h < 240:
                return 0
            target_x, target_y, target_w, target_h = 0, 0, root_w, root_h
            wa = _x11_get_ulongs_prop(libx11, dpy, root, b"_NET_WORKAREA")
            if len(wa) >= 4:
                wx, wy, ww, wh = int(wa[0]), int(wa[1]), int(wa[2]), int(wa[3])
                if ww >= 320 and wh >= 240 and wx >= 0 and wy >= 0 and wx + ww <= root_w and wy + wh <= root_h:
                    target_x, target_y, target_w, target_h = wx, wy, ww, wh
            atom_mr = libx11.XInternAtom(dpy, b"_NET_MOVERESIZE_WINDOW", 0)
            atom_type = libx11.XInternAtom(dpy, b"_NET_WM_WINDOW_TYPE", 0)
            atom_dock = libx11.XInternAtom(dpy, b"_NET_WM_WINDOW_TYPE_DOCK", 0)

            def _is_dock_window(wid: int) -> bool:
                if not atom_type or not atom_dock:
                    return False
                return atom_dock in _x11_get_ulongs_prop_by_atom(libx11, dpy, wid, atom_type)

            def _send_ewmh_moveresize(client_win: int) -> None:
                if not atom_mr:
                    return
                ev = _XClientMessageEvent()
                ev.type = 33  # ClientMessage
                ev.window = client_win
                ev.message_type = atom_mr
                ev.format = 32
                # StaticGravity(10) | X | Y | W | H | Source=2(pager)
                ev.data[0] = 10 | (1 << 8) | (1 << 9) | (1 << 10) | (1 << 11) | (2 << 12)
                ev.data[1] = target_x
                ev.data[2] = target_y
                ev.data[3] = target_w
                ev.data[4] = target_h
                # SubstructureRedirectMask | SubstructureNotifyMask
                libx11.XSendEvent(dpy, root, 0, (1 << 20) | (1 << 19), ctypes.byref(ev))

            r_out = ctypes.c_ulong()
            p_out = ctypes.c_ulong()
            children = ctypes.POINTER(ctypes.c_ulong)()
            n_children = ctypes.c_uint(0)
            if not libx11.XQueryTree(
                dpy, root, ctypes.byref(r_out), ctypes.byref(p_out), ctypes.byref(children), ctypes.byref(n_children)
            ):
                return 0
            try:
                for i in range(n_children.value):
                    win = children[i]
                    attr = _XWindowAttributes()
                    if not libx11.XGetWindowAttributes(dpy, win, ctypes.byref(attr)):
                        continue
                    # IsViewable == 2; skip tiny helper/tooltip/popup/dock-strut windows.
                    if attr.map_state != 2 or attr.width < 300 or attr.height < 200:
                        continue
                    if _is_dock_window(win):
                        continue
                    needs_snap = (
                        attr.x != target_x
                        or attr.y != target_y
                        or attr.width != target_w
                        or attr.height != target_h
                    )
                    if attr.override_redirect == 0:
                        if needs_snap:
                            _send_ewmh_moveresize(win)
                            libx11.XMoveResizeWindow(dpy, win, target_x, target_y, target_w, target_h)
                            snapped += 1
                        aligned += 1
                    else:
                        # Fluxbox reparenting frame carries override_redirect=1; send EWMH
                        # _NET_MOVERESIZE_WINDOW for managed client children and align the frame.
                        r2 = ctypes.c_ulong()
                        p2 = ctypes.c_ulong()
                        ch2 = ctypes.POINTER(ctypes.c_ulong)()
                        n2 = ctypes.c_uint(0)
                        if libx11.XQueryTree(
                            dpy, win, ctypes.byref(r2), ctypes.byref(p2), ctypes.byref(ch2), ctypes.byref(n2)
                        ):
                            try:
                                child_snapped = False
                                child_aligned = False
                                for j in range(n2.value):
                                    cwin = ch2[j]
                                    cattr = _XWindowAttributes()
                                    if not libx11.XGetWindowAttributes(dpy, cwin, ctypes.byref(cattr)):
                                        continue
                                    if (
                                        cattr.map_state == 2
                                        and cattr.override_redirect == 0
                                        and cattr.width >= 300
                                        and cattr.height >= 200
                                        and not _is_dock_window(cwin)
                                    ):
                                        child_aligned = True
                                        if needs_snap or cattr.width != target_w or cattr.height != target_h:
                                            _send_ewmh_moveresize(cwin)
                                            libx11.XMoveResizeWindow(dpy, cwin, 0, 0, target_w, target_h)
                                            child_snapped = True
                                if child_aligned and (child_snapped or needs_snap):
                                    libx11.XMoveResizeWindow(dpy, win, target_x, target_y, target_w, target_h)
                                    snapped += 1
                                if child_aligned:
                                    aligned += 1
                            finally:
                                if ch2:
                                    libx11.XFree(ch2)
            finally:
                if children:
                    libx11.XFree(children)
            if snapped:
                libx11.XSync(dpy, 0)
        finally:
            libx11.XCloseDisplay(dpy)
        return aligned
    except Exception:
        return 0


def _x11_get_ulongs_prop_by_atom(libx11: Any, dpy: Any, wid: int, atom: int) -> list[int]:
    if not atom:
        return []
    atype = ctypes.c_ulong()
    afmt = ctypes.c_int()
    nitems = ctypes.c_ulong()
    bafter = ctypes.c_ulong()
    data = ctypes.c_void_p()
    rc = libx11.XGetWindowProperty(
        dpy,
        wid,
        atom,
        0,
        1024,
        0,
        0,
        ctypes.byref(atype),
        ctypes.byref(afmt),
        ctypes.byref(nitems),
        ctypes.byref(bafter),
        ctypes.byref(data),
    )
    out: list[int] = []
    try:
        if rc == 0 and data.value and afmt.value == 32 and nitems.value > 0:
            arr = ctypes.cast(data, ctypes.POINTER(ctypes.c_ulong))
            out = [int(arr[i]) for i in range(nitems.value)]
    finally:
        if data.value:
            libx11.XFree(data)
    return out


def _x11_get_ulongs_prop(libx11: Any, dpy: Any, wid: int, atom_name: bytes) -> list[int]:
    atom = libx11.XInternAtom(dpy, atom_name, 0)
    return _x11_get_ulongs_prop_by_atom(libx11, dpy, wid, atom)


def _has_ewmh_wm(display_str: str) -> bool:
    if sys.platform != "linux" or not display_str:
        return False
    try:
        libx11 = _get_libx11()
        if libx11 is None:
            return False
        dpy = libx11.XOpenDisplay(display_str.encode("utf-8"))
        if not dpy:
            return False
        try:
            root = libx11.XDefaultRootWindow(dpy)
            return bool(_x11_get_ulongs_prop(libx11, dpy, root, b"_NET_SUPPORTING_WM_CHECK"))
        finally:
            libx11.XCloseDisplay(dpy)
    except Exception:
        return False


def _x11_get_string_prop(libx11: Any, dpy: Any, wid: int, atom_name: bytes) -> str:
    atom = libx11.XInternAtom(dpy, atom_name, 0)
    if not atom:
        return ""
    atype = ctypes.c_ulong()
    afmt = ctypes.c_int()
    nitems = ctypes.c_ulong()
    bafter = ctypes.c_ulong()
    data = ctypes.c_void_p()
    rc = libx11.XGetWindowProperty(
        dpy,
        wid,
        atom,
        0,
        1024,
        0,
        0,
        ctypes.byref(atype),
        ctypes.byref(afmt),
        ctypes.byref(nitems),
        ctypes.byref(bafter),
        ctypes.byref(data),
    )
    val = ""
    try:
        if rc == 0 and data.value and afmt.value == 8 and nitems.value > 0:
            val = ctypes.string_at(data, nitems.value).decode("utf-8", "replace")
    finally:
        if data.value:
            libx11.XFree(data)
    return val


def _list_x11_client_windows(display_str: str, *, pids: set[int] | None = None) -> list[int]:
    """List EWMH-managed top-level client X11 windows on `display_str`, optionally filtered by `_NET_WM_PID`."""
    if sys.platform != "linux" or not display_str:
        return []
    try:
        libx11 = _get_libx11()
        if libx11 is None:
            return []
        dpy = libx11.XOpenDisplay(display_str.encode("utf-8"))
        if not dpy:
            return []
        try:
            root = libx11.XDefaultRootWindow(dpy)
            clients = _x11_get_ulongs_prop(libx11, dpy, root, b"_NET_CLIENT_LIST")
            if not clients:
                clients = _x11_get_ulongs_prop(libx11, dpy, root, b"_NET_CLIENT_LIST_STACKING")
            if not clients:
                return []
            if pids:
                pid_set = {int(p) for p in pids if isinstance(p, int) and p > 0}
                if pid_set:
                    filtered: list[int] = []
                    for wid in clients:
                        win_pids = _x11_get_ulongs_prop(libx11, dpy, wid, b"_NET_WM_PID")
                        if any(p in pid_set for p in win_pids):
                            filtered.append(wid)
                    return filtered
            return clients
        finally:
            libx11.XCloseDisplay(dpy)
    except Exception:
        return []


def _get_x11_active_window(display_str: str) -> int | None:
    """Return the EWMH `_NET_ACTIVE_WINDOW` X11 window ID on `display_str`, or None."""
    if sys.platform != "linux" or not display_str:
        return None
    try:
        libx11 = _get_libx11()
        if libx11 is None:
            return None
        dpy = libx11.XOpenDisplay(display_str.encode("utf-8"))
        if not dpy:
            return None
        try:
            root = libx11.XDefaultRootWindow(dpy)
            vals = _x11_get_ulongs_prop(libx11, dpy, root, b"_NET_ACTIVE_WINDOW")
            if vals and vals[0] > 0:
                return int(vals[0])
            return None
        finally:
            libx11.XCloseDisplay(dpy)
    except Exception:
        return None


def _find_x11_window_for_hint(
    display_str: str,
    *,
    title: str = "",
    pids: set[int] | None = None,
    prefer_demands_attention: bool = False,
    exclude_wids: set[int] | None = None,
) -> int | None:
    """Resolve the owning X11 window ID using PID ownership, `_NET_WM_STATE_DEMANDS_ATTENTION`, or title."""
    if sys.platform != "linux" or not display_str:
        return None
    try:
        libx11 = _get_libx11()
        if libx11 is None:
            return None
        dpy = libx11.XOpenDisplay(display_str.encode("utf-8"))
        if not dpy:
            return None
        try:
            root = libx11.XDefaultRootWindow(dpy)
            clients = _x11_get_ulongs_prop(libx11, dpy, root, b"_NET_CLIENT_LIST")
            if not clients:
                clients = _x11_get_ulongs_prop(libx11, dpy, root, b"_NET_CLIENT_LIST_STACKING")
            if pids:
                pid_set = {int(p) for p in pids if isinstance(p, int) and p > 0}
                if pid_set:
                    clients = [
                        w for w in clients if any(p in pid_set for p in _x11_get_ulongs_prop(libx11, dpy, w, b"_NET_WM_PID"))
                    ]
            if not clients:
                return None
            if len(clients) == 1:
                return clients[0]

            excluded = exclude_wids or set()
            unmapped = [w for w in clients if w not in excluded]

            if prefer_demands_attention:
                demands_atom = libx11.XInternAtom(dpy, b"_NET_WM_STATE_DEMANDS_ATTENTION", 0)
                if demands_atom:
                    demanding = [
                        w for w in clients if demands_atom in _x11_get_ulongs_prop(libx11, dpy, w, b"_NET_WM_STATE")
                    ]
                    demanding_unmapped = [w for w in demanding if w in unmapped]
                    if len(demanding_unmapped) == 1:
                        return demanding_unmapped[0]
                    if len(demanding) == 1:
                        return demanding[0]

            clean_title = (title or "").strip()
            if clean_title:
                title_matches: list[int] = []
                for wid in clients:
                    wm_name = (
                        _x11_get_string_prop(libx11, dpy, wid, b"_NET_WM_NAME")
                        or _x11_get_string_prop(libx11, dpy, wid, b"WM_NAME")
                    ).strip()
                    if wm_name == clean_title or wm_name.startswith(f"{clean_title} — ") or wm_name.startswith(f"{clean_title} - "):
                        title_matches.append(wid)
                unmapped_title = [w for w in title_matches if w in unmapped]
                if len(unmapped_title) == 1:
                    return unmapped_title[0]
                if len(title_matches) == 1:
                    return title_matches[0]

            if len(unmapped) == 1:
                return unmapped[0]
            return None
        finally:
            libx11.XCloseDisplay(dpy)
    except Exception:
        return None


def _activate_x11_window(display_str: str, window_id: int) -> bool:
    """Bring `window_id` to front via EWMH `_NET_ACTIVE_WINDOW` (source=2 pager) + `XRaiseWindow`.

    In Firefox/Camoucat `--kiosk` mode, each Playwright `context.new_page()` opens a separate
    fullscreen X11 top-level window. Fluxbox elevates the focused fullscreen window into the
    `_NET_WM_STATE_ABOVE` layer and ignores application-level focus requests (`source=1`, merely
    marking the other window `_NET_WM_STATE_DEMANDS_ATTENTION`), which kept Tab 1 visually pinned
    on noVNC. Sending a pager-sourced `_NET_ACTIVE_WINDOW` transfers `_NET_WM_STATE_ABOVE` and
    focus cleanly to the selected tab's X11 window.
    """
    if sys.platform != "linux" or not display_str or not window_id or window_id <= 0:
        return False
    try:
        libx11 = _get_libx11()
        if libx11 is None:
            return False
        dpy = libx11.XOpenDisplay(display_str.encode("utf-8"))
        if not dpy:
            return False
        try:
            root = libx11.XDefaultRootWindow(dpy)
            atom_active = libx11.XInternAtom(dpy, b"_NET_ACTIVE_WINDOW", 0)
            if atom_active:
                ev = _XClientMessageEvent()
                ev.type = 33  # ClientMessage
                ev.window = int(window_id)
                ev.message_type = atom_active
                ev.format = 32
                ev.data[0] = 2  # Source indication: pager / direct user action
                ev.data[1] = 0
                ev.data[2] = 0
                # SubstructureRedirectMask | SubstructureNotifyMask
                libx11.XSendEvent(dpy, root, 0, (1 << 20) | (1 << 19), ctypes.byref(ev))
            libx11.XRaiseWindow(dpy, int(window_id))
            libx11.XSync(dpy, 0)
            return True
        finally:
            libx11.XCloseDisplay(dpy)
    except Exception:
        return False
