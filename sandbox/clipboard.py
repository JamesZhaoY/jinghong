"""Exchange UTF-8 text with the X11 CLIPBOARD selection of one desktop.

Pure Python stdlib implementation using `ctypes` against the container's preinstalled
`libX11.so.6`, `libXfixes.so.3`, and `libXtst.so.6` shared libraries — requiring zero
additional apt packages (`xclip`) or PyPI packages (`python-xlib`) so existing Docker
deployments can receive this feature via in-app hot update without rebuilding images.
"""

from __future__ import annotations

import os
import select
import sys
import time

MAX_BYTES = 1024 * 1024
_INCR_THRESHOLD = 200 * 1024
_INCR_CHUNK = 128 * 1024
_EXIT_TOO_LARGE = 2
_EXIT_TIMEOUT = 3
_OWNER_MAX_LIFETIME_SEC = 6 * 3600.0


class TooLarge(ValueError):
    pass


async def exchange(display: str, text: str | None, *, copy_deadline: float | None = None) -> str:
    import asyncio

    payload = text.encode("utf-8") if text is not None else None
    if payload is not None and (
        copy_deadline is not None or not payload or len(payload) > MAX_BYTES or b"\0" in payload
    ):
        raise ValueError("Invalid clipboard text")

    # Run all blocking X11 / XFixes / XTest I/O inside a killable isolated Python worker
    # under the display deadline so a stuck X server or selection owner can never wedge RPC.
    if copy_deadline is not None:
        command = (sys.executable, "-I", __file__, "copy", str(copy_deadline))
    elif payload is not None:
        command = (sys.executable, "-I", __file__, "write")
    else:
        command = (sys.executable, "-I", __file__, "read")

    proc = await asyncio.create_subprocess_exec(
        *command,
        env={**os.environ, "DISPLAY": display},
        stdin=asyncio.subprocess.PIPE if payload is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE if payload is None else asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(3):
            data = bytearray()
            if proc.stdout:
                while chunk := await proc.stdout.read(65536):
                    data.extend(chunk)
                    if len(data) > MAX_BYTES:
                        raise TooLarge("Clipboard too large")
            else:
                await proc.communicate(payload)
            rc = await proc.wait()
            if rc == _EXIT_TOO_LARGE:
                raise TooLarge("Clipboard too large")
            if rc == _EXIT_TIMEOUT:
                raise TimeoutError("Clipboard timeout")
            if rc != 0:
                raise RuntimeError("Clipboard unavailable")
            return data.decode("utf-8")
    finally:
        if proc.returncode is None:
            proc.kill()
            if proc.stdout:
                try:
                    await asyncio.wait_for(proc.stdout.read(), timeout=1.0)
                except Exception:
                    pass
            await proc.wait()


# ---------------------------------------------------------------------------
# Minimal LP64-safe X11 / XFixes / XTest ctypes bindings (run in worker proc)
# ---------------------------------------------------------------------------

def _load_x11_libs():
    import ctypes

    x11 = ctypes.CDLL("libX11.so.6")
    xfixes = ctypes.CDLL("libXfixes.so.3")
    xtst = ctypes.CDLL("libXtst.so.6")

    c_void_p = ctypes.c_void_p
    c_char_p = ctypes.c_char_p
    c_int = ctypes.c_int
    c_uint = ctypes.c_uint
    c_long = ctypes.c_long
    c_ulong = ctypes.c_ulong
    c_ubyte = ctypes.c_ubyte
    POINTER = ctypes.POINTER

    class _XAnyEvent(ctypes.Structure):
        _fields_ = [
            ("type", c_int),
            ("serial", c_ulong),
            ("send_event", c_int),
            ("display", c_void_p),
            ("window", c_ulong),
        ]

    class _XPropertyEvent(ctypes.Structure):
        _fields_ = [
            ("type", c_int),
            ("serial", c_ulong),
            ("send_event", c_int),
            ("display", c_void_p),
            ("window", c_ulong),
            ("atom", c_ulong),
            ("time", c_ulong),
            ("state", c_int),
        ]

    class _XSelectionClearEvent(ctypes.Structure):
        _fields_ = [
            ("type", c_int),
            ("serial", c_ulong),
            ("send_event", c_int),
            ("display", c_void_p),
            ("window", c_ulong),
            ("selection", c_ulong),
            ("time", c_ulong),
        ]

    class _XSelectionRequestEvent(ctypes.Structure):
        _fields_ = [
            ("type", c_int),
            ("serial", c_ulong),
            ("send_event", c_int),
            ("display", c_void_p),
            ("owner", c_ulong),
            ("requestor", c_ulong),
            ("selection", c_ulong),
            ("target", c_ulong),
            ("property", c_ulong),
            ("time", c_ulong),
        ]

    class _XSelectionEvent(ctypes.Structure):
        _fields_ = [
            ("type", c_int),
            ("serial", c_ulong),
            ("send_event", c_int),
            ("display", c_void_p),
            ("requestor", c_ulong),
            ("selection", c_ulong),
            ("target", c_ulong),
            ("property", c_ulong),
            ("time", c_ulong),
        ]

    class _XFixesSelectionNotifyEvent(ctypes.Structure):
        _fields_ = [
            ("type", c_int),
            ("serial", c_ulong),
            ("send_event", c_int),
            ("display", c_void_p),
            ("window", c_ulong),
            ("subtype", c_int),
            ("owner", c_ulong),
            ("selection", c_ulong),
            ("timestamp", c_ulong),
            ("selection_timestamp", c_ulong),
        ]

    class _XEvent(ctypes.Union):
        _fields_ = [
            ("type", c_int),
            ("xany", _XAnyEvent),
            ("xproperty", _XPropertyEvent),
            ("xselectionclear", _XSelectionClearEvent),
            ("xselectionrequest", _XSelectionRequestEvent),
            ("xselection", _XSelectionEvent),
            ("xfixes_selection", _XFixesSelectionNotifyEvent),
            ("pad", c_long * 24),
        ]

    # Configure exact signatures so pointers and 64-bit Atoms/Windows never truncate.
    x11.XOpenDisplay.argtypes = [c_char_p]
    x11.XOpenDisplay.restype = c_void_p
    x11.XCloseDisplay.argtypes = [c_void_p]
    x11.XCloseDisplay.restype = c_int
    x11.XConnectionNumber.argtypes = [c_void_p]
    x11.XConnectionNumber.restype = c_int
    x11.XDefaultRootWindow.argtypes = [c_void_p]
    x11.XDefaultRootWindow.restype = c_ulong
    x11.XCreateSimpleWindow.argtypes = [
        c_void_p, c_ulong, c_int, c_int, c_uint, c_uint, c_uint, c_ulong, c_ulong
    ]
    x11.XCreateSimpleWindow.restype = c_ulong
    x11.XDestroyWindow.argtypes = [c_void_p, c_ulong]
    x11.XDestroyWindow.restype = c_int
    x11.XInternAtom.argtypes = [c_void_p, c_char_p, c_int]
    x11.XInternAtom.restype = c_ulong
    x11.XSelectInput.argtypes = [c_void_p, c_ulong, c_long]
    x11.XSelectInput.restype = c_int
    x11.XFlush.argtypes = [c_void_p]
    x11.XFlush.restype = c_int
    x11.XSync.argtypes = [c_void_p, c_int]
    x11.XSync.restype = c_int
    x11.XPending.argtypes = [c_void_p]
    x11.XPending.restype = c_int
    x11.XNextEvent.argtypes = [c_void_p, POINTER(_XEvent)]
    x11.XNextEvent.restype = c_int
    x11.XGetSelectionOwner.argtypes = [c_void_p, c_ulong]
    x11.XGetSelectionOwner.restype = c_ulong
    x11.XSetSelectionOwner.argtypes = [c_void_p, c_ulong, c_ulong, c_ulong]
    x11.XSetSelectionOwner.restype = c_int
    x11.XConvertSelection.argtypes = [c_void_p, c_ulong, c_ulong, c_ulong, c_ulong, c_ulong]
    x11.XConvertSelection.restype = c_int
    x11.XGetWindowProperty.argtypes = [
        c_void_p, c_ulong, c_ulong, c_long, c_long, c_int, c_ulong,
        POINTER(c_ulong), POINTER(c_int), POINTER(c_ulong), POINTER(c_ulong), POINTER(c_void_p),
    ]
    x11.XGetWindowProperty.restype = c_int
    x11.XChangeProperty.argtypes = [
        c_void_p, c_ulong, c_ulong, c_ulong, c_int, c_int, c_void_p, c_int
    ]
    x11.XChangeProperty.restype = c_int
    x11.XDeleteProperty.argtypes = [c_void_p, c_ulong, c_ulong]
    x11.XDeleteProperty.restype = c_int
    x11.XSendEvent.argtypes = [c_void_p, c_ulong, c_int, c_long, POINTER(_XEvent)]
    x11.XSendEvent.restype = c_int
    x11.XFree.argtypes = [c_void_p]
    x11.XFree.restype = c_int
    x11.XKeysymToKeycode.argtypes = [c_void_p, c_ulong]
    x11.XKeysymToKeycode.restype = c_ubyte

    err_cb_type = ctypes.CFUNCTYPE(c_int, c_void_p, c_void_p)
    x11.XSetErrorHandler.argtypes = [err_cb_type]
    x11.XSetErrorHandler.restype = c_void_p

    xfixes.XFixesQueryExtension.argtypes = [c_void_p, POINTER(c_int), POINTER(c_int)]
    xfixes.XFixesQueryExtension.restype = c_int
    xfixes.XFixesSelectSelectionInput.argtypes = [c_void_p, c_ulong, c_ulong, c_ulong]
    xfixes.XFixesSelectSelectionInput.restype = None

    xtst.XTestFakeKeyEvent.argtypes = [c_void_p, c_uint, c_int, c_ulong]
    xtst.XTestFakeKeyEvent.restype = c_int

    return ctypes, x11, xfixes, xtst, _XEvent, err_cb_type


_PROPERTY_NOTIFY = 28
_SELECTION_CLEAR = 29
_SELECTION_REQUEST = 30
_SELECTION_NOTIFY = 31
_PROPERTY_CHANGE_MASK = 1 << 22
_PROPERTY_NEW_VALUE = 0
_PROPERTY_DELETE = 1
_PROP_MODE_REPLACE = 0
_XA_ATOM = 4
_XA_STRING = 31
_CURRENT_TIME = 0
_XFIXES_SET_SELECTION_OWNER_NOTIFY_MASK = 1
_XK_CONTROL_L = 0xFFE3
_XK_C = 0x0063


def _wait_event(x11, dpy, ev_struct, deadline: float) -> bool:
    import ctypes

    fd = x11.XConnectionNumber(dpy)
    while True:
        if x11.XPending(dpy) > 0:
            x11.XNextEvent(dpy, ctypes.byref(ev_struct))
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        ready, _, _ = select.select([fd], [], [], remaining)
        if not ready:
            return False


def _read_clipboard_bytes(ctypes, x11, XEvent, dpy, *, deadline: float) -> bytes:
    """Read X11 CLIPBOARD as UTF-8 bytes, handling UTF8_STRING, STRING fallback, and INCR."""
    atom_clipboard = x11.XInternAtom(dpy, b"CLIPBOARD", 0)
    if not x11.XGetSelectionOwner(dpy, atom_clipboard):
        return b""

    atom_utf8 = x11.XInternAtom(dpy, b"UTF8_STRING", 0)
    atom_text_utf8 = x11.XInternAtom(dpy, b"text/plain;charset=utf-8", 0)
    atom_incr = x11.XInternAtom(dpy, b"INCR", 0)
    atom_prop = x11.XInternAtom(dpy, b"JINGHONG_CLIP_DATA", 0)

    root = x11.XDefaultRootWindow(dpy)
    win = x11.XCreateSimpleWindow(dpy, root, 0, 0, 1, 1, 0, 0, 0)
    x11.XSelectInput(dpy, win, _PROPERTY_CHANGE_MASK)
    try:
        for target in (atom_utf8, atom_text_utf8, _XA_STRING):
            x11.XDeleteProperty(dpy, win, atom_prop)
            x11.XConvertSelection(dpy, atom_clipboard, target, atom_prop, win, _CURRENT_TIME)
            x11.XFlush(dpy)

            ev = XEvent()
            prop_atom = 0
            while _wait_event(x11, dpy, ev, deadline):
                if ev.type == _SELECTION_NOTIFY and ev.xselection.selection == atom_clipboard:
                    prop_atom = int(ev.xselection.property)
                    break
            else:
                raise TimeoutError("SelectionNotify timeout")

            if prop_atom == 0:
                continue

            actual_type = ctypes.c_ulong(0)
            actual_fmt = ctypes.c_int(0)
            nitems = ctypes.c_ulong(0)
            bytes_after = ctypes.c_ulong(0)
            prop_ptr = ctypes.c_void_p(0)
            # Request up to MAX_BYTES + 4 bytes (long_length is in 32-bit units)
            rc = x11.XGetWindowProperty(
                dpy,
                win,
                prop_atom,
                0,
                (MAX_BYTES // 4) + 16,
                1,  # delete=True (for INCR this signals owner to push first chunk)
                0,  # AnyPropertyType
                ctypes.byref(actual_type),
                ctypes.byref(actual_fmt),
                ctypes.byref(nitems),
                ctypes.byref(bytes_after),
                ctypes.byref(prop_ptr),
            )
            try:
                if rc != 0:
                    continue
                if actual_type.value == atom_incr:
                    # Incremental transfer protocol for large selections (>256KB)
                    buf = bytearray()
                    while _wait_event(x11, dpy, ev, deadline):
                        if (
                            ev.type == _PROPERTY_NOTIFY
                            and ev.xproperty.window == win
                            and ev.xproperty.atom == prop_atom
                            and ev.xproperty.state == _PROPERTY_NEW_VALUE
                        ):
                            c_type = ctypes.c_ulong(0)
                            c_fmt = ctypes.c_int(0)
                            c_items = ctypes.c_ulong(0)
                            c_after = ctypes.c_ulong(0)
                            c_ptr = ctypes.c_void_p(0)
                            x11.XGetWindowProperty(
                                dpy,
                                win,
                                prop_atom,
                                0,
                                (MAX_BYTES // 4) + 16,
                                1,
                                0,
                                ctypes.byref(c_type),
                                ctypes.byref(c_fmt),
                                ctypes.byref(c_items),
                                ctypes.byref(c_after),
                                ctypes.byref(c_ptr),
                            )
                            try:
                                if c_items.value == 0:
                                    break
                                if c_fmt.value == 8 and c_ptr.value:
                                    chunk = ctypes.string_at(c_ptr.value, c_items.value)
                                    buf.extend(chunk)
                                    if len(buf) > MAX_BYTES or c_after.value > 0:
                                        raise TooLarge("Clipboard too large")
                            finally:
                                if c_ptr.value:
                                    x11.XFree(c_ptr)
                    else:
                        raise TimeoutError("INCR clipboard timeout")
                    raw = bytes(buf)
                else:
                    if actual_fmt.value != 8:
                        continue
                    if bytes_after.value > 0 or nitems.value > MAX_BYTES:
                        raise TooLarge("Clipboard too large")
                    raw = ctypes.string_at(prop_ptr.value, nitems.value) if (prop_ptr.value and nitems.value) else b""
            finally:
                if prop_ptr.value:
                    x11.XFree(prop_ptr)

            if target == _XA_STRING:
                try:
                    raw.decode("utf-8")
                except UnicodeDecodeError:
                    raw = raw.decode("latin1").encode("utf-8")
            else:
                # Validate UTF-8 strictly
                raw.decode("utf-8")
            return raw
        return b""
    finally:
        x11.XDestroyWindow(dpy, win)
        x11.XFlush(dpy)


def _worker_read() -> int:
    ctypes, x11, _xfixes, _xtst, XEvent, _err_cb = _load_x11_libs()
    dpy = x11.XOpenDisplay(None)
    if not dpy:
        return 1
    try:
        raw = _read_clipboard_bytes(ctypes, x11, XEvent, dpy, deadline=time.monotonic() + 2.5)
        if raw:
            sys.stdout.buffer.write(raw)
            sys.stdout.buffer.flush()
        return 0
    except TooLarge:
        return _EXIT_TOO_LARGE
    except TimeoutError:
        return _EXIT_TIMEOUT
    except Exception:
        return 1
    finally:
        x11.XCloseDisplay(dpy)


def _worker_copy_and_read(expires_at: float) -> int:
    """Listen via XFixes BEFORE injecting Ctrl+C so PRIMARY mouse selections never count."""
    ctypes, x11, xfixes, xtst, XEvent, _err_cb = _load_x11_libs()
    dpy = x11.XOpenDisplay(None)
    if not dpy:
        return 1
    try:
        ev_base = ctypes.c_int(0)
        err_base = ctypes.c_int(0)
        if not xfixes.XFixesQueryExtension(dpy, ctypes.byref(ev_base), ctypes.byref(err_base)):
            return 1
        atom_clipboard = x11.XInternAtom(dpy, b"CLIPBOARD", 0)
        root = x11.XDefaultRootWindow(dpy)
        xfixes.XFixesSelectSelectionInput(
            dpy, root, atom_clipboard, _XFIXES_SET_SELECTION_OWNER_NOTIFY_MASK
        )
        ctrl = int(x11.XKeysymToKeycode(dpy, _XK_CONTROL_L))
        key_c = int(x11.XKeysymToKeycode(dpy, _XK_C))
        if not ctrl or not key_c:
            return 1
        if time.time() >= expires_at:
            return _EXIT_TIMEOUT
        xtst.XTestFakeKeyEvent(dpy, ctrl, 1, 0)
        xtst.XTestFakeKeyEvent(dpy, key_c, 1, 0)
        xtst.XTestFakeKeyEvent(dpy, key_c, 0, 0)
        xtst.XTestFakeKeyEvent(dpy, ctrl, 0, 0)
        x11.XFlush(dpy)

        selection_notify_type = ev_base.value  # XFixesSelectionNotify == event_base + 0
        copy_deadline = time.monotonic() + max(0.0, min(1.2, expires_at - time.time()))
        ev = XEvent()
        copied = False
        while _wait_event(x11, dpy, ev, copy_deadline):
            if ev.type == selection_notify_type:
                sev = ev.xfixes_selection
                if sev.selection == atom_clipboard and sev.owner:
                    if sev.owner == x11.XGetSelectionOwner(dpy, atom_clipboard):
                        copied = True
                        break
        if not copied:
            return 0
        read_deadline = time.monotonic() + max(0.2, min(2.0, expires_at - time.time()))
        raw = _read_clipboard_bytes(ctypes, x11, XEvent, dpy, deadline=read_deadline)
        if raw:
            sys.stdout.buffer.write(raw)
            sys.stdout.buffer.flush()
        return 0
    except TooLarge:
        return _EXIT_TOO_LARGE
    except TimeoutError:
        return _EXIT_TIMEOUT
    except Exception:
        return 1
    finally:
        x11.XCloseDisplay(dpy)


def _serve_clipboard_daemon(payload: bytes, ready_fd: int) -> None:
    """Detached X11 CLIPBOARD selection owner; exits automatically on SelectionClear or display close."""
    ctypes, x11, _xfixes, _xtst, XEvent, err_cb_type = _load_x11_libs()

    # Non-fatal X11 error handler so a destroyed requestor window cannot abort this owner.
    _ignore_err = err_cb_type(lambda _dpy, _ev: 0)
    x11.XSetErrorHandler(_ignore_err)

    dpy = x11.XOpenDisplay(None)
    if not dpy:
        try:
            os.write(ready_fd, b"0")
        finally:
            os.close(ready_fd)
        os._exit(1)

    root = x11.XDefaultRootWindow(dpy)
    win = x11.XCreateSimpleWindow(dpy, root, 0, 0, 1, 1, 0, 0, 0)
    atom_clipboard = x11.XInternAtom(dpy, b"CLIPBOARD", 0)
    atom_targets = x11.XInternAtom(dpy, b"TARGETS", 0)
    atom_utf8 = x11.XInternAtom(dpy, b"UTF8_STRING", 0)
    atom_text_utf8 = x11.XInternAtom(dpy, b"text/plain;charset=utf-8", 0)
    atom_text_plain = x11.XInternAtom(dpy, b"text/plain", 0)
    atom_incr = x11.XInternAtom(dpy, b"INCR", 0)

    x11.XSetSelectionOwner(dpy, atom_clipboard, win, _CURRENT_TIME)
    x11.XSync(dpy, 0)
    owned = x11.XGetSelectionOwner(dpy, atom_clipboard) == win
    try:
        os.write(ready_fd, b"1" if owned else b"0")
    finally:
        os.close(ready_fd)
    if not owned:
        x11.XDestroyWindow(dpy, win)
        x11.XCloseDisplay(dpy)
        os._exit(1)

    text_targets = {atom_utf8, atom_text_utf8, atom_text_plain, _XA_STRING}
    supported_atoms = (ctypes.c_ulong * 5)(
        atom_targets, atom_utf8, atom_text_utf8, atom_text_plain, _XA_STRING
    )
    # Active INCR transfers keyed by (requestor_window, property_atom) -> (target_atom, offset, expires_mono)
    incr_state: dict[tuple[int, int], tuple[int, int, float]] = {}

    fd = x11.XConnectionNumber(dpy)
    ev = XEvent()
    end_mono = time.monotonic() + _OWNER_MAX_LIFETIME_SEC

    try:
        while time.monotonic() < end_mono:
            if x11.XPending(dpy) == 0:
                ready, _, _ = select.select([fd], [], [], min(30.0, max(0.1, end_mono - time.monotonic())))
                if not ready:
                    # Prune abandoned INCR transfers
                    now_m = time.monotonic()
                    for k, (_, _, exp) in list(incr_state.items()):
                        if now_m >= exp:
                            incr_state.pop(k, None)
                    continue
                if x11.XPending(dpy) == 0:
                    # Could be a swallowed XError (e.g. BadWindow) or server close; XSync probes liveness.
                    x11.XSync(dpy, 0)
                    continue

            x11.XNextEvent(dpy, ctypes.byref(ev))
            if ev.type == _SELECTION_CLEAR:
                if ev.xselectionclear.selection == atom_clipboard:
                    break
                continue

            if ev.type == _PROPERTY_NOTIFY and ev.xproperty.state == _PROPERTY_DELETE:
                key = (int(ev.xproperty.window), int(ev.xproperty.atom))
                st = incr_state.get(key)
                if st is not None:
                    req_target, offset, _exp = st
                    req_win, req_prop = key
                    chunk = payload[offset : offset + _INCR_CHUNK]
                    if chunk:
                        buf = ctypes.create_string_buffer(chunk, len(chunk))
                        x11.XChangeProperty(
                            dpy, req_win, req_prop, req_target, 8, _PROP_MODE_REPLACE, buf, len(chunk)
                        )
                        incr_state[key] = (req_target, offset + len(chunk), time.monotonic() + 10.0)
                    else:
                        x11.XChangeProperty(
                            dpy, req_win, req_prop, req_target, 8, _PROP_MODE_REPLACE, None, 0
                        )
                        incr_state.pop(key, None)
                    x11.XFlush(dpy)
                continue

            if ev.type == _SELECTION_REQUEST:
                req = ev.xselectionrequest
                req_win = int(req.requestor)
                req_target = int(req.target)
                req_prop = int(req.property) if req.property else req_target

                notify = XEvent()
                notify.xselection.type = _SELECTION_NOTIFY
                notify.xselection.serial = 0
                notify.xselection.send_event = 1
                notify.xselection.display = dpy
                notify.xselection.requestor = req_win
                notify.xselection.selection = int(req.selection)
                notify.xselection.target = req_target
                notify.xselection.property = 0
                notify.xselection.time = int(req.time)

                if int(req.selection) == atom_clipboard:
                    if req_target == atom_targets:
                        x11.XChangeProperty(
                            dpy, req_win, req_prop, _XA_ATOM, 32, _PROP_MODE_REPLACE, supported_atoms, 5
                        )
                        notify.xselection.property = req_prop
                    elif req_target in text_targets:
                        if len(payload) > _INCR_THRESHOLD:
                            x11.XSelectInput(dpy, req_win, _PROPERTY_CHANGE_MASK)
                            size_hint = ctypes.c_ulong(len(payload))
                            x11.XChangeProperty(
                                dpy, req_win, req_prop, atom_incr, 32, _PROP_MODE_REPLACE, ctypes.byref(size_hint), 1
                            )
                            incr_state[(req_win, req_prop)] = (req_target, 0, time.monotonic() + 10.0)
                        else:
                            buf = ctypes.create_string_buffer(payload, len(payload))
                            x11.XChangeProperty(
                                dpy, req_win, req_prop, req_target, 8, _PROP_MODE_REPLACE, buf, len(payload)
                            )
                        notify.xselection.property = req_prop

                x11.XSendEvent(dpy, req_win, 0, 0, ctypes.byref(notify))
                x11.XFlush(dpy)
    finally:
        try:
            x11.XDestroyWindow(dpy, win)
            x11.XCloseDisplay(dpy)
        except Exception:
            pass
    os._exit(0)


def _worker_write() -> int:
    payload = sys.stdin.buffer.read(MAX_BYTES + 1)
    if not payload or len(payload) > MAX_BYTES or b"\0" in payload:
        return _EXIT_TOO_LARGE if len(payload) > MAX_BYTES else 1

    r_fd, w_fd = os.pipe()
    pid = os.fork()
    if pid > 0:
        # Original worker waits for intermediate child (double-fork reaps zombies cleanly)
        # and waits for the detached daemon to confirm X11 CLIPBOARD ownership.
        os.close(w_fd)
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass
        try:
            ready, _, _ = select.select([r_fd], [], [], 2.5)
            status_byte = os.read(r_fd, 1) if ready else b""
        finally:
            os.close(r_fd)
        return 0 if status_byte == b"1" else 1

    # Intermediate child: detach session, close inherited stdin/stdout/stderr, double-fork daemon.
    os.close(r_fd)
    try:
        os.setsid()
    except OSError:
        pass
    devnull = os.open(os.devnull, os.O_RDWR)
    for target_fd in (0, 1, 2):
        try:
            os.dup2(devnull, target_fd)
        except OSError:
            pass
    if devnull > 2:
        os.close(devnull)

    daemon_pid = os.fork()
    if daemon_pid > 0:
        os.close(w_fd)
        os._exit(0)

    _serve_clipboard_daemon(payload, w_fd)
    return 0


def _main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "read":
        return _worker_read()
    if mode == "write":
        return _worker_write()
    if mode == "copy" and len(sys.argv) > 2:
        return _worker_copy_and_read(float(sys.argv[2]))
    return 1


if __name__ == "__main__":
    raise SystemExit(_main())
