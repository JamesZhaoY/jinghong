"""Tests for the opt-in REA extended analyzer toolchain."""

from __future__ import annotations

import asyncio
import io
import json
import os
import platform
import stat
import subprocess
import sys
import tarfile
import threading
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from host import rea_tools_provisioner as rtp  # noqa: E402
from host.rea_provisioner import ReaProvisioner  # noqa: E402
from host.rea_tools_provisioner import (  # noqa: E402
    ReaToolsProvisioner,
    ToolComponent,
    _extract_archive,
    _redact_secret_text,
    _validate_tools_download_url,
    build_manifest,
    read_rea_pins,
)
from host.state_db import HostStateStore  # noqa: E402
from host.watchdog import WatchdogConfig, evaluate_action_gate  # noqa: E402
from sandbox import path_guard, rea_client  # noqa: E402
from sandbox.path_guard import SandboxBoundaryError  # noqa: E402


# ---------------------------------------------------------------------------
# 1. Manifest arch gating, REA pin reading, and JAR name sanitization
# ---------------------------------------------------------------------------
def test_manifest_arch_specific_ghidra_and_rizin() -> None:
    x64_map = {c.id: c for c in build_manifest("x64")}
    arm64_map = {c.id: c for c in build_manifest("arm64")}

    assert set(arm64_map) == {"jdk", "jadx-mcp", "apktool"}
    assert "ghidra" not in arm64_map
    assert "rizin" not in arm64_map

    assert {"jdk", "ghidra", "jadx-mcp", "apktool", "rizin"} <= set(x64_map)
    assert x64_map["ghidra"].verify == "support/analyzeHeadless"
    assert "Ghidra/Features/Decompiler/os/linux_x86_64/decompile" in x64_map["ghidra"].extra_verify


def test_manifest_pins_follow_installed_rea(tmp_path: Path) -> None:
    rea_root = tmp_path / "rea-agents"
    (rea_root / "dist" / "android").mkdir(parents=True)
    (rea_root / "dist" / "ghidra").mkdir(parents=True)
    (rea_root / "dist" / "android" / "JadxRelease.js").write_text(
        'export const JADX_RELEASE = Object.freeze({\n'
        '    version: "9.9.9",\n'
        '    revision: "abc",\n'
        '    sha256: "' + "a" * 64 + '",\n'
        '    url: "https://github.com/example/jadx/releases/download/v9.9.9/jadx-headless-mcp-9.9.9-all.jar",\n'
        "});\n",
        encoding="utf-8",
    )
    (rea_root / "dist" / "ghidra" / "GhidraReleasePolicy.js").write_text(
        'export const SUPPORTED_GHIDRA_VERSION = "13.1";\n'
        "export const SUPPORTED_GHIDRA_JAVA_MAJOR = 27;\n",
        encoding="utf-8",
    )
    pins = read_rea_pins(rea_root)
    assert pins["jadx"]["version"] == "9.9.9"
    assert pins["jadx"]["sha256"] == "a" * 64
    assert pins["ghidra_version"] == "13.1"
    assert pins["java_major"] == 27

    arm_manifest = {c.id: c for c in build_manifest("arm64", rea_root)}
    assert arm_manifest["jadx-mcp"].version == "9.9.9"
    assert arm_manifest["jadx-mcp"].sha256 == "a" * 64
    assert "ghidra" not in arm_manifest
    assert arm_manifest["jdk"].version == "27"
    assert "aarch64" in arm_manifest["jdk"].url

    x64_manifest = {c.id: c for c in build_manifest("x64", rea_root)}
    assert x64_manifest["ghidra"].version == "13.1"
    assert x64_manifest["jdk"].version == "27"


def test_manifest_sanitizes_malformed_jadx_jar_name(tmp_path: Path) -> None:
    rea_root = tmp_path / "rea-agents"
    (rea_root / "dist" / "android").mkdir(parents=True)
    (rea_root / "dist" / "android" / "JadxRelease.js").write_text(
        'export const JADX_RELEASE = Object.freeze({\n'
        '    version: "1.0.0",\n'
        '    sha256: "' + "b" * 64 + '",\n'
        '    url: "https://github.com/org/repo/releases/download/v1/..%2F..%2Fpwn.jar?token=abc",\n'
        "});\n",
        encoding="utf-8",
    )
    manifest = {c.id: c for c in build_manifest("arm64", rea_root)}
    dest = manifest["jadx-mcp"].dest
    assert dest.startswith("jadx-mcp/")
    assert ".." not in dest
    assert "?" not in dest
    assert dest.endswith(".jar")


