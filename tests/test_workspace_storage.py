import secrets
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from host.app import create_workbench_app
from sandbox import path_guard


def test_session_outputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path.resolve()
    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", root)
    first = path_guard.resolve_output_path("sample.py", "first")
    assert first == root / "tmp/run_first/sample.py"
    assert path_guard.resolve_output_path(str(first), "first") == first
    assert path_guard.resolve_output_path("sample.py", "second") != first
    assert path_guard.resolve_output_path("result.txt", "first", persist=True) == root / "workspace/run_first/result.txt"
    (root / "tmp/run_first/link").symlink_to(root)
    for filename in ("link/bad", "../bad", "workspace/bad.py", "/outside"):
        with pytest.raises(path_guard.SandboxBoundaryError):
            path_guard.resolve_output_path(filename, "first")
    with pytest.raises(path_guard.SandboxBoundaryError):
        path_guard.resolve_output_path("sample.py", "first", persist=True)


def test_cleanup_scopes_and_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JINGHONG_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("JINGHONG_AUTH_DISABLED", raising=False)
    app = create_workbench_app(data_dir=tmp_path)
    client = TestClient(app)
    root = app.state.store.sandbox_root
    for name in ("tmp", "workspace", "artifacts"):
        folder = root / name / "nested"
        folder.mkdir()
        (folder / "file").write_text("test")
    (root / "tmp/link").symlink_to(root / "artifacts/nested")

    def cleanup(scope: str, confirm: bool = True):
        return client.post("/api/sandbox/fs/cleanup", json={"scope": scope, "confirm": confirm})

    assert cleanup("tmp").status_code == 401
    assert client.post("/api/auth/setup", json={"password": secrets.token_urlsafe(24)}).is_success
    assert cleanup("artifacts").status_code == 422
    assert cleanup("tmp", False).status_code == 422
    assert client.delete("/api/sandbox/fs/delete", params={"path": "tmp"}).status_code == 400
    active = app.state.orchestrator.active_runs
    for status in ("running", "waiting_for_human"):
        active["first"] = SimpleNamespace(status=status, task=None)
        assert cleanup("both").status_code == 409
    active.clear()
    assert cleanup("tmp").json()["removed"] == 2
    assert (root / "workspace/nested/file").is_file()
    (root / "tmp").rmdir()
    (root / "tmp").symlink_to(root / "artifacts")
    assert cleanup("both").status_code == 403
    (root / "tmp").unlink()
    assert cleanup("both").json()["removed"] == 1
    assert cleanup("workspace").json()["removed"] == 0
    assert (root / "artifacts/nested/file").is_file()
