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


def test_resolve_output_path_blocks_local_doc_files(sandbox_root: Path) -> None:
    for doc_name in ("report.md", "notes.markdown", "summary.docx", "analysis.pdf", "report.txt", "站点报告.txt", "调研文档.txt"):
        with pytest.raises(path_guard.SandboxBoundaryError, match="文档性文件"):
            path_guard.resolve_output_path(doc_name, "run_a", persist=True)
        with pytest.raises(path_guard.SandboxBoundaryError, match="文档性文件"):
            path_guard.resolve_output_path(doc_name, "run_a", persist=False)

    # Non-doc scripts and data deliverables remain permitted.
    assert path_guard.resolve_output_path("probe.py", "run_a", persist=False) == sandbox_root / "tmp/run_a/probe.py"
    assert path_guard.resolve_output_path("results.json", "run_a", persist=True) == sandbox_root / "workspace/run_a/results.json"
    assert path_guard.resolve_output_path("docker.txt", "run_a", persist=True) == sandbox_root / "workspace/run_a/docker.txt"


def test_cleanup_intermediate_only_removes_tmp_and_artifacts_and_preserves_workspace(sandbox_root: Path) -> None:
    # Multi-browser child sessions pass explicit `browser_id="b1"` and land INSIDE parent run_a's
    # `browsers/b1` folder, never as a sibling directory and never inferred from `__`.
    child_tmp = path_guard.resolve_output_path("helper.py", "run_a", persist=False, browser_id="b1")
    assert child_tmp == sandbox_root / "tmp/run_a/browsers/b1/helper.py"
    child_tmp.parent.mkdir(parents=True, exist_ok=True)
    child_tmp.write_text("print(1)", encoding="utf-8")

    child_art = path_guard.session_artifact_dir("run_a", "cap2", browser_id="b1") / "network.har"
    assert child_art == sandbox_root / "artifacts/run_a/browsers/b1/cap2/network.har"
    child_art.write_text("{}", encoding="utf-8")

    child_proto = path_guard.resolve_artifact_target("web_bundle/app.js", "run_a", browser_id="b1")
    assert child_proto == sandbox_root / "artifacts/run_a/browsers/b1/web_bundle/app.js"
    child_proto.parent.mkdir(parents=True, exist_ok=True)
    child_proto.write_text("console.log(1)", encoding="utf-8")
    # Reading via either parent or child browser_id finds the nested browser artifact.
    assert path_guard.resolve_task_path("artifacts/web_bundle/app.js", "run_a", browser_id="b1") == child_proto
    assert path_guard.resolve_task_path(str(child_proto), "run_a") == child_proto

    # P1-1: A legacy task whose ID itself contains `__` (`run_a__other`) MUST use its OWN workspace,
    # tmp, and artifacts folders and NEVER read, overwrite, or share directories with `run_a`!
    legacy_ws = path_guard.resolve_output_path("data.json", "run_a__other", persist=True)
    assert legacy_ws == sandbox_root / "workspace/run_a__other/data.json"
    legacy_ws.parent.mkdir(parents=True, exist_ok=True)
    legacy_ws.write_text('{"owner":"legacy"}', encoding="utf-8")

    parent_ws = path_guard.resolve_output_path("data.json", "run_a", persist=True)
    assert parent_ws == sandbox_root / "workspace/run_a/data.json"
    parent_ws.parent.mkdir(parents=True, exist_ok=True)
    parent_ws.write_text('{"owner":"run_a"}', encoding="utf-8")

    # Reading `workspace/data.json` for each task returns its own file without cross-talk or overwrite.
    assert path_guard.resolve_task_path("workspace/data.json", "run_a__other").read_text() == '{"owner":"legacy"}'
    assert path_guard.resolve_task_path("workspace/data.json", "run_a").read_text() == '{"owner":"run_a"}'

    # Legacy task spawning its own multi-browser `b1` puts it under `run_a__other/browsers/b1`.
    legacy_child_tmp = path_guard.resolve_output_path("sub.py", "run_a__other", persist=False, browser_id="b1")
    assert legacy_child_tmp == sandbox_root / "tmp/run_a__other/browsers/b1/sub.py"
    legacy_child_tmp.parent.mkdir(parents=True, exist_ok=True)
    legacy_child_tmp.write_text("print('legacy b1')", encoding="utf-8")

    # Task run_a default dirs + persistent/historical workspace files (csv, pdf, md).
    for rel in (
        "tmp/run_a/probe.py",
        "artifacts/run_a/cap1/network.har",
        "workspace/run_a/export.csv",
        "workspace/run_a/previous.pdf",
        "workspace/run_a/old-notes.md",
        # Independent legacy task sharing prefix `run_a__` MUST NEVER be deleted when cleaning/purging run_a.
        "tmp/run_a__other/independent.py",
        "artifacts/run_a__other/cap/network.har",
        "workspace/run_a__other/keep.csv",
        # Unrelated sibling run_b.
        "tmp/run_b/keep.py",
        "artifacts/run_b/cap/network.har",
        "workspace/run_b/keep.md",
    ):
        p = sandbox_root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("data", encoding="utf-8")

    removed = path_guard.cleanup_intermediate_dirs("run_a")
    assert removed["tmp"] >= 2  # probe.py + browsers/
    assert removed["artifacts"] >= 2  # cap1/ + browsers/

    # run_a's tmp & artifacts (including nested browsers/b1) are completely removed.
    assert not (sandbox_root / "tmp/run_a").exists()
    assert not (sandbox_root / "artifacts/run_a").exists()
    # ALL run_a workspace files (including historical .pdf and .md) are strictly preserved.
    assert (sandbox_root / "workspace/run_a/export.csv").is_file()
    assert (sandbox_root / "workspace/run_a/previous.pdf").is_file()
    assert (sandbox_root / "workspace/run_a/old-notes.md").is_file()
    assert (sandbox_root / "workspace/run_a/data.json").read_text() == '{"owner":"run_a"}'
    # Independent legacy task `run_a__other` (including its nested `browsers/b1`) AND `run_b` stay 100% untouched!
    assert (sandbox_root / "tmp/run_a__other/independent.py").is_file()
    assert (sandbox_root / "tmp/run_a__other/browsers/b1/sub.py").is_file()
    assert (sandbox_root / "artifacts/run_a__other/cap/network.har").is_file()
    assert (sandbox_root / "workspace/run_a__other/keep.csv").is_file()
    assert (sandbox_root / "workspace/run_a__other/data.json").read_text() == '{"owner":"legacy"}'
    assert (sandbox_root / "tmp/run_b/keep.py").is_file()
    assert (sandbox_root / "artifacts/run_b/cap/network.har").is_file()
    assert (sandbox_root / "workspace/run_b/keep.md").is_file()

    # Full task purge (only invoked on explicit conversation delete) removes run_a workspace,
    # and STILL never touches `run_a__other` or `run_b`.
    purged = path_guard.purge_task_dirs("run_a")
    assert purged == {"tmp": 0, "workspace": 4, "artifacts": 0}
    assert not (sandbox_root / "workspace/run_a").exists()
    assert (sandbox_root / "tmp/run_a__other/independent.py").is_file()
    assert (sandbox_root / "artifacts/run_a__other/cap/network.har").is_file()
    assert (sandbox_root / "workspace/run_a__other/keep.csv").is_file()
    assert (sandbox_root / "workspace/run_b/keep.md").is_file()

    # Cleaning up legacy task `run_a__other` cleans its own tmp (including nested browsers/b1) & artifacts.
    removed_legacy = path_guard.cleanup_intermediate_dirs("run_a__other")
    assert removed_legacy["tmp"] >= 2
    assert removed_legacy["artifacts"] >= 1
    assert not (sandbox_root / "tmp/run_a__other").exists()
    assert not (sandbox_root / "artifacts/run_a__other").exists()
    assert (sandbox_root / "workspace/run_a__other/data.json").read_text() == '{"owner":"legacy"}'