# ---------------------------------------------------------------------------
# 2. Archive extraction: +x preservation, SUID/SGID strip, Zip Slip, bombs
# ---------------------------------------------------------------------------
def _make_zip_entry(zf: zipfile.ZipFile, name: str, data: bytes, unix_mode: int) -> None:
    zi = zipfile.ZipInfo(name)
    zi.external_attr = (unix_mode & 0xFFFF) << 16
    zf.writestr(zi, data)


def test_zip_extract_preserves_exec_strips_suid_and_normalizes(tmp_path: Path) -> None:
    archive = tmp_path / "pkg.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        _make_zip_entry(zf, "tool/support/analyzeHeadless", b"#!/bin/sh\necho ok\n", stat.S_IFREG | 0o700)
        _make_zip_entry(zf, "tool/support/suid_bin", b"bin", stat.S_IFREG | 0o4755)
        _make_zip_entry(zf, "tool/support/sgid_bin", b"bin", stat.S_IFREG | 0o2750)
        _make_zip_entry(zf, "tool/readme.txt", b"hello", stat.S_IFREG | 0o600)

    out = tmp_path / "out"
    _extract_archive(archive, out, "zip")

    headless = out / "tool" / "support" / "analyzeHeadless"
    suid = out / "tool" / "support" / "suid_bin"
    sgid = out / "tool" / "support" / "sgid_bin"
    readme = out / "tool" / "readme.txt"

    assert stat.S_IMODE(headless.stat().st_mode) == 0o755
    assert os.access(headless, os.X_OK)
    assert stat.S_IMODE(suid.stat().st_mode) == 0o755
    assert stat.S_IMODE(sgid.stat().st_mode) == 0o755
    assert stat.S_IMODE(readme.stat().st_mode) == 0o644
    assert stat.S_IMODE((out / "tool" / "support").stat().st_mode) == 0o755


@pytest.mark.parametrize("bad_name", ["../escape.txt", "sub/../../escape.txt", "/etc/passwd"])
def test_zip_extract_rejects_zip_slip(tmp_path: Path, bad_name: str) -> None:
    archive = tmp_path / "slip.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        _make_zip_entry(zf, bad_name, b"pwn", stat.S_IFREG | 0o644)
    with pytest.raises(RuntimeError, match="非法"):
        _extract_archive(archive, tmp_path / "out", "zip")


def test_zip_extract_rejects_unsafe_symlink(tmp_path: Path) -> None:
    archive = tmp_path / "symlink.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        _make_zip_entry(zf, "tool/escape", b"/etc/passwd", stat.S_IFLNK | 0o777)
    with pytest.raises(RuntimeError, match="符号链接"):
        _extract_archive(archive, tmp_path / "out", "zip")


def test_zip_extract_enforces_bomb_caps(tmp_path: Path) -> None:
    archive = tmp_path / "bomb.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        _make_zip_entry(zf, "a.bin", b"A" * 4096, stat.S_IFREG | 0o644)
        _make_zip_entry(zf, "b.bin", b"B" * 4096, stat.S_IFREG | 0o644)

    with pytest.raises(RuntimeError, match="条目数超出上限"):
        _extract_archive(archive, tmp_path / "out1", "zip", max_entries=1)
    with pytest.raises(RuntimeError, match="解压体积超出上限"):
        _extract_archive(archive, tmp_path / "out2", "zip", max_total_bytes=4096)


def test_tar_extract_enforces_size_cap_and_normalizes_perms(tmp_path: Path) -> None:
    archive = tmp_path / "pkg.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        data = b"#!/bin/sh\nexit 0\n"
        ti = tarfile.TarInfo("pkg/bin/java")
        ti.size = len(data)
        ti.mode = 0o700
        tf.addfile(ti, io.BytesIO(data))

        txt = b"doc"
        ti2 = tarfile.TarInfo("pkg/NOTICE")
        ti2.size = len(txt)
        ti2.mode = 0o600
        tf.addfile(ti2, io.BytesIO(txt))

    with pytest.raises(RuntimeError, match="解压体积超出上限"):
        _extract_archive(archive, tmp_path / "out_cap", "tar.gz", max_total_bytes=4)

    out = tmp_path / "out_ok"
    _extract_archive(archive, out, "tar.gz")
    assert stat.S_IMODE((out / "pkg" / "bin" / "java").stat().st_mode) == 0o755
    assert stat.S_IMODE((out / "pkg" / "NOTICE").stat().st_mode) == 0o644


