"""Chat session image & file upload storage, magic-byte validation, and LLM context hydration.

Stores uploads under ``<sandbox_root>/workspace/uploads/<upload_id>/<safe_name>`` so both
the Host (UI previews + multimodal LLM hydration) and the air-gapped Sandbox container
(``/sandbox/workspace/uploads/...`` for Python/REA/browser tools) can read them seamlessly.
Zero third-party dependencies beyond Python stdlib.
"""

from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import re
import shutil
import struct
import time
import uuid
from pathlib import Path
from typing import Any

MAX_CHAT_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MiB per file
MAX_CHAT_IMAGE_BYTES = 8 * 1024 * 1024    # 8 MiB per raster image
MAX_CHAT_ATTACHMENTS_PER_MSG = 6
MAX_INLINE_TEXT_FILE_BYTES = 2 * 1024 * 1024
MAX_INLINE_TEXT_CHARS_PER_FILE = 12_000
MAX_INLINE_TEXT_CHARS_TOTAL = 24_000

_UPLOAD_ID_RE = re.compile(r"^up_[0-9a-f]{12}$")
_UNSAFE_NAME_CHARS_RE = re.compile(r"[\x00-\x1f\x7f<>:\"/\\|?*]+")
_META_FILENAME = "_meta.json"

_RASTER_IMAGE_MIMES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
_MIME_TO_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}


def uploads_root_for(sandbox_root: Path) -> Path:
    root = (sandbox_root / "workspace" / "uploads").resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def is_valid_upload_id(upload_id: str) -> bool:
    return bool(_UPLOAD_ID_RE.fullmatch((upload_id or "").strip()))