def test_structured_session_key_and_pools_never_collide_with_legacy_double_underscore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import sys
    import types

    # Host CI does not install the sandbox container's camoucat/playwright binaries;
    # stub the module boundaries only if absent so the real CamoucatSessionPool logic runs.
    for mod_name, attrs in (
        ("camoucat", {}),
        ("camoucat.async_api", {"AsyncCamoucat": object}),
        ("camoucat.browser_pin", {"load_pin": lambda: None}),
        ("camoucat.pkgman", {"camoucat_path": lambda: ""}),
        ("playwright", {}),
        (
            "playwright.async_api",
            {"Browser": object, "BrowserContext": object, "Page": object, "Request": object, "Response": object},
        ),
    ):
        if mod_name not in sys.modules:
            stub = types.ModuleType(mod_name)
            for k, v in attrs.items():
                setattr(stub, k, v)
            monkeypatch.setitem(sys.modules, mod_name, stub)

    from sandbox.camoucat_driver import CamoucatManager, CamoucatSessionPool, _SessionDisplay
    from sandbox.protocol_client import ProtocolHttpSessionPool

    child_key = path_guard.make_session_key("run_legacy", "case1")
    legacy_key = path_guard.make_session_key("run_legacy__case1", "default")
    assert child_key == "run_legacy::case1"
    assert legacy_key == "run_legacy__case1::default"
    assert child_key != legacy_key
    assert path_guard.normalize_session_key("run_legacy__case1") == legacy_key
    assert path_guard.session_matches_scope(child_key, "run_legacy") is True
    assert path_guard.session_matches_scope(legacy_key, "run_legacy") is False
    assert path_guard.session_matches_scope("run_legacy__case1", "run_legacy") is False

    # Protocol cookie-jar pool isolates `run_legacy` (including `case1`) from `run_legacy__case1`.
    proto = ProtocolHttpSessionPool()
    proto._get_jar("run_legacy::default", owner_run_id="run_legacy").set("sid", "a_default")
    proto._get_jar("run_legacy::case1", owner_run_id="run_legacy").set("sid", "a_case1")
    proto._get_jar("run_legacy__case1::default", owner_run_id="run_legacy__case1").set("sid", "legacy_own")

    cleared = proto.clear_session("run_legacy::default", run_id="run_legacy", include_children=True)
    assert set(cleared) == {"run_legacy::default", "run_legacy::case1"}
    assert "run_legacy__case1::default" in proto._jars
    assert proto._jars["run_legacy__case1::default"].get("sid") == "legacy_own"

    # Camoucat pool close_session & abort_inflight_navigation isolate `run_legacy` from `run_legacy__case1`.
    class _StubMgr(CamoucatManager):
        def __init__(self, sid: str, rid: str, bid: str) -> None:
            super().__init__(sid, _SessionDisplay(99, 5900, managed=False), run_id=rid, browser_id=bid)
            self.closed = False
            self.aborted = False

        async def close(self, *, stop_display: bool = False) -> None:
            self.closed = True

        async def abort_inflight_navigation(self) -> bool:
            self.aborted = True
            return True

    async def _run_pool_checks() -> None:
        pool = CamoucatSessionPool()
        m_def = _StubMgr("run_legacy::default", "run_legacy", "default")
        m_child = _StubMgr("run_legacy::case1", "run_legacy", "case1")
        m_legacy = _StubMgr("run_legacy__case1::default", "run_legacy__case1", "default")
        pool.sessions[m_def.session_id] = m_def
        pool.sessions[m_child.session_id] = m_child
        pool.sessions[m_legacy.session_id] = m_legacy

        # Single-browser abort touches ONLY `run_legacy::case1`.
        await pool.abort_inflight_navigation(session_id="run_legacy::case1")
        assert m_child.aborted is True
        assert m_def.aborted is False
        assert m_legacy.aborted is False

        # Whole-run abort by `run_id="run_legacy"` aborts both `run_legacy` browsers, NOT `run_legacy__case1`.
        m_child.aborted = False
        await pool.abort_inflight_navigation(run_id="run_legacy")
        assert m_def.aborted is True
        assert m_child.aborted is True
        assert m_legacy.aborted is False

        # Whole-run close_session closes ONLY `run_legacy`'s browsers, NOT `run_legacy__case1`.
        closed = await pool.close_session("run_legacy::default", run_id="run_legacy", include_children=True)
        assert set(closed) == {"run_legacy::default", "run_legacy::case1"}
        assert m_def.closed is True and m_child.closed is True
        assert m_legacy.closed is False
        assert "run_legacy__case1::default" in pool.sessions

    asyncio.run(_run_pool_checks())


