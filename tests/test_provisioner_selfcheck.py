"""Self-check coverage for the REA and Camoucat runtime provisioners.

The pair of provisioners share one contract: a repair that only proves the binary
exists is not a repair. `repair_async` must report whether the runtime actually
launches, expose that as `launch_ok` / `launch_detail`, and never raise out of a
failed probe.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from host.camoucat_provisioner import CamoucatProvisioner  # noqa: E402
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


# --- Camoucat ---------------------------------------------------------------


def _install_fake_camoucat(tmp_path: Path) -> CamoucatProvisioner:
    prov = CamoucatProvisioner(tmp_path, docker_mgr=_FakeDockerMgr())
    rel = "v158.0.1-beta.41"
    install_dir = prov.camoucat_dir / rel
    install_dir.mkdir(parents=True)
    (install_dir / "camoucat-bin").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (install_dir / "version.json").write_text(
        json.dumps({"version": "158.0.1", "build": "beta.41"}), encoding="utf-8"
    )
    (prov.camoucat_dir / "config.json").write_text(
        json.dumps({"active_version": rel}), encoding="utf-8"
    )
    return prov


def test_camoucat_probe_starts_and_closes_session(tmp_path: Path) -> None:
    mgr = _FakeDockerMgr()
    prov = CamoucatProvisioner(tmp_path, docker_mgr=mgr)
    ok, detail = asyncio.run(prov._probe_launch(timeout_sec=5.0))
    assert ok is True
    paths = [c[1] for c in mgr.calls]
    assert "browser/start" in paths
    assert "browser/close" in paths  # probe session is always released
    start_body = next(c[2] for c in mgr.calls if c[1] == "browser/start")
    assert start_body["session_id"].startswith("selfcheck_")
    assert start_body["proxy_url"] == ""  # must not consume a proxy slot


def test_camoucat_probe_reports_start_failure_and_still_closes(tmp_path: Path) -> None:
    mgr = _FakeDockerMgr(start_error=RuntimeError("Camoucat 浏览器尚未初始化"))
    prov = CamoucatProvisioner(tmp_path, docker_mgr=mgr)
    ok, detail = asyncio.run(prov._probe_launch(timeout_sec=5.0))
    assert ok is False
    assert "启动失败" in detail
    assert "尚未初始化" in detail
    assert any(c[1] == "browser/close" for c in mgr.calls)


def test_camoucat_probe_timeout(tmp_path: Path) -> None:
    mgr = _FakeDockerMgr(start_hang=True)
    prov = CamoucatProvisioner(tmp_path, docker_mgr=mgr)
    ok, detail = asyncio.run(prov._probe_launch(timeout_sec=0.3))
    assert ok is False
    assert "超时" in detail


def test_camoucat_probe_requires_docker_mgr(tmp_path: Path) -> None:
    prov = CamoucatProvisioner(tmp_path, docker_mgr=None)
    ok, detail = asyncio.run(prov._probe_launch())
    assert ok is False
    assert "未接入沙箱管理器" in detail


def test_camoucat_repair_exposes_launch_fields(tmp_path: Path, monkeypatch) -> None:
    prov = _install_fake_camoucat(tmp_path)

    async def _ok_probe(timeout_sec: float = 20.0):
        return True, "启动成功（沙箱临时会话已就绪）"

    monkeypatch.setattr(prov, "_probe_launch", _ok_probe)
    st = asyncio.run(prov.repair_async())
    assert st["ok"] is True
    assert st["launch_ok"] is True
    assert st["launch_detail"].startswith("启动成功")
    # Existing fields must still be present for the UI.
    assert "repair_message" in st and "phase" in st


def test_camoucat_repair_launch_failure_keeps_filesystem_ok(tmp_path: Path, monkeypatch) -> None:
    prov = _install_fake_camoucat(tmp_path)

    async def _fail_probe(timeout_sec: float = 20.0):
        return False, "启动失败：libnss3.so: cannot open shared object file"

    monkeypatch.setattr(prov, "_probe_launch", _fail_probe)
    st = asyncio.run(prov.repair_async())
    assert st["ok"] is True
    assert st["launch_ok"] is False
    assert "libnss3" in st["launch_detail"]


def test_semver_prerelease_numeric_comparison() -> None:
    from host.app_updater import is_newer_version

    assert is_newer_version("159.0-beta.10", "159.0-beta.9") is True
    assert is_newer_version("159.0-beta.9", "159.0-beta.10") is False
    assert is_newer_version("159.0-beta.100", "159.0-beta.44") is True
    assert is_newer_version("159.0-beta.44", "158.0.1-beta.41") is True
    assert is_newer_version("158.0.1-beta.41", "159.0-beta.44") is False
    assert is_newer_version("159.0-beta.44", "v159.0-beta.44") is False
    assert is_newer_version("159.0.0-beta.44", "159.0-beta.44") is False
    assert is_newer_version("159.0", "159.0-beta.44") is True
    assert is_newer_version("159.0-rc.1", "159.0-beta.44") is True
    assert is_newer_version("159.0-beta.1", "159.0-alpha.26") is True


def test_camoucat_check_update_prefers_stable_compatible_release(tmp_path: Path, monkeypatch) -> None:
    import host.camoucat_provisioner as cp

    prov = _install_fake_camoucat(tmp_path)
    active = prov.camoucat_dir / "v158.0.1-beta.41"

    fake_releases = [
        # Prerelease should be skipped when a stable compatible release exists
        {
            "tag_name": "v159.0-beta.49",
            "draft": False,
            "prerelease": True,
            "assets": [
                {"name": "camoucat-159.0-beta.49-lin.arm64.zip"},
                {"name": "camoucat-159.0-beta.49-lin.x86_64.zip"},
            ],
        },
        # Future incompatible interface=2 manifest -> must be skipped
        {
            "tag_name": "v160.0-beta.1",
            "draft": False,
            "prerelease": False,
            "assets": [
                {"name": "camoucat-160.0-beta.1-lin.arm64.zip"},
                {"name": "camoucat-160.0-beta.1-lin.x86_64.zip"},
                {"name": "manifest.json", "browser_download_url": "https://example.test/v160-manifest.json"},
            ],
        },
        # Highest compatible stable camoucat-* release
        {
            "tag_name": "v159.0-beta.48",
            "draft": False,
            "prerelease": False,
            "assets": [
                {"name": "camoucat-159.0-beta.48-lin.arm64.zip"},
                {"name": "camoucat-159.0-beta.48-lin.x86_64.zip"},
                {"name": "manifest.json", "browser_download_url": "https://example.test/v159-manifest.json"},
            ],
        },
        # Older backport published later -> must NOT beat beta.48
        {
            "tag_name": "v159.0-beta.9",
            "draft": False,
            "prerelease": False,
            "assets": [
                {"name": "camoucat-159.0-beta.9-lin.arm64.zip"},
                {"name": "camoucat-159.0-beta.9-lin.x86_64.zip"},
            ],
        },
    ]

    class _Resp:
        def __init__(self, body):
            self.status_code = 200
            self._body = body

        def json(self):
            return self._body

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None, **kwargs):
            if url.endswith("v160-manifest.json"):
                return _Resp({"interface": 2})
            if url.endswith("v159-manifest.json"):
                return _Resp({"interface": 1})
            return _Resp(fake_releases)

    async def _allow_url(url: str) -> str:
        return url

    monkeypatch.setattr(cp.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(cp, "_validate_download_url_dns", _allow_url)
    st = asyncio.run(prov.check_update_async())
    assert st["version"] == "158.0.1-beta.41"
    assert st["latest_version"] == "159.0-beta.48"
    assert st["update_available"] is True

    # When already on 159.0-beta.48, update_available must be False
    (active / "version.json").write_text('{"version": "159.0", "build": "beta.48"}', encoding="utf-8")
    st2 = asyncio.run(prov.status_async())
    assert st2["version"] == "159.0-beta.48"
    assert st2["update_available"] is False


def test_camoucat_check_update_filters_non_camoucat_assets(tmp_path: Path, monkeypatch) -> None:
    import host.camoucat_provisioner as cp

    prov = _install_fake_camoucat(tmp_path)

    fake_releases = [
        {
            "tag_name": "v160.0-beta.1",
            "draft": False,
            "prerelease": False,
            "assets": [
                {"name": "other-browser-160.0-beta.1-lin.arm64.zip"},
                {"name": "other-browser-160.0-beta.1-lin.x86_64.zip"},
            ],
        },
        {
            "tag_name": "v159.0-beta.48",
            "draft": False,
            "prerelease": False,
            "assets": [
                {"name": "camoucat-159.0-beta.48-lin.arm64.zip"},
                {"name": "camoucat-159.0-beta.48-lin.x86_64.zip"},
            ],
        },
    ]

    class _Resp:
        status_code = 200

        def json(self):
            return fake_releases

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None, **kwargs):
            return _Resp()

    monkeypatch.setattr(cp.httpx, "AsyncClient", _Client)
    st = asyncio.run(prov.check_update_async())
    assert st["installed"] is True
    assert st["version"] == "158.0.1-beta.41"
    assert st["latest_version"] == "159.0-beta.48"
    assert st["update_available"] is True


def test_camoucat_repair_auto_pins_local_build_when_unpinned(tmp_path: Path, monkeypatch) -> None:
    prov = CamoucatProvisioner(tmp_path, docker_mgr=_FakeDockerMgr())
    local_active = prov.camoucat_dir / "browsers" / "official" / "159.0-beta.44-deadbeef"
    local_active.mkdir(parents=True)
    (local_active / "camoucat-bin").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (local_active / "version.json").write_text('{"version": "159.0", "build": "beta.44"}', encoding="utf-8")
    (prov.camoucat_dir / "config.json").write_text(
        json.dumps({"active_version": "browsers/official/159.0-beta.44-deadbeef"}),
        encoding="utf-8",
    )

    async def _ok_probe(timeout_sec: float = 20.0):
        return True, "启动成功（沙箱临时会话已就绪）"

    monkeypatch.setattr(prov, "_probe_launch", _ok_probe)
    st = asyncio.run(prov.repair_async())
    assert st["ok"] is True
    assert st["launch_ok"] is True
    assert st["version"] == "159.0-beta.44"
    cfg = json.loads((prov.camoucat_dir / "config.json").read_text(encoding="utf-8"))
    assert cfg["pinned"] == "159.0-beta.44"


def test_camoucat_install_extracts_camoucat_bin_and_prunes_old_builds(tmp_path: Path, monkeypatch) -> None:
    import hashlib
    import platform
    import zipfile
    import host.camoucat_provisioner as cp

    prov = CamoucatProvisioner(tmp_path, docker_mgr=_FakeDockerMgr())
    # Pre-seed an older cached build to verify post-install pruning.
    old_dir = prov.camoucat_dir / "browsers" / "official" / "159.0-beta.44-old"
    old_dir.mkdir(parents=True)
    (old_dir / "camoucat-bin").write_text("old", encoding="utf-8")
    (prov.camoucat_dir / "config.json").write_text(
        json.dumps({"active_version": "browsers/official/159.0-beta.44-old"}), encoding="utf-8"
    )

    arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x86_64"
    asset_name = f"camoucat-159.0-beta.48-lin.{arch}.zip"
    zip_path = tmp_path / "fixture.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("camoucat-159.0/camoucat-bin", "#!/bin/sh\nexit 0\n")
        zf.writestr("camoucat-159.0/fonts/W/arial.ttf", "winfont")
        zf.writestr("camoucat-159.0/fonts/L/linux.ttf", "linfont")
    zip_bytes = zip_path.read_bytes()
    zip_sha = hashlib.sha256(zip_bytes).hexdigest()

    fake_release = {
        "tag_name": "v159.0-beta.48",
        "prerelease": False,
        "assets": [
            {
                "id": 99,
                "name": asset_name,
                "size": len(zip_bytes),
                "digest": f"sha256:{zip_sha}",
                "browser_download_url": f"https://example.test/{asset_name}",
            },
            {
                "id": 100,
                "name": "manifest.json",
                "browser_download_url": "https://example.test/manifest.json",
            },
        ],
    }

    class _Resp:
        def __init__(self, body):
            self.status_code = 200
            self._body = body
            self.text = json.dumps(body)

        def json(self):
            return self._body

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None, **kwargs):
            if url.endswith("manifest.json"):
                return _Resp({"interface": 1})
            return _Resp(fake_release)

    async def _fake_download(dl_url, zip_dest, **kwargs):
        zip_dest.write_bytes(zip_bytes)
        return zip_sha, len(zip_bytes)

    async def _allow_url(url: str) -> str:
        return url

    monkeypatch.setattr(cp.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(cp, "_validate_download_url_dns", _allow_url)
    monkeypatch.setattr(prov, "_download_asset_resumable", _fake_download)

    asyncio.run(prov._install())
    st = asyncio.run(prov.status_async())
    assert st["phase"] == "ready"
    assert st["installed"] is True
    assert st["version"] == "159.0-beta.48"
    assert (prov.camoucat_dir / "config.json").is_file()
    cfg = json.loads((prov.camoucat_dir / "config.json").read_text(encoding="utf-8"))
    installed_dir = prov.camoucat_dir / cfg["active_version"]
    assert (installed_dir / "camoucat-bin").is_file()
    assert (installed_dir / "fonts" / "W" / "arial.ttf").is_file()
    assert not (installed_dir / "fonts" / "L").exists()
    assert not old_dir.exists()


def test_camoucat_auto_migrates_legacy_sibling_cache_on_upgrade(tmp_path: Path) -> None:
    legacy_dir = tmp_path / "legacy_browser_cache" / "legacy_browser"
    legacy_build = legacy_dir / "browsers" / "official" / "159.0-beta.44-4e011e49"
    legacy_build.mkdir(parents=True)
    (legacy_build / "browser-bin").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (legacy_build / "version.json").write_text('{"version": "159.0", "build": "beta.44"}', encoding="utf-8")
    (legacy_dir / "config.json").write_text(
        json.dumps({"active_version": "browsers/official/159.0-beta.44-4e011e49"}),
        encoding="utf-8",
    )

    prov = CamoucatProvisioner(tmp_path, docker_mgr=_FakeDockerMgr())
    st = asyncio.run(prov.status_async())
    assert st["installed"] is True
    assert st["version"] == "159.0-beta.44"
    assert (prov.camoucat_dir / "config.json").is_file()
    cfg = json.loads((prov.camoucat_dir / "config.json").read_text(encoding="utf-8"))
    assert cfg["pinned"] == "159.0-beta.44"
    assert not legacy_dir.exists()
