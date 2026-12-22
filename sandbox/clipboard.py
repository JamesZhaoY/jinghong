"""Exchange UTF-8 text with the X11 CLIPBOARD selection of one desktop."""

import os
import sys
import time

MAX_BYTES = 1024 * 1024
XCLIP = ("xclip", "-selection", "clipboard")


class TooLarge(ValueError):
    pass


async def exchange(display: str, text: str | None, *, copy_deadline: float | None = None) -> str:
    import asyncio

    payload = text.encode("utf-8") if text is not None else None
    if payload is not None and (copy_deadline is not None or not payload or len(payload) > MAX_BYTES or b"\0" in payload):
        raise ValueError("Invalid clipboard text")

    # Xlib can block even while connecting. Run Ctrl+C in the same killable
    # process as the subsequent xclip read, under the display's deadline.
    command = (*XCLIP, "-out" if payload is None else "-in")
    if copy_deadline is not None:
        command = (sys.executable, "-I", __file__, str(copy_deadline))
    # In write mode xclip forks a selection owner until another app copies.
    # Never let that owner inherit pipes the RPC is waiting to read.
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
            if await proc.wait():
                if payload is None and copy_deadline is None and proc.returncode == 1:
                    return ""  # No owner or no text target.
                raise RuntimeError("Clipboard unavailable")
            return data.decode("utf-8")
    finally:
        if proc.returncode is None:
            proc.kill()
            # Drain a paused stdout pipe before waiting on an oversized selection.
            if proc.stdout:
                await proc.stdout.read()
            await proc.wait()


def _copy_selection(expires_at: float) -> bool:
    """Listen before Ctrl+C. PRIMARY (mouse selection) must never count as a copy."""
    import select

    from Xlib import X, XK
    from Xlib.display import Display
    from Xlib.ext import xfixes, xtest

    conn = Display()
    try:
        conn.xfixes_query_version()
        atom = conn.intern_atom("CLIPBOARD")
        conn.xfixes_select_selection_input(
            conn.screen().root, atom, xfixes.XFixesSetSelectionOwnerNotifyMask
        )
        ctrl = conn.keysym_to_keycode(XK.XK_Control_L)
        key = conn.keysym_to_keycode(XK.XK_c)
        if time.time() >= expires_at:
            raise TimeoutError
        for kind, code in ((X.KeyPress, ctrl), (X.KeyPress, key), (X.KeyRelease, key), (X.KeyRelease, ctrl)):
            xtest.fake_input(conn, kind, code)
        conn.flush()
        deadline = time.monotonic() + min(1.2, expires_at - time.time())
        while (remaining := deadline - time.monotonic()) > 0:
            if not conn.pending_events() and not select.select([conn], [], [], remaining)[0]:
                break
            event = conn.next_event()
            if getattr(event, "selection", None) == atom and event.owner:
                return event.owner == conn.get_selection_owner(atom)
        return False
    finally:
        conn.close()


if __name__ == "__main__" and _copy_selection(float(sys.argv[1])):
    os.execvp("xclip", [*XCLIP, "-out"])
