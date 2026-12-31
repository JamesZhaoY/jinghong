"""Source script, revision, execution and global-search persistence mixin."""

from __future__ import annotations

import base64
import io
import json
import posixpath
import sqlite3
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any
from .document_parser import normalize_document_site
from .source_params import (
    MAX_SOURCE_CODE_BYTES,
    infer_language_from_filename,
    inspect_source_parameters,
    normalize_source_filename,
    validate_source_fields,
)

_MAX_SOURCE_IMPORT_FILES = 100
_MAX_SOURCE_ZIP_RAW_BYTES = 8 * 1024 * 1024
_MAX_SOURCE_ZIP_UNCOMPRESSED_BYTES = 16 * 1024 * 1024
_ZIP_SKIP_DIR_PARTS = frozenset(
    {"__macosx", ".git", ".svn", ".hg", "node_modules", ".venv", "venv", "__pycache__", ".idea", ".vscode"}
)
_IMPORT_ALLOWED_EXTS = frozenset(
    {
        ".py", ".sh", ".bash", ".zsh", ".js", ".mjs", ".cjs", ".jsx",
        ".ts", ".mts", ".cts", ".tsx", ".json", ".yaml", ".yml", ".toml",
        ".txt", ".md", ".sql", ".rb", ".go", ".rs", ".php", ".lua",
    }
)


