import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import ANY, AsyncMock, patch

from fastapi.testclient import TestClient

from host.app import create_workbench_app
from host.docker_manager import DockerSandboxManager


class DesktopClipboardTest(TestCase):
    def test_session_and_auth(self):
        endpoint = "/api/desktop/clipboard"
        headers = {"X-Desktop-Tool": "clipboard"}
        data = {"session_id": "run1::second", "text": "中文\n😀"}
        rpc = AsyncMock(return_value={"text": ""})
        with TemporaryDirectory() as folder, patch.object(DockerSandboxManager, "sandbox_rpc", rpc):
            with TestClient(create_workbench_app(data_dir=Path(folder))) as client:
                assert client.post(endpoint, headers=headers, json=data).status_code == 401
                setup = client.post("/api/auth/setup", json={"username": "admin", "password": "TestPassword123!"})
                assert setup.status_code == 200
                assert "mountTools" in client.get("/novnc/desktop-tools.js").text
                assert client.post(endpoint, json=data).status_code == 403
                assert client.post(endpoint, headers=headers, json=data).status_code == 200
                rpc.assert_awaited_with(
                    "POST", "browser/clipboard", json_body={**data, "copy_selection": False, "expires_at": ANY}, timeout=5
                )
                assert client.post(endpoint, headers=headers, json={**data, "text": "你" * 350000}).status_code == 413
                assert client.post(endpoint, headers=headers, content=b"bad").status_code == 400
                for invalid in (br'{"session_id":"\ud800"}', br'{"session_id":"abc","text":"\ud800"}'):
                    assert client.post(endpoint, headers=headers, content=invalid).status_code == 400
                assert client.post(endpoint, headers=headers, json={**data, "copy_selection": True}).status_code == 400
                assert client.post(endpoint, headers=headers, json={**data, "copy_selection": 0}).status_code == 400
                rpc.return_value = {"text": data["text"]}
                reply = client.post(endpoint, headers=headers, json={"session_id": data["session_id"]})
                assert reply.json() == rpc.return_value
                assert reply.headers["cache-control"] == "no-store"
                assert rpc.await_args.kwargs["json_body"]["text"] is None
                assert "mountClipboard" in client.get("/novnc/desktop-clipboard.mjs").text
                for code, status in (("too_large", 413), ("desktop_unavailable", 409), ("timeout", 504)):
                    rpc.return_value = {"error": code}
                    assert client.post(endpoint, headers=headers, json=data).status_code == status

    def test_only_the_copying_desktop_defers_vnc_input(self):
        started, release = Event(), Event()
        sent = {b"one": Event(), b"two": Event()}

        async def copy(*args, **kwargs):
            started.set()
            assert await asyncio.to_thread(release.wait, 3)
            return {"error": "timeout"}

        async def upstream_messages():
            await asyncio.Future()  # Keep the upstream open until the client disconnects.
            yield b""

        class _FakeUpstream:
            transport = None
            socket = None

            def __aiter__(self):
                return upstream_messages()

            async def send(self, data):
                sent[data].set()

            async def close(self):
                return None

        upstream = _FakeUpstream()
        with (
            TemporaryDirectory() as folder,
            patch.object(DockerSandboxManager, "sandbox_rpc", side_effect=copy),
            patch("websockets.connect", return_value=nullcontext(upstream)),
            TestClient(create_workbench_app(data_dir=Path(folder))) as client,
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            client.post("/api/auth/setup", json={"username": "admin", "password": "TestPassword123!"})
            with (
                client.websocket_connect("/websockify?session_id=one") as one,
                client.websocket_connect("/websockify?session_id=two") as two,
            ):
                response = executor.submit(
                    client.post, "/api/desktop/clipboard", headers={"X-Desktop-Tool": "clipboard"},
                    json={"session_id": "one", "copy_selection": True},
                )
                try:
                    assert started.wait(2)
                    one.send_bytes(b"one")
                    two.send_bytes(b"two")
                    assert sent[b"two"].wait(2)
                    assert not sent[b"one"].is_set()
                finally:
                    release.set()
                assert response.result(timeout=2).status_code == 504
                assert sent[b"one"].wait(2)