# ---------------------------------------------------------------------------
# 3. Settings + basic install / remove / partial & total failure / health
# ---------------------------------------------------------------------------
def test_settings_default_off_and_toggle() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        store = HostStateStore(data_dir=Path(td))
        assert store.get_settings()["rea_extended_tools"] is False
        store.update_settings({"rea_extended_tools": True})
        assert store.get_settings()["rea_extended_tools"] is True
        try:
            store.update_settings({"rea_extended_tools": "yes"})
        except ValueError:
            pass
        else:
            raise AssertionError("non-boolean rea_extended_tools must be rejected")


def test_status_planned_components_when_disabled(tmp_path: Path) -> None:
    prov = ReaToolsProvisioner(tmp_path, enabled_getter=lambda: False)
    st = prov.status()
    assert st["enabled"] is False
    assert st["installed"] is False
    assert st["phase"] == "idle"
    assert st["components"]
    assert all(not c["installed"] for c in st["components"])


def test_install_and_remove_roundtrip(tmp_path: Path, monkeypatch) -> None:
    prov = ReaToolsProvisioner(tmp_path, enabled_getter=lambda: True)
    comp = ToolComponent(
        id="demo",
        name="Demo Tool",
        version="1.0",
        url="https://example.invalid/demo.bin",
        archive="file",
        dest="demo/demo.bin",
    )
    monkeypatch.setattr(rtp, "build_manifest", lambda arch, rea_root=None: [comp])

    def fake_download(url: str, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"demo-binary")

    monkeypatch.setattr(ReaToolsProvisioner, "_download", staticmethod(fake_download))

    async def _run() -> None:
        prov.start_install(force=True)
        assert prov._task is not None
        await prov._task
        st = prov.status()
        assert st["installed"] is True
        assert st["phase"] == "ready"
        assert (prov.home / "demo" / "demo.bin").read_bytes() == b"demo-binary"
        manifest = json.loads((prov.home / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["components"][0]["id"] == "demo"

        await prov.remove_async()
        assert not prov.home.exists()
        assert prov.status()["installed"] is False

    asyncio.run(_run())


def test_install_marks_component_error_without_aborting(tmp_path: Path, monkeypatch) -> None:
    prov = ReaToolsProvisioner(tmp_path, enabled_getter=lambda: True)
    good = ToolComponent(
        id="good", name="Good", version="1", url="https://example.invalid/g", archive="file", dest="good/g.bin"
    )
    bad = ToolComponent(
        id="bad", name="Bad", version="1", url="https://example.invalid/b", archive="file", dest="bad/b.bin"
    )
    monkeypatch.setattr(rtp, "build_manifest", lambda arch, rea_root=None: [good, bad])

    def fake_download(url: str, dest: Path) -> None:
        if url.endswith("/b"):
            raise RuntimeError("boom")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"ok")

    monkeypatch.setattr(ReaToolsProvisioner, "_download", staticmethod(fake_download))

    async def _run() -> None:
        prov.start_install(force=True)
        assert prov._task is not None
        await prov._task
        st = prov.status()
        assert st["installed"] is True
        assert st["phase"] == "error"
        comps = {c["id"]: c for c in st["components"]}
        assert comps["good"]["installed"] is True
        assert comps["bad"]["installed"] is False
        assert "boom" in comps["bad"]["error"]

    asyncio.run(_run())


def test_total_failure_preserves_error_phase_and_component_errors(tmp_path: Path, monkeypatch) -> None:
    prov = ReaToolsProvisioner(tmp_path, enabled_getter=lambda: True)
    c1 = ToolComponent(id="c1", name="Comp1", version="1", url="https://example.invalid/1", archive="file", dest="c1/a")
    c2 = ToolComponent(id="c2", name="Comp2", version="2", url="https://example.invalid/2", archive="file", dest="c2/b")
    monkeypatch.setattr(rtp, "build_manifest", lambda arch, rea_root=None: [c1, c2])

    def fail_download(url: str, dest: Path) -> None:
        raise RuntimeError(f"network down for {url}?secret=tok123")

    monkeypatch.setattr(ReaToolsProvisioner, "_download", staticmethod(fail_download))

    async def _run() -> None:
        prov.start_install(force=True)
        assert prov._task is not None
        await prov._task
        st = prov.status()
        assert st["phase"] == "error"
        assert st["installed"] is False
        comps = {c["id"]: c for c in st["components"]}
        assert "network down" in comps["c1"]["error"]
        assert "tok123" not in comps["c1"]["error"]
        assert "?<redacted>" in comps["c1"]["error"]

    asyncio.run(_run())


def test_failed_repair_surfaces_error_while_preserving_existing_install(tmp_path: Path, monkeypatch) -> None:
    prov = ReaToolsProvisioner(tmp_path, enabled_getter=lambda: True)
    comp = ToolComponent(id="demo", name="Demo", version="1", url="https://example.invalid/d", archive="file", dest="demo/d")
    monkeypatch.setattr(rtp, "build_manifest", lambda arch, rea_root=None: [comp])

    should_fail = {"flag": False}

    def fake_download(url: str, dest: Path) -> None:
        if should_fail["flag"]:
            raise RuntimeError("repair offline")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"v1")

    monkeypatch.setattr(ReaToolsProvisioner, "_download", staticmethod(fake_download))

    async def _run() -> None:
        prov.start_install(force=True)
        assert prov._task is not None
        await prov._task
        assert prov.status()["phase"] == "ready"
        assert (prov.home / "demo" / "d").read_bytes() == b"v1"

        should_fail["flag"] = True
        prov.start_install(force=True)
        assert prov._task is not None
        await prov._task

        st = prov.status()
        assert st["phase"] == "error"
        assert (prov.home / "demo" / "d").read_bytes() == b"v1"
        assert "repair offline" in st["components"][0]["error"]

    asyncio.run(_run())


