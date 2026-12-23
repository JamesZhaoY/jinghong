import asyncio
import sys
import time
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch

from sandbox import clipboard

try:
    from sandbox.camoucat_driver import CamoucatSessionPool
except ModuleNotFoundError as exc:
    if exc.name.split(".")[0] not in {"camoucat", "playwright"}:
        raise
    # Host CI has no browser binaries. Exercise the real pool with only its driver imports stubbed.
    modules = ("camoucat.async_api", "camoucat.browser_pin", "camoucat.pkgman", "playwright.async_api")
    with patch.dict(sys.modules, {name: Mock() for name in modules}):
        from sandbox.camoucat_driver import CamoucatSessionPool


class ClipboardIsolationTest(IsolatedAsyncioTestCase):
    async def test_same_display_serializes_other_display_remains_available(self):
        pool = CamoucatSessionPool(max_sessions=3)
        a = await pool.get_or_create("one")
        b = await pool.get_or_create("two")
        # No actual X server is needed for a lease test.
        a.display.managed = b.display.managed = False

        async def acquire(sid):
            async with pool.clipboard_display(sid, time.time() + 2) as display:
                return display

        async with pool.clipboard_display("one", time.time() + 2) as display:
            self.assertEqual(display, a.display.display_str)
            waiting = asyncio.create_task(acquire("one"))
            self.assertEqual(await asyncio.wait_for(acquire("two"), 1), b.display.display_str)
            self.assertFalse(waiting.done())
            await asyncio.wait_for(pool.get_or_create("three"), 1)
        self.assertEqual(await asyncio.wait_for(waiting, 1), display)

    async def test_queued_operation_rejects_replaced_session(self):
        pool = CamoucatSessionPool()
        manager = await pool.get_or_create("default")

        async def acquire():
            async with pool.clipboard_display("default", time.time() + 2) as display:
                return display

        async with pool.clipboard_display("default", time.time() + 2):
            waiting = asyncio.create_task(acquire())
            await asyncio.sleep(0)
            pool.sessions.pop(manager.session_id)
            await pool.get_or_create("default")
        self.assertIsNone(await asyncio.wait_for(waiting, 1))

    async def test_deadline_includes_display_queue_and_operation(self):
        pool = CamoucatSessionPool()
        await pool.get_or_create("default")
        async with pool.clipboard_display("default", time.time() + 2):
            with self.assertRaises(TimeoutError):
                async with pool.clipboard_display("default", time.time() + 0.02):
                    self.fail("expired request reached the display")
        with self.assertRaises(TimeoutError):
            async with pool.clipboard_display("default", time.time() - 1):
                self.fail("expired request reached the display")
        with self.assertRaises(TimeoutError):
            async with pool.clipboard_display("default", time.time() + 0.02):
                await asyncio.sleep(1)

    async def test_timeout_reaps_stuck_copy_before_releasing_display(self):
        pool = CamoucatSessionPool()
        await pool.get_or_create("default")
        worker = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time; time.sleep(30)", stdout=asyncio.subprocess.PIPE
        )
        try:
            with patch("asyncio.create_subprocess_exec", return_value=worker):
                deadline = time.time() + 0.05
                with self.assertRaises(TimeoutError):
                    async with pool.clipboard_display("default", deadline) as display:
                        await clipboard.exchange(display, None, copy_deadline=deadline)
            self.assertIsNotNone(worker.returncode)
        finally:
            if worker.returncode is None:
                worker.kill()
                await worker.wait()

    async def test_exchange_validates_payload_and_maps_worker_exit_codes(self):
        with self.assertRaises(ValueError):
            await clipboard.exchange(":99", "")
        with self.assertRaises(ValueError):
            await clipboard.exchange(":99", "abc\x00def")
        with self.assertRaises(ValueError):
            await clipboard.exchange(":99", "x" * (clipboard.MAX_BYTES + 1))
        with self.assertRaises(ValueError):
            await clipboard.exchange(":99", "hi", copy_deadline=time.time() + 1)

        worker_too_large = await asyncio.create_subprocess_exec(
            sys.executable, "-c", f"import sys; sys.exit({clipboard._EXIT_TOO_LARGE})", stdout=asyncio.subprocess.PIPE
        )
        with patch("asyncio.create_subprocess_exec", return_value=worker_too_large):
            with self.assertRaises(clipboard.TooLarge):
                await clipboard.exchange(":99", None)

        worker_timeout = await asyncio.create_subprocess_exec(
            sys.executable, "-c", f"import sys; sys.exit({clipboard._EXIT_TIMEOUT})", stdout=asyncio.subprocess.PIPE
        )
        with patch("asyncio.create_subprocess_exec", return_value=worker_timeout):
            with self.assertRaises(TimeoutError):
                await clipboard.exchange(":99", None, copy_deadline=time.time() + 2)
