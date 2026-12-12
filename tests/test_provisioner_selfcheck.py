"""Self-check coverage for the REA and Camoufox runtime provisioners.

The pair of provisioners share one contract: a repair that only proves the binary
exists is not a repair. `repair_async` must report whether the runtime actually
launches, expose that as `launch_ok` / `launch_detail`, and never raise out of a
failed probe.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from host.camoufox_provisioner import CamoufoxProvisioner  # noqa: E402
from host.rea_provisioner import ReaProvisioner  # noqa: E402


class _FakeDockerMgr:
    """Records sandbox RPCs and can be told to fail the browser start."""

    def __init__(self, *, start_error: Exception | None = None, start_hang: bool = False) -> None:
        self.start_error = start_error
        self.start_hang = start_hang
        self.calls: list[tuple[str, str, dict]] = []

    async def sandbox_rpc(self, method: str, subpath: str, *, json_body=None, params=None, timeout=150.0):
        self.calls.append((method, subpath, dict(json_body or {})))
        if subpath == "browser/start":
            if self.start_hang:
                await asyncio.sleep(3600)
            if self.start_error is not None:
                raise self.start_error
            return {"started": True}
        if subpath == "browser/close":
            return {"closed": True}
        return {}


# --- REA -------------------------------------------------------------------


def _make_rea(tmp_path: Path) -> ReaProvisioner:
    prov = ReaProvisioner(tmp_path)
    return prov


def test_rea_repair_reports_missing_wrapper(tmp_path: Path) -> None:
    prov = _make_rea(tmp_path)
    st = asyncio.run(prov.repair_async())
    assert st["ok"] is False
    assert st["launch_ok"] is False
    assert "launch_detail" in st
    assert "未检测到" in st["repair_message"]


def test_rea_repair_passes_when_probe_succeeds(tmp_path: Path, monkeypatch) -> None:
    prov = _make_rea(tmp_path)
    prov.wrapper.parent.mkdir(parents=True, exist_ok=True)
    prov.wrapper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    prov.wrapper.chmod(0o755)

    monkeypatch.setattr(prov, "_probe_versions_sync", lambda: ("7.1.0", "v24.22.3"))

    async def _ok_probe(timeout_sec: float = 20.0):
        return True, "启动成功（doctor）"

    monkeypatch.setattr(prov, "_probe_launch", _ok_probe)

    st = asyncio.run(prov.repair_async())
    assert st["ok"] is True
    assert st["launch_ok"] is True
    assert "启动成功" in st["launch_detail"]


def test_rea_repair_surfaces_probe_failure(tmp_path: Path, monkeypatch) -> None:
    prov = _make_rea(tmp_path)
    prov.wrapper.parent.mkdir(parents=True, exist_ok=True)
    prov.wrapper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    prov.wrapper.chmod(0o755)

    monkeypatch.setattr(prov, "_probe_versions_sync", lambda: ("7.1.0", "v24.22.3"))

    async def _fail_probe(timeout_sec: float = 20.0):
        return False, "启动失败：node: cannot find module"

    monkeypatch.setattr(prov, "_probe_launch", _fail_probe)

    st = asyncio.run(prov.repair_async())
    assert st["ok"] is True  # filesystem checks passed
    assert st["launch_ok"] is False  # but the runtime cannot actually start
    assert "cannot find module" in st["launch_detail"]


def test_rea_probe_launch_all_failures_return_false(tmp_path: Path) -> None:
    """The real probe runs subprocesses; a wrapper that always fails must not raise."""
    prov = _make_rea(tmp_path)
    prov.wrapper.parent.mkdir(parents=True, exist_ok=True)
    prov.wrapper.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
    prov.wrapper.chmod(0o755)

    ok, detail = asyncio.run(prov._probe_launch(timeout_sec=5.0))
    assert ok is False
    assert "退出码 3" in detail


def test_rea_probe_launch_timeout_is_reported(tmp_path: Path) -> None:
    prov = _make_rea(tmp_path)
    prov.wrapper.parent.mkdir(parents=True, exist_ok=True)
    prov.wrapper.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
    prov.wrapper.chmod(0o755)

    ok, detail = asyncio.run(prov._probe_launch(timeout_sec=0.3))
    assert ok is False
    assert "超时" in detail


# --- Camoufox ---------------------------------------------------------------


def _install_fake_camoufox(tmp_path: Path) -> CamoufoxProvisioner:
    prov = CamoufoxProvisioner(tmp_path, docker_mgr=_FakeDockerMgr())
    rel = "v158.0.1-beta.41"
    install_dir = prov.camoufox_dir / rel
    install_dir.mkdir(parents=True)
    (install_dir / "camoufox-bin").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (install_dir / "version.json").write_text(
        json.dumps({"version": "158.0.1", "build": "beta.41"}), encoding="utf-8"
    )
    (prov.camoufox_dir / "config.json").write_text(
        json.dumps({"active_version": rel}), encoding="utf-8"
    )
    return prov


def test_camoufox_probe_starts_and_closes_session(tmp_path: Path) -> None:
    mgr = _FakeDockerMgr()
    prov = CamoufoxProvisioner(tmp_path, docker_mgr=mgr)
    ok, detail = asyncio.run(prov._probe_launch(timeout_sec=5.0))
    assert ok is True
    paths = [c[1] for c in mgr.calls]
    assert "browser/start" in paths
    assert "browser/close" in paths  # probe session is always released
    start_body = next(c[2] for c in mgr.calls if c[1] == "browser/start")
    assert start_body["session_id"].startswith("selfcheck_")
    assert start_body["proxy_url"] == ""  # must not consume a proxy slot


def test_camoufox_probe_reports_start_failure_and_still_closes(tmp_path: Path) -> None:
    mgr = _FakeDockerMgr(start_error=RuntimeError("Camoufox 浏览器尚未初始化"))
    prov = CamoufoxProvisioner(tmp_path, docker_mgr=mgr)
    ok, detail = asyncio.run(prov._probe_launch(timeout_sec=5.0))
    assert ok is False
    assert "启动失败" in detail
    assert "尚未初始化" in detail
    assert any(c[1] == "browser/close" for c in mgr.calls)


def test_camoufox_probe_timeout(tmp_path: Path) -> None:
    mgr = _FakeDockerMgr(start_hang=True)
    prov = CamoufoxProvisioner(tmp_path, docker_mgr=mgr)
    ok, detail = asyncio.run(prov._probe_launch(timeout_sec=0.3))
    assert ok is False
    assert "超时" in detail


def test_camoufox_probe_requires_docker_mgr(tmp_path: Path) -> None:
    prov = CamoufoxProvisioner(tmp_path, docker_mgr=None)
    ok, detail = asyncio.run(prov._probe_launch())
    assert ok is False
    assert "未接入沙箱管理器" in detail


def test_camoufox_repair_exposes_launch_fields(tmp_path: Path, monkeypatch) -> None:
    prov = _install_fake_camoufox(tmp_path)

    async def _ok_probe(timeout_sec: float = 20.0):
        return True, "启动成功（沙箱临时会话已就绪）"

    monkeypatch.setattr(prov, "_probe_launch", _ok_probe)
    st = asyncio.run(prov.repair_async())
    assert st["ok"] is True
    assert st["launch_ok"] is True
    assert st["launch_detail"].startswith("启动成功")
    # Existing fields must still be present for the UI.
    assert "repair_message" in st and "phase" in st


def test_camoufox_repair_launch_failure_keeps_filesystem_ok(tmp_path: Path, monkeypatch) -> None:
    prov = _install_fake_camoufox(tmp_path)

    async def _fail_probe(timeout_sec: float = 20.0):
        return False, "启动失败：libnss3.so: cannot open shared object file"

    monkeypatch.setattr(prov, "_probe_launch", _fail_probe)
    st = asyncio.run(prov.repair_async())
    assert st["ok"] is True
    assert st["launch_ok"] is False
    assert "libnss3" in st["launch_detail"]