def test_jdk_failure_marks_java_dependent_tools_unhealthy(tmp_path: Path, monkeypatch) -> None:
    prov = ReaToolsProvisioner(tmp_path, enabled_getter=lambda: True)
    jdk = ToolComponent(id="jdk", name="Temurin JDK", version="25", url="https://example.invalid/jdk", archive="tar.gz", dest="jdk", verify="bin/java")
    jadx = ToolComponent(id="jadx-mcp", name="jadx-headless-mcp", version="0.8.0", url="https://example.invalid/jadx.jar", archive="file", dest="jadx-mcp/jadx.jar")
    monkeypatch.setattr(rtp, "build_manifest", lambda arch, rea_root=None: [jdk, jadx])

    def fake_download(url: str, dest: Path) -> None:
        if url.endswith("/jdk"):
            raise RuntimeError("jdk download failed")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"jar-bytes")

    monkeypatch.setattr(ReaToolsProvisioner, "_download", staticmethod(fake_download))

    async def _run() -> None:
        prov.start_install(force=True)
        assert prov._task is not None
        await prov._task
        st = prov.status()
        assert st["phase"] == "error"
        assert st["installed"] is False
        comps = {c["id"]: c for c in st["components"]}
        assert comps["jdk"]["installed"] is False
        assert comps["jadx-mcp"]["installed"] is False
        assert "JDK" in comps["jadx-mcp"]["error"]

    asyncio.run(_run())


def test_cleanup_stale_dirs_and_rea_size_excludes_tools(tmp_path: Path) -> None:
    prov = ReaToolsProvisioner(tmp_path)
    rea_env = prov.home.parent
    rea_env.mkdir(parents=True, exist_ok=True)
    (rea_env / ".tools_staging_abc").mkdir()
    (rea_env / ".tools_staging_abc" / "tmp.bin").write_bytes(b"x" * 100)
    (rea_env / ".tools_old_def").mkdir()
    (rea_env / ".tools_removed_ghi").mkdir()
    (rea_env / "tools").mkdir()
    (rea_env / "tools" / "big.bin").write_bytes(b"z" * 5000)
    (rea_env / "releases").mkdir()
    (rea_env / "releases" / "core.js").write_bytes(b"y" * 200)

    removed = prov.cleanup_stale_dirs()
    assert removed == 3
    assert not (rea_env / ".tools_staging_abc").exists()
    assert not (rea_env / ".tools_old_def").exists()
    assert not (rea_env / ".tools_removed_ghi").exists()
    assert (rea_env / "tools" / "big.bin").exists()

    rea_prov = ReaProvisioner(tmp_path)
    assert rea_prov._calc_dir_size_sync() == 200