def test_child_browser_reads_and_writes_are_strictly_isolated_from_default_and_siblings(sandbox_root: Path) -> None:
    # Default browser writes tmp & artifacts files, plus a legacy flat file exists in tmp/.
    def_tmp = path_guard.resolve_output_path("shared.py", "run_task99")
    def_tmp.parent.mkdir(parents=True, exist_ok=True)
    def_tmp.write_text("DEFAULT_SECRET = 1", encoding="utf-8")

    flat_tmp = sandbox_root / "tmp/flat_legacy.py"
    flat_tmp.write_text("FLAT_LEGACY = 1", encoding="utf-8")

    def_art = path_guard.resolve_artifact_target("default_cap.json", "run_task99")
    def_art.write_text('{"owner":"default"}', encoding="utf-8")

    # Child browser `child` and sibling browser `other` write their own files.
    child_tmp = path_guard.resolve_output_path("own.py", "run_task99", browser_id="child")
    child_tmp.parent.mkdir(parents=True, exist_ok=True)
    child_tmp.write_text("CHILD_OWN = 1", encoding="utf-8")

    child_art = path_guard.resolve_artifact_target("own.json", "run_task99", browser_id="child")
    child_art.write_text('{"owner":"child"}', encoding="utf-8")

    other_tmp = path_guard.resolve_output_path("secret.py", "run_task99", browser_id="other")
    other_tmp.parent.mkdir(parents=True, exist_ok=True)
    other_tmp.write_text("OTHER_SECRET = 1", encoding="utf-8")

    other_task_tmp = path_guard.resolve_output_path("secret.py", "run_other")
    other_task_tmp.parent.mkdir(parents=True, exist_ok=True)
    other_task_tmp.write_text("OTHER_TASK = 1", encoding="utf-8")

    # P1-B: Child browser MUST NOT fall back to default browser's tmp/artifacts or flat tmp/.
    miss_default = path_guard.resolve_task_path("tmp/shared.py", "run_task99", browser_id="child")
    assert miss_default == sandbox_root / "tmp/run_task99/browsers/child/shared.py"
    assert not miss_default.exists()

    # Passing structured key `run_task99::child` without explicit browser_id enforces the same isolation.
    miss_structured = path_guard.resolve_task_path("tmp/shared.py", "run_task99::child")
    assert miss_structured == sandbox_root / "tmp/run_task99/browsers/child/shared.py"
    assert not miss_structured.exists()

    miss_flat = path_guard.resolve_task_path("tmp/flat_legacy.py", "run_task99", browser_id="child")
    assert miss_flat == sandbox_root / "tmp/run_task99/browsers/child/flat_legacy.py"
    assert not miss_flat.exists()

    miss_art = path_guard.resolve_task_path("artifacts/default_cap.json", "run_task99", browser_id="child")
    assert miss_art == sandbox_root / "artifacts/run_task99/browsers/child/default_cap.json"
    assert not miss_art.exists()

    # Child browser CAN read its own tmp and artifacts files.
    assert path_guard.resolve_task_path("tmp/own.py", "run_task99", browser_id="child") == child_tmp
    assert path_guard.resolve_task_path("artifacts/own.json", "run_task99", browser_id="child") == child_art

    # Explicit cross-browser and cross-task paths are refused on both reads and writes.
    with pytest.raises(path_guard.SandboxBoundaryError):
        path_guard.resolve_task_path("tmp/run_task99/browsers/other/secret.py", "run_task99", browser_id="child")
    with pytest.raises(path_guard.SandboxBoundaryError):
        path_guard.resolve_task_path("tmp/browsers/other/secret.py", "run_task99", browser_id="child")
    with pytest.raises(path_guard.SandboxBoundaryError):
        path_guard.resolve_task_path("tmp/run_other/secret.py", "run_task99", browser_id="child")
    with pytest.raises(path_guard.SandboxBoundaryError):
        path_guard.resolve_task_path("tmp/run_other/secret.py", "run_task99")
    with pytest.raises(path_guard.SandboxBoundaryError):
        path_guard.resolve_output_path("tmp/run_task99/browsers/other/pwn.py", "run_task99", browser_id="child")
    with pytest.raises(path_guard.SandboxBoundaryError):
        path_guard.resolve_output_path("tmp/run_other/pwn.py", "run_task99")
    with pytest.raises(path_guard.SandboxBoundaryError):
        path_guard.resolve_artifact_target("artifacts/run_task99/browsers/other/pwn.json", "run_task99", browser_id="child")
    with pytest.raises(path_guard.SandboxBoundaryError):
        path_guard.resolve_artifact_target("artifacts/run_other/pwn.json", "run_task99")
