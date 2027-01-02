"""Tests for stale runtime cache pruning across Chrome, Camoucat, REA, and ResourceLeakMonitor."""

from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
import time
from pathlib import Path

import pytest

from host.camoucat_provisioner import CamoucatProvisioner
from host.chrome_provisioner import ChromeProvisioner
from host.rea_provisioner import ReaProvisioner
from host.resource_monitor import ResourceLeakMonitor, summarize_reclaim_audit_entry
from host.state_db import HostStateStore
from tests.test_resource_leak_monitor import _FakeDockerMgr, _FakeOrchestrator, _FakePool


def _seed_chrome_version(
    cache_root: Path,
    dir_name: str,
    *,
    payload_bytes: int = 1024,
    active: bool = False,
    version: str = "159.0.8154.112",
) -> Path:
    ver_dir = cache_root / "chrome" / dir_name
    chrome_bin = ver_dir / "google-chrome" / "chrome"
    chrome_bin.parent.mkdir(parents=True, exist_ok=True)
    chrome_bin.write_bytes(b"#!/bin/sh\n" + b"x" * payload_bytes)
    chrome_bin.chmod(0o755)
    if active:
        rel = f"chrome/{dir_name}/google-chrome/chrome"
        (cache_root / "active.json").write_text(
            json.dumps(
                {
                    "version": version,
                    "binary_rel": rel,
                    "deb_arch": "arm64",
                    "channel": "stable",
                    "distribution": "google-chrome-stable",
                    "folder_name": "google-chrome",
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    return ver_dir


def _seed_camoucat_version(
    cache_root: Path,
    folder_name: str,
    *,
    repo_name: str = "official",
    payload_bytes: int = 2048,
    active: bool = False,
    version: str = "159.0",
    build: str = "beta.54",
) -> Path:
    camoucat_dir = cache_root / "camoucat"
    ver_dir = camoucat_dir / "browsers" / repo_name / folder_name
    ver_dir.mkdir(parents=True, exist_ok=True)
    bin_file = ver_dir / "camoucat-bin"
    bin_file.write_bytes(b"#!/bin/sh\n" + b"y" * payload_bytes)
    bin_file.chmod(0o755)
    (ver_dir / "version.json").write_text(
        json.dumps({"version": version, "build": build}),
        encoding="utf-8",
    )
    if active:
        (camoucat_dir / "config.json").write_text(
            json.dumps({"active_version": f"browsers/{repo_name}/{folder_name}"}, indent=2) + "\n",
            encoding="utf-8",
        )
    return ver_dir


def _seed_rea_release(
    rea_home: Path,
    release_id: str,
    *,
    payload_bytes: int = 4096,
    active: bool = False,
    version: str = "7.2.0",
) -> Path:
    rel_dir = rea_home / "releases" / release_id
    node_bin = rel_dir / "node" / "bin" / "node"
    node_bin.parent.mkdir(parents=True, exist_ok=True)
    node_bin.write_bytes(b"#!/bin/sh\n" + b"z" * payload_bytes)
    node_bin.chmod(0o755)
    (rel_dir / "VERSION").write_text(version + "\n", encoding="utf-8")
    wrapper = rea_home / "bin" / "rea"
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    if not wrapper.exists():
        wrapper.write_text("#!/bin/sh\necho 7.2.0\n", encoding="utf-8")
        wrapper.chmod(0o755)
    if active:
        cur = rea_home / "current"
        if cur.exists() or cur.is_symlink():
            cur.unlink()
        os.symlink(f"releases/{release_id}", cur)
    return rel_dir


def _build_fake_chrome_deb(dest: Path, files: dict[str, bytes]) -> bytes:
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w:xz") as tf:
        for arc_name, data in files.items():
            info = tarfile.TarInfo(name=arc_name)
            info.size = len(data)
            info.mode = 0o755
            tf.addfile(info, io.BytesIO(data))
    data_tar_xz = tar_buf.getvalue()

    def _ar_entry(name: str, payload: bytes) -> bytes:
        hdr = f"{name:<16}{'0':<12}{'0':<6}{'0':<6}{'100644':<8}{len(payload):<10}`\n".encode("ascii")
        pad = b"\n" if (len(payload) % 2 == 1) else b""
        return hdr + payload + pad

    raw = b"!<arch>\n" + _ar_entry("debian-binary", b"2.0\n") + _ar_entry("data.tar.xz", data_tar_xz)
    dest.write_bytes(raw)
    return raw


def test_chrome_scan_and_prune_stale_versions(tmp_path: Path) -> None:
    prov = ChromeProvisioner(tmp_path / "data")
    active_dir = _seed_chrome_version(
        prov.cache_root, "159.0.8154.112-d0ef3c", payload_bytes=2000, active=True
    )
    stale_dir = _seed_chrome_version(
        prov.cache_root, "159.0.8154.112-71b5c3", payload_bytes=3000, active=False
    )
    # Non-version directories that must NEVER be reported or deleted
    downloads = prov.cache_root / "_downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    (downloads / "partial.deb.part").write_bytes(b"dl")
    inner_downloads = prov.chrome_dir / "_downloads"
    inner_downloads.mkdir(parents=True, exist_ok=True)
    staging = prov.chrome_dir / ".staging-abcdef12"
    staging.mkdir(parents=True, exist_ok=True)

    stale = prov.scan_stale_versions()
    assert len(stale) == 1
    assert stale[0]["runtime"] == "chrome"
    assert stale[0]["name"] == "159.0.8154.112-71b5c3"
    assert stale[0]["path"] == str(stale_dir.resolve())
    assert stale[0]["size_bytes"] >= 3000
    assert stale[0]["mtime"] > 0

    # Passing active version explicitly in target_names skips it and keeps it intact
    res_active = prov.prune_stale_versions(target_names=["159.0.8154.112-d0ef3c"])
    assert res_active["removed"] == []
    assert res_active["skipped"] == ["159.0.8154.112-d0ef3c"]
    assert res_active["errors"] == []
    assert active_dir.is_dir()

    # Keep filter respects keep_names
    res_kept = prov.prune_stale_versions(keep_names={"159.0.8154.112-71b5c3"})
    assert res_kept["removed"] == []
    assert res_kept["skipped"] == ["159.0.8154.112-71b5c3"]
    assert stale_dir.is_dir()

    # Full prune removes ONLY stale version
    res = prov.prune_stale_versions()
    assert res["removed"] == ["159.0.8154.112-71b5c3"]
    assert res["reclaimed_bytes"] >= 3000
    assert res["errors"] == []
    assert not stale_dir.exists()
    assert active_dir.is_dir()
    assert (prov.cache_root / "active.json").is_file()
    assert downloads.is_dir() and (downloads / "partial.deb.part").is_file()
    assert inner_downloads.is_dir()
    assert staging.is_dir()
    assert prov.scan_stale_versions() == []


def test_camoucat_scan_and_prune_stale_versions(tmp_path: Path) -> None:
    prov = CamoucatProvisioner(tmp_path / "data")
    active_dir = _seed_camoucat_version(
        prov.cache_root,
        "159.0-beta.54-9c57f794",
        payload_bytes=1500,
        active=True,
        build="beta.54",
    )
    stale_official = _seed_camoucat_version(
        prov.cache_root,
        "159.0-beta.48-11223344",
        payload_bytes=2500,
        active=False,
        build="beta.48",
    )
    stale_other_repo = _seed_camoucat_version(
        prov.cache_root,
        "160.0-alpha.1-deadbeef",
        repo_name="nightly",
        payload_bytes=1200,
        active=False,
        version="160.0",
        build="alpha.1",
    )

    stale = prov.scan_stale_versions()
    by_name = {item["name"]: item for item in stale}
    assert set(by_name.keys()) == {"159.0-beta.48-11223344", "nightly/160.0-alpha.1-deadbeef"}
    assert by_name["159.0-beta.48-11223344"]["runtime"] == "camoucat"
    assert by_name["159.0-beta.48-11223344"]["path"] == str(stale_official.resolve())
    assert by_name["159.0-beta.48-11223344"]["size_bytes"] >= 2500

    # Targeted prune removes ONLY the requested official version
    res1 = prov.prune_stale_versions(target_names=["159.0-beta.48-11223344"])
    assert res1["removed"] == ["159.0-beta.48-11223344"]
    assert res1["reclaimed_bytes"] >= 2500
    assert res1["errors"] == []
    assert not stale_official.exists()
    assert active_dir.is_dir()
    assert stale_other_repo.is_dir()

    # Second prune cleans remaining cross-repo stale version while keeping active
    res2 = prov.prune_stale_versions()
    assert res2["removed"] == ["nightly/160.0-alpha.1-deadbeef"]
    assert not stale_other_repo.exists()
    assert active_dir.is_dir()
    assert prov.scan_stale_versions() == []


def test_rea_scan_and_prune_stale_versions(tmp_path: Path) -> None:
    prov = ReaProvisioner(tmp_path / "data")
    active_rel = _seed_rea_release(prov.home, "7.2.0_86deaf91", payload_bytes=2000, active=True)
    stale_rel = _seed_rea_release(prov.home, "7.1.0_12345678", payload_bytes=4500, active=False, version="7.1.0")

    stale = prov.scan_stale_versions()
    assert len(stale) == 1
    assert stale[0]["runtime"] == "rea"
    assert stale[0]["name"] == "7.1.0_12345678"
    assert stale[0]["path"] == str(stale_rel.resolve())
    assert stale[0]["size_bytes"] >= 4500
    assert stale[0]["mtime"] > 0

    res = prov.prune_stale_versions()
    assert res["removed"] == ["7.1.0_12345678"]
    assert res["reclaimed_bytes"] >= 4500
    assert res["errors"] == []
    assert not stale_rel.exists()
    assert active_rel.is_dir()
    assert (prov.home / "current").is_symlink()
    assert (prov.home / "current").resolve() == active_rel.resolve()
    assert prov.scan_stale_versions() == []


def test_safety_symlinks_path_traversal_corrupt_pointers_and_missing_dirs(tmp_path: Path) -> None:
    outside = tmp_path / "outside_important"
    outside.mkdir()
    sentinel = outside / "keep.txt"
    sentinel.write_text("do not delete", encoding="utf-8")

    # 1. Chrome: symlink inside chrome/ + path traversal in target_names
    chrome = ChromeProvisioner(tmp_path / "d1")
    _seed_chrome_version(chrome.cache_root, "159.0-active", active=True)
    chrome_sym = chrome.chrome_dir / "159.0-symlink"
    os.symlink(outside, chrome_sym)

    assert chrome.scan_stale_versions() == []
    res = chrome.prune_stale_versions(target_names=["159.0-symlink", "../outside_important", "/etc/passwd"])
    assert res["removed"] == []
    assert set(res["skipped"]) == {"159.0-symlink", "../outside_important", "/etc/passwd"}
    assert chrome_sym.is_symlink()
    assert sentinel.is_file()

    # Corrupt active.json fails closed (preserves existing real dirs)
    stale_chrome = _seed_chrome_version(chrome.cache_root, "159.0-other", active=False)
    (chrome.cache_root / "active.json").write_text("{corrupt json", encoding="utf-8")
    assert chrome.scan_stale_versions() == []
    assert chrome.prune_stale_versions()["removed"] == []
    assert stale_chrome.is_dir()

    # 2. Camoucat: symlink inside browsers/official + missing config.json fails closed
    cam = CamoucatProvisioner(tmp_path / "d2")
    _seed_camoucat_version(cam.cache_root, "159.0-beta.54-aaa11111", active=True)
    cam_sym = cam.camoucat_dir / "browsers" / "official" / "159.0-beta.40-sym"
    os.symlink(outside, cam_sym)
    assert cam.scan_stale_versions() == []
    res_cam = cam.prune_stale_versions(target_names=["159.0-beta.40-sym", "../../outside_important"])
    assert res_cam["removed"] == []
    assert cam_sym.is_symlink()
    assert sentinel.is_file()

    stale_cam = _seed_camoucat_version(cam.cache_root, "159.0-beta.48-bbb22222", active=False)
    (cam.camoucat_dir / "config.json").unlink()
    assert cam.scan_stale_versions() == []
    assert cam.prune_stale_versions()["removed"] == []
    assert stale_cam.is_dir()

    # 3. REA: symlink inside releases/ + dangling current symlink fails closed
    rea = ReaProvisioner(tmp_path / "d3")
    _seed_rea_release(rea.home, "7.2.0_active", active=True)
    rea_sym = rea.home / "releases" / "7.1.0_sym"
    os.symlink(outside, rea_sym)
    assert rea.scan_stale_versions() == []
    res_rea = rea.prune_stale_versions(target_names=["7.1.0_sym", "../outside_important"])
    assert res_rea["removed"] == []
    assert rea_sym.is_symlink()
    assert sentinel.is_file()

    stale_rea = _seed_rea_release(rea.home, "7.1.0_old", active=False)
    (rea.home / "current").unlink()
    os.symlink("releases/does_not_exist", rea.home / "current")
    assert rea.scan_stale_versions() == []
    assert rea.prune_stale_versions()["removed"] == []
    assert stale_rea.is_dir()

    # 4. Missing cache directories never crash
    empty = tmp_path / "missing_all"
    c_empty = ChromeProvisioner(empty)
    (c_empty.cache_root).rmdir()
    assert c_empty.scan_stale_versions() == []
    assert c_empty.prune_stale_versions() == {"removed": [], "reclaimed_bytes": 0, "skipped": [], "errors": []}


def test_active_switched_mid_prune_and_install_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Active switches between scan and deletion inside prune_stale_versions
    prov = ChromeProvisioner(tmp_path / "switch_race")
    v1 = _seed_chrome_version(prov.cache_root, "159.0-v1", payload_bytes=1000, active=True)
    v2 = _seed_chrome_version(prov.cache_root, "159.0-v2", payload_bytes=1000, active=False)
    v3 = _seed_chrome_version(prov.cache_root, "159.0-v3", payload_bytes=1000, active=False)

    orig_resolve = __import__("host.chrome_provisioner", fromlist=["_resolve_chrome_active_dir_name_sync"])._resolve_chrome_active_dir_name_sync
    calls = {"n": 0}

    def _switching_resolve(cache_root: Path) -> str | None:
        calls["n"] += 1
        # Call 1 is inside scan_chrome_stale_versions_sync -> returns v1
        # Call 2 is right before deleting v2 -> simulate concurrent switch to v2!
        if calls["n"] >= 2:
            (cache_root / "active.json").write_text(
                json.dumps({"version": "159.0", "binary_rel": "chrome/159.0-v2/google-chrome/chrome"}),
                encoding="utf-8",
            )
        return orig_resolve(cache_root)

    monkeypatch.setattr("host.chrome_provisioner._resolve_chrome_active_dir_name_sync", _switching_resolve)
    res = prov.prune_stale_versions()
    monkeypatch.undo()
    assert "159.0-v2" in res["skipped"]
    assert "159.0-v2" not in res["removed"]
    assert "159.0-v3" in res["removed"]
    assert v2.is_dir()  # Newly active version preserved!
    assert v1.is_dir()  # Previously active version wasn't in stale scan
    assert not v3.exists()

    # 2. Installing guard prevents prune while _task is active
    prov2 = ChromeProvisioner(tmp_path / "installing_guard")
    _seed_chrome_version(prov2.cache_root, "159.0-a", active=True)
    stale_b = _seed_chrome_version(prov2.cache_root, "159.0-b", active=False)

    class _FakeRunningTask:
        def done(self) -> bool:
            return False

    prov2._task = _FakeRunningTask()  # type: ignore[assignment]
    res_busy = prov2.prune_stale_versions()
    assert res_busy["removed"] == []
    assert res_busy["skipped"] == ["159.0-b"]
    assert stale_b.is_dir()


@pytest.mark.asyncio
async def test_chrome_install_auto_prunes_and_tolerates_cleanup_os_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "auto_chrome"
    prov = ChromeProvisioner(data_dir)
    old_dir = _seed_chrome_version(
        prov.cache_root, "159.0.8154.110-aaa111", payload_bytes=2048, active=True, version="159.0.8154.110"
    )
    deb_bytes = _build_fake_chrome_deb(
        tmp_path / "new_chrome.deb",
        {"./opt/google/chrome/chrome": b"#!/bin/sh\necho 159.0.8154.112\n"},
    )
    deb_sha = hashlib.sha256(deb_bytes).hexdigest()

    monkeypatch.setattr("host.chrome_provisioner._platform_spec", lambda: ("amd64", "google-chrome"))

    async def _fake_resolve(_self, req_ver: str, deb_arch: str, *, explicit_version: bool = False):
        return (req_ver, f"https://dl.google.com/linux/chrome/deb/pool/main/g/google-chrome-stable/google-chrome-stable_{req_ver}-1_{deb_arch}.deb", deb_sha)

    async def _fake_download(_self, _url: str, part_dest: Path, **_kw) -> int:
        part_dest.write_bytes(deb_bytes)
        return len(deb_bytes)

    async def _fake_probe(_self, *, version: str = "", **_kw) -> tuple[bool, str]:
        return True, f"Google Chrome {version} ok"

    monkeypatch.setattr(ChromeProvisioner, "_resolve_download_target", _fake_resolve)
    monkeypatch.setattr(ChromeProvisioner, "_download_archive", _fake_download)
    monkeypatch.setattr(ChromeProvisioner, "_probe_launch", _fake_probe)

    prov.start_install(version_tag="159.0.8154.112")
    assert prov._task is not None
    await prov._task
    st = await prov.status_async()
    assert st["phase"] == "ready"
    assert st["version"] == "159.0.8154.112"
    assert not old_dir.exists()
    assert any("已自动清理 1 个旧版本缓存" in line for line in prov.log)

    # Install must still succeed even if cleanup encounters a transient OSError
    old_dir2 = _seed_chrome_version(prov.cache_root, "159.0.8154.111-bbb222", payload_bytes=1024, active=False)
    monkeypatch.setattr("host.chrome_provisioner.shutil.rmtree", lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("busy")))
    rep = await prov.repair_async()
    assert rep["ok"] is True
    assert rep["launch_ok"] is True
    assert rep["phase"] == "ready"
    assert old_dir2.is_dir()
    assert any("非致命错误" in line for line in prov.log)


@pytest.mark.asyncio
async def test_camoucat_and_rea_repair_auto_prune_stale_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Camoucat repair prunes stale official version after successful launch probe
    cam = CamoucatProvisioner(tmp_path / "cam_repair")
    cam_active = _seed_camoucat_version(cam.cache_root, "159.0-beta.54-active01", active=True)
    cam_stale = _seed_camoucat_version(cam.cache_root, "159.0-beta.48-stale001", active=False)

    async def _ok_cam_probe(_self, timeout_sec: float = 20.0) -> tuple[bool, str]:
        return True, "启动成功"

    monkeypatch.setattr(CamoucatProvisioner, "_probe_launch", _ok_cam_probe)
    cam_st = await cam.repair_async()
    assert cam_st["ok"] is True and cam_st["launch_ok"] is True
    assert cam_active.is_dir()
    assert not cam_stale.exists()
    assert any("已自动清理 1 个旧版本缓存" in line for line in cam.log)

    # REA repair prunes stale release after successful launch probe
    rea = ReaProvisioner(tmp_path / "rea_repair")
    rea_active = _seed_rea_release(rea.home, "7.2.0_active01", active=True)
    rea_stale = _seed_rea_release(rea.home, "7.1.0_stale001", active=False)
    monkeypatch.setattr(rea, "_probe_versions_sync", lambda: ("7.2.0", "v24.22.3"))

    async def _ok_rea_probe(_self, timeout_sec: float = 20.0) -> tuple[bool, str]:
        return True, "启动成功（doctor）"

    monkeypatch.setattr(ReaProvisioner, "_probe_launch", _ok_rea_probe)
    rea_st = await rea.repair_async()
    assert rea_st["ok"] is True and rea_st["launch_ok"] is True
    assert rea_active.is_dir()
    assert not rea_stale.exists()
    assert any("已自动清理 1 个旧版本缓存" in line for line in rea.log)


@pytest.mark.asyncio
async def test_resource_monitor_runtime_caches_inspect_preview_and_exact_reclaim(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    store = HostStateStore(data_dir)
    docker_mgr = _FakeDockerMgr()
    orch = _FakeOrchestrator()
    monitor = ResourceLeakMonitor(
        store=store,
        docker_mgr=docker_mgr,
        orchestrator=orch,
        llm_gw=_FakePool("llm_gateway"),
        mail_gw=_FakePool("mail_gateway"),
        remote_approval=object(),
    )

    # 1. Clean data_dir has zero runtime_caches leaks and creates no cache dirs on disk
    clean_rep = await monitor.inspect(trigger="manual", write_audit=False)
    assert clean_rep["total_leaks"] == 0
    assert clean_rep["categories"]["runtime_caches"]["leaked_count"] == 0
    assert clean_rep["categories"]["runtime_caches"]["items"] == []
    assert not (data_dir / "chrome_cache").exists()
    assert not (data_dir / "camoucat_cache").exists()
    assert not (data_dir / "rea_env").exists()

    # 2. Seed stale caches directly under store.data_dir (tests store.data_dir fallback without passing provisioners!)
    chrome_active = _seed_chrome_version(data_dir / "chrome_cache", "159.0-active", payload_bytes=1000, active=True)
    chrome_stale_1 = _seed_chrome_version(data_dir / "chrome_cache", "159.0-stale1", payload_bytes=2000, active=False)
    chrome_stale_2 = _seed_chrome_version(data_dir / "chrome_cache", "159.0-stale2", payload_bytes=2200, active=False)
    cam_active = _seed_camoucat_version(data_dir / "camoucat_cache", "159.0-beta.54-act11111", payload_bytes=1000, active=True)
    cam_stale = _seed_camoucat_version(data_dir / "camoucat_cache", "159.0-beta.48-old22222", payload_bytes=3000, active=False)
    rea_active = _seed_rea_release(data_dir / "rea_env", "7.2.0_act", payload_bytes=1000, active=True)
    rea_stale = _seed_rea_release(data_dir / "rea_env", "7.1.0_old", payload_bytes=4000, active=False)

    rep = await monitor.inspect(trigger="manual", write_audit=False)
    rc_cat = rep["categories"]["runtime_caches"]
    assert rc_cat["status"] == "warning"
    assert rc_cat["leaked_count"] == 4
    assert rc_cat["reclaimable_bytes"] >= 11200
    assert rep["total_leaks"] == 4
    seen_pairs = {(it["runtime"], it["name"]) for it in rc_cat["items"]}
    assert seen_pairs == {
        ("chrome", "159.0-stale1"),
        ("chrome", "159.0-stale2"),
        ("camoucat", "159.0-beta.48-old22222"),
        ("rea", "7.1.0_old"),
    }

    # 3. Dry-run preview captures exact snapshot without mutating disk
    preview = await monitor.reclaim(targets=["runtime_caches"], dry_run=True)
    pid = preview["preview_id"]
    assert preview["dry_run"] is True
    assert preview["reclaimed"]["runtime_caches"]["would_reclaim"] == 4
    assert preview["reclaimed"]["runtime_caches"]["snapshot_mode"] == "exact"
    assert chrome_stale_1.is_dir() and chrome_stale_2.is_dir() and cam_stale.is_dir() and rea_stale.is_dir()

    # 4. Mid-preview mutations:
    #    (a) Switch Chrome active.json to 159.0-stale2 -> must be SKIPPED and preserved!
    #    (b) Introduce a brand-new stale REA release 7.0.0_new -> NOT in preview, must NOT be deleted!
    (data_dir / "chrome_cache" / "active.json").write_text(
        json.dumps({"version": "159.0", "binary_rel": "chrome/159.0-stale2/google-chrome/chrome"}),
        encoding="utf-8",
    )
    rea_new_stale = _seed_rea_release(data_dir / "rea_env", "7.0.0_new", payload_bytes=1500, active=False)

    # 5. Confirm with preview_id
    confirm = await monitor.reclaim(targets=["runtime_caches"], dry_run=False, preview_id=pid)
    assert confirm["ok"] is True
    assert confirm["errors"] == []
    rc_out = confirm["reclaimed"]["runtime_caches"]
    removed_pairs = {(x["runtime"], x["name"]) for x in rc_out["removed"]}
    assert removed_pairs == {
        ("chrome", "159.0-stale1"),
        ("camoucat", "159.0-beta.48-old22222"),
        ("rea", "7.1.0_old"),
    }
    assert rc_out["removed_count"] == 3
    assert rc_out["reclaimed_bytes"] >= 9000
    assert confirm["skipped_state_changed"]["runtime_caches"] == ["chrome:159.0-stale2"]

    # Verify disk state: active + switched-active + unpreviewed-new all preserved; snapshotted stale removed!
    assert not chrome_stale_1.exists()
    assert chrome_stale_2.is_dir()  # switched to active mid-preview -> preserved!
    assert chrome_active.is_dir()   # was active at preview time -> never targeted!
    assert not cam_stale.exists()
    assert cam_active.is_dir()
    assert not rea_stale.exists()
    assert rea_active.is_dir()
    assert rea_new_stale.is_dir()   # appeared after preview -> untouched!

    # Audit summary helper counts reclaimed runtime_caches properly
    summary = summarize_reclaim_audit_entry(
        {
            "id": 1,
            "ts": time.time(),
            "detail": {
                "targets": ["runtime_caches"],
                "preview_id": pid,
                "reclaimed": confirm["reclaimed"],
                "skipped_state_changed": confirm["skipped_state_changed"],
                "errors": [],
                "remaining_leaks": confirm["report"]["total_leaks"],
            },
        }
    )
    assert summary["reclaimed_counts"] == {"runtime_caches": 3}
    assert summary["reclaimed_total"] == 3
    assert summary["skipped_counts"] == {"runtime_caches": 1}


@pytest.mark.asyncio
async def test_resource_monitor_skips_runtime_while_live_provisioner_installing(tmp_path: Path) -> None:
    data_dir = tmp_path / "live_installing"
    store = HostStateStore(data_dir)
    chrome_prov = ChromeProvisioner(data_dir)
    _seed_chrome_version(chrome_prov.cache_root, "159.0-active", active=True)
    chrome_stale = _seed_chrome_version(chrome_prov.cache_root, "159.0-old", active=False)

    # Note: do NOT pass chrome_provisioner explicitly — ResourceLeakMonitor detects the live
    # registered ChromeProvisioner sharing store.data_dir!
    monitor = ResourceLeakMonitor(
        store=store,
        docker_mgr=_FakeDockerMgr(),
        orchestrator=_FakeOrchestrator(),
        llm_gw=_FakePool("llm_gateway"),
        mail_gw=_FakePool("mail_gateway"),
        remote_approval=object(),
    )

    # Preview before install starts
    preview = await monitor.reclaim(targets=["runtime_caches"], dry_run=True)
    pid = preview["preview_id"]
    assert preview["reclaimed"]["runtime_caches"]["would_reclaim"] == 1

    # Simulate an active install starting right before confirm
    class _FakeRunningTask:
        def done(self) -> bool:
            return False

    chrome_prov._task = _FakeRunningTask()  # type: ignore[assignment]

    # Inspect skips installing runtime
    mid_rep = await monitor.inspect(trigger="manual", write_audit=False)
    assert mid_rep["categories"]["runtime_caches"]["leaked_count"] == 0

    # Confirm skips installing runtime and preserves directory
    confirm = await monitor.reclaim(targets=["runtime_caches"], dry_run=False, preview_id=pid)
    assert confirm["ok"] is True
    assert confirm["reclaimed"]["runtime_caches"]["removed_count"] == 0
    assert confirm["skipped_state_changed"]["runtime_caches"] == ["chrome:159.0-old"]
    assert chrome_stale.is_dir()

    # Once install finishes, monitor detects and reclaims it cleanly
    chrome_prov._task = None
    post_res = await monitor.reclaim(targets=["runtime_caches"], dry_run=False)
    assert post_res["ok"] is True
    assert post_res["reclaimed"]["runtime_caches"]["removed_count"] == 1
    assert not chrome_stale.exists()


@pytest.mark.asyncio
async def test_resource_monitor_empty_preview_never_deletes_later_stale_versions(tmp_path: Path) -> None:
    data_dir = tmp_path / "empty_preview"
    store = HostStateStore(data_dir)
    _seed_chrome_version(data_dir / "chrome_cache", "159.0-active", active=True)

    monitor = ResourceLeakMonitor(
        store=store,
        docker_mgr=_FakeDockerMgr(),
        orchestrator=_FakeOrchestrator(),
        llm_gw=_FakePool("llm_gateway"),
        mail_gw=_FakePool("mail_gateway"),
        remote_approval=object(),
    )

    preview = await monitor.reclaim(targets=["runtime_caches"], dry_run=True)
    pid = preview["preview_id"]
    assert preview["reclaimed"]["runtime_caches"]["would_reclaim"] == 0

    # A stale version appears AFTER the empty preview
    later_stale = _seed_chrome_version(data_dir / "chrome_cache", "159.0-later", active=False)

    confirm = await monitor.reclaim(targets=["runtime_caches"], dry_run=False, preview_id=pid)
    assert confirm["ok"] is True
    assert confirm["reclaimed"]["runtime_caches"]["skipped_empty_preview"] is True
    assert confirm["reclaimed"]["runtime_caches"]["removed_count"] == 0
    assert later_stale.is_dir()