# ---------------------------------------------------------------------------
# 4. Download URL SSRF / allowlist validation + secret redaction
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "good_url",
    [
        "https://github.com/rizinorg/rizin/releases/download/v0.9.1/rizin.tar.xz",
        "https://api.github.com/repos/NationalSecurityAgency/ghidra/releases/tags/Ghidra_12.2_build",
        "https://objects.githubusercontent.com/github-production-release-asset/foo.zip",
        "https://github-releases.githubusercontent.com/123/ghidra.zip",
        "https://api.adoptium.net/v3/binary/latest/25/ga/linux/x64/jdk/hotspot/normal/eclipse",
    ],
)
def test_validate_tools_download_url_allows_known_hosts(good_url: str) -> None:
    assert _validate_tools_download_url(good_url) == good_url


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://github.com/org/repo/releases/download/v1/a.zip",
        "file:///etc/passwd",
        "ftp://github.com/a.zip",
        "https://localhost/a.zip",
        "https://127.0.0.1/a.zip",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.5/a.zip",
        "https://[::1]/a.zip",
        "https://host.docker.internal/a.zip",
        "https://sandbox.internal/a.zip",
        "https://user:pass@github.com/a.zip",
        "https://evil.example.com/ghidra.zip",
    ],
)
def test_validate_tools_download_url_rejects_unsafe_targets(bad_url: str) -> None:
    with pytest.raises(RuntimeError):
        _validate_tools_download_url(bad_url)


def test_validate_tools_download_url_supports_mirror_and_redacts_token(monkeypatch) -> None:
    monkeypatch.setenv("JINGHONG_REA_TOOLS_MIRROR_HOST", "mirror.example.org")
    assert _validate_tools_download_url("https://mirror.example.org/ghidra.zip") == "https://mirror.example.org/ghidra.zip"

    monkeypatch.setenv("JINGHONG_GITHUB_TOKEN", "ghp_super_secret_token_999")
    redacted = _redact_secret_text(
        "failed https://objects.githubusercontent.com/a?sig=xyz123 Authorization: Bearer ghp_super_secret_token_999"
    )
    assert "xyz123" not in redacted
    assert "ghp_super_secret_token_999" not in redacted
    assert "?<redacted>" in redacted


# ---------------------------------------------------------------------------
# 5. Rizin wrapper enforces cfg.sandbox=true and blocks disabling
# ---------------------------------------------------------------------------
def test_rizin_wrapper_enforces_sandbox_and_allows_version(tmp_path: Path) -> None:
    tools = tmp_path / "tools"
    real_rizin = tools / "rizin" / "bin" / "rizin"
    real_rizin.parent.mkdir(parents=True)
    real_rizin.write_text("#!/bin/sh\nprintf 'ARGS:%s\\n' \"$*\"\n", encoding="utf-8")
    real_rizin.chmod(0o755)

    ReaToolsProvisioner._write_launchers(tools, [{"id": "rizin", "installed": True}])
    wrapper = tools / "bin" / "rizin"
    assert wrapper.is_file() and os.access(wrapper, os.X_OK)

    # Version probe runs real rizin directly without -e cfg.sandbox=true
    r_ver = subprocess.run([str(wrapper), "-v"], capture_output=True, text=True, check=False)
    assert r_ver.returncode == 0
    assert r_ver.stdout.strip() == "ARGS:-v"

    # Normal invocation prepends -e cfg.sandbox=true
    r_ok = subprocess.run([str(wrapper), "-q", "-c", "afl", "/sandbox/a.bin"], capture_output=True, text=True, check=False)
    assert r_ok.returncode == 0
    assert r_ok.stdout.strip() == "ARGS:-e cfg.sandbox=true -q -c afl /sandbox/a.bin"

    # Attempts to disable sandbox are rejected before invoking real rizin
    for bad_args in (
        ["-e", "cfg.sandbox=false", "/sandbox/a.bin"],
        ["-ecfg.sandbox=0", "/sandbox/a.bin"],
        ["-e", "cfg.sandbox=off", "/sandbox/a.bin"],
        ["-c", "e cfg.sandbox=false; !id", "/sandbox/a.bin"],
        ["-v", "-e", "cfg.sandbox=false"],
    ):
        res = subprocess.run([str(wrapper), *bad_args], capture_output=True, text=True, check=False)
        assert res.returncode == 126, f"expected 126 for {bad_args}, got {res.returncode}"
        assert "ARGS:" not in res.stdout


