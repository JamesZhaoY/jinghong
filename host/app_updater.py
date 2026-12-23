"""Product version checker, zero-rebuild in-app hot updater, and rollback manager for jinghong.

Hot updates download the target GitHub Release tarball into `data/app_runtime/releases/<id>`,
verify that no Docker/dependency configuration files changed against the running image's
`.docker-fingerprint.json`, compile-check every Python module, atomically flip the relative
symlink `data/app_runtime/current`, and gracefully reload `sandbox -> proxy-gateway -> workbench`
in order without rebuilding Docker images.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import py_compile
import re
import shutil
import signal
import tarfile
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

APP_NAME = "jinghong"
DEFAULT_GITHUB_REPO = "JamesZhaoY/jinghong"
DEFAULT_VERSION = "1.3.5"
DOCKER_REBUILD_CMD = "git pull && docker compose up -d --build"

DOCKER_CONFIG_FILES = (
    "compose.yaml",
    "docker/Dockerfile.web",
    "docker/Dockerfile.gateway",
    "docker/Dockerfile.sandbox",
    "docker/requirements-web.txt",
    "docker/requirements-gateway.txt",
    "docker/requirements-sandbox.txt",
    "docker/entrypoint-sandbox.sh",
    "docker/run-service.sh",
    "docker/gen_fingerprint.py",
)

_REQUIRED_RUNTIME_FILES = (
    "VERSION",
    "host/app.py",
    "web/index.html",
    "gateway/app.py",
    "sandbox/server.py",
)

# `web/app.js` 是 v1.3.x 静态前端的入口。React 迁移后入口变成 `web/assets/main-*.js`，
# 但旧容器上的本文件仍会校验 `web/app.js`，所以新产物必须保留一个可加载的兼容入口，
# 同时新版校验器改为「入口 HTML 存在 + 其引用的资源全部存在」。
_LEGACY_APP_JS = "web/app.js"


def _missing_web_assets(dest_root: Path) -> list[str]:
    """index.html 里以 /static/ 引用的资源必须全部随包发布。"""
    index = dest_root / "web" / "index.html"
    if not index.is_file():
        return ["web/index.html"]
    html = index.read_text(encoding="utf-8", errors="ignore")
    missing: list[str] = []
    for ref in re.findall(r'(?:src|href)="(/static/[^"]+)"', html):
        rel = ref.removeprefix("/static/").split("?")[0]
        if not (dest_root / "web" / rel).is_file():
            missing.append(f"web/{rel}")
    return missing

_ALLOWED_EXTRACT_PREFIXES = ("host/", "web/", "gateway/", "sandbox/", "docker/")
_ALLOWED_EXTRACT_EXACT = {"VERSION", "compose.yaml", "CHANGELOG.md"}

_SEMVER_RE = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[-._](.+))?$", re.IGNORECASE)
_PRERELEASE_CHANNEL_ORDER = {
    "dev": 0,
    "alpha": 1,
    "a": 1,
    "beta": 2,
    "b": 2,
    "rc": 3,
    "pre": 3,
}


def read_app_version(project_root: Path | None = None) -> str:
    root = project_root or Path(__file__).resolve().parent.parent
    ver_file = root / "VERSION"
    if ver_file.is_file():
        txt = ver_file.read_text(encoding="utf-8").strip()
        if txt:
            return txt.lstrip("v")
    return DEFAULT_VERSION


def _parse_prerelease(raw: str) -> tuple[tuple[int, int, str], ...]:
    """Parse prerelease tags into numerically comparable tokens (e.g. beta.9 < beta.10 < beta.100)."""
    cleaned = (raw or "").split("+", 1)[0].strip()
    if not cleaned:
        return ()
    tokens: list[tuple[int, int, str]] = []
    for part in re.findall(r"\d+|[a-zA-Z]+", cleaned):
        if part.isdigit():
            tokens.append((0, int(part), ""))
        else:
            low = part.lower()
            if low in _PRERELEASE_CHANNEL_ORDER:
                tokens.append((1, _PRERELEASE_CHANNEL_ORDER[low], low))
            else:
                tokens.append((2, 0, low))
    return tuple(tokens)


def _parse_semver(ver: str) -> tuple[int, int, int, int, tuple[tuple[int, int, str], ...]]:
    """Return sortable tuple; final release (1) sorts higher than prerelease (0) of same base."""
    s = (ver or "").strip().split("+", 1)[0].strip()
    m = _SEMVER_RE.match(s)
    if not m:
        return (0, 0, 0, 0, ((2, 0, s.lower()),) if s else ())
    major = int(m.group(1) or 0)
    minor = int(m.group(2) or 0)
    patch = int(m.group(3) or 0)
    pre = _parse_prerelease(m.group(4) or "")
    is_final = 0 if pre else 1
    return (major, minor, patch, is_final, pre)


def is_newer_version(latest: str, current: str) -> bool:
    if not latest or not current:
        return False
    return _parse_semver(latest) > _parse_semver(current)


def is_docker_config_path(rel_path: str) -> bool:
    clean = (rel_path or "").strip().lstrip("./")
    return clean == "compose.yaml" or clean.startswith("docker/")


def compute_docker_fingerprint(root: Path) -> dict[str, Any]:
    files: dict[str, str] = {}
    compose_fp = root / "compose.yaml"
    if compose_fp.is_file():
        files["compose.yaml"] = hashlib.sha256(compose_fp.read_bytes()).hexdigest()
    docker_dir = root / "docker"
    if docker_dir.is_dir():
        for fp in sorted(docker_dir.rglob("*")):
            if not fp.is_file():
                continue
            rel = fp.relative_to(root).as_posix()
            if "__pycache__" in rel or rel.endswith(".pyc") or fp.name == ".DS_Store":
                continue
            files[rel] = hashlib.sha256(fp.read_bytes()).hexdigest()
    canonical = json.dumps(files, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {
        "files": files,
        "overall_sha256": hashlib.sha256(canonical).hexdigest(),
    }


def load_image_docker_fingerprint(image_root: Path) -> dict[str, Any]:
    fp_file = image_root / ".docker-fingerprint.json"
    if fp_file.is_file():
        try:
            data = json.loads(fp_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("files"), dict):
                return data
        except Exception:
            pass
    return compute_docker_fingerprint(image_root)


def diff_docker_fingerprints(base_fp: dict[str, Any], candidate_fp: dict[str, Any]) -> list[str]:
    base_files = base_fp.get("files") if isinstance(base_fp, dict) else {}
    cand_files = candidate_fp.get("files") if isinstance(candidate_fp, dict) else {}
    if not isinstance(base_files, dict) or not isinstance(cand_files, dict):
        return []
    changed: list[str] = []
    for rel in sorted(set(base_files.keys()) | set(cand_files.keys())):
        if base_files.get(rel) != cand_files.get(rel):
            changed.append(rel)
    return changed


def _is_allowed_extract_rel(rel: str) -> bool:
    if rel in _ALLOWED_EXTRACT_EXACT:
        return True
    return any(rel.startswith(p) for p in _ALLOWED_EXTRACT_PREFIXES)


def extract_release_tarball(tar_bytes: bytes, dest_dir: Path) -> Path:
    """Safely extract allowlisted runtime code files from a GitHub Release tarball into `dest_dir`."""
    dest_root = dest_dir.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)

    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:*") as tf:
        members = tf.getmembers()
        if not members:
            raise ValueError("发布包为空，无法解压")

        # Detect GitHub archive top-level wrapper folder (e.g. JamesZhaoY-jinghong-abcdef/)
        top_segments: set[str] = set()
        for m in members:
            parts = [p for p in Path(m.name).parts if p not in ("", ".")]
            if parts:
                top_segments.add(parts[0])
        strip_prefix = len(top_segments) == 1 and next(iter(top_segments)) not in (
            "host",
            "web",
            "gateway",
            "sandbox",
            "docker",
            "VERSION",
            "compose.yaml",
            "CHANGELOG.md",
        )

        extracted_count = 0
        for m in members:
            raw_name = m.name or ""
            if raw_name.startswith("/") or raw_name.startswith("\\"):
                raise ValueError(f"发布包存在非法绝对路径：{raw_name}")
            raw_parts = [p for p in Path(raw_name).parts if p not in ("", ".")]
            if any(p == ".." for p in raw_parts):
                raise ValueError(f"发布包存在非法路径越界：{raw_name}")
            if strip_prefix and raw_parts:
                raw_parts = raw_parts[1:]
            if not raw_parts:
                continue
            if m.issym() or m.islnk() or not (m.isfile() or m.isdir()):
                continue

            rel_str = "/".join(raw_parts)
            if m.isdir():
                if any(rel_str == p.rstrip("/") or rel_str.startswith(p) for p in _ALLOWED_EXTRACT_PREFIXES):
                    target_dir = (dest_root / rel_str).resolve()
                    if not str(target_dir).startswith(str(dest_root) + os.sep):
                        raise ValueError(f"发布包目录越界：{m.name}")
                    target_dir.mkdir(parents=True, exist_ok=True)
                continue

            if not _is_allowed_extract_rel(rel_str):
                continue

            target = (dest_root / rel_str).resolve()
            if not str(target).startswith(str(dest_root) + os.sep):
                raise ValueError(f"发布包文件越界：{m.name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            src_fp = tf.extractfile(m)
            if src_fp is None:
                continue
            with src_fp, target.open("wb") as out_fp:
                shutil.copyfileobj(src_fp, out_fp)
            extracted_count += 1

    if extracted_count == 0:
        raise ValueError("发布包中未找到有效的 jinghong 运行时文件")

    missing = [rel for rel in _REQUIRED_RUNTIME_FILES if not (dest_root / rel).is_file()]
    if missing:
        raise ValueError(f"发布包缺少核心文件：{', '.join(missing)}")
    missing_assets = _missing_web_assets(dest_root)
    if missing_assets:
        raise ValueError(f"发布包缺少前端资源：{', '.join(missing_assets[:5])}")

    return dest_root


def verify_python_syntax(stage_dir: Path) -> int:
    """Compile-check every Python module in host/gateway/sandbox without leaving .pyc artifacts behind."""
    checked = 0
    with tempfile.TemporaryDirectory(prefix="jh_pyc_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        for pkg in ("host", "gateway", "sandbox"):
            pkg_dir = stage_dir / pkg
            if not pkg_dir.is_dir():
                continue
            for py_file in sorted(pkg_dir.rglob("*.py")):
                out_pyc = tmp_root / f"{checked}.pyc"
                py_compile.compile(str(py_file), cfile=str(out_pyc), doraise=True)
                checked += 1
    return checked


def _make_runtime_link(rel_target: str, link_path: Path, base_dir: Path) -> None:
    """Create `link_path` -> `rel_target` as a symlink (POSIX) or directory junction (Windows).

    Windows lacks the relative-symlink privilege for ordinary users (WinError 1314) unless
    Developer Mode or an elevated shell is used; a directory junction needs no extra privileges.
    """
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str((base_dir / rel_target).resolve()), str(link_path))
    else:
        os.symlink(rel_target, link_path)


class AppReleaseChecker:
    """Checks GitHub Releases and performs zero-rebuild in-app hot updates & rollbacks for jinghong."""

    def __init__(
        self,
        project_root: Path | None = None,
        *,
        data_dir: Path | None = None,
        docker_mgr: Any = None,
        orchestrator: Any = None,
        source_runner: Any = None,
        self_reload_hook: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.project_root = (project_root or Path(__file__).resolve().parent.parent).resolve()
        self.image_root = Path(os.environ.get("JINGHONG_IMAGE_ROOT") or self.project_root).resolve()
        self.source_runner = source_runner
        self.data_dir = (
            data_dir
            or Path(os.environ.get("WORKBENCH_DATA_DIR") or (self.project_root / "data"))
        ).resolve()
        self.runtime_dir = Path(
            os.environ.get("JINGHONG_RUNTIME_DIR") or (self.data_dir / "app_runtime")
        ).resolve()
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.releases_dir = self.runtime_dir / "releases"
        self.current_link = self.runtime_dir / "current"

        self.docker_mgr = docker_mgr
        self.orchestrator = orchestrator
        self._self_reload_hook = self_reload_hook

        self.current_version = read_app_version(self.project_root)
        self.image_version = read_app_version(self.image_root)
        self.repo = (os.environ.get("JINGHONG_GITHUB_REPO") or DEFAULT_GITHUB_REPO).strip().strip("/")

        self.latest_version = ""
        self.latest_tag = ""
        self.release_name = ""
        self.release_url = ""
        self.tarball_url = ""
        self.release_notes = ""
        self.published_at = ""
        self.last_checked_at = 0.0
        self.check_error = ""

        self.docker_rebuild_required = False
        self.changed_docker_files: list[str] = []

        self.phase = "idle"  # idle | updating | rolling_back | reloading | ready | error
        self.progress = 0
        self.message = ""
        self.log: list[str] = []
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

        self.last_update_result = self._load_last_update_result()
        if self.last_update_result and self.last_update_result.get("message"):
            self._say(str(self.last_update_result["message"]))

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def reload_supervisor_ready(self) -> bool:
        return bool(os.environ.get("JINGHONG_RELOAD_FLAG", "").strip()) or self._self_reload_hook is not None

    @property
    def runtime_mode(self) -> str:
        cur_real = self._resolve_current_release_dir()
        if cur_real is not None and self.project_root == cur_real:
            return "overlay"
        return "image"

    @property
    def current_release_id(self) -> str:
        if self.runtime_mode != "overlay":
            return ""
        meta = self._read_active_meta()
        rid = str(meta.get("release_id") or "").strip()
        return rid or self.project_root.name

    @staticmethod
    def _extract_service_release_id(health: dict[str, Any]) -> str:
        """Extract normalized release_id ('' for image mode) without comparing container-local paths."""
        if "release_id" in health:
            return str(health.get("release_id") or "").strip()
        code_root = str(health.get("code_root") or "").strip()
        if code_root:
            p = Path(code_root)
            if p.parent.name == "releases" and p.name:
                return p.name
        return ""

    @classmethod
    def _health_matches_target(
        cls,
        health: dict[str, Any],
        *,
        expected_version: str = "",
        expected_release_id: str | None = None,
    ) -> tuple[bool, str]:
        exp_ver = str(expected_version or "").strip().lstrip("v")
        got_ver = str(health.get("version") or "").strip().lstrip("v")
        if exp_ver:
            if not got_ver:
                return False, f"missing version (expected {exp_ver})"
            if got_ver != exp_ver:
                return False, f"version mismatch (got {got_ver}, expected {exp_ver})"
        if expected_release_id is not None:
            exp_rid = str(expected_release_id or "").strip()
            got_rid = cls._extract_service_release_id(health)
            if got_rid != exp_rid:
                return False, f"release_id mismatch (got {got_rid or 'image'}, expected {exp_rid or 'image'})"
        return True, ""

    def _resolve_current_release_dir(self) -> Path | None:
        if not self.current_link.exists():
            return None
        try:
            return self.current_link.resolve(strict=True)
        except OSError:
            return None

    def _read_active_meta(self) -> dict[str, Any]:
        cur_dir = self._resolve_current_release_dir()
        if not cur_dir:
            return {}
        mf = cur_dir / ".update-meta.json"
        if not mf.is_file():
            return {"release_id": cur_dir.name, "version": read_app_version(cur_dir)}
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _resolve_rollback_target(self) -> tuple[bool, str | None, str]:
        """Return `(can_rollback, target_release_id_or_None_for_image, display_version)`."""
        cur_dir = self._resolve_current_release_dir()
        if cur_dir is None:
            return False, None, ""
        meta = self._read_active_meta()
        prev_id = str(meta.get("previous_release_id") or "").strip()
        if prev_id and (self.releases_dir / prev_id).is_dir():
            prev_ver = read_app_version(self.releases_dir / prev_id)
            return True, prev_id, prev_ver
        return True, None, self.image_version

    def _load_last_update_result(self) -> dict[str, Any]:
        fp = self.runtime_dir / "last_update_result.json"
        if not fp.is_file():
            return {}
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_last_update_result(self, payload: dict[str, Any]) -> None:
        self.last_update_result = dict(payload)
        fp = self.runtime_dir / "last_update_result.json"
        tmp = fp.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, fp)

    def _say(self, line: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.log.append(f"[{stamp}] [jinghong] {line}")
        if len(self.log) > 80:
            self.log = self.log[-80:]

    def _github_headers(self) -> dict[str, str]:
        token = (os.environ.get("JINGHONG_GITHUB_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": f"{APP_NAME}/{self.current_version}",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _has_active_runs(self) -> list[str]:
        active_titles: list[str] = []
        if self.orchestrator is not None:
            active_map = getattr(self.orchestrator, "active_runs", None) or {}
            for rid, run in active_map.items():
                st = getattr(run, "status", "")
                if st in ("running", "waiting_for_human"):
                    active_titles.append(getattr(run, "title", "") or rid)
        if self.source_runner is not None and callable(getattr(self.source_runner, "list_active_executions", None)):
            try:
                for ex in self.source_runner.list_active_executions():
                    if isinstance(ex, dict) and str(ex.get("status") or "") == "running":
                        label = str(
                            ex.get("source_title")
                            or ex.get("filename")
                            or ex.get("id")
                            or ex.get("source_id")
                            or "script"
                        )
                        active_titles.append(f"[源码] {label}")
            except Exception:
                pass
        return active_titles

    def _flip_current_symlink(self, target_release_id: str | None) -> None:
        if not target_release_id:
            if self.current_link.is_symlink() or self.current_link.exists():
                self.current_link.unlink(missing_ok=True)
            return
        rel_target = f"releases/{target_release_id}"
        # On POSIX, `os.replace(tmp_link, current_link)` atomically replaces an existing symlink
        # with zero window where `current` is missing. Only unlink first on Windows junctions.
        if os.name == "nt" and (self.current_link.exists() or self.current_link.is_symlink()):
            self.current_link.unlink(missing_ok=True)
        tmp_link = self.runtime_dir / f".current.{uuid.uuid4().hex[:8]}"
        _make_runtime_link(rel_target, tmp_link, base_dir=self.runtime_dir)
        os.replace(tmp_link, self.current_link)

    @property
    def pending_boot_path(self) -> Path:
        return self.runtime_dir / ".pending_boot.json"

    def _write_pending_boot(
        self,
        *,
        target_release_id: str | None,
        rollback_release_id: str | None,
        version: str,
        attempts: int = 0,
        max_attempts: int = 3,
        last_error: str = "",
        peer_rollback: bool = False,
    ) -> None:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "target_release_id": target_release_id or "",
            "rollback_release_id": rollback_release_id or "",
            "version": version,
            "attempts": max(0, int(attempts)),
            "max_attempts": max(1, int(max_attempts)),
            "last_error": last_error,
            "peer_rollback": peer_rollback,
            "rollback_version": self.current_version,
            "at": time.time(),
        }
        tmp = self.pending_boot_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.pending_boot_path)

    def has_pending_recovery(self) -> bool:
        """Return True when a failed-boot rollback sentinel still has remaining retry budget."""
        if not self.pending_boot_path.is_file():
            return False
        try:
            raw = json.loads(self.pending_boot_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return False
            attempts = int(raw.get("attempts") or 0)
            max_attempts = max(1, int(raw.get("max_attempts") or 3))
            return (attempts > 0 or bool(raw.get("peer_rollback"))) and attempts < max_attempts
        except Exception:
            return False

    def confirm_boot_healthy(self, *, keep_pending: bool = False) -> dict[str, Any] | None:
        """Clear pending-boot sentinel; if supervisor fell back to image after a failed overlay boot, align `current`."""
        rollback_info: dict[str, Any] | None = None
        try:
            if not self.pending_boot_path.is_file():
                return None
            raw = json.loads(self.pending_boot_path.read_text(encoding="utf-8"))
            target_id = str(raw.get("target_release_id") or "").strip() if isinstance(raw, dict) else ""
            target_ver = str(raw.get("version") or "").strip() if isinstance(raw, dict) else ""
            attempts = int(raw.get("attempts") or 0) if isinstance(raw, dict) else 0
            max_attempts = max(1, int(raw.get("max_attempts") or 3)) if isinstance(raw, dict) else 3
            if target_id and self.runtime_mode == "image":
                # Workbench is running the image baseline; point `current` to image (None) rather
                # than a separate older overlay so workbench/sandbox/gateway converge on one version.
                self._flip_current_symlink(None)
                msg = f"检测到新版本 {target_ver or target_id} 启动异常并回退到镜像，已自动回滚覆盖层链接至镜像基线。"
                rollback_info = {
                    "action": "auto_rollback",
                    "version": self.image_version,
                    "release_id": "",
                    "failed_target_id": target_id,
                    "failed_version": target_ver,
                    "attempts": attempts,
                    "max_attempts": max_attempts,
                    "at": time.time(),
                    "message": msg,
                }
                self._save_last_update_result(rollback_info)
                if not keep_pending:
                    self.pending_boot_path.unlink(missing_ok=True)
                return rollback_info
            self.pending_boot_path.unlink(missing_ok=True)
            return None
        except Exception:
            if not keep_pending:
                try:
                    self.pending_boot_path.unlink(missing_ok=True)
                except Exception:
                    pass
            return rollback_info

    async def _reload_and_verify_peer_services(
        self,
        *,
        expected_version: str,
        expected_release_id: str | None = None,
        timeout_sec: float = 18.0,
    ) -> dict[str, Any]:
        """Reload sandbox & proxy-gateway after symlink flip and verify (version, release_id) alignment."""
        exp_ver = str(expected_version or "").strip().lstrip("v")
        exp_rid = "" if expected_release_id is None else str(expected_release_id).strip()
        report: dict[str, Any] = {
            "workbench": {"version": exp_ver, "release_id": exp_rid},
            "sandbox": {},
            "gateway": {},
            "consistent": True,
            "warnings": [],
        }
        if self.docker_mgr is None:
            return report

        sb_health: dict[str, Any] = {}
        try:
            await self.docker_mgr.sandbox_rpc("POST", "internal/reload", timeout=8.0)
            sb_health = await self._wait_sandbox_healthy(
                timeout_sec=timeout_sec,
                expected_version=exp_ver,
                expected_release_id=exp_rid if expected_release_id is not None else None,
            )
        except Exception as exc:
            report["consistent"] = False
            report["warnings"].append(f"sandbox reload failed: {exc}")
        else:
            sb_ver = str(sb_health.get("version") or "").strip().lstrip("v")
            sb_rid = self._extract_service_release_id(sb_health)
            report["sandbox"] = {"version": sb_ver, "release_id": sb_rid}
            ok, reason = self._health_matches_target(
                sb_health,
                expected_version=exp_ver,
                expected_release_id=exp_rid if expected_release_id is not None else None,
            )
            if not ok:
                report["consistent"] = False
                report["warnings"].append(f"sandbox {reason}")

        gw_health: dict[str, Any] = {}
        try:
            await self.docker_mgr.gateway_request("POST", "internal/reload", timeout=8.0)
            gw_health = await self._wait_gateway_healthy(
                timeout_sec=timeout_sec,
                expected_version=exp_ver,
                expected_release_id=exp_rid if expected_release_id is not None else None,
            )
        except Exception as exc:
            report["consistent"] = False
            report["warnings"].append(f"gateway reload failed: {exc}")
        else:
            gw_ver = str(gw_health.get("version") or "").strip().lstrip("v")
            gw_rid = self._extract_service_release_id(gw_health)
            report["gateway"] = {"version": gw_ver, "release_id": gw_rid}
            ok, reason = self._health_matches_target(
                gw_health,
                expected_version=exp_ver,
                expected_release_id=exp_rid if expected_release_id is not None else None,
            )
            if not ok:
                report["consistent"] = False
                report["warnings"].append(f"gateway {reason}")

        return report

    async def reconcile_boot_health(self, *, peer_timeout_sec: float = 18.0) -> dict[str, Any] | None:
        """Async startup & retry companion to `confirm_boot_healthy`: converge all 3 services cleanly."""
        if self._lock.locked():
            return None
        async with self._lock:
            return await self._reconcile_pending(peer_timeout_sec)

    async def _reconcile_pending(self, peer_timeout_sec: float) -> dict[str, Any] | None:
        if not self.pending_boot_path.is_file():
            return None
        try:
            raw = json.loads(self.pending_boot_path.read_text(encoding="utf-8"))
        except Exception:
            self.pending_boot_path.unlink(missing_ok=True)
            return None
        if not isinstance(raw, dict):
            self.pending_boot_path.unlink(missing_ok=True)
            return None

        attempts = int(raw.get("attempts") or 0)
        max_attempts = max(1, int(raw.get("max_attempts") or 3))
        if attempts >= max_attempts:
            return None

        if raw.get("peer_rollback"):
            rollback_id = str(raw.get("rollback_release_id") or "")
            if rollback_id != self.current_release_id or self.current_version != str(raw.get("rollback_version") or self.current_version):
                return None
            rb = self._rollback_report(raw["target_release_id"], raw["version"])
        else:
            rb = self.confirm_boot_healthy(keep_pending=True)
            if not rb:
                return None
        return await self._recover_rollback(rb, attempts, max_attempts, peer_timeout_sec)

    def _rollback_report(self, failed_id: str, failed_version: str) -> dict[str, Any]:
        return {
            "action": "auto_rollback",
            "version": self.current_version,
            "release_id": self.current_release_id,
            "failed_target_id": failed_id,
            "failed_version": failed_version,
            "at": time.time(),
        }

    async def _recover_rollback(
        self, rb: dict[str, Any], attempts: int, max_attempts: int, timeout_sec: float
    ) -> dict[str, Any]:
        rb["attempts"] = attempts + 1
        rb["max_attempts"] = max_attempts
        report = await self._reload_and_verify_peer_services(
            expected_version=self.current_version,
            expected_release_id=self.current_release_id,
            timeout_sec=timeout_sec,
        )
        rb["services"] = report
        rb["consistent"] = bool(report["consistent"])
        rb["pending_recovery"] = not rb["consistent"] and rb["attempts"] < max_attempts
        rb["retry_exhausted"] = not rb["consistent"] and not rb["pending_recovery"]
        if rb["consistent"]:
            rb["message"] = f"已自动回滚至 v{self.current_version}，工作台、沙盒和代理网关版本已核验。"
            self._save_last_update_result(rb)
            self.pending_boot_path.unlink(missing_ok=True)
        else:
            warnings = "; ".join(report["warnings"])
            state = "等待重试" if rb["pending_recovery"] else "重试次数已用尽，请手动检查"
            rb["message"] = f"自动回滚未完成（{rb['attempts']}/{max_attempts}），{state}：{warnings}"
            self._write_pending_boot(
                target_release_id=rb["failed_target_id"],
                rollback_release_id=self.current_release_id,
                version=rb["failed_version"],
                attempts=rb["attempts"],
                max_attempts=max_attempts,
                last_error=warnings,
                peer_rollback=True,
            )
            self._save_last_update_result(rb)
        return rb

    def _prune_old_releases(self, keep_ids: set[str], *, max_keep: int = 3) -> None:
        if not self.releases_dir.is_dir():
            return
        dirs = [p for p in self.releases_dir.iterdir() if p.is_dir()]
        dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        kept = 0
        for p in dirs:
            if p.name in keep_ids:
                kept += 1
                continue
            if kept < max_keep:
                kept += 1
                continue
            shutil.rmtree(p, ignore_errors=True)

    def status(self) -> dict[str, Any]:
        releases_url = f"https://github.com/{self.repo}/releases"
        update_available = is_newer_version(self.latest_version, self.current_version)
        can_rb, _rb_id, rb_ver = self._resolve_rollback_target()
        active_meta = self._read_active_meta()
        can_hot_update = (
            update_available
            and self.reload_supervisor_ready
            and not self.docker_rebuild_required
        )
        return {
            "name": APP_NAME,
            "current_version": self.current_version,
            "image_version": self.image_version,
            "runtime_mode": self.runtime_mode,
            "active_release_id": str(active_meta.get("release_id") or ""),
            "active_code_root": str(self.project_root),
            "repo": self.repo,
            "repo_url": f"https://github.com/{self.repo}",
            "releases_url": releases_url,
            "latest_version": self.latest_version,
            "latest_tag": self.latest_tag,
            "release_name": self.release_name,
            "release_url": self.release_url or releases_url,
            "tarball_url": self.tarball_url,
            "release_notes": self.release_notes,
            "published_at": self.published_at,
            "update_available": update_available,
            "last_checked_at": self.last_checked_at,
            "check_error": self.check_error,
            "reload_supervisor_ready": self.reload_supervisor_ready,
            "can_hot_update": can_hot_update,
            "docker_rebuild_required": self.docker_rebuild_required,
            "changed_docker_files": list(self.changed_docker_files),
            "docker_rebuild_command": DOCKER_REBUILD_CMD,
            "can_rollback": can_rb,
            "rollback_target_version": rb_ver,
            "phase": self.phase,
            "running": self.running,
            "progress": self.progress,
            "message": self.message,
            "last_update_result": self.last_update_result,
            "log": self.log[-50:],
        }

    async def _fetch_release_info(self, target_tag: str = "") -> dict[str, Any] | None:
        headers = self._github_headers()
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            if target_tag:
                resp = await client.get(
                    f"https://api.github.com/repos/{self.repo}/releases/tags/{target_tag}",
                    headers=headers,
                )
                if resp.status_code == 200:
                    return resp.json()
                raise RuntimeError(f"未找到目标 Release（{target_tag}，HTTP {resp.status_code}）")

            resp = await client.get(
                f"https://api.github.com/repos/{self.repo}/releases/latest", headers=headers
            )
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code == 404:
                r2 = await client.get(
                    f"https://api.github.com/repos/{self.repo}/releases?per_page=5", headers=headers
                )
                if r2.status_code == 200:
                    items = [x for x in r2.json() if not x.get("draft")]
                    if items:
                        return items[0]
                    self.check_error = "仓库尚未发布 Release"
                    return None
                self.check_error = "暂未发现公开 Release（私有仓库可配置 JINGHONG_GITHUB_TOKEN 或直接前往仓库 Releases 查看）"
                return None
            self.check_error = f"GitHub API 返回 HTTP {resp.status_code}"
            return None

    async def _precheck_docker_changes_via_compare(self, target_tag: str) -> list[str]:
        """Best-effort pre-check via GitHub Compare API from baked-in image version to target_tag."""
        if not target_tag or not self.image_version:
            return []
        headers = self._github_headers()
        base_candidates = [f"v{self.image_version}", self.image_version]
        try:
            async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
                for base_ref in base_candidates:
                    r = await client.get(
                        f"https://api.github.com/repos/{self.repo}/compare/{base_ref}...{target_tag}",
                        headers=headers,
                    )
                    if r.status_code == 200:
                        data = r.json()
                        files = data.get("files") or []
                        changed = sorted(
                            {
                                str(f.get("filename") or "")
                                for f in files
                                if is_docker_config_path(str(f.get("filename") or ""))
                            }
                        )
                        return changed
        except Exception:
            return []
        return []

    async def check_update_async(self) -> dict[str, Any]:
        self.check_error = ""
        rel: dict[str, Any] | None = None
        try:
            rel = await self._fetch_release_info()
        except Exception as exc:
            self.check_error = f"检查 Release 失败：{exc}"

        self.last_checked_at = time.time()
        if rel:
            tag = str(rel.get("tag_name") or "").strip()
            self.latest_tag = tag
            self.latest_version = tag.lstrip("v")
            self.release_name = str(rel.get("name") or tag).strip()
            self.release_url = str(rel.get("html_url") or f"https://github.com/{self.repo}/releases").strip()
            self.tarball_url = str(
                rel.get("tarball_url")
                or (f"https://github.com/{self.repo}/archive/refs/tags/{tag}.tar.gz" if tag else "")
            ).strip()
            self.published_at = str(rel.get("published_at") or "").strip()
            body = str(rel.get("body") or "").strip()
            self.release_notes = body[:1200] + ("…" if len(body) > 1200 else "")

            if is_newer_version(self.latest_version, self.current_version):
                changed_docker = await self._precheck_docker_changes_via_compare(tag)
                self.changed_docker_files = changed_docker
                self.docker_rebuild_required = bool(changed_docker)
                if changed_docker:
                    self._say(
                        f"发现新版本 v{self.latest_version}（当前 v{self.current_version}），"
                        f"包含 Docker/依赖变更（{', '.join(changed_docker)}），需重建镜像"
                    )
                elif self.reload_supervisor_ready:
                    self._say(
                        f"发现新版本 v{self.latest_version}（当前 v{self.current_version}），支持软件内一键热更新"
                    )
                else:
                    self._say(
                        f"发现新版本 v{self.latest_version}（当前容器未启用热重载引导，请先重建一次基础镜像）"
                    )
            else:
                self.changed_docker_files = []
                self.docker_rebuild_required = False
                self._say(f"已是最新版本 v{self.current_version}（上游 Release {tag or self.latest_version}）")
        else:
            self._say(self.check_error or f"当前版本 v{self.current_version}")

        return self.status()

    def start_update(self, *, tag: str = "", force: bool = False) -> dict[str, Any]:
        if self.running:
            return self.status()

        active_runs = self._has_active_runs()
        if active_runs and not force:
            raise RuntimeError(
                f"当前有正在执行的任务（{active_runs[0]}），请等待完成或先手动停止后再执行在线更新"
            )

        if not self.reload_supervisor_ready:
            raise RuntimeError(
                f"当前容器未启用热重载引导，请先在宿主机执行一次 `{DOCKER_REBUILD_CMD}` 升级底座，之后所有非 Docker 变更均可在软件内一键热更新"
            )

        self.phase = "updating"
        self.progress = 5
        self.message = "正在准备在线热更新…"
        self.docker_rebuild_required = False
        self.changed_docker_files = []
        self._task = asyncio.create_task(self._run_update_task(target_tag=tag.strip()))
        return self.status()

    def start_rollback(self, *, force: bool = False) -> dict[str, Any]:
        if self.running:
            return self.status()

        active_runs = self._has_active_runs()
        if active_runs and not force:
            raise RuntimeError(
                f"当前有正在执行的任务（{active_runs[0]}），请等待完成或先手动停止后再执行回滚"
            )

        if not self.reload_supervisor_ready:
            raise RuntimeError("当前容器未启用热重载引导，无法在线回滚")

        can_rb, target_id, target_ver = self._resolve_rollback_target()
        if not can_rb:
            raise RuntimeError("当前已处于镜像内置基线版本，无需回滚")

        self.phase = "rolling_back"
        self.progress = 15
        self.message = f"正在回滚至 v{target_ver}…"
        self._task = asyncio.create_task(self._run_rollback_task(target_id, target_ver))
        return self.status()

    async def _download_tarball(self, url: str) -> bytes:
        headers = self._github_headers()
        buf = bytearray()
        async with httpx.AsyncClient(timeout=120.0, follow_redirects=True) as client:
            async with client.stream("GET", url, headers=headers) as resp:
                if resp.status_code != 200:
                    raise RuntimeError(f"下载 Release 源码包失败（HTTP {resp.status_code}）")
                total = int(resp.headers.get("content-length") or 0)
                async for chunk in resp.aiter_bytes(65536):
                    buf.extend(chunk)
                    if total > 0:
                        pct = 20 + int(min(1.0, len(buf) / total) * 32)
                        self.progress = max(self.progress, pct)
        return bytes(buf)

    async def _wait_sandbox_healthy(
        self,
        timeout_sec: float = 22.0,
        *,
        expected_version: str = "",
        expected_release_id: str | None = None,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + max(0.05, float(timeout_sec))
        poll_interval = min(0.6, max(0.02, float(timeout_sec) / 10.0))
        last_err = ""
        while time.monotonic() < deadline:
            await asyncio.sleep(poll_interval)
            try:
                res = await self.docker_mgr.sandbox_rpc("GET", "health", timeout=3.0)
                if isinstance(res, dict) and res.get("status") == "ok":
                    ok, reason = self._health_matches_target(
                        res,
                        expected_version=expected_version,
                        expected_release_id=expected_release_id,
                    )
                    if ok:
                        return res
                    last_err = reason
            except Exception as exc:
                last_err = str(exc)
        raise RuntimeError(f"等待沙盒重载恢复超时：{last_err or 'timeout'}")

    async def _wait_gateway_healthy(
        self,
        timeout_sec: float = 22.0,
        *,
        expected_version: str = "",
        expected_release_id: str | None = None,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + max(0.05, float(timeout_sec))
        poll_interval = min(0.6, max(0.02, float(timeout_sec) / 10.0))
        last_err = ""
        while time.monotonic() < deadline:
            await asyncio.sleep(poll_interval)
            try:
                res = await self.docker_mgr.gateway_request("GET", "health", timeout=3.0)
                if isinstance(res, dict) and res.get("gateway") == "ok" and res.get("sandbox_reachable"):
                    ok, reason = self._health_matches_target(
                        res,
                        expected_version=expected_version,
                        expected_release_id=expected_release_id,
                    )
                    if not ok:
                        last_err = reason
                        continue
                    sb_sub = res.get("sandbox")
                    if isinstance(sb_sub, dict) and ("version" in sb_sub or "release_id" in sb_sub):
                        sb_ok, sb_reason = self._health_matches_target(
                            sb_sub,
                            expected_version=expected_version,
                            expected_release_id=expected_release_id,
                        )
                        if not sb_ok:
                            last_err = f"gateway->sandbox {sb_reason}"
                            continue
                    return res
            except Exception as exc:
                last_err = str(exc)
        raise RuntimeError(f"等待代理网关重载恢复超时：{last_err or 'timeout'}")

    async def _trigger_self_reload(self) -> None:
        if self._self_reload_hook is not None:
            await self._self_reload_hook()
            return
        flag_raw = os.environ.get("JINGHONG_RELOAD_FLAG", "").strip()
        if not flag_raw:
            return
        Path(flag_raw).write_text(f"workbench:{time.time()}\n", encoding="utf-8")
        loop = asyncio.get_running_loop()
        loop.call_later(0.25, lambda: os.kill(os.getpid(), signal.SIGTERM))

    async def _coordinated_reload(
        self,
        *,
        action: str,
        target_version: str,
        target_release_id: str | None,
        rollback_release_id: str | None,
        peer_timeout_sec: float = 22.0,
    ) -> None:
        try:
            await self._reload_target(action, target_version, target_release_id, rollback_release_id, peer_timeout_sec)
        except Exception as exc:
            self._flip_current_symlink(rollback_release_id)
            failed_id = str(target_release_id or "")
            self._write_pending_boot(
                target_release_id=failed_id,
                rollback_release_id=self.current_release_id,
                version=target_version,
                peer_rollback=True,
            )
            result = await self._recover_rollback(
                self._rollback_report(failed_id, target_version), 0, 3, min(12.0, peer_timeout_sec)
            )
            raise RuntimeError(f"热重载失败：{exc}。{result['message']}") from exc

    async def _reload_target(
        self, action: str, target_version: str, target_release_id: str | None,
        rollback_release_id: str | None, peer_timeout_sec: float,
    ) -> None:
        expected_rid = str(target_release_id or "").strip()
        if self.docker_mgr is not None:
            self.progress = 78
            self.message = "正在热重载沙盒服务（jinghong-sandbox）…"
            self._say("触发沙盒服务热重载…")
            await self.docker_mgr.sandbox_rpc("POST", "internal/reload", timeout=10.0)
            await self._wait_sandbox_healthy(
                timeout_sec=peer_timeout_sec, expected_version=target_version, expected_release_id=expected_rid,
            )
            self._say(f"沙盒已就绪（v{target_version}）")
            self.progress = 88
            self.message = "正在热重载代理网关（jinghong-gateway）…"
            self._say("触发代理网关热重载…")
            await self.docker_mgr.gateway_request("POST", "internal/reload", timeout=10.0)
            await self._wait_gateway_healthy(
                timeout_sec=peer_timeout_sec, expected_version=target_version, expected_release_id=expected_rid,
            )
            self._say(f"代理网关已就绪（v{target_version}）")

        # 3. Record pending workbench reload & reload Web Console last
        verb = "回滚" if action == "rollback" else "热更新"
        done_msg = f"已完成在线{verb}至 v{target_version}（沙盒与网关已核验，正在同步重载控制台）"
        self._save_last_update_result(
            {
                "action": action,
                "version": target_version,
                "release_id": expected_rid,
                "at": time.time(),
                "message": done_msg,
            }
        )
        self.phase = "reloading"
        self.progress = 96
        self.message = f"沙盒与网关已切换至 v{target_version}，正在重载控制台…"
        self._say(self.message)

        # Give active UI pollers a brief window to observe `phase == "reloading"` before SIGTERM
        self._write_pending_boot(
            target_release_id=target_release_id,
            rollback_release_id=rollback_release_id,
            version=target_version,
        )
        if self._self_reload_hook is None:
            await asyncio.sleep(0.9)
        await self._trigger_self_reload()

    async def _run_update_task(self, *, target_tag: str = "") -> None:
        stage_dir: Path | None = None
        async with self._lock:
            try:
                self.progress = 10
                self.message = "正在获取目标 Release 元数据…"
                rel = await self._fetch_release_info(target_tag=target_tag)
                if not rel:
                    raise RuntimeError(self.check_error or "未找到可用的 GitHub Release")

                tag = str(rel.get("tag_name") or target_tag).strip()
                tarball_url = str(
                    rel.get("tarball_url")
                    or (f"https://github.com/{self.repo}/archive/refs/tags/{tag}.tar.gz" if tag else "")
                ).strip()
                if not tarball_url:
                    raise RuntimeError("Release 未提供源码下载链接")

                self.latest_tag = tag
                self.latest_version = tag.lstrip("v")
                self.tarball_url = tarball_url
                self.release_url = str(rel.get("html_url") or self.release_url).strip()

                self.progress = 20
                self.message = f"正在下载 {tag} 发布包…"
                self._say(f"开始下载 Release {tag} 源码包…")
                tar_bytes = await self._download_tarball(tarball_url)
                self._say(f"下载完成（{len(tar_bytes) / 1024:.1f} KB），正在安全解包并校验…")

                self.progress = 55
                self.message = "正在安全解包并校验文件完整性…"
                stage_dir = self.runtime_dir / f".staging_{uuid.uuid4().hex[:10]}"
                await asyncio.to_thread(extract_release_tarball, tar_bytes, stage_dir)

                new_version = read_app_version(stage_dir) or self.latest_version
                self.progress = 62
                self.message = "正在比对 Docker 与依赖配置指纹…"
                base_fp = load_image_docker_fingerprint(self.image_root)
                cand_fp = compute_docker_fingerprint(stage_dir)
                changed_docker = diff_docker_fingerprints(base_fp, cand_fp)
                if changed_docker:
                    self.docker_rebuild_required = True
                    self.changed_docker_files = changed_docker
                    raise RuntimeError(
                        f"版本 v{new_version} 调整了 Docker/依赖配置（{', '.join(changed_docker)}），"
                        f"无法跳过镜像构建；请在宿主机执行 `{DOCKER_REBUILD_CMD}` 更新"
                    )

                self.progress = 68
                self.message = "正在执行 Python 语法预检…"
                py_count = await asyncio.to_thread(verify_python_syntax, stage_dir)
                self._say(f"校验通过：Docker 配置无变更，已预检 {py_count} 个 Python 模块")

                self.progress = 74
                self.message = f"正在原子切换运行时代码至 v{new_version}…"
                self.releases_dir.mkdir(parents=True, exist_ok=True)
                prev_dir = self._resolve_current_release_dir()
                prev_release_id = prev_dir.name if prev_dir is not None else ""

                safe_ver = re.sub(r"[^A-Za-z0-9._-]+", "_", new_version).strip("._-") or "release"
                release_id = f"v{safe_ver}_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
                final_dir = self.releases_dir / release_id

                meta = {
                    "release_id": release_id,
                    "version": new_version,
                    "tag": tag,
                    "docker_fingerprint": str(base_fp.get("overall_sha256") or ""),
                    "installed_at": time.time(),
                    "previous_release_id": prev_release_id,
                }
                (stage_dir / ".update-meta.json").write_text(
                    json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                os.replace(stage_dir, final_dir)
                stage_dir = None

                self._flip_current_symlink(release_id)
                self._prune_old_releases(keep_ids={release_id, prev_release_id} - {""})
                self._say(f"代码覆盖卷已原子切换至 {release_id}")

                await self._coordinated_reload(
                    action="update",
                    target_version=new_version,
                    target_release_id=release_id,
                    rollback_release_id=prev_release_id or None,
                )
            except Exception as exc:
                self.phase = "error"
                self.message = str(exc)
                self._say(f"更新中止：{exc}")
            finally:
                if stage_dir is not None and stage_dir.exists():
                    shutil.rmtree(stage_dir, ignore_errors=True)

    async def _run_rollback_task(self, target_release_id: str | None, target_version: str) -> None:
        async with self._lock:
            try:
                cur_dir = self._resolve_current_release_dir()
                cur_id = cur_dir.name if cur_dir is not None else None
                self.progress = 55
                self.message = (
                    f"正在切换回历史热更新版本 v{target_version}…"
                    if target_release_id
                    else f"正在还原至镜像内置基线版本 v{target_version}…"
                )
                self._say(self.message)
                self._flip_current_symlink(target_release_id)

                await self._coordinated_reload(
                    action="rollback",
                    target_version=target_version,
                    target_release_id=target_release_id,
                    rollback_release_id=cur_id,
                )
            except Exception as exc:
                self.phase = "error"
                self.message = str(exc)
                self._say(f"回滚失败：{exc}")