class SourcesMixin:
    def _row_to_source_script(self, row: sqlite3.Row, *, include_code: bool = True) -> dict[str, Any]:
        lang = str(row["language"] or "python")
        keys = set(row.keys())
        if include_code:
            code_str = str(row["code"] or "")
            schema = inspect_source_parameters(code_str, language=lang)
            code_lines = len(code_str.splitlines())
            code_bytes = len(code_str.encode("utf-8"))
            params_count = len(schema.get("params") or [])
            executable = bool(schema.get("executable"))
            runtime_hints = schema.get("runtime_hints") or {}
        else:
            code_str = ""
            schema = None
            code_lines = int(row["code_lines"] or 0) if "code_lines" in keys else 0
            code_bytes = int(row["code_bytes"] or 0) if "code_bytes" in keys else 0
            params_count = int(row["params_count"] or 0) if "params_count" in keys else 0
            executable = lang in ("python", "bash")
            runtime_hints = self._json_load(row["runtime_hints_json"], {}) if "runtime_hints_json" in keys else {}
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "site": str(row["site"] or ""),
            "title": str(row["title"] or ""),
            "filename": str(row["filename"] or "script.py"),
            "language": lang,
            "description": str(row["description"] or ""),
            "tags": self._json_load(row["tags_json"], []),
            "default_use_proxy": bool(row["default_use_proxy"]),
            "default_proxy_region": str(row["default_proxy_region"] or "any"),
            "default_use_mail": bool(row["default_use_mail"]),
            "default_mail_provider": str(row["default_mail_provider"] or "any"),
            "default_mail_domain": str(row["default_mail_domain"] or ""),
            "version": int(row["version"] or 1),
            "source_run_id": str(row["source_run_id"] or ""),
            "schedule_enabled": bool(row["schedule_enabled"]) if "schedule_enabled" in keys else False,
            "schedule_interval_min": int(row["schedule_interval_min"] or 0) if "schedule_interval_min" in keys else 0,
            "last_scheduled_at": float(row["last_scheduled_at"] or 0.0) if "last_scheduled_at" in keys else 0.0,
            "next_run_at": float(row["next_run_at"] or 0.0) if "next_run_at" in keys else 0.0,
            "last_run_at": float(row["last_run_at"] or 0.0),
            "last_run_status": str(row["last_run_status"] or ""),
            "created_at": float(row["created_at"] or 0.0),
            "updated_at": float(row["updated_at"] or 0.0),
            "code_lines": code_lines,
            "code_bytes": code_bytes,
            "params_count": params_count,
            "executable": executable,
            "runtime_hints": runtime_hints,
        }
        if include_code:
            item["schedule_params"] = (
                self._decode_schedule_params(row["schedule_params_json"])
                if "schedule_params_json" in keys
                else {}
            )
            if schema is not None:
                item["code"] = code_str
                item["params_schema"] = schema
        return item

    def _decode_schedule_params(self, raw_stored: Any) -> dict[str, Any]:
        raw_str = str(raw_stored or "").strip()
        if not raw_str or raw_str == "{}":
            return {}
        plain, _, unreadable = self._inspect_encrypted_field(raw_str)
        if unreadable or not plain:
            return {}
        parsed = self._json_load(plain, {})
        return parsed if isinstance(parsed, dict) else {}

    def _insert_source_script_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        site: str = "",
        title: str,
        filename: str = "",
        language: str = "python",
        description: str = "",
        code: str = "",
        tags: list[str] | None = None,
        default_use_proxy: bool = True,
        default_proxy_region: str = "any",
        default_use_mail: bool = True,
        default_mail_provider: str = "any",
        default_mail_domain: str = "",
        source_run_id: str = "",
        now: float | None = None,
        source_id: str = "",
        version: int = 1,
        schedule_enabled: bool = False,
        schedule_interval_min: int = 0,
        schedule_params: dict[str, Any] | None = None,
        last_scheduled_at: float = 0.0,
        next_run_at: float = 0.0,
        last_run_at: float = 0.0,
        last_run_status: str = "",
        created_at: float | None = None,
        updated_at: float | None = None,
    ) -> tuple[str, str]:
        raw_site = (site or "").strip()
        site_val = (normalize_document_site(raw_site) or raw_site[:120]) if raw_site else ""
        title_val = (title or "").strip()
        lang_val = infer_language_from_filename(filename, explicit=language)
        fname_val = normalize_source_filename(filename, language=lang_val, title=title_val)
        desc_val = (description or "").strip()
        code_val = code or ""
        clean_tags = self._normalize_tags(tags)
        errors = validate_source_fields(
            title=title_val,
            filename=fname_val,
            language=lang_val,
            description=desc_val,
            code=code_val,
            tags=clean_tags,
        )
        if errors:
            raise ValueError("；".join(errors))
        resolved_id = (source_id or "").strip() or f"src_{uuid.uuid4().hex[:12]}"
        ts = time.time() if now is None else now
        created_ts = ts if created_at is None else float(created_at)
        updated_ts = ts if updated_at is None else float(updated_at)
        ver_val = max(1, int(version or 1))
        sched_enabled_val = bool(schedule_enabled)
        sched_interval_val = self._clean_nonneg_int(schedule_interval_min, cap=43200)
        if sched_enabled_val and sched_interval_val < 5:
            sched_interval_val = 60
        sched_params_dict = dict(schedule_params) if isinstance(schedule_params, dict) else {}
        sched_params_raw = json.dumps(sched_params_dict, ensure_ascii=False)
        if len(sched_params_raw.encode("utf-8")) > 65536:
            raise ValueError("定时调度参数体积超出上限（最大 64KB）")
        stored_sched_params = self.encrypt_secret(sched_params_raw) if sched_params_dict else "{}"
        if not sched_enabled_val or sched_interval_val <= 0:
            resolved_next_run = 0.0
        elif next_run_at and float(next_run_at) > 0:
            resolved_next_run = float(next_run_at)
        else:
            resolved_next_run = ts + sched_interval_val * 60.0
        schema = inspect_source_parameters(code_val, language=lang_val)
        conn.execute(
            """
            INSERT INTO source_scripts (
                id, site, title, filename, language, description, code, tags_json,
                default_use_proxy, default_proxy_region, default_use_mail,
                default_mail_provider, default_mail_domain,
                code_lines, code_bytes, params_count, runtime_hints_json,
                schedule_enabled, schedule_interval_min, schedule_params_json,
                last_scheduled_at, next_run_at,
                version, source_run_id, last_run_at, last_run_status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                resolved_id,
                site_val,
                title_val,
                fname_val,
                lang_val,
                desc_val,
                code_val,
                json.dumps(clean_tags, ensure_ascii=False),
                1 if default_use_proxy else 0,
                (default_proxy_region or "any").strip().lower() or "any",
                1 if default_use_mail else 0,
                (default_mail_provider or "any").strip().lower() or "any",
                (default_mail_domain or "").strip().lower(),
                len(code_val.splitlines()),
                len(code_val.encode("utf-8")),
                len(schema.get("params") or []),
                json.dumps(schema.get("runtime_hints") or {}, ensure_ascii=False),
                1 if sched_enabled_val else 0,
                sched_interval_val,
                stored_sched_params,
                max(0.0, float(last_scheduled_at or 0.0)),
                resolved_next_run,
                ver_val,
                (source_run_id or "").strip(),
                max(0.0, float(last_run_at or 0.0)),
                str(last_run_status or "")[:40],
                created_ts,
                updated_ts,
            ),
        )
        return resolved_id, site_val

    def create_source_script(
        self,
        *,
        site: str = "",
        title: str,
        filename: str = "",
        language: str = "python",
        description: str = "",
        code: str = "",
        tags: list[str] | None = None,
        default_use_proxy: bool = True,
        default_proxy_region: str = "any",
        default_use_mail: bool = True,
        default_mail_provider: str = "any",
        default_mail_domain: str = "",
        source_run_id: str = "",
    ) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            src_id, site_val = self._insert_source_script_in_conn(
                conn,
                site=site,
                title=title,
                filename=filename,
                language=language,
                description=description,
                code=code,
                tags=tags,
                default_use_proxy=default_use_proxy,
                default_proxy_region=default_proxy_region,
                default_use_mail=default_use_mail,
                default_mail_provider=default_mail_provider,
                default_mail_domain=default_mail_domain,
                source_run_id=source_run_id,
            )
            self._insert_audit_in_conn(conn, "source", "create", {"source_id": src_id, "site": site_val})
        created = self.get_source_script(src_id)
        assert created is not None
        return created

    @staticmethod
    def _unpack_json_source_bundle(text: str) -> list[dict[str, Any]] | None:
        """If `text` is a JSON source-export bundle (`{"sources": [...]}` or `[{"code": ...}]`), return its items."""
        stripped = (text or "").lstrip()
        if not stripped.startswith(("{", "[")):
            return None
        try:
            parsed = json.loads(stripped)
        except Exception:
            return None
        raw_list: Any = None
        if isinstance(parsed, dict) and isinstance(parsed.get("sources"), list):
            raw_list = parsed["sources"]
        elif isinstance(parsed, list) and parsed and all(
            isinstance(x, dict) and isinstance(x.get("code"), str) and (x.get("title") or x.get("filename"))
            for x in parsed
        ):
            raw_list = parsed
        if not isinstance(raw_list, list):
            return None
        out: list[dict[str, Any]] = []
        for entry in raw_list:
            if isinstance(entry, dict) and isinstance(entry.get("code"), str):
                out.append(entry)
        return out if out else None

    @classmethod
    def _extract_source_items_from_zip(cls, zip_b64: str) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        """Safely extract UTF-8 code files (or JSON source bundles) from a base64 `.zip` archive."""
        raw_b64 = str(zip_b64 or "").strip()
        if raw_b64.startswith("data:") and "," in raw_b64:
            raw_b64 = raw_b64.split(",", 1)[1]
        try:
            archive_bytes = base64.b64decode(raw_b64, validate=True)
        except Exception as exc:
            raise ValueError("ZIP 压缩包 base64 解码失败") from exc
        if len(archive_bytes) > _MAX_SOURCE_ZIP_RAW_BYTES:
            raise ValueError("ZIP 压缩包体积超出 8MB 上限")

        extracted: list[dict[str, Any]] = []
        warnings_list: list[dict[str, str]] = []
        total_uncompressed = 0
        try:
            zf_ctx = zipfile.ZipFile(io.BytesIO(archive_bytes), "r")
        except zipfile.BadZipFile as exc:
            raise ValueError("无效的 ZIP 压缩包文件") from exc

        with zf_ctx as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                # Reject Unix symlinks inside zip archives.
                if (info.external_attr >> 16) & 0o170000 == 0o120000:
                    warnings_list.append({"filename": info.filename, "error": "已跳过符号链接"})
                    continue
                raw_name = info.filename.replace("\\", "/")
                norm_path = posixpath.normpath(raw_name).lstrip("/")
                parts = [p for p in norm_path.split("/") if p and p != "."]
                if not parts or any(p == ".." for p in parts):
                    warnings_list.append({"filename": info.filename, "error": "已跳过非法路径"})
                    continue
                if any(p.lower() in _ZIP_SKIP_DIR_PARTS for p in parts[:-1]):
                    continue
                base_name = parts[-1]
                if base_name.startswith(".") or base_name.startswith("._"):
                    continue
                ext = Path(base_name).suffix.lower()
                if ext not in _IMPORT_ALLOWED_EXTS:
                    warnings_list.append({"filename": base_name, "error": f"不支持的文件类型：{ext or '无后缀'}"})
                    continue
                if info.file_size > MAX_SOURCE_CODE_BYTES:
                    warnings_list.append({"filename": base_name, "error": "单文件体积超出 512KB 上限"})
                    continue
                total_uncompressed += int(info.file_size or 0)
                if total_uncompressed > _MAX_SOURCE_ZIP_UNCOMPRESSED_BYTES:
                    raise ValueError("ZIP 解压后总体积超出 16MB 上限")
                data = zf.read(info)
                if len(data) > MAX_SOURCE_CODE_BYTES:
                    warnings_list.append({"filename": base_name, "error": "单文件体积超出 512KB 上限"})
                    continue
                if b"\x00" in data:
                    warnings_list.append({"filename": base_name, "error": "已跳过二进制文件"})
                    continue
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    try:
                        text = data.decode("utf-8-sig")
                    except UnicodeDecodeError:
                        warnings_list.append({"filename": base_name, "error": "非 UTF-8 文本文件，已跳过"})
                        continue
                if ext == ".json":
                    bundled = cls._unpack_json_source_bundle(text)
                    if bundled:
                        for b_item in bundled:
                            if len(extracted) >= _MAX_SOURCE_IMPORT_FILES:
                                break
                            extracted.append(b_item)
                        continue
                if len(extracted) >= _MAX_SOURCE_IMPORT_FILES:
                    warnings_list.append({"filename": base_name, "error": f"单次最多导入 {_MAX_SOURCE_IMPORT_FILES} 个文件"})
                    break
                extracted.append({"filename": base_name, "code": text})
        return extracted, warnings_list

    def import_source_scripts(
        self,
        *,
        items: list[dict[str, Any]] | None = None,
        zip_b64: str = "",
        default_site: str = "",
        default_tags: list[str] | None = None,
        default_use_proxy: bool = True,
        default_use_mail: bool = True,
        conflict_mode: str = "rename",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Batch-import source scripts from uploaded files, JSON bundles, or a `.zip` archive."""
        mode = str(conflict_mode or "rename").strip().lower()
        if mode not in ("rename", "overwrite", "skip"):
            raise ValueError("conflict_mode 仅支持 rename / overwrite / skip")

        candidates: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []

        for raw_item in items or []:
            if not isinstance(raw_item, dict):
                continue
            raw_fname = str(raw_item.get("filename") or "").strip()
            raw_code = str(raw_item.get("code") or "")
            if raw_fname.lower().endswith(".json") and not str(raw_item.get("title") or "").strip():
                bundled = self._unpack_json_source_bundle(raw_code)
                if bundled:
                    for b in bundled:
                        if len(candidates) >= _MAX_SOURCE_IMPORT_FILES:
                            errors.append({"filename": str(b.get("filename") or raw_fname), "error": f"单次最多导入 {_MAX_SOURCE_IMPORT_FILES} 个文件"})
                            break
                        candidates.append(b)
                    continue
            if len(candidates) >= _MAX_SOURCE_IMPORT_FILES:
                errors.append({"filename": raw_fname or "script", "error": f"单次最多导入 {_MAX_SOURCE_IMPORT_FILES} 个文件"})
                break
            candidates.append(raw_item)

        if str(zip_b64 or "").strip():
            zip_items, zip_errs = self._extract_source_items_from_zip(zip_b64)
            errors.extend(zip_errs)
            for zi in zip_items:
                if len(candidates) >= _MAX_SOURCE_IMPORT_FILES:
                    errors.append({"filename": str(zi.get("filename") or "script"), "error": f"单次最多导入 {_MAX_SOURCE_IMPORT_FILES} 个文件"})
                    break
                candidates.append(zi)

        if not candidates and not errors:
            raise ValueError("请至少提供一个可导入的源码文件、JSON 或 ZIP 压缩包")

        raw_def_site = (default_site or "").strip()
        norm_def_site = (normalize_document_site(raw_def_site) or raw_def_site[:120]) if raw_def_site else ""
        norm_def_tags = self._normalize_tags(default_tags)

        # Snapshot existing `(site_lower, filename_lower) -> id` for conflict resolution.
        existing_map: dict[tuple[str, str], str] = {}
        with self._lock, self._connect() as conn:
            for r in conn.execute("SELECT id, site, filename FROM source_scripts").fetchall():
                existing_map[(str(r["site"] or "").strip().lower(), str(r["filename"] or "").strip().lower())] = str(r["id"])

        used_keys = set(existing_map.keys())
        preview: list[dict[str, Any]] = []
        created: list[dict[str, Any]] = []
        updated: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []

        def _make_unique_filename(site_low: str, fname: str) -> str:
            stem = Path(fname).stem or "script"
            suffix = Path(fname).suffix
            for n in range(2, 500):
                cand = f"{stem}_{n}{suffix}"
                if (site_low, cand.lower()) not in used_keys:
                    return cand
            return f"{stem}_{uuid.uuid4().hex[:6]}{suffix}"

        for raw in candidates:
            raw_site = str(raw.get("site") or "").strip()
            eff_site = (normalize_document_site(raw_site) or raw_site[:120]) if raw_site else norm_def_site
            raw_fname = str(raw.get("filename") or "").strip()
            raw_title = str(raw.get("title") or "").strip()
            if not raw_title:
                raw_title = Path(raw_fname).stem if raw_fname else "imported_script"
            explicit_lang = str(raw.get("language") or "").strip().lower()
            lang_val = infer_language_from_filename(raw_fname, explicit=explicit_lang)
            fname_val = normalize_source_filename(raw_fname, language=lang_val, title=raw_title)
            desc_val = str(raw.get("description") or "").strip()
            code_val = str(raw.get("code") or "")
            item_tags = self._normalize_tags([*(norm_def_tags or []), *(raw.get("tags") or [])])
            use_proxy = default_use_proxy if raw.get("default_use_proxy") is None else bool(raw.get("default_use_proxy"))
            use_mail = default_use_mail if raw.get("default_use_mail") is None else bool(raw.get("default_use_mail"))
            proxy_region = str(raw.get("default_proxy_region") or "any").strip().lower() or "any"
            mail_provider = str(raw.get("default_mail_provider") or "any").strip().lower() or "any"
            mail_domain = str(raw.get("default_mail_domain") or "").strip().lower()

            v_errs = validate_source_fields(
                title=raw_title,
                filename=fname_val,
                language=lang_val,
                description=desc_val,
                code=code_val,
                tags=item_tags,
            )
            if v_errs:
                msg = "；".join(v_errs)
                errors.append({"filename": fname_val or raw_fname or raw_title, "error": msg})
                preview.append(
                    {
                        "title": raw_title,
                        "filename": fname_val or raw_fname,
                        "language": lang_val,
                        "site": eff_site,
                        "code_lines": len(code_val.splitlines()),
                        "code_bytes": len(code_val.encode("utf-8")),
                        "params_count": 0,
                        "conflict": False,
                        "existing_id": "",
                        "action": "error",
                        "error": msg,
                    }
                )
                continue

            key = (eff_site.lower(), fname_val.lower())
            existing_id = existing_map.get(key, "")
            has_conflict = bool(existing_id) or (key in used_keys)
            final_fname = fname_val
            action = "create"
            if has_conflict:
                if mode == "skip":
                    action = "skip"
                elif mode == "overwrite" and existing_id:
                    action = "overwrite"
                else:
                    final_fname = _make_unique_filename(eff_site.lower(), fname_val)
                    action = "rename"

            schema = inspect_source_parameters(code_val, language=lang_val)
            preview_row = {
                "title": raw_title,
                "filename": final_fname,
                "original_filename": fname_val,
                "language": lang_val,
                "site": eff_site,
                "description": desc_val,
                "tags": item_tags,
                "code_lines": len(code_val.splitlines()),
                "code_bytes": len(code_val.encode("utf-8")),
                "params_count": len(schema.get("params") or []),
                "conflict": has_conflict,
                "existing_id": existing_id,
                "action": action,
                "error": "",
            }
            preview.append(preview_row)

            if dry_run:
                if action in ("create", "rename"):
                    used_keys.add((eff_site.lower(), final_fname.lower()))
                continue

            if action == "skip":
                skipped.append({"filename": fname_val, "site": eff_site, "existing_id": existing_id, "reason": "exists"})
                continue

            if action == "overwrite" and existing_id:
                upd = self.update_source_script(
                    existing_id,
                    {
                        "site": eff_site,
                        "title": raw_title,
                        "filename": fname_val,
                        "language": lang_val,
                        "description": desc_val,
                        "code": code_val,
                        "tags": item_tags,
                        "default_use_proxy": use_proxy,
                        "default_proxy_region": proxy_region,
                        "default_use_mail": use_mail,
                        "default_mail_provider": mail_provider,
                        "default_mail_domain": mail_domain,
                    },
                )
                if upd:
                    updated.append(upd)
                continue

            try:
                rec = self.create_source_script(
                    site=eff_site,
                    title=raw_title,
                    filename=final_fname,
                    language=lang_val,
                    description=desc_val,
                    code=code_val,
                    tags=item_tags,
                    default_use_proxy=use_proxy,
                    default_proxy_region=proxy_region,
                    default_use_mail=use_mail,
                    default_mail_provider=mail_provider,
                    default_mail_domain=mail_domain,
                )
                created.append(rec)
                used_keys.add((eff_site.lower(), final_fname.lower()))
                existing_map[(eff_site.lower(), final_fname.lower())] = str(rec["id"])
            except ValueError as exc:
                errors.append({"filename": final_fname, "error": str(exc)})

        if not dry_run and (created or updated):
            self.log_audit(
                "source",
                "import",
                {
                    "created": len(created),
                    "updated": len(updated),
                    "skipped": len(skipped),
                    "errors": len(errors),
                    "conflict_mode": mode,
                },
            )

        return {
            "ok": True,
            "dry_run": bool(dry_run),
            "created_count": len(created),
            "updated_count": len(updated),
            "skipped_count": len(skipped),
            "error_count": len(errors),
            "created": created,
            "updated": updated,
            "skipped": skipped,
            "errors": errors,
            "preview": preview,
        }

    def get_source_script(self, source_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM source_scripts WHERE id = ?", (source_id,)).fetchone()
        if not row:
            return None
        return self._row_to_source_script(row, include_code=True)

    def list_source_scripts(self, *, site: str = "", query: str = "", language: str = "") -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if (site or "").strip():
            raw_site = site.strip()
            if raw_site in ("通用", "general"):
                clauses.append("(TRIM(site) = '' OR LOWER(site) IN ('通用', 'general'))")
            else:
                norm = normalize_document_site(raw_site) or raw_site
                clauses.append("LOWER(site) = LOWER(?)")
                params.append(norm)
        if (language or "").strip():
            clauses.append("LOWER(language) = LOWER(?)")
            params.append(language.strip())
        if (query or "").strip():
            like = f"%{query.strip()}%"
            clauses.append("(title LIKE ? OR filename LIKE ? OR site LIKE ? OR description LIKE ? OR tags_json LIKE ?)")
            params.extend([like, like, like, like, like])
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, site, title, filename, language, description, tags_json,
                       default_use_proxy, default_proxy_region, default_use_mail,
                       default_mail_provider, default_mail_domain,
                       code_lines, code_bytes, params_count, runtime_hints_json,
                       schedule_enabled, schedule_interval_min,
                       last_scheduled_at, next_run_at,
                       version, source_run_id, last_run_at, last_run_status, created_at, updated_at
                FROM source_scripts
                {where_sql}
                ORDER BY updated_at DESC, created_at DESC
                """,
                params,
            ).fetchall()
        return [self._row_to_source_script(r, include_code=False) for r in rows]

    def list_source_sites(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT COALESCE(NULLIF(TRIM(site), ''), '通用') AS site, COUNT(*) AS count
                FROM source_scripts
                GROUP BY COALESCE(NULLIF(TRIM(site), ''), '通用')
                ORDER BY count DESC, site ASC
                """
            ).fetchall()
        return [{"site": str(r["site"]), "count": int(r["count"])} for r in rows]

    def update_source_script(self, source_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM source_scripts WHERE id = ?", (source_id,)).fetchone()
            if not row:
                return None
            raw_site = (
                str(patch["site"]).strip()
                if patch.get("site") is not None
                else str(row["site"] or "").strip()
            )
            next_site = (normalize_document_site(raw_site) or raw_site[:120]) if raw_site else ""
            next_title = (
                str(patch["title"]).strip()
                if patch.get("title") is not None
                else str(row["title"])
            )
            raw_lang = (
                str(patch["language"]).strip()
                if patch.get("language") is not None
                else str(row["language"] or "python")
            )
            raw_fname = (
                str(patch["filename"]).strip()
                if patch.get("filename") is not None
                else str(row["filename"] or "")
            )
            next_lang = infer_language_from_filename(raw_fname, explicit=raw_lang)
            next_fname = normalize_source_filename(raw_fname, language=next_lang, title=next_title)
            next_desc = (
                str(patch["description"]).strip()
                if patch.get("description") is not None
                else str(row["description"] or "")
            )
            next_code = (
                str(patch["code"])
                if patch.get("code") is not None
                else str(row["code"] or "")
            )
            next_tags = (
                self._normalize_tags(patch.get("tags"))
                if patch.get("tags") is not None
                else self._json_load(row["tags_json"], [])
            )
            errors = validate_source_fields(
                title=next_title,
                filename=next_fname,
                language=next_lang,
                description=next_desc,
                code=next_code,
                tags=next_tags,
            )
            if errors:
                raise ValueError("；".join(errors))
            next_use_proxy = (
                bool(patch["default_use_proxy"])
                if patch.get("default_use_proxy") is not None
                else bool(row["default_use_proxy"])
            )
            next_proxy_region = (
                str(patch["default_proxy_region"] or "any").strip().lower() or "any"
                if patch.get("default_proxy_region") is not None
                else str(row["default_proxy_region"] or "any").strip().lower() or "any"
            )
            next_use_mail = (
                bool(patch["default_use_mail"])
                if patch.get("default_use_mail") is not None
                else bool(row["default_use_mail"])
            )
            next_mail_provider = (
                str(patch["default_mail_provider"] or "any").strip().lower() or "any"
                if patch.get("default_mail_provider") is not None
                else str(row["default_mail_provider"] or "any").strip().lower() or "any"
            )
            next_mail_domain = (
                str(patch["default_mail_domain"] or "").strip().lower()
                if patch.get("default_mail_domain") is not None
                else str(row["default_mail_domain"] or "").strip().lower()
            )
            row_keys = set(row.keys())
            old_sched_enabled = bool(row["schedule_enabled"]) if "schedule_enabled" in row_keys else False
            old_sched_interval = int(row["schedule_interval_min"] or 0) if "schedule_interval_min" in row_keys else 0
            old_sched_params = self._decode_schedule_params(row["schedule_params_json"]) if "schedule_params_json" in row_keys else {}
            old_next_run = float(row["next_run_at"] or 0.0) if "next_run_at" in row_keys else 0.0

            next_sched_enabled = (
                bool(patch["schedule_enabled"])
                if patch.get("schedule_enabled") is not None
                else old_sched_enabled
            )
            next_sched_interval = (
                self._clean_nonneg_int(patch["schedule_interval_min"], cap=43200)
                if patch.get("schedule_interval_min") is not None
                else old_sched_interval
            )
            if next_sched_enabled and next_sched_interval < 5:
                next_sched_interval = 60
            raw_sched_params = patch.get("schedule_params")
            next_sched_params = (
                dict(raw_sched_params)
                if isinstance(raw_sched_params, dict)
                else (old_sched_params if isinstance(old_sched_params, dict) else {})
            )
            sched_params_raw_json = json.dumps(next_sched_params, ensure_ascii=False)
            if len(sched_params_raw_json.encode("utf-8")) > 65536:
                raise ValueError("定时调度参数体积超出上限（最大 64KB）")
            stored_sched_params = self.encrypt_secret(sched_params_raw_json) if next_sched_params else "{}"
            now = time.time()
            if not next_sched_enabled or next_sched_interval <= 0:
                next_run_at = 0.0
            elif not old_sched_enabled or next_sched_interval != old_sched_interval or old_next_run <= 0.0:
                next_run_at = now + next_sched_interval * 60.0
            else:
                next_run_at = old_next_run

            code_changed = next_code != str(row["code"] or "")
            if code_changed:
                self._snapshot_source_revision_in_conn(conn, row, reason=str(patch.get("_revision_reason") or "edit"), now=now)
            next_version = int(row["version"] or 1) + (1 if code_changed else 0)
            next_schema = inspect_source_parameters(next_code, language=next_lang)
            conn.execute(
                """
                UPDATE source_scripts
                SET site = ?, title = ?, filename = ?, language = ?, description = ?, code = ?, tags_json = ?,
                    default_use_proxy = ?, default_proxy_region = ?, default_use_mail = ?,
                    default_mail_provider = ?, default_mail_domain = ?,
                    schedule_enabled = ?, schedule_interval_min = ?, schedule_params_json = ?, next_run_at = ?,
                    code_lines = ?, code_bytes = ?, params_count = ?, runtime_hints_json = ?,
                    version = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    next_site,
                    next_title,
                    next_fname,
                    next_lang,
                    next_desc,
                    next_code,
                    json.dumps(next_tags, ensure_ascii=False),
                    1 if next_use_proxy else 0,
                    next_proxy_region,
                    1 if next_use_mail else 0,
                    next_mail_provider,
                    next_mail_domain,
                    1 if next_sched_enabled else 0,
                    next_sched_interval,
                    stored_sched_params,
                    next_run_at,
                    len(next_code.splitlines()),
                    len(next_code.encode("utf-8")),
                    len(next_schema.get("params") or []),
                    json.dumps(next_schema.get("runtime_hints") or {}, ensure_ascii=False),
                    next_version,
                    now,
                    source_id,
                ),
            )
            self._insert_audit_in_conn(conn, "source", "update", {"source_id": source_id, "version": next_version}, ts=now)
        return self.get_source_script(source_id)

    def _snapshot_source_revision_in_conn(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        reason: str = "edit",
        now: float | None = None,
    ) -> str:
        rev_id = f"srev_{uuid.uuid4().hex[:12]}"
        ts = time.time() if now is None else now
        conn.execute(
            """
            INSERT INTO source_revisions (
                id, source_id, version, title, filename, language, description, code, tags_json, reason, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rev_id,
                str(row["id"]),
                int(row["version"] or 1),
                str(row["title"] or ""),
                str(row["filename"] or "script.py"),
                str(row["language"] or "python"),
                str(row["description"] or ""),
                str(row["code"] or ""),
                str(row["tags_json"] or "[]"),
                (reason or "edit")[:40],
                ts,
            ),
        )
        conn.execute(
            """
            DELETE FROM source_revisions
            WHERE source_id = ? AND id NOT IN (
                SELECT id FROM source_revisions
                WHERE source_id = ?
                ORDER BY version DESC, created_at DESC
                LIMIT 25
            )
            """,
            (str(row["id"]), str(row["id"])),
        )
        return rev_id

    def list_source_revisions(self, source_id: str, *, limit: int = 25) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit or 25), 50))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, source_id, version, title, filename, language, description,
                       LENGTH(code) AS code_chars, reason, created_at
                FROM source_revisions
                WHERE source_id = ?
                ORDER BY version DESC, created_at DESC
                LIMIT ?
                """,
                (source_id, capped),
            ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "source_id": str(r["source_id"]),
                "version": int(r["version"] or 1),
                "title": str(r["title"] or ""),
                "filename": str(r["filename"] or ""),
                "language": str(r["language"] or "python"),
                "description": str(r["description"] or ""),
                "code_chars": int(r["code_chars"] or 0),
                "reason": str(r["reason"] or "edit"),
                "created_at": float(r["created_at"] or 0.0),
            }
            for r in rows
        ]

    def get_source_revision(self, source_id: str, rev_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM source_revisions WHERE source_id = ? AND id = ?",
                (source_id, rev_id),
            ).fetchone()
        if not row:
            return None
        return {
            "id": str(row["id"]),
            "source_id": str(row["source_id"]),
            "version": int(row["version"] or 1),
            "title": str(row["title"] or ""),
            "filename": str(row["filename"] or ""),
            "language": str(row["language"] or "python"),
            "description": str(row["description"] or ""),
            "code": str(row["code"] or ""),
            "tags": self._json_load(row["tags_json"], []),
            "reason": str(row["reason"] or "edit"),
            "created_at": float(row["created_at"] or 0.0),
        }

    def restore_source_revision(self, source_id: str, rev_id: str) -> dict[str, Any] | None:
        rev = self.get_source_revision(source_id, rev_id)
        if not rev:
            return None
        return self.update_source_script(
            source_id,
            {
                "title": rev["title"],
                "filename": rev["filename"],
                "language": rev["language"],
                "description": rev["description"],
                "code": rev["code"],
                "tags": rev["tags"],
                "_revision_reason": f"rollback_v{rev['version']}",
            },
        )

    def claim_due_scheduled_sources(self, *, now: float | None = None) -> list[dict[str, Any]]:
        """Atomically advance `next_run_at` for due scheduled scripts and return their full specs."""
        ts = time.time() if now is None else now
        claimed_ids: list[str] = []
        with self._lock, self._connect(immediate=True) as conn:
            rows = conn.execute(
                """
                SELECT id, schedule_interval_min
                FROM source_scripts
                WHERE schedule_enabled = 1
                  AND schedule_interval_min >= 5
                  AND next_run_at > 0
                  AND next_run_at <= ?
                  AND language IN ('python', 'bash')
                ORDER BY next_run_at ASC
                LIMIT 10
                """,
                (ts,),
            ).fetchall()
            for r in rows:
                sid = str(r["id"])
                interval_sec = max(300.0, float(int(r["schedule_interval_min"] or 60) * 60))
                conn.execute(
                    "UPDATE source_scripts SET last_scheduled_at = ?, next_run_at = ? WHERE id = ?",
                    (ts, ts + interval_sec, sid),
                )
                claimed_ids.append(sid)
        out: list[dict[str, Any]] = []
        for sid in claimed_ids:
            item = self.get_source_script(sid)
            if item:
                out.append(item)
        return out

    def delete_source_script(self, source_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM source_scripts WHERE id = ?", (source_id,))
            if cur.rowcount > 0:
                conn.execute("DELETE FROM source_executions WHERE source_id = ?", (source_id,))
                conn.execute("DELETE FROM source_revisions WHERE source_id = ?", (source_id,))
                self._insert_audit_in_conn(conn, "source", "delete", {"source_id": source_id})
                return True
        return False

    def create_source_execution(
        self,
        *,
        exec_id: str,
        source_id: str,
        source_title: str,
        filename: str,
        params: dict[str, Any],
        extra_args: list[str],
        use_proxy: bool,
        proxy_region: str,
        use_mail: bool,
        mail_provider: str,
        mail_domain: str,
        trigger_kind: str = "manual",
    ) -> dict[str, Any]:
        now = time.time()
        clean_trigger = (trigger_kind or "manual").strip().lower()[:32] or "manual"
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO source_executions (
                    id, source_id, source_title, filename, status, trigger_kind, params_json, extra_args_json,
                    use_proxy, proxy_region, use_mail, mail_provider, mail_domain, started_at
                ) VALUES (?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    exec_id,
                    source_id,
                    source_title,
                    filename,
                    clean_trigger,
                    json.dumps(params or {}, ensure_ascii=False),
                    json.dumps(extra_args or [], ensure_ascii=False),
                    1 if use_proxy else 0,
                    proxy_region or "any",
                    1 if use_mail else 0,
                    mail_provider or "any",
                    mail_domain or "",
                    now,
                ),
            )
            conn.execute(
                "UPDATE source_scripts SET last_run_at = ?, last_run_status = 'running' WHERE id = ?",
                (now, source_id),
            )
            self._insert_audit_in_conn(
                conn,
                "source_exec",
                "start",
                {"exec_id": exec_id, "source_id": source_id, "use_proxy": use_proxy, "use_mail": use_mail},
                ts=now,
            )
        rec = self.get_source_execution(exec_id)
        assert rec is not None
        return rec

    def update_source_execution_proxy(self, exec_id: str, *, exit_ip: str = "", country: str = "") -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE source_executions SET proxy_exit_ip = ?, proxy_country = ? WHERE id = ?",
                (exit_ip or "", country or "", exec_id),
            )

    def finish_source_execution(
        self,
        exec_id: str,
        *,
        status: str,
        exit_code: int | None,
        log_text: str,
        duration_ms: float,
        error_message: str = "",
        outputs: list[dict[str, Any]] | None = None,
        saved_credentials_count: int = 0,
    ) -> dict[str, Any] | None:
        now = time.time()
        capped_log = (log_text or "")[-524288:]
        safe_outputs = list(outputs or [])[:500]
        outputs_json = json.dumps(safe_outputs, ensure_ascii=False)
        if len(outputs_json) > 524288:
            outputs_json = json.dumps(safe_outputs[:50], ensure_ascii=False)
        cred_cnt = max(0, int(saved_credentials_count or 0))
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT source_id FROM source_executions WHERE id = ?", (exec_id,)).fetchone()
            if not row:
                return None
            source_id = str(row["source_id"])
            conn.execute(
                """
                UPDATE source_executions
                SET status = ?, exit_code = ?, log_text = ?, error_message = ?,
                    outputs_json = ?, saved_credentials_count = ?, ended_at = ?, duration_ms = ?
                WHERE id = ?
                """,
                (
                    status,
                    exit_code,
                    capped_log,
                    (error_message or "")[:1000],
                    outputs_json,
                    cred_cnt,
                    now,
                    float(duration_ms or 0.0),
                    exec_id,
                ),
            )
            conn.execute(
                "UPDATE source_scripts SET last_run_at = ?, last_run_status = ? WHERE id = ?",
                (now, status, source_id),
            )
            self._insert_audit_in_conn(
                conn,
                "source_exec",
                "finish",
                {
                    "exec_id": exec_id,
                    "source_id": source_id,
                    "status": status,
                    "exit_code": exit_code,
                    "outputs_count": len(safe_outputs),
                    "saved_credentials_count": cred_cnt,
                },
                ts=now,
            )
        return self.get_source_execution(exec_id)

    def _row_to_source_execution(
        self, row: sqlite3.Row, *, include_log: bool = True, include_outputs: bool = False
    ) -> dict[str, Any]:
        keys = set(row.keys())
        parsed_outputs = self._json_load(row["outputs_json"], []) if "outputs_json" in keys else []
        if not isinstance(parsed_outputs, list):
            parsed_outputs = []
        outputs_count = (
            int(row["outputs_count"] or 0)
            if "outputs_count" in keys and "outputs_json" not in keys
            else len(parsed_outputs)
        )
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "source_id": str(row["source_id"]),
            "source_title": str(row["source_title"] or ""),
            "filename": str(row["filename"] or ""),
            "status": str(row["status"] or "running"),
            "trigger_kind": str(row["trigger_kind"] or "manual") if "trigger_kind" in keys else "manual",
            "params": self._json_load(row["params_json"], {}),
            "extra_args": self._json_load(row["extra_args_json"], []),
            "use_proxy": bool(row["use_proxy"]),
            "proxy_region": str(row["proxy_region"] or "any"),
            "proxy_exit_ip": str(row["proxy_exit_ip"] or ""),
            "proxy_country": str(row["proxy_country"] or ""),
            "use_mail": bool(row["use_mail"]),
            "mail_provider": str(row["mail_provider"] or "any"),
            "mail_domain": str(row["mail_domain"] or ""),
            "outputs_count": outputs_count,
            "saved_credentials_count": int(row["saved_credentials_count"] or 0) if "saved_credentials_count" in keys else 0,
            "exit_code": row["exit_code"],
            "error_message": str(row["error_message"] or ""),
            "started_at": float(row["started_at"] or 0.0),
            "ended_at": float(row["ended_at"] or 0.0),
            "duration_ms": float(row["duration_ms"] or 0.0),
        }
        if include_outputs:
            item["outputs"] = parsed_outputs
        if include_log:
            item["log_text"] = str(row["log_text"] or "")
        return item

    def get_source_execution(self, exec_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM source_executions WHERE id = ?", (exec_id,)).fetchone()
        if not row:
            return None
        return self._row_to_source_execution(row, include_log=True, include_outputs=True)

    def update_source_execution_log(self, exec_id: str, log_text: str) -> None:
        """Incrementally checkpoint scrubbed execution logs for crash resilience."""
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE source_executions SET log_text = ? WHERE id = ? AND status = 'running'",
                ((log_text or "")[-524288:], exec_id),
            )

    def list_source_executions(self, source_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit or 20), 100))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, source_id, source_title, filename, status, trigger_kind,
                       params_json, extra_args_json, use_proxy, proxy_region,
                       proxy_exit_ip, proxy_country, use_mail, mail_provider, mail_domain,
                       CASE WHEN json_valid(outputs_json) AND json_type(outputs_json) = 'array'
                            THEN json_array_length(outputs_json) ELSE 0 END AS outputs_count,
                       saved_credentials_count, exit_code, error_message,
                       started_at, ended_at, duration_ms
                FROM source_executions
                WHERE source_id = ?
                ORDER BY started_at DESC
                LIMIT ?
                """,
                (source_id, capped),
            ).fetchall()
        return [self._row_to_source_execution(r, include_log=False) for r in rows]

    def mark_stale_source_executions_stopped(self) -> int:
        now = time.time()
        with self._lock, self._connect(immediate=True) as conn:
            stale_rows = conn.execute(
                "SELECT id FROM source_executions WHERE status = 'running'"
            ).fetchall()
            stale_ids = [str(r["id"]) for r in stale_rows if r["id"]]
            cur = conn.execute(
                """
                UPDATE source_executions
                SET status = 'stopped', error_message = '服务重启，执行已中断', ended_at = ?
                WHERE status = 'running'
                """,
                (now,),
            )
            conn.execute(
                "UPDATE source_scripts SET last_run_status = 'stopped' WHERE last_run_status = 'running'"
            )
            if stale_ids:
                placeholders = ",".join("?" for _ in stale_ids)
                conn.execute(
                    f"""
                    UPDATE mail_site_usages
                    SET status = 'unknown',
                        note = CASE WHEN COALESCE(note, '') = '' THEN '服务重启，源码执行已中断，请人工核实。' ELSE note END,
                        updated_at = ?
                    WHERE status = 'reserved' AND run_id IN ({placeholders})
                    """,
                    [now, *stale_ids],
                )
            return int(cur.rowcount or 0)

    @staticmethod
    def _escape_like(text: str) -> str:
        return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    def global_search(self, query: str, *, limit: int = 6) -> dict[str, Any]:
        """Cross-entity search across runs, documents, source scripts, and vault metadata.

        Strictly never queries, matches, or returns `secret_enc` or plaintext secrets.
        """
        kw = (query or "").strip()[:120]
        capped = max(1, min(int(limit or 6), 20))
        if not kw:
            return {"query": "", "runs": [], "documents": [], "sources": [], "vault": [], "mail": []}

        like_pat = f"%{self._escape_like(kw)}%"
        with self._lock, self._connect() as conn:
            run_rows = conn.execute(
                """
                SELECT id, title, status, folder_id, is_pinned, updated_at
                FROM agent_runs
                WHERE is_archived = 0
                  AND (title LIKE ? ESCAPE '\\' OR id LIKE ? ESCAPE '\\')
                ORDER BY is_pinned DESC, updated_at DESC
                LIMIT ?
                """,
                (like_pat, like_pat, capped),
            ).fetchall()

            doc_rows = conn.execute(
                """
                SELECT id, site, title, summary, version, updated_at
                FROM research_documents
                WHERE title LIKE ? ESCAPE '\\'
                   OR site LIKE ? ESCAPE '\\'
                   OR summary LIKE ? ESCAPE '\\'
                   OR EXISTS (SELECT 1 FROM json_each(tags_json) WHERE value LIKE ? ESCAPE '\\')
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (like_pat, like_pat, like_pat, like_pat, capped),
            ).fetchall()

            src_rows = conn.execute(
                """
                SELECT id, site, title, filename, language, version, updated_at
                FROM source_scripts
                WHERE title LIKE ? ESCAPE '\\'
                   OR site LIKE ? ESCAPE '\\'
                   OR filename LIKE ? ESCAPE '\\'
                   OR description LIKE ? ESCAPE '\\'
                   OR EXISTS (SELECT 1 FROM json_each(tags_json) WHERE value LIKE ? ESCAPE '\\')
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (like_pat, like_pat, like_pat, like_pat, like_pat, capped),
            ).fetchall()

            # Deliberately omit `secret_enc` from SELECT and WHERE so secrets are never touched.
            vault_rows = conn.execute(
                """
                SELECT id, site, kind, label, account, meta_json, status, updated_at
                FROM vault_entries
                WHERE label LIKE ? ESCAPE '\\'
                   OR site LIKE ? ESCAPE '\\'
                   OR account LIKE ? ESCAPE '\\'
                   OR note LIKE ? ESCAPE '\\'
                   OR json_extract(meta_json, '$.brand') LIKE ? ESCAPE '\\'
                   OR json_extract(meta_json, '$.last4') LIKE ? ESCAPE '\\'
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (like_pat, like_pat, like_pat, like_pat, like_pat, like_pat, capped),
            ).fetchall()

            mail_rows = conn.execute(
                """
                SELECT email, source, kind, label, status, synced_at
                FROM mail_accounts
                WHERE email LIKE ? ESCAPE '\\'
                   OR label LIKE ? ESCAPE '\\'
                   OR source LIKE ? ESCAPE '\\'
                   OR kind LIKE ? ESCAPE '\\'
                ORDER BY synced_at DESC
                LIMIT ?
                """,
                (like_pat, like_pat, like_pat, like_pat, capped),
            ).fetchall()

        vault_items: list[dict[str, Any]] = []
        for r in vault_rows:
            kind = str(r["kind"] or "account")
            entry: dict[str, Any] = {
                "id": str(r["id"]),
                "site": str(r["site"] or ""),
                "kind": kind,
                "label": str(r["label"] or ""),
                "account": str(r["account"] or ""),
                "status": str(r["status"] or "active"),
                "updated_at": float(r["updated_at"] or 0.0),
            }
            if kind == "bank_card":
                meta = self._json_load(r["meta_json"], {})
                if isinstance(meta, dict):
                    entry["card_info"] = {
                        "masked_number": str(meta.get("masked_number") or "•••• ••••"),
                        "last4": str(meta.get("last4") or ""),
                        "expiry": str(meta.get("expiry") or ""),
                        "brand": str(meta.get("brand") or ""),
                        "has_cvv": bool(meta.get("has_cvv")),
                    }
            vault_items.append(entry)

        return {
            "query": kw,
            "runs": [
                {
                    "id": str(r["id"]),
                    "title": str(r["title"] or ""),
                    "status": str(r["status"] or "idle"),
                    "folder_id": str(r["folder_id"] or ""),
                    "is_pinned": bool(r["is_pinned"]),
                    "updated_at": float(r["updated_at"] or 0.0),
                }
                for r in run_rows
            ],
            "documents": [
                {
                    "id": str(r["id"]),
                    "site": str(r["site"] or ""),
                    "title": str(r["title"] or ""),
                    "summary": str(r["summary"] or "")[:160],
                    "version": int(r["version"] or 1),
                    "updated_at": float(r["updated_at"] or 0.0),
                }
                for r in doc_rows
            ],
            "sources": [
                {
                    "id": str(r["id"]),
                    "site": str(r["site"] or ""),
                    "title": str(r["title"] or ""),
                    "filename": str(r["filename"] or ""),
                    "language": str(r["language"] or "python"),
                    "version": int(r["version"] or 1),
                    "updated_at": float(r["updated_at"] or 0.0),
                }
                for r in src_rows
            ],
            "vault": vault_items,
            "mail": [
                {
                    "email": str(r["email"] or ""),
                    "source": str(r["source"] or ""),
                    "kind": str(r["kind"] or ""),
                    "label": str(r["label"] or ""),
                    "status": str(r["status"] or "ready"),
                    "updated_at": float(r["synced_at"] or 0.0),
                }
                for r in mail_rows
            ],
        }