# ---------------------------------------------------------------------------
# 6. Sandbox rea_tool_env(): X_OK, JDK gating, native decompiler, rizin wrapper
# ---------------------------------------------------------------------------
def _make_exec(path: Path, content: str = "#!/bin/sh\nexit 0\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def test_sandbox_rea_tool_env_injection(tmp_path: Path, monkeypatch) -> None:
    tools = tmp_path / "tools"
    _make_exec(tools / "jdk" / "bin" / "java")
    _make_exec(tools / "ghidra" / "support" / "analyzeHeadless")
    machine = platform.machine().lower()
    decomp_os = "linux_arm_64" if machine in ("arm64", "aarch64") else "linux_x86_64"
    _make_exec(tools / "ghidra" / "Ghidra" / "Features" / "Decompiler" / "os" / decomp_os / "decompile")
    (tools / "jadx-mcp").mkdir(parents=True)
    (tools / "jadx-mcp" / "jadx-headless-mcp-0.8.0-all.jar").write_text("jar", encoding="utf-8")
    _make_exec(tools / "bin" / "apktool")
    _make_exec(tools / "bin" / "rizin")
    _make_exec(tools / "rizin" / "bin" / "rizin")
    (tools / "manifest.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(rea_client, "REA_TOOLS_HOME", str(tools))

    env = rea_client.rea_tool_env({"PATH": "/usr/bin"})
    assert env["JAVA_HOME"] == str(tools / "jdk")
    assert env["GHIDRA_INSTALL_DIR"] == str(tools / "ghidra")
    assert env["REA_JADX_MCP_JAR"] == str(tools / "jadx-mcp" / "jadx-headless-mcp-0.8.0-all.jar")
    assert env["REA_APKTOOL_COMMAND"] == str(tools / "bin" / "apktool")
    assert env["REA_RIZIN_COMMAND"] == str(tools / "bin" / "rizin")
    assert env["PATH"].startswith(str(tools / "jdk" / "bin"))
    assert env["PATH"].endswith("/usr/bin")


def test_sandbox_rea_tool_env_withholds_on_missing_exec_or_jdk(tmp_path: Path, monkeypatch) -> None:
    tools = tmp_path / "tools"
    # JDK java exists but is NOT executable
    (tools / "jdk" / "bin").mkdir(parents=True)
    java_path = tools / "jdk" / "bin" / "java"
    java_path.write_text("", encoding="utf-8")
    java_path.chmod(0o644)

    _make_exec(tools / "ghidra" / "support" / "analyzeHeadless")
    machine = platform.machine().lower()
    decomp_os = "linux_arm_64" if machine in ("arm64", "aarch64") else "linux_x86_64"
    _make_exec(tools / "ghidra" / "Ghidra" / "Features" / "Decompiler" / "os" / decomp_os / "decompile")
    (tools / "jadx-mcp").mkdir(parents=True)
    (tools / "jadx-mcp" / "jadx-headless-mcp-0.8.0-all.jar").write_text("jar", encoding="utf-8")
    _make_exec(tools / "bin" / "apktool")
    _make_exec(tools / "bin" / "rizin")
    (tools / "manifest.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(rea_client, "REA_TOOLS_HOME", str(tools))

    # Without executable JDK, ALL Java-dependent tools are withheld, while Rizin still works
    env = rea_client.rea_tool_env({"PATH": "/usr/bin"})
    assert "JAVA_HOME" not in env
    assert "GHIDRA_INSTALL_DIR" not in env
    assert "REA_JADX_MCP_JAR" not in env
    assert "REA_APKTOOL_COMMAND" not in env
    assert env["REA_RIZIN_COMMAND"] == str(tools / "bin" / "rizin")

    # Restore +x on java, but strip +x on native decompile -> Ghidra withheld, others enabled
    java_path.chmod(0o755)
    decomp = tools / "ghidra" / "Ghidra" / "Features" / "Decompiler" / "os" / decomp_os / "decompile"
    decomp.chmod(0o644)
    env2 = rea_client.rea_tool_env({"PATH": "/usr/bin"})
    assert env2["JAVA_HOME"] == str(tools / "jdk")
    assert "GHIDRA_INSTALL_DIR" not in env2
    assert env2["REA_JADX_MCP_JAR"].endswith(".jar")
    assert env2["REA_APKTOOL_COMMAND"] == str(tools / "bin" / "apktool")


def test_sandbox_rea_tool_env_absent_is_noop(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(rea_client, "REA_TOOLS_HOME", str(tmp_path / "missing"))
    base = {"PATH": "/usr/bin"}
    assert rea_client.rea_tool_env(base) == base


# ---------------------------------------------------------------------------
# 7. Watchdog Rizin shell-escape block & debug session approval
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "bad_cmd",
    [
        "!id",
        ".!id",
        "aaa; !whoami",
        "aaa; .!sh",
        "aaa\n!cat /etc/passwd",
        "#!sh",
        "e cfg.sandbox=false",
        "e cfg.sandbox = 0",
        "e cfg.sandbox=off",
        "afl | head",
        "echo `id`",
        "echo $(id)",
    ],
)
def test_watchdog_blocks_rizin_shell_escapes(bad_cmd: str) -> None:
    dec = evaluate_action_gate(
        "rea_call_any_tool",
        {"tool_name": "execute_rizin_command", "arguments": {"command": bad_cmd}},
        config=WatchdogConfig(mode="protect"),
    )
    assert dec.decision == "block"
    assert dec.rule_id == "WD-GATE-REA-RIZIN-SHELL"


def test_watchdog_allows_benign_rizin_and_gates_debug_sessions() -> None:
    benign = evaluate_action_gate(
        "rea_call_any_tool",
        {"tool_name": "execute_rizin_command", "arguments": {"command": "aaa; afl; pdf @ main"}},
        config=WatchdogConfig(mode="protect"),
    )
    assert benign.decision == "allow_with_notice"

    for dbg_tool in ("start_rizin_debug_session", "rizin_debug_command"):
        dec = evaluate_action_gate(
            "rea_call_any_tool",
            {"tool_name": dbg_tool, "arguments": {"command": "dr"}},
            config=WatchdogConfig(mode="protect"),
        )
        assert dec.decision == "require_approval"
        assert dec.rule_id == "WD-GATE-REA-RIZIN-DEBUG"

    # Debug command containing shell escape is blocked outright before approval
    dbg_shell = evaluate_action_gate(
        "rea_call_any_tool",
        {"tool_name": "rizin_debug_command", "arguments": {"command": "!sh"}},
        config=WatchdogConfig(mode="protect"),
    )
    assert dbg_shell.decision == "block"
    assert dbg_shell.rule_id == "WD-GATE-REA-RIZIN-SHELL"


# ---------------------------------------------------------------------------
# 8. ReaMcpClient path confinement & restart lock/cache clearing
# ---------------------------------------------------------------------------
def test_rea_client_sanitize_arguments_confines_all_paths_and_tty(tmp_path: Path, monkeypatch) -> None:
    sbx_root = (tmp_path / "sandbox").resolve()
    (sbx_root / "workspace").mkdir(parents=True)
    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", sbx_root)
    monkeypatch.setattr(rea_client, "SANDBOX_ROOT", sbx_root)

    client = rea_client.ReaMcpClient()

    # Valid paths inside sandbox are resolved cleanly
    ok_args = client._sanitize_arguments(
        "some_tool",
        {
            "mapping_path": "workspace/map.json",
            "nested": {"snapshot_path": str(sbx_root / "workspace" / "s.snap"), "extra_dir": "workspace/out"},
            "inferior_tty": "",
        },
    )
    assert ok_args["mapping_path"] == str(sbx_root / "workspace" / "map.json")
    assert ok_args["nested"]["snapshot_path"] == str(sbx_root / "workspace" / "s.snap")
    assert ok_args["nested"]["extra_dir"] == str(sbx_root / "workspace" / "out")

    # Outside-sandbox / traversal paths are strictly rejected across single, nested, and suffix keys
    for bad_payload in (
        {"mapping_path": "/etc/passwd"},
        {"snapshot_path": "/home/sandbox/pwn.snap"},
        {"nested": {"custom_output_path": "../../etc/shadow"}},
        {"items": [{"target_directory": "/tmp/outside"}]},
        {"extra_paths": ["workspace/ok", "/etc/hosts"]},
    ):
        with pytest.raises(SandboxBoundaryError):
            client._sanitize_arguments("some_tool", bad_payload)

    # Non-empty inferior_tty is explicitly rejected
    with pytest.raises(ValueError, match="TTY"):
        client._sanitize_arguments("start_rizin_debug_session", {"inferior_tty": "/dev/pts/0"})


def test_rea_client_restart_acquires_io_lock_and_clears_tools_cache() -> None:
    client = rea_client.ReaMcpClient()
    client._tools_cache["analyze_apk"] = {"name": "analyze_apk"}
    stopped = {"called": False}

    async def fake_stop() -> None:
        stopped["called"] = True

    client.stop = fake_stop  # type: ignore[method-assign]

    async def _run() -> None:
        events: list[str] = []
        async with client._io_lock:
            task = asyncio.create_task(client.restart())
            await asyncio.sleep(0.02)
            assert not task.done(), "restart() must wait for _io_lock"
            events.append("releasing")
        await task
        events.append("done")
        assert events == ["releasing", "done"]
        assert stopped["called"] is True
        assert client._tools_cache == {}

    asyncio.run(_run())


def test_download_cancellation_aborts_cleanly(tmp_path: Path) -> None:
    ev = threading.Event()
    ev.set()
    # Even before network, passing an already-cancelled event with an allowed URL
    # won't hang; test with a fake opener to verify mid-stream abort.
    dest = tmp_path / "file.bin"

    class _FakeResp:
        headers = {"Content-Length": "1000000"}

        def read(self, _n: int) -> bytes:
            return b"x" * 1024

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    class _FakeOpener:
        def open(self, _req, timeout=300):
            return _FakeResp()

    orig_build = rtp.urllib.request.build_opener
    orig_val = rtp._validate_tools_download_url
    try:
        rtp._validate_tools_download_url = lambda u, check_dns=False: u  # type: ignore[assignment]
        rtp.urllib.request.build_opener = lambda *_a, **_kw: _FakeOpener()  # type: ignore[assignment]
        with pytest.raises(RuntimeError, match="下载已取消"):
            ReaToolsProvisioner._download("https://github.com/org/repo/a.bin", dest, ev)
        assert not dest.exists()
        assert not (tmp_path / "file.bin.part").exists()
    finally:
        rtp.urllib.request.build_opener = orig_build
        rtp._validate_tools_download_url = orig_val


def test_start_install_without_force_reinstalls_when_files_missing_or_pins_changed(
    tmp_path: Path, monkeypatch
) -> None:
    prov = ReaToolsProvisioner(tmp_path, enabled_getter=lambda: True)
    comp_v1 = ToolComponent(id="demo", name="Demo", version="1.0", url="https://example.invalid/d1", archive="file", dest="demo/d.bin")
    comp_v2 = ToolComponent(id="demo", name="Demo", version="2.0", url="https://example.invalid/d2", archive="file", dest="demo/d.bin")
    active = {"comp": comp_v1}
    downloads = {"count": 0}

    monkeypatch.setattr(rtp, "build_manifest", lambda arch, rea_root=None: [active["comp"]])

    def fake_download(url: str, dest: Path) -> None:
        downloads["count"] += 1
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(url.encode("utf-8"))

    monkeypatch.setattr(ReaToolsProvisioner, "_download", staticmethod(fake_download))

    async def _run() -> None:
        prov.start_install(force=False)
        assert prov._task is not None
        await prov._task
        assert downloads["count"] == 1

        # Valid install on disk -> force=False is a no-op
        prov.start_install(force=False)
        assert prov._task.done()
        assert downloads["count"] == 1

        # Deleting a file on disk triggers re-install even with force=False
        (prov.home / "demo" / "d.bin").unlink()
        prov.start_install(force=False)
        assert prov._task is not None
        await prov._task
        assert downloads["count"] == 2

        # Pin version bump triggers re-install even with force=False
        active["comp"] = comp_v2
        prov.start_install(force=False)
        assert prov._task is not None
        await prov._task
        assert downloads["count"] == 3
        assert (prov.home / "demo" / "d.bin").read_bytes() == b"https://example.invalid/d2"

    asyncio.run(_run())


def test_atomic_swap_rollback_restores_previous_tools_on_replace_failure(
    tmp_path: Path, monkeypatch
) -> None:
    prov = ReaToolsProvisioner(tmp_path, enabled_getter=lambda: True)
    comp = ToolComponent(id="demo", name="Demo", version="1.0", url="https://example.invalid/d", archive="file", dest="demo/d.bin")
    monkeypatch.setattr(rtp, "build_manifest", lambda arch, rea_root=None: [comp])

    def fake_download(url: str, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"new-version")

    monkeypatch.setattr(ReaToolsProvisioner, "_download", staticmethod(fake_download))

    # Seed existing install
    (prov.home / "demo").mkdir(parents=True)
    (prov.home / "demo" / "d.bin").write_bytes(b"old-version")
    (prov.home / "manifest.json").write_text(
        json.dumps({"arch": rtp.host_arch(), "installed_at": 1.0, "components": [{"id": "demo", "name": "Demo", "version": "1.0", "installed": True, "size_bytes": 11, "error": ""}]}),
        encoding="utf-8",
    )

    real_replace = os.replace
    calls = {"n": 0}

    def flaky_replace(src, dst):
        calls["n"] += 1
        # Fail on the second os.replace (moving staging tools_dir -> self.home)
        if calls["n"] == 2:
            raise OSError("simulated swap failure")
        return real_replace(src, dst)

    monkeypatch.setattr(rtp.os, "replace", flaky_replace)

    async def _run() -> None:
        prov.start_install(force=True)
        assert prov._task is not None
        await prov._task
        # Rollback must have restored the original directory intact AND status reports error
        assert (prov.home / "demo" / "d.bin").read_bytes() == b"old-version"
        st = prov.status()
        assert st["phase"] == "error"
        assert "simulated swap failure" in st["message"]

    asyncio.run(_run())
