"""Per-task sandbox folders: writes are scoped, reads fall back, purge stays narrow."""

from pathlib import Path

import pytest

from sandbox import path_guard


@pytest.fixture()
def sandbox_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path.resolve()
    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", root)
    for name in ("tmp", "workspace", "artifacts"):
        (root / name).mkdir()
    return root


def test_writes_land_in_own_run_folder(sandbox_root: Path) -> None:
    tmp_file = path_guard.resolve_output_path("probe.py", "run_a")
    assert tmp_file == sandbox_root / "tmp/run_a/probe.py"
    assert path_guard.resolve_output_path("tmp/run_a/probe.py", "run_a") == tmp_file
    assert path_guard.resolve_output_path(str(tmp_file), "run_a") == tmp_file

    delivered = path_guard.resolve_output_path("workspace/report.json", "run_a", persist=True)
    assert delivered == sandbox_root / "workspace/run_a/report.json"
    assert path_guard.resolve_output_path("run_a/report.json", "run_a", persist=True) == delivered
    assert path_guard.resolve_output_path("probe.py", "run_b").parent != tmp_file.parent


def test_nested_output_and_artifact_dirs(sandbox_root: Path) -> None:
    nested = path_guard.resolve_output_path("sub/dir/data.csv", "run_a", persist=True)
    assert nested == sandbox_root / "workspace/run_a/sub/dir/data.csv"
    nested.parent.mkdir(parents=True, exist_ok=True)
    nested.write_text("ok")

    capture = path_guard.session_artifact_dir("run_a", "cap1")
    assert capture == sandbox_root / "artifacts/run_a/cap1"
    assert capture.is_dir()
    assert path_guard.session_workspace_dir("run_a") == sandbox_root / "workspace/run_a"


def test_protocol_pulls_land_in_task_artifacts(sandbox_root: Path) -> None:
    bare = path_guard.resolve_artifact_target("web_bundle/app.js", "run_a")
    assert bare == sandbox_root / "artifacts/run_a/web_bundle/app.js"
    prefixed = path_guard.resolve_artifact_target("/sandbox/artifacts/web_bundle/app.js", "run_a")
    assert prefixed == bare
    assert path_guard.resolve_artifact_target("artifacts/run_a/web_bundle/app.js", "run_a") == bare

    with pytest.raises(path_guard.SandboxBoundaryError):
        path_guard.resolve_artifact_target("tmp/leak.js", "run_a")
    with pytest.raises(path_guard.SandboxBoundaryError):
        path_guard.resolve_artifact_target("artifacts/../../etc/passwd", "run_a")
    with pytest.raises(path_guard.SandboxBoundaryError):
        path_guard.resolve_artifact_target(sandbox_root.parent / "outside.js", "run_a")


def test_process_files_cannot_escape_to_workspace(sandbox_root: Path) -> None:
    with pytest.raises(path_guard.SandboxBoundaryError):
        path_guard.resolve_output_path("workspace/secret.txt", "run_a")
    with pytest.raises(path_guard.SandboxBoundaryError):
        path_guard.resolve_output_path("artifacts/har.json", "run_a")
    with pytest.raises(path_guard.SandboxBoundaryError):
        path_guard.resolve_output_path("run.py", "run_a", persist=True)
    with pytest.raises(path_guard.SandboxBoundaryError):
        path_guard.resolve_output_path("../escape.txt", "run_a")


def test_read_prefers_task_folder_then_legacy(sandbox_root: Path) -> None:
    scoped = sandbox_root / "workspace/run_a/out.txt"
    scoped.parent.mkdir(parents=True)
    scoped.write_text("new")
    legacy = sandbox_root / "workspace/legacy.txt"
    legacy.write_text("old")

    assert path_guard.resolve_task_path("workspace/out.txt", "run_a") == scoped
    assert path_guard.resolve_task_path(str(scoped), "run_a") == scoped
    assert path_guard.resolve_task_path("workspace/legacy.txt", "run_a") == legacy
    # Another task must never be served this task's folder.
    missing = path_guard.resolve_task_path("workspace/out.txt", "run_b")
    assert missing == sandbox_root / "workspace/run_b/out.txt"
    assert not missing.exists()

    with pytest.raises(path_guard.SandboxBoundaryError):
        path_guard.resolve_task_path("workspace/../tmp/x.txt", "run_a")
    with pytest.raises(path_guard.SandboxBoundaryError):
        path_guard.resolve_task_path("/etc/passwd", "run_a")


def test_purge_only_removes_own_task_dirs(sandbox_root: Path) -> None:
    for bucket in ("tmp", "workspace", "artifacts"):
        for scope in ("run_a", "run_b"):
            folder = sandbox_root / bucket / scope / "nested"
            folder.mkdir(parents=True)
            (folder / "data.bin").write_text(bucket)
        (sandbox_root / bucket / "loose.txt").write_text("keep")

    assert path_guard.purge_task_dirs("run_a") == {"tmp": 1, "workspace": 1, "artifacts": 1}
    for bucket in ("tmp", "workspace", "artifacts"):
        assert not (sandbox_root / bucket / "run_a").exists()
        assert (sandbox_root / bucket / "run_b/nested/data.bin").is_file()
        assert (sandbox_root / bucket / "loose.txt").is_file()
    assert (sandbox_root / "tmp").is_dir()


def test_purge_tolerates_missing_and_sanitizes_ids(sandbox_root: Path) -> None:
    assert path_guard.purge_task_dirs("never_existed") == {"tmp": 0, "workspace": 0, "artifacts": 0}
    # A traversal-looking id is sanitized into a plain folder name, never applied as a path.
    assert path_guard.purge_task_dirs("../../etc") == {"tmp": 0, "workspace": 0, "artifacts": 0}
    assert (sandbox_root / "tmp").is_dir()


def test_purge_refuses_symlinked_bucket(sandbox_root: Path) -> None:
    outside = sandbox_root.parent / "outside"
    outside.mkdir()
    (outside / "victim.txt").write_text("keep")
    (sandbox_root / "tmp").rmdir()
    (sandbox_root / "tmp").symlink_to(outside)
    with pytest.raises(path_guard.SandboxBoundaryError):
        path_guard.purge_task_dirs("run_a")
    assert (outside / "victim.txt").is_file()