def sanitize_upload_filename(raw_name: str, *, fallback_ext: str = "") -> str:
    """Return a clean, single-segment filename safe for both Host and Sandbox paths."""
    name = (raw_name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    name = _UNSAFE_NAME_CHARS_RE.sub("_", name).strip(" .")
    if not name or name in (".", ".."):
        name = f"upload{fallback_ext or '.bin'}"
    if name.lower() == _META_FILENAME:
        name = "upload_meta.json"

    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        stem = name
        ext = fallback_ext.lstrip(".")
    ext_clean = re.sub(r"[^A-Za-z0-9]+", "", ext)[:16]
    stem_clean = stem.strip(" ._")[:80] or "upload"
    result = f"{stem_clean}.{ext_clean}" if ext_clean else stem_clean
    if result.lower() == _META_FILENAME:
        result = "upload_meta.json"
    return result[:100]


def _parse_png_size(raw: bytes) -> tuple[int, int]:
    if len(raw) >= 24 and raw[12:16] == b"IHDR":
        w, h = struct.unpack(">II", raw[16:24])
        return int(w), int(h)
    return 0, 0


def _parse_jpeg_size(raw: bytes) -> tuple[int, int]:
    i = 2
    n = len(raw)
    while i + 9 < n:
        if raw[i] != 0xFF:
            i += 1
            continue
        while i < n and raw[i] == 0xFF:
            i += 1
        if i >= n:
            break
        marker = raw[i]
        i += 1
        if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
            continue
        if i + 2 > n:
            break
        seg_len = int.from_bytes(raw[i : i + 2], "big")
        if seg_len < 2 or i + seg_len > n:
            break
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            if i + 7 <= n:
                h = int.from_bytes(raw[i + 3 : i + 5], "big")
                w = int.from_bytes(raw[i + 5 : i + 7], "big")
                return w, h
            break
        i += seg_len
    return 0, 0


def _parse_gif_size(raw: bytes) -> tuple[int, int]:
    if len(raw) >= 10:
        w, h = struct.unpack("<HH", raw[6:10])
        return int(w), int(h)
    return 0, 0


def _parse_webp_size(raw: bytes) -> tuple[int, int]:
    if len(raw) < 30:
        return 0, 0
    chunk = raw[12:16]
    if chunk == b"VP8X" and len(raw) >= 30:
        w = 1 + int.from_bytes(raw[24:27], "little")
        h = 1 + int.from_bytes(raw[27:30], "little")
        return w, h
    if chunk == b"VP8 " and len(raw) >= 30 and raw[23:26] == b"\x9d\x01\x2a":
        w = struct.unpack("<H", raw[26:28])[0] & 0x3FFF
        h = struct.unpack("<H", raw[28:30])[0] & 0x3FFF
        return int(w), int(h)
    if chunk == b"VP8L" and len(raw) >= 25 and raw[20] == 0x2F:
        bits = struct.unpack("<I", raw[21:25])[0]
        w = (bits & 0x3FFF) + 1
        h = ((bits >> 14) & 0x3FFF) + 1
        return int(w), int(h)
    return 0, 0


def detect_raster_image(raw: bytes) -> tuple[str, int, int] | None:
    """Verify raster image format strictly by magic bytes (never trusts client MIME or SVG)."""
    if len(raw) < 12:
        return None
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        w, h = _parse_png_size(raw)
        return "image/png", w, h
    if raw.startswith(b"\xff\xd8\xff"):
        w, h = _parse_jpeg_size(raw)
        return "image/jpeg", w, h
    if raw.startswith((b"GIF87a", b"GIF89a")):
        w, h = _parse_gif_size(raw)
        return "image/gif", w, h
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        w, h = _parse_webp_size(raw)
        return "image/webp", w, h
    return None


def _is_utf8_text_payload(raw: bytes) -> bool:
    if not raw or len(raw) > MAX_INLINE_TEXT_FILE_BYTES:
        return False
    if b"\x00" in raw[:8192]:
        return False
    try:
        raw.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def _public_attachment_meta(meta: dict[str, Any]) -> dict[str, Any]:
    uid = str(meta.get("id") or "")
    out: dict[str, Any] = {
        "id": uid,
        "kind": str(meta.get("kind") or "file"),
        "name": str(meta.get("name") or ""),
        "mime_type": str(meta.get("mime_type") or "application/octet-stream"),
        "size": int(meta.get("size") or 0),
        "sandbox_path": str(meta.get("sandbox_path") or ""),
        "url": f"/api/agent/uploads/{uid}",
        "is_text": bool(meta.get("is_text")),
    }
    if out["kind"] == "image":
        out["width"] = int(meta.get("width") or 0)
        out["height"] = int(meta.get("height") or 0)
    return out


def save_chat_upload(
    sandbox_root: Path,
    raw_bytes: bytes,
    *,
    filename: str = "",
    content_type_hint: str = "",
) -> dict[str, Any]:
    """Persist an uploaded chat image or file under `<sandbox_root>/workspace/uploads/<id>/`."""
    if not raw_bytes:
        raise ValueError("上传文件不能为空")
    size = len(raw_bytes)
    if size > MAX_CHAT_UPLOAD_BYTES:
        raise ValueError(f"单文件体积超过上限（最大 {MAX_CHAT_UPLOAD_BYTES // (1024 * 1024)} MB）")

    raster = detect_raster_image(raw_bytes)
    if raster is not None:
        if size > MAX_CHAT_IMAGE_BYTES:
            raise ValueError(f"单张图片体积超过上限（最大 {MAX_CHAT_IMAGE_BYTES // (1024 * 1024)} MB）")
        mime_type, width, height = raster
        kind = "image"
        safe_name = sanitize_upload_filename(filename, fallback_ext=_MIME_TO_EXT.get(mime_type, ".png"))
        is_text = False
    else:
        kind = "file"
        width, height = 0, 0
        safe_name = sanitize_upload_filename(filename)
        is_text = _is_utf8_text_payload(raw_bytes)
        guessed = mimetypes.guess_type(safe_name)[0] or ""
        hint_clean = (content_type_hint or "").split(";", 1)[0].strip().lower()
        # Never store executable web content types (svg/html) as inline image; keep safe mime metadata.
        if guessed and guessed not in _RASTER_IMAGE_MIMES:
            mime_type = guessed
        elif hint_clean and hint_clean not in _RASTER_IMAGE_MIMES and "/" in hint_clean and len(hint_clean) <= 80:
            mime_type = hint_clean
        else:
            mime_type = "text/plain" if is_text else "application/octet-stream"

    upload_id = f"up_{uuid.uuid4().hex[:12]}"
    root = uploads_root_for(sandbox_root)
    item_dir = (root / upload_id).resolve()
    if os.path.commonpath([str(root), str(item_dir)]) != str(root):
        raise ValueError("上传目录路径异常")
    item_dir.mkdir(parents=True, exist_ok=True)

    file_path = (item_dir / safe_name).resolve()
    if os.path.commonpath([str(item_dir), str(file_path)]) != str(item_dir):
        raise ValueError("上传文件名路径异常")
    file_path.write_bytes(raw_bytes)

    meta: dict[str, Any] = {
        "id": upload_id,
        "kind": kind,
        "name": safe_name,
        "mime_type": mime_type,
        "size": size,
        "width": width,
        "height": height,
        "is_text": is_text,
        "sha256": hashlib.sha256(raw_bytes).hexdigest()[:16],
        "sandbox_path": f"/sandbox/workspace/uploads/{upload_id}/{safe_name}",
        "created_at": time.time(),
        "bound_run_id": "",
    }
    meta_path = item_dir / _META_FILENAME
    meta_tmp = item_dir / f"{_META_FILENAME}.tmp"
    meta_tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    meta_tmp.replace(meta_path)
    return _public_attachment_meta(meta)


def load_chat_upload(sandbox_root: Path, upload_id: str) -> tuple[dict[str, Any], Path] | None:
    """Return `(meta_dict, absolute_file_path)` for a valid upload ID, or `None` if missing."""
    uid = (upload_id or "").strip()
    if not is_valid_upload_id(uid):
        return None
    root = uploads_root_for(sandbox_root)
    item_dir = (root / uid).resolve()
    if os.path.commonpath([str(root), str(item_dir)]) != str(root) or not item_dir.is_dir():
        return None
    meta_path = item_dir / _META_FILENAME
    if meta_path.is_symlink() or not meta_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(meta, dict) or str(meta.get("id") or "") != uid:
        return None
    fname = str(meta.get("name") or "").strip()
    if not fname or "/" in fname or "\\" in fname or fname == _META_FILENAME:
        return None
    raw_fpath = item_dir / fname
    if raw_fpath.is_symlink():
        return None
    fpath = raw_fpath.resolve()
    if os.path.commonpath([str(item_dir), str(fpath)]) != str(item_dir) or not fpath.is_file():
        return None
    try:
        if fpath.stat().st_size > MAX_CHAT_UPLOAD_BYTES:
            return None
    except OSError:
        return None
    return meta, fpath


def delete_unbound_chat_upload(sandbox_root: Path, upload_id: str) -> bool:
    """Delete an upload only if it has not yet been bound to a conversation run."""
    loaded = load_chat_upload(sandbox_root, upload_id)
    if loaded is None:
        return False
    meta, fpath = loaded
    if str(meta.get("bound_run_id") or "").strip():
        return False
    shutil.rmtree(fpath.parent, ignore_errors=True)
    return not fpath.parent.exists()


def purge_run_chat_uploads(sandbox_root: Path, run_id: str) -> int:
    """Remove uploaded files exclusively bound to `run_id` when that session is deleted."""
    rid = (run_id or "").strip()
    if not rid:
        return 0
    root = uploads_root_for(sandbox_root)
    removed = 0
    try:
        entries = list(root.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if not entry.is_dir() or not is_valid_upload_id(entry.name):
            continue
        meta_path = entry / _META_FILENAME
        if not meta_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(meta, dict) and str(meta.get("bound_run_id") or "").strip() == rid:
            shutil.rmtree(entry, ignore_errors=True)
            if not entry.exists():
                removed += 1
    return removed


def purge_stale_unbound_chat_uploads(sandbox_root: Path, *, max_age_sec: float = 86400.0) -> int:
    """Remove abandoned unbound upload drafts older than `max_age_sec`."""
    if max_age_sec <= 0:
        return 0
    root = uploads_root_for(sandbox_root)
    cutoff = time.time() - max_age_sec
    removed = 0
    try:
        entries = list(root.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if not entry.is_dir() or not is_valid_upload_id(entry.name):
            continue
        meta_path = entry / _META_FILENAME
        try:
            if meta_path.is_file():
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(meta, dict) and str(meta.get("bound_run_id") or "").strip():
                    continue
                created_at = float(meta.get("created_at") or 0.0) if isinstance(meta, dict) else 0.0
            else:
                created_at = entry.stat().st_mtime
        except Exception:
            continue
        if created_at and created_at < cutoff:
            shutil.rmtree(entry, ignore_errors=True)
            if not entry.exists():
                removed += 1
    return removed


def _write_upload_meta_atomic(meta_dir: Path, meta: dict[str, Any]) -> None:
    meta_path = meta_dir / _META_FILENAME
    meta_tmp = meta_dir / f"{_META_FILENAME}.tmp"
    meta_tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    meta_tmp.replace(meta_path)


def unbind_chat_attachments(
    sandbox_root: Path,
    upload_ids: list[str] | None,
    *,
    run_id: str,
) -> int:
    """Best-effort rollback: clear `bound_run_id` for uploads currently bound to `run_id`."""
    if not upload_ids or not run_id:
        return 0
    reverted = 0
    for raw_id in upload_ids:
        uid = str(raw_id or "").strip()
        if not uid or not is_valid_upload_id(uid):
            continue
        loaded = load_chat_upload(sandbox_root, uid)
        if loaded is None:
            continue
        meta, fpath = loaded
        if str(meta.get("bound_run_id") or "").strip() != run_id:
            continue
        meta["bound_run_id"] = ""
        try:
            _write_upload_meta_atomic(fpath.parent, meta)
            reverted += 1
        except OSError:
            continue
    return reverted


def bind_and_prepare_chat_attachments(
    sandbox_root: Path,
    attachment_ids: list[str] | None,
    *,
    run_id: str,
    newly_bound_out: list[str] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Two-phase validate & bind attachment IDs to `run_id`.

    Phase 1 validates every attachment's format, existence, and ownership before writing
    any `meta.json` on disk. Phase 2 persists new `bound_run_id` values and rolls back
    all newly-written bindings if any write fails midway.
    """
    if not attachment_ids:
        return [], ""
    clean_ids: list[str] = []
    seen: set[str] = set()
    for raw_id in attachment_ids[:MAX_CHAT_ATTACHMENTS_PER_MSG]:
        uid = str(raw_id or "").strip()
        if not uid:
            continue
        if not is_valid_upload_id(uid):
            raise ValueError(f"上传附件 ID 格式无效: {uid}")
        if uid not in seen:
            seen.add(uid)
            clean_ids.append(uid)
    if not clean_ids:
        return [], ""

    # Phase 1: Validate every attachment in the batch before mutating ANY metadata.
    validated: list[tuple[str, dict[str, Any], Path, bool]] = []
    for uid in clean_ids:
        loaded = load_chat_upload(sandbox_root, uid)
        if loaded is None:
            raise ValueError(f"上传附件不存在或已失效: {uid}")
        meta, fpath = loaded
        bound = str(meta.get("bound_run_id") or "").strip()
        if bound and bound != run_id:
            raise ValueError(f"附件 {meta.get('name') or uid} 已绑定其他会话，无法跨会话引用")
        validated.append((uid, meta, fpath, not bound and bool(run_id)))

    # Build context lines before persisting bindings so file-read errors never leave partial binds.
    public_list: list[dict[str, Any]] = []
    context_lines: list[str] = []
    total_text_chars = 0
    for uid, meta, fpath, needs_bind in validated:
        effective_meta = {**meta, "bound_run_id": run_id} if needs_bind else meta
        pub = _public_attachment_meta(effective_meta)
        public_list.append(pub)
        sb_path = pub["sandbox_path"]
        if pub["kind"] == "image":
            dims = f" ({pub.get('width', 0)}x{pub.get('height', 0)})" if pub.get("width") and pub.get("height") else ""
            context_lines.append(
                f"- [图片] {pub['name']}{dims} · {pub['mime_type']} · {pub['size']} bytes · 沙盒路径: `{sb_path}`"
            )
        else:
            context_lines.append(
                f"- [文件] {pub['name']} · {pub['mime_type']} · {pub['size']} bytes · 沙盒路径: `{sb_path}`"
            )
            if pub["is_text"] and total_text_chars < MAX_INLINE_TEXT_CHARS_TOTAL:
                raw_text = ""
                truncated = False
                try:
                    budget = min(MAX_INLINE_TEXT_CHARS_PER_FILE, MAX_INLINE_TEXT_CHARS_TOTAL - total_text_chars)
                    max_read_bytes = min(MAX_INLINE_TEXT_FILE_BYTES, budget * 4 + 64)
                    with fpath.open("rb") as fh:
                        chunk = fh.read(max_read_bytes + 1)
                    if b"\x00" not in chunk[:8192]:
                        if len(chunk) > max_read_bytes:
                            chunk = chunk[:max_read_bytes]
                            truncated = True
                        decoded = chunk.decode("utf-8", errors="replace")
                        if len(decoded) > budget:
                            raw_text = decoded[:budget]
                            truncated = True
                        else:
                            raw_text = decoded
                except OSError:
                    raw_text = ""
                if raw_text:
                    total_text_chars += len(raw_text)
                    suffix = "\n...(内容已截断，完整内容请通过 sandbox_fs 或 sandbox_run_python 读取上述沙盒路径)" if truncated else ""
                    context_lines.append(f"  <UPLOADED_FILE_CONTENT name=\"{pub['name']}\">\n{raw_text}{suffix}\n  </UPLOADED_FILE_CONTENT>")

    # Phase 2: Commit bindings atomically; roll back partial writes on error.
    bound_now: list[tuple[str, dict[str, Any], Path]] = []
    try:
        for uid, meta, fpath, needs_bind in validated:
            if not needs_bind:
                continue
            meta["bound_run_id"] = run_id
            _write_upload_meta_atomic(fpath.parent, meta)
            bound_now.append((uid, meta, fpath))
    except BaseException:
        for _uid, meta, fpath in reversed(bound_now):
            meta["bound_run_id"] = ""
            try:
                _write_upload_meta_atomic(fpath.parent, meta)
            except OSError:
                pass
        raise

    if newly_bound_out is not None and bound_now:
        newly_bound_out.extend(uid for uid, _meta, _fpath in bound_now)

    block = (
        "\n\n[用户上传附件] 以下文件/图片由用户本次上传，已同步保存在沙盒工作空间中（可直接用 sandbox_fs / sandbox_run_python 读取，图片同时作为视觉输入提供）：\n"
        + "\n".join(context_lines)
    )
    return public_list, block


def load_image_attachment_b64(
    sandbox_root: Path,
    upload_id: str,
    *,
    max_bytes: int = MAX_CHAT_IMAGE_BYTES,
) -> tuple[str, str] | None:
    """Return `(mime_type, base64_data)` for an uploaded raster image if present and within size budget."""
    loaded = load_chat_upload(sandbox_root, upload_id)
    if loaded is None:
        return None
    meta, fpath = loaded
    if meta.get("kind") != "image":
        return None
    mime = str(meta.get("mime_type") or "")
    if mime not in _RASTER_IMAGE_MIMES:
        return None
    try:
        if fpath.stat().st_size > max_bytes:
            return None
        raw = fpath.read_bytes()
    except OSError:
        return None
    if not raw or len(raw) > max_bytes:
        return None
    detected = detect_raster_image(raw)
    if detected is None:
        return None
    return detected[0], base64.b64encode(raw).decode("ascii")
