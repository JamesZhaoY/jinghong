"""Vault entries, research documents, proposals and baselines persistence mixin."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from typing import Any
from .state_common import (
    MIN_REDACT_SECRET_LEN,
    build_secret_redactor,
    json_load,
    mask_secret,
    mask_totp_secret,
)
from .bank_card import (
    build_bank_card_info,
    mask_bank_card_summary,
    parse_bank_card_secret,
    serialize_bank_card_secret,
)
from .document_parser import (
    TEMPLATE_SITE_EN,
    TEMPLATE_SITE_ZH,
    TEMPLATE_SUMMARY_EN,
    TEMPLATE_SUMMARY_ZH,
    TEMPLATE_TITLE_EN,
    TEMPLATE_TITLE_ZH,
    find_archive_secret_hit,
    find_local_evidence_paths,
    normalize_document_site,
    validate_document_fields,
)
from .source_params import (
    infer_language_from_filename,
    inspect_source_parameters,
    normalize_source_filename,
    validate_source_fields,
)
from .totp import parse_totp_input


class VaultMixin:
    @staticmethod
    def _format_vault_row(row: Any, *, reveal: bool = False) -> dict[str, Any]:
        d = dict(row)
        enc = d.pop("secret_enc", "")
        meta_raw = d.pop("meta_json", "{}")
        d["has_secret"] = bool(enc)
        if str(d.get("kind") or "") == "bank_card":
            meta = json_load(meta_raw, {})
            if isinstance(meta, dict):
                d["card_info"] = {
                    "masked_number": str(meta.get("masked_number") or "•••• ••••"),
                    "last4": str(meta.get("last4") or ""),
                    "expiry": str(meta.get("expiry") or ""),
                    "brand": str(meta.get("brand") or ""),
                    "has_cvv": bool(meta.get("has_cvv")),
                }
        if reveal:
            d["secret"] = enc
        return d

    def _format_vault_entry(self, row: Any, *, reveal: bool = False) -> dict[str, Any]:
        item = self._format_vault_row(row)
        if reveal:
            plain = self.decrypt_secret(str(dict(row).get("secret_enc") or ""))
            item["secret"] = plain
            if str(item.get("kind") or "") == "bank_card" and plain:
                try:
                    card = parse_bank_card_secret(plain, require_cvv=False)
                    item["card_info"] = build_bank_card_info(card)
                    item["card_secret"] = {
                        "card_number": card.card_number,
                        "card_number_formatted": card.formatted_number,
                        "expiry": card.expiry,
                        "cvv": card.cvv,
                    }
                except ValueError:
                    pass
        return item

    def list_vault_entries(
        self, site: str = "", kind: str = "", query: str = "", status: str = ""
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        site_val = (site or "").strip()
        kind_val = (kind or "").strip()
        status_val = (status or "").strip().lower()
        kw = (query or "").strip()
        if site_val:
            clauses.append("site = ?")
            params.append(site_val)
        if kind_val:
            clauses.append("kind = ?")
            params.append(kind_val)
        if status_val:
            clauses.append("LOWER(status) = ?")
            params.append(status_val)
        if kw:
            clauses.append(
                "("
                "label LIKE ? OR account LIKE ? OR site LIKE ? OR note LIKE ? "
                "OR json_extract(meta_json, '$.last4') LIKE ? "
                "OR json_extract(meta_json, '$.brand') LIKE ? "
                "OR json_extract(meta_json, '$.expiry') LIKE ?"
                ")"
            )
            params.extend([f"%{kw}%"] * 7)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, site, kind, label, account, secret_enc, meta_json, note, status, source,
                       created_at, updated_at, last_used_at
                FROM vault_entries
                {where_sql}
                ORDER BY updated_at DESC
                """,
                tuple(params),
            ).fetchall()
        return [self._format_vault_row(r) for r in rows]

    def get_vault_secret_pairs_checked(self) -> tuple[list[tuple[str, str]], bool, int]:
        """Return `(pairs, complete, failed_count)` for in-memory output redaction & scrubbing."""
        def _load() -> tuple[list[tuple[str, str]], int]:
            with self._lock, self._connect() as conn:
                rows = conn.execute("SELECT id, secret_enc FROM vault_entries WHERE secret_enc != ''").fetchall()
            pairs: list[tuple[str, str]] = []
            failed = 0
            for r in rows:
                enc = str(r["secret_enc"] or "")
                if not enc:
                    continue
                try:
                    sec = self.decrypt_secret(enc)
                except ValueError:
                    failed += 1
                    continue
                if len(sec) >= MIN_REDACT_SECRET_LEN:
                    pairs.append((str(r["id"]), sec))
            return pairs, failed

        return self._get_cached_secret_pairs_checked("vault", _load)

    def get_vault_secret_pairs(self) -> list[tuple[str, str]]:
        """Return `(entry_id, plaintext_secret)` pairs solely for in-memory output redaction."""
        pairs, _complete, _failed = self.get_vault_secret_pairs_checked()
        return pairs

    def _vault_scrub_fingerprint(self) -> str:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, updated_at FROM vault_entries WHERE secret_enc != '' ORDER BY id ASC"
            ).fetchall()
        raw = "|".join(f"{r['id']}:{r['updated_at']}" for r in rows)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def scrub_vault_secrets_from_runs(
        self, run_ids: list[str] | None = None, *, if_changed_only: bool = False
    ) -> dict[str, int]:
        """Scrub persisted run transcripts, events, checkpoints, and retained tool evidence."""
        watermark_path = self.data_dir / ".vault_scrub_watermark"
        fp = ""
        if if_changed_only and not run_ids:
            try:
                fp = self._vault_scrub_fingerprint()
                if watermark_path.is_file() and watermark_path.read_text(encoding="utf-8").strip() == fp:
                    return {"runs": 0, "evidence": 0, "skipped": 1}
            except Exception:
                fp = ""
        pairs, secrets_complete, failed_secret_reads = self.get_vault_secret_pairs_checked()
        if not secrets_complete:
            logging.getLogger("jinghong.vault").warning(
                "vault secret load incomplete during history scrub (%d unreadable secret(s)); watermark will not advance",
                failed_secret_reads,
            )
        redactor = build_secret_redactor(pairs)
        scrubbed_runs = 0
        scrubbed_evidence = 0
        _empty_json_vals = ("", "{}", "[]")

        with self._lock, self._connect() as conn:
            read_cur = conn.cursor()
            write_cur = conn.cursor()
            if run_ids:
                placeholders = ",".join("?" for _ in run_ids)
                read_cur.execute(
                    f"SELECT id, messages_json, events_json, checkpoint_json, plan_json, compaction_json FROM agent_runs WHERE id IN ({placeholders})",
                    tuple(run_ids),
                )
            else:
                read_cur.execute(
                    "SELECT id, messages_json, events_json, checkpoint_json, plan_json, compaction_json FROM agent_runs"
                )

            while True:
                chunk = read_cur.fetchmany(50)
                if not chunk:
                    break
                for row in chunk:
                    rid = str(row["id"])
                    changed = False
                    next_fields: dict[str, str] = {}
                    for col in ("messages_json", "events_json", "checkpoint_json", "plan_json", "compaction_json"):
                        raw_str = str(row[col] or "")
                        if raw_str in _empty_json_vals:
                            next_fields[col] = raw_str
                            continue
                        try:
                            parsed = json.loads(raw_str)
                        except (TypeError, ValueError):
                            cleaned = redactor(raw_str)
                            if cleaned != raw_str:
                                changed = True
                            next_fields[col] = cleaned
                            continue
                        cleaned_obj = redactor(parsed)
                        cleaned_str = json.dumps(cleaned_obj, ensure_ascii=False)
                        if cleaned_str != raw_str:
                            changed = True
                        next_fields[col] = cleaned_str
                    if changed:
                        write_cur.execute(
                            "UPDATE agent_runs SET messages_json = ?, events_json = ?, checkpoint_json = ?, plan_json = ?, compaction_json = ? WHERE id = ?",
                            (
                                next_fields["messages_json"],
                                next_fields["events_json"],
                                next_fields["checkpoint_json"],
                                next_fields["plan_json"],
                                next_fields["compaction_json"],
                                rid,
                            ),
                        )
                        scrubbed_runs += 1

        failed_files = 0
        evidence_root = self.data_dir / "tool_evidence"
        if pairs and evidence_root.is_dir():
            from .evidence_store import EvidenceStore, run_lock

            target_dirs = (
                [evidence_root / rid for rid in run_ids if (evidence_root / rid).is_dir()]
                if run_ids
                else [p for p in evidence_root.iterdir() if p.is_dir()]
            )
            for run_dir in target_dirs:
                with run_lock(run_dir.name):
                    for ev_file in run_dir.glob("*.json"):
                        if ev_file.is_symlink():
                            continue
                        try:
                            raw = ev_file.read_text(encoding="utf-8")
                            parsed = json.loads(raw)
                            cleaned_obj = redactor(parsed)
                            cleaned_str = json.dumps(cleaned_obj, ensure_ascii=False)
                            if cleaned_str != raw:
                                if isinstance(cleaned_obj, dict):
                                    EvidenceStore._write_json_atomic(ev_file, cleaned_obj)
                                else:
                                    tmp_path = ev_file.with_suffix(f".json.tmp.{uuid.uuid4().hex[:8]}")
                                    try:
                                        tmp_path.write_text(cleaned_str, encoding="utf-8")
                                        os.chmod(tmp_path, 0o600)
                                        os.replace(tmp_path, ev_file)
                                    except Exception:
                                        tmp_path.unlink(missing_ok=True)
                                        raise
                                scrubbed_evidence += 1
                        except Exception:
                            failed_files += 1
                            continue

        if scrubbed_runs or scrubbed_evidence or failed_files or failed_secret_reads:
            self.log_audit(
                "vault",
                "scrub_run_secrets",
                {
                    "scrubbed_runs": scrubbed_runs,
                    "scrubbed_evidence": scrubbed_evidence,
                    "failed_files": failed_files,
                    "failed_secret_reads": failed_secret_reads,
                    "incomplete_secrets": not secrets_complete,
                },
            )
        if not run_ids and failed_files == 0 and secrets_complete:
            try:
                watermark_val = fp or self._vault_scrub_fingerprint()
                watermark_path.write_text(watermark_val + "\n", encoding="utf-8")
            except Exception:
                pass
        return {
            "scrubbed_runs": scrubbed_runs,
            "scrubbed_evidence": scrubbed_evidence,
            "failed_files": failed_files,
            "failed_secret_reads": failed_secret_reads,
            "incomplete_secrets": not secrets_complete,
        }

    def get_vault_entry(self, entry_id: str, *, reveal: bool = False) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, site, kind, label, account, secret_enc, meta_json, note, status, source,
                       created_at, updated_at, last_used_at
                FROM vault_entries WHERE id = ?
                """,
                (entry_id,),
            ).fetchone()
            if not row:
                return None
            item = self._format_vault_entry(row, reveal=reveal)
            if reveal:
                conn.execute("UPDATE vault_entries SET last_used_at = ? WHERE id = ?", (time.time(), entry_id))
        return item

    def _insert_vault_entry_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        site: str,
        kind: str,
        label: str,
        account: str,
        secret: str = "",
        card_number: str = "",
        card_expiry: str = "",
        card_cvv: str = "",
        note: str = "",
        status: str = "active",
        source: str = "manual",
        now: float | None = None,
        entry_id: str = "",
        created_at: float | None = None,
        updated_at: float | None = None,
        last_used_at: float = 0.0,
    ) -> tuple[str, str, str]:
        site_val = (site or "").strip()
        kind_val = (kind or "").strip() or "account"
        label_val = (label or "").strip()
        status_val = (status or "").strip() or "active"
        source_val = (source or "").strip() or "manual"
        if not site_val:
            raise ValueError("站点不能为空")
        if kind_val not in self.VAULT_KINDS:
            raise ValueError(f"无效的凭据类型: {kind_val}")
        if not label_val:
            raise ValueError("条目名称不能为空")
        if status_val not in self.VAULT_STATUSES:
            raise ValueError(f"无效的状态: {status_val}")
        if source_val not in self.VAULT_SOURCES:
            raise ValueError(f"无效的来源: {source_val}")
        clean_secret = (secret or "").strip()
        meta_json = "{}"
        if kind_val == "totp":
            parse_totp_input(clean_secret)
        elif kind_val == "bank_card":
            if (card_number or "").strip() or (card_expiry or "").strip() or (card_cvv or "").strip():
                clean_secret, card = serialize_bank_card_secret(
                    card_number=card_number,
                    expiry=card_expiry,
                    cvv=card_cvv,
                    require_cvv=True,
                )
            else:
                card = parse_bank_card_secret(clean_secret, require_cvv=True)
                clean_secret, card = serialize_bank_card_secret(
                    card_number=card.card_number,
                    expiry=card.expiry,
                    cvv=card.cvv,
                    require_cvv=True,
                )
            meta_json = json.dumps(build_bank_card_info(card), ensure_ascii=False)

        resolved_id = (entry_id or "").strip() or f"vault_{uuid.uuid4().hex[:12]}"
        ts = time.time() if now is None else now
        created_ts = ts if created_at is None else float(created_at)
        updated_ts = ts if updated_at is None else float(updated_at)
        used_ts = max(0.0, float(last_used_at or 0.0))
        conn.execute(
            """
            INSERT INTO vault_entries (
                id, site, kind, label, account, secret_enc, meta_json, note, status, source,
                created_at, updated_at, last_used_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                resolved_id,
                site_val,
                kind_val,
                label_val,
                (account or "").strip(),
                self.encrypt_secret(clean_secret),
                meta_json,
                (note or "").strip(),
                status_val,
                source_val,
                created_ts,
                updated_ts,
                used_ts,
            ),
        )
        return resolved_id, site_val, source_val

    def create_vault_entry(
        self,
        *,
        site: str,
        kind: str,
        label: str,
        account: str,
        secret: str = "",
        card_number: str = "",
        card_expiry: str = "",
        card_cvv: str = "",
        note: str = "",
        status: str = "active",
        source: str = "manual",
    ) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            entry_id, site_val, source_val = self._insert_vault_entry_in_conn(
                conn,
                site=site,
                kind=kind,
                label=label,
                account=account,
                secret=secret,
                card_number=card_number,
                card_expiry=card_expiry,
                card_cvv=card_cvv,
                note=note,
                status=status,
                source=source,
            )
            self._insert_audit_in_conn(conn, "vault", "create", {"entry_id": entry_id, "site": site_val, "source": source_val})
        self.bump_secrets_version()
        created = self.get_vault_entry(entry_id)
        assert created is not None
        return created

    def update_vault_entry(self, entry_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, site, kind, label, account, secret_enc, meta_json, note, status, source,
                       created_at, updated_at, last_used_at
                FROM vault_entries WHERE id = ?
                """,
                (entry_id,),
            ).fetchone()
            if not row:
                return None

            prev_kind = str(row["kind"])
            next_site = str(patch["site"]).strip() if "site" in patch else str(row["site"])
            next_kind = str(patch["kind"]).strip() if "kind" in patch else prev_kind
            next_label = str(patch["label"]).strip() if "label" in patch else str(row["label"])
            next_status = str(patch["status"]).strip() if "status" in patch else str(row["status"])
            if not next_site:
                raise ValueError("站点不能为空")
            if next_kind not in self.VAULT_KINDS:
                raise ValueError(f"无效的凭据类型: {next_kind}")
            if not next_label:
                raise ValueError("条目名称不能为空")
            if next_status not in self.VAULT_STATUSES:
                raise ValueError(f"无效的状态: {next_status}")

            next_account = str(patch["account"]).strip() if "account" in patch else str(row["account"])
            next_note = str(patch["note"]).strip() if "note" in patch else str(row["note"])
            # 空字符串表示「不修改密钥」，避免编辑元数据时把密文清空。
            raw_secret = str(patch.get("secret") or "").strip()
            next_secret_enc = str(row["secret_enc"])
            next_meta_json = str(row["meta_json"] or "{}")

            if next_kind == "bank_card":
                raw_num = str(patch.get("card_number") or "").strip()
                raw_exp = str(patch.get("card_expiry") or "").strip()
                raw_cvv = str(patch.get("card_cvv") or "").strip()
                has_card_fields = bool(raw_num or raw_exp or raw_cvv)
                if raw_secret and has_card_fields:
                    raise ValueError("请勿同时传递 secret 与银行卡分段字段")
                if raw_secret:
                    parsed_card = parse_bank_card_secret(raw_secret, require_cvv=True)
                    canon_secret, card = serialize_bank_card_secret(
                        card_number=parsed_card.card_number,
                        expiry=parsed_card.expiry,
                        cvv=parsed_card.cvv,
                        require_cvv=True,
                    )
                    next_secret_enc = self.encrypt_secret(canon_secret)
                    next_meta_json = json.dumps(build_bank_card_info(card), ensure_ascii=False)
                elif raw_num and raw_exp and raw_cvv:
                    # Full replacement succeeds even if the previous stored ciphertext was corrupted.
                    canon_secret, card = serialize_bank_card_secret(
                        card_number=raw_num,
                        expiry=raw_exp,
                        cvv=raw_cvv,
                        require_cvv=True,
                    )
                    next_secret_enc = self.encrypt_secret(canon_secret)
                    next_meta_json = json.dumps(build_bank_card_info(card), ensure_ascii=False)
                elif prev_kind == "bank_card":
                    existing_enc = str(row["secret_enc"] or "")
                    existing_plain = self.decrypt_secret(existing_enc) if existing_enc else ""
                    existing_card = parse_bank_card_secret(existing_plain, require_cvv=False)
                    if has_card_fields:
                        canon_secret, card = serialize_bank_card_secret(
                            card_number=raw_num or existing_card.card_number,
                            expiry=raw_exp or existing_card.expiry,
                            cvv=raw_cvv or existing_card.cvv,
                            require_cvv=True,
                        )
                        next_secret_enc = self.encrypt_secret(canon_secret)
                        next_meta_json = json.dumps(build_bank_card_info(card), ensure_ascii=False)
                    else:
                        next_meta_json = json.dumps(build_bank_card_info(existing_card), ensure_ascii=False)
                else:
                    raise ValueError("切换为银行卡类型时请填写卡号、有效日期与 CVV")
            else:
                if prev_kind == "bank_card" and not raw_secret:
                    raise ValueError("变更银行卡为其他凭据类型时请填写新的密钥值")
                if next_kind == "totp":
                    if raw_secret:
                        parse_totp_input(raw_secret)
                    else:
                        existing_enc = str(row["secret_enc"] or "")
                        existing_plain = self.decrypt_secret(existing_enc) if existing_enc else ""
                        parse_totp_input(existing_plain)
                if raw_secret:
                    next_secret_enc = self.encrypt_secret(raw_secret)
                next_meta_json = "{}"

            conn.execute(
                """
                UPDATE vault_entries
                SET site = ?, kind = ?, label = ?, account = ?, secret_enc = ?, meta_json = ?, note = ?,
                    status = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    next_site,
                    next_kind,
                    next_label,
                    next_account,
                    next_secret_enc,
                    next_meta_json,
                    next_note,
                    next_status,
                    time.time(),
                    entry_id,
                ),
            )
        self.bump_secrets_version()
        self.log_audit("vault", "update", {"entry_id": entry_id, "fields": sorted(patch.keys())})
        return self.get_vault_entry(entry_id)

    def delete_vault_entry(self, entry_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM vault_entries WHERE id = ?", (entry_id,))
            deleted = cur.rowcount > 0
        if deleted:
            self.bump_secrets_version()
            self.log_audit("vault", "delete", {"entry_id": entry_id})
        return deleted

    def list_vault_sites(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT site, COUNT(*) AS count, MAX(updated_at) AS last_updated
                FROM vault_entries
                GROUP BY site
                ORDER BY last_updated DESC
                """
            ).fetchall()
        return [
            {"site": str(r["site"]), "count": int(r["count"]), "last_updated": float(r["last_updated"] or 0)}
            for r in rows
        ]

    @staticmethod
    def _format_document_row(row: Any, *, include_body: bool) -> dict[str, Any]:
        d = dict(row)
        d["tags"] = json_load(d.pop("tags_json", "[]"), [])
        d["evidence"] = json_load(d.pop("evidence_json", "[]"), [])
        d["version"] = int(d.get("version") or 1)
        body = str(d.pop("body_md", "") or "")
        if include_body:
            d["body_md"] = body
        else:
            d["body_chars"] = len(body)
            d["has_body"] = bool(body.strip())
        return d

    def list_documents(self, site: str = "", query: str = "") -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        site_val = (site or "").strip()
        kw = (query or "").strip()
        if site_val:
            clauses.append("site = ?")
            params.append(site_val)
        if kw:
            clauses.append("(title LIKE ? OR summary LIKE ? OR site LIKE ? OR body_md LIKE ?)")
            params.extend([f"%{kw}%"] * 4)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, site, title, summary, body_md, tags_json, version, confidence,
                       source_run_id, evidence_json, created_at, updated_at
                FROM research_documents
                {where_sql}
                ORDER BY updated_at DESC
                """,
                tuple(params),
            ).fetchall()
        return [self._format_document_row(r, include_body=False) for r in rows]

    def get_document(self, doc_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, site, title, summary, body_md, tags_json, version, confidence,
                       source_run_id, evidence_json, created_at, updated_at
                FROM research_documents WHERE id = ?
                """,
                (doc_id,),
            ).fetchone()
        return self._format_document_row(row, include_body=True) if row else None

    def _insert_document_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        site: str,
        title: str,
        summary: str = "",
        body_md: str = "",
        tags: list[str] | None = None,
        confidence: str = "medium",
        source_run_id: str = "",
        evidence: list[Any] | None = None,
        now: float | None = None,
        doc_id: str = "",
        version: int = 1,
        created_at: float | None = None,
        updated_at: float | None = None,
    ) -> tuple[str, str]:
        title_val = (title or "").strip()
        summary_val = (summary or "").strip()
        confidence_val = (confidence or "").strip() or "medium"
        raw_site = (site or "").strip()
        site_val = normalize_document_site(raw_site) if raw_site else ""
        if not raw_site:
            raise ValueError("文档站点不能为空，请填写有效域名（如 example.com）")
        if not site_val:
            raise ValueError("文档站点格式无效，请填写有效域名（如 example.com）")
        if not title_val:
            raise ValueError("文档标题不能为空")
        if not (body_md or "").strip():
            raise ValueError("文档正文不能为空")
        if confidence_val not in self.CONFIDENCE_LEVELS:
            raise ValueError(f"无效的置信度: {confidence_val}")
        clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()]
        field_errors = validate_document_fields(title=title_val, summary=summary_val, tags=clean_tags)
        if field_errors:
            raise ValueError("；".join(field_errors))
        resolved_id = (doc_id or "").strip() or f"doc_{uuid.uuid4().hex[:12]}"
        ts = time.time() if now is None else now
        created_ts = ts if created_at is None else float(created_at)
        updated_ts = ts if updated_at is None else float(updated_at)
        ver_val = max(1, int(version or 1))
        conn.execute(
            """
            INSERT INTO research_documents (
                id, site, title, summary, body_md, tags_json, version, confidence,
                source_run_id, evidence_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                resolved_id,
                site_val,
                title_val,
                (summary or "").strip(),
                body_md or "",
                json.dumps(clean_tags, ensure_ascii=False),
                ver_val,
                confidence_val,
                (source_run_id or "").strip(),
                json.dumps(evidence or [], ensure_ascii=False),
                created_ts,
                updated_ts,
            ),
        )
        return resolved_id, site_val

    def create_document(
        self,
        *,
        site: str,
        title: str,
        summary: str = "",
        body_md: str = "",
        tags: list[str] | None = None,
        confidence: str = "medium",
        source_run_id: str = "",
        evidence: list[Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            doc_id, site_val = self._insert_document_in_conn(
                conn,
                site=site,
                title=title,
                summary=summary,
                body_md=body_md,
                tags=tags,
                confidence=confidence,
                source_run_id=source_run_id,
                evidence=evidence,
            )
            self._insert_audit_in_conn(conn, "document", "create", {"doc_id": doc_id, "site": site_val})
        created = self.get_document(doc_id)
        assert created is not None
        return created

    def update_document(self, doc_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM research_documents WHERE id = ?",
                (doc_id,),
            ).fetchone()
            if not row:
                return None

            raw_next_site = str(patch["site"]).strip() if "site" in patch else str(row["site"]).strip()
            next_site = normalize_document_site(raw_next_site) if raw_next_site else ""
            next_title = str(patch["title"]).strip() if "title" in patch else str(row["title"])
            next_confidence = (
                str(patch["confidence"]).strip() if "confidence" in patch else str(row["confidence"])
            )
            if not raw_next_site:
                raise ValueError("文档站点不能为空，请填写有效域名（如 example.com）")
            if not next_site:
                raise ValueError("文档站点格式无效，请填写有效域名（如 example.com）")
            if not next_title:
                raise ValueError("文档标题不能为空")
            if next_confidence not in self.CONFIDENCE_LEVELS:
                raise ValueError(f"无效的置信度: {next_confidence}")

            next_summary = str(patch["summary"]).strip() if "summary" in patch else str(row["summary"])
            next_body = str(patch["body_md"]) if "body_md" in patch else str(row["body_md"])
            if not next_body.strip():
                raise ValueError("文档正文不能为空")
            next_source_run = (
                str(patch["source_run_id"]).strip() if "source_run_id" in patch else str(row["source_run_id"])
            )
            if "tags" in patch:
                next_tags = [str(t).strip() for t in (patch["tags"] or []) if str(t).strip()]
            else:
                next_tags = self._json_load(row["tags_json"], [])
            field_errors = validate_document_fields(title=next_title, summary=next_summary, tags=next_tags)
            if field_errors:
                raise ValueError("；".join(field_errors))
            if "evidence" in patch:
                next_evidence = list(patch["evidence"] or [])
            else:
                next_evidence = self._json_load(row["evidence_json"], [])
            next_version = int(row["version"] or 1) + (1 if next_body != str(row["body_md"]) else 0)

            conn.execute(
                """
                UPDATE research_documents
                SET site = ?, title = ?, summary = ?, body_md = ?, tags_json = ?, version = ?,
                    confidence = ?, source_run_id = ?, evidence_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    next_site,
                    next_title,
                    next_summary,
                    next_body,
                    json.dumps(next_tags, ensure_ascii=False),
                    next_version,
                    next_confidence,
                    next_source_run,
                    json.dumps(next_evidence, ensure_ascii=False),
                    time.time(),
                    doc_id,
                ),
            )
        self.log_audit("document", "update", {"doc_id": doc_id, "version": next_version})
        return self.get_document(doc_id)

    @staticmethod
    def document_reference(ref: Any, source: str) -> tuple[str, str]:
        run_id = ref.get('run_id', source) if isinstance(ref, dict) else source
        evidence_id = ref.get('evidence_id') if isinstance(ref, dict) else ref
        if not re.fullmatch(r'ev_[A-Za-z0-9]{8,40}', str(evidence_id)):
            return '', ''
        return str(run_id), str(evidence_id)

    def evidence_documents(self, run_id: str) -> dict[str, list[dict[str, str]]]:
        links: dict[str, list[dict[str, str]]] = {}
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, title, source_run_id, evidence_json FROM research_documents "
                "WHERE evidence_json != '[]' AND (source_run_id=? OR instr(evidence_json,?)>0)", (run_id, run_id)
            ).fetchall()
        for row in rows:
            for ref in self._json_load(row['evidence_json'], []):
                owner, evidence_id = self.document_reference(ref, row['source_run_id'])
                if owner == run_id:
                    links.setdefault(evidence_id, []).append({'id': row['id'], 'title': row['title']})
        return links

    def link_document(self, doc_id: str, run_id: str, evidence_id: str, linked: bool) -> None:
        with self._lock, self._connect(immediate=True) as conn:
            row = conn.execute('SELECT source_run_id, evidence_json FROM research_documents WHERE id=?', (doc_id,)).fetchone()
            if not row or not conn.execute('SELECT 1 FROM agent_runs WHERE id=?', (run_id,)).fetchone():
                raise KeyError(doc_id)
            refs = [ref for ref in self._json_load(row['evidence_json'], [])
                    if self.document_reference(ref, row['source_run_id']) != (run_id, evidence_id)]
            if linked:
                refs.append({'run_id': run_id, 'evidence_id': evidence_id})
            conn.execute('UPDATE research_documents SET evidence_json=?, updated_at=? WHERE id=?',
                         (json.dumps(refs, ensure_ascii=False), time.time(), doc_id))

    def delete_document(self, doc_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM research_documents WHERE id = ?", (doc_id,))
            deleted = cur.rowcount > 0
        if deleted:
            self.log_audit("document", "delete", {"doc_id": doc_id})
        return deleted

    def list_document_sites(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT site, COUNT(*) AS count, MAX(updated_at) AS last_updated
                FROM research_documents
                GROUP BY site
                ORDER BY last_updated DESC
                """
            ).fetchall()
        return [
            {"site": str(r["site"]), "count": int(r["count"]), "last_updated": float(r["last_updated"] or 0)}
            for r in rows
        ]

    def document_template(self, lang: str = "") -> str:
        if (lang or "").strip().lower().startswith("en"):
            return (
                f"# {TEMPLATE_TITLE_EN}\n\n"
                f"## Site\n\n> {TEMPLATE_SITE_EN}\n\n"
                f"## Summary\n\n> {TEMPLATE_SUMMARY_EN}\n\n"
                "## Key Details\n\n"
                "- Account model / sign-in flow:\n"
                "- Core endpoints & protocol mechanism:\n"
                "- Quotas, thresholds, or limits:\n\n"
                "## Core Code Implementation\n\n"
                "```python\n"
                "# Reusable core protocol / signing / reproduction snippet\n"
                "# Reference vault IDs (e.g. vault_xxx) or placeholders (<API_KEY>), never plaintext secrets\n"
                "```\n\n"
                "## Steps\n\n"
                "1. Step 1\n"
                "2. Step 2\n\n"
                "## Risks & Notes\n\n"
                "- Reference vault entry IDs only; never paste plaintext secrets or local /sandbox/... evidence paths.\n\n"
                "## Confidence\n\n"
                "low | medium | high (current: medium)\n"
            )
        return (
            f"# {TEMPLATE_TITLE_ZH}\n\n"
            f"## 站点\n\n> {TEMPLATE_SITE_ZH}\n\n"
            f"## 摘要\n\n> {TEMPLATE_SUMMARY_ZH}\n\n"
            "## 关键信息\n\n"
            "- 账号体系 / 登录方式：\n"
            "- 核心接口与协议机制：\n"
            "- 额度、门槛或限制：\n\n"
            "## 核心代码实现\n\n"
            "```python\n"
            "# 可复用的核心协议调用 / 签名 / 复现代码片段\n"
            "# 凭据仅使用占位符（如 <API_KEY>）或保险库 ID（vault_xxx），禁止明文\n"
            "```\n\n"
            "## 操作步骤\n\n"
            "1. 步骤一\n"
            "2. 步骤二\n\n"
            "## 风险与备注\n\n"
            "- 仅写关键分析与结论；凭据只登记保险库条目 ID，不写明文，不留存 `/sandbox/...` 本地证据路径。\n\n"
            "## 置信度\n\n"
            "low | medium | high（当前：medium）\n"
        )

    @staticmethod
    def _normalize_tags(raw: Any) -> list[str]:
        """Normalize document tags from list, JSON array string, or delimited string into `list[str]`."""
        if raw is None:
            return []
        items: list[str]
        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                return []
            if text.startswith("[") and text.endswith("]"):
                try:
                    parsed = json.loads(text)
                    items = [str(v) for v in parsed] if isinstance(parsed, list) else [text]
                except ValueError:
                    items = re.split(r"[,，、;；]+", text)
            else:
                items = re.split(r"[,，、;；]+", text)
        elif isinstance(raw, (list, tuple, set)):
            items = [str(v) for v in raw]
        else:
            items = [str(raw)]

        clean: list[str] = []
        seen: set[str] = set()
        for item in items:
            for part in re.split(r"[,，、;；]+", item):
                tag = part.strip().lstrip("#").strip("`\"' ")
                if tag and tag.lower() not in seen:
                    seen.add(tag.lower())
                    clean.append(tag)
        return clean

    @staticmethod
    def _proposal_hash(
        kind: str,
        payload_json: str,
        secret_enc: str,
        *,
        title: str = "",
        site: str = "",
        summary: str = "",
    ) -> str:
        raw = "\n".join((kind, title, site, summary, payload_json, secret_enc))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _format_proposal(self, row: Any) -> dict[str, Any]:
        d = dict(row)
        secret_enc = str(d.pop("secret_enc", "") or "")
        d["payload"] = self._json_load(d.pop("payload_json", "{}"), {})
        d["has_secret"] = bool(secret_enc)
        if secret_enc:
            try:
                plain = self.decrypt_secret(secret_enc)
                cred_kind = (
                    str(d["payload"].get("kind") or "").strip().lower()
                    if d.get("kind") == "credential" and isinstance(d["payload"], dict)
                    else ""
                )
                if cred_kind == "totp":
                    d["secret_masked"] = mask_totp_secret(plain)
                elif cred_kind == "bank_card":
                    d["secret_masked"] = mask_bank_card_summary(plain)
                else:
                    d["secret_masked"] = mask_secret(plain)
            except ValueError:
                d["secret_masked"] = "••••••••"
        else:
            d["secret_masked"] = ""
        return d

    def _find_matching_pending_proposal(
        self,
        conn: sqlite3.Connection,
        *,
        run_id: str,
        kind: str,
        title: str,
        site: str,
        summary: str,
        payload_json: str,
        secret: str = "",
        content_hash: str = "",
    ) -> dict[str, str] | None:
        """Find an exact-duplicate pending proposal from the same run.

        Automatic deduplication only collapses identical submissions (both documents and
        credentials). Modifying or replacing an existing pending proposal requires passing
        `replace_proposal_id` explicitly so distinct keys on the same account never overwrite
        each other.
        """
        if not run_id:
            return None
        rows = conn.execute(
            """
            SELECT id, title, site, summary, payload_json, secret_enc, content_hash
            FROM approval_proposals
            WHERE run_id = ? AND kind = ? AND status = 'pending'
            ORDER BY updated_at DESC, created_at DESC
            """,
            (run_id, kind),
        ).fetchall()
        if not rows:
            return None

        if kind in ("document", "source_code"):
            if not content_hash:
                return None
            for row in rows:
                if str(row["content_hash"] or "") == content_hash:
                    return {
                        "id": str(row["id"]),
                        "secret_enc": str(row["secret_enc"] or ""),
                        "content_hash": str(row["content_hash"] or ""),
                    }
            return None

        if kind == "credential":
            clean_secret = (secret or "").strip()
            for row in rows:
                if (
                    str(row["title"] or "") != title
                    or str(row["site"] or "") != site
                    or str(row["summary"] or "") != summary
                    or str(row["payload_json"] or "") != payload_json
                ):
                    continue
                old_enc = str(row["secret_enc"] or "")
                try:
                    old_secret = self.decrypt_secret(old_enc) if old_enc else ""
                except ValueError:
                    continue
                if hmac.compare_digest(old_secret, clean_secret):
                    return {
                        "id": str(row["id"]),
                        "secret_enc": old_enc,
                        "content_hash": str(row["content_hash"] or ""),
                    }
        return None

    def create_proposal(
        self,
        *,
        kind: str,
        title: str,
        site: str,
        summary: str,
        payload: dict[str, Any],
        secret: str = "",
        agent_label: str = "Agent",
        run_id: str = "",
        replace_proposal_id: str = "",
        dedupe_pending: bool = True,
        append_mode: bool = False,
    ) -> dict[str, Any]:
        kind_val = (kind or "").strip()
        title_val = (title or "").strip()
        if kind_val not in self.PROPOSAL_KINDS:
            raise ValueError(f"无效的提案类型: {kind_val}")
        if not title_val and not append_mode:
            raise ValueError("提案标题不能为空")
        clean_payload = dict(payload) if isinstance(payload, dict) else {}
        site_val = (site or "").strip()
        summary_val = (summary or "").strip()
        run_id_val = (run_id or "").strip()
        replace_id = (replace_proposal_id or "").strip()
        if append_mode and not replace_id:
            raise ValueError("追加写入必须提供 replace_proposal_id 以合并到同一待审核提案")

        def _normalize_kind_payload(
            p_kind: str,
            p_title: str,
            p_site: str,
            p_summary: str,
            p_payload: dict[str, Any],
            p_secret: str,
        ) -> tuple[str, str, str, dict[str, Any], str]:
            out_payload = dict(p_payload)
            out_title = p_title
            out_site = p_site
            out_summary = p_summary
            out_secret = (p_secret or "").strip()
            if p_kind == "document":
                if not out_summary and "summary" in out_payload:
                    out_summary = str(out_payload.get("summary") or "").strip()
                if not out_site and "site" in out_payload:
                    out_site = str(out_payload.get("site") or "").strip()
                clean_tags = self._normalize_tags(out_payload.get("tags")) if "tags" in out_payload else []
                field_errors = validate_document_fields(title=out_title, summary=out_summary, tags=clean_tags)
                if field_errors:
                    raise ValueError("；".join(field_errors))
                out_payload["title"] = out_title
                out_payload["site"] = out_site
                out_payload["summary"] = out_summary
                if "tags" in out_payload:
                    out_payload["tags"] = clean_tags
                if "evidence" in out_payload and not isinstance(out_payload.get("evidence"), list):
                    out_payload["evidence"] = []
            elif p_kind == "source_code":
                if not out_summary and "description" in out_payload:
                    out_summary = str(out_payload.get("description") or "").strip()
                if not out_site and "site" in out_payload:
                    out_site = str(out_payload.get("site") or "").strip()
                norm_site = normalize_document_site(out_site) if out_site else ""
                out_site = norm_site or out_site[:120]
                raw_lang = str(out_payload.get("language") or "").strip()
                raw_fname = str(out_payload.get("filename") or "").strip()
                lang = infer_language_from_filename(raw_fname, explicit=raw_lang)
                fname = normalize_source_filename(raw_fname, language=lang, title=out_title)
                code_str = str(out_payload.get("code") or "")
                clean_tags = self._normalize_tags(out_payload.get("tags")) if "tags" in out_payload else []
                src_errors = validate_source_fields(
                    title=out_title,
                    filename=fname,
                    language=lang,
                    description=out_summary,
                    code=code_str,
                    tags=clean_tags,
                )
                if src_errors:
                    raise ValueError("；".join(src_errors))
                out_payload["title"] = out_title
                out_payload["site"] = out_site
                out_payload["filename"] = fname
                out_payload["language"] = lang
                out_payload["description"] = out_summary
                out_payload["code"] = code_str
                out_payload["tags"] = clean_tags
                raw_up = out_payload.get("default_use_proxy")
                out_payload["default_use_proxy"] = True if raw_up is None else bool(raw_up)
                out_payload["default_proxy_region"] = str(out_payload.get("default_proxy_region") or "any").strip() or "any"
                raw_um = out_payload.get("default_use_mail")
                out_payload["default_use_mail"] = True if raw_um is None else bool(raw_um)
                out_payload["default_mail_provider"] = str(out_payload.get("default_mail_provider") or "any").strip().lower() or "any"
                out_payload["default_mail_domain"] = str(out_payload.get("default_mail_domain") or "").strip().lower()
                out_payload["params_schema"] = inspect_source_parameters(code_str, language=lang)
            elif p_kind == "credential":
                for forbidden in ("card_number", "card_cvv", "cvv", "cvc", "security_code", "pan", "secret"):
                    out_payload.pop(forbidden, None)
                cred_kind = str(out_payload.get("kind") or "account").strip().lower()
                if cred_kind not in self.VAULT_KINDS:
                    raise ValueError(f"无效的凭据类型: {cred_kind}")
                out_payload["kind"] = cred_kind
                if cred_kind == "totp":
                    parse_totp_input(out_secret)
                elif cred_kind == "bank_card":
                    card = parse_bank_card_secret(out_secret, require_cvv=True)
                    out_secret, card = serialize_bank_card_secret(
                        card_number=card.card_number,
                        expiry=card.expiry,
                        cvv=card.cvv,
                        require_cvv=True,
                    )
                    out_payload["card_masked"] = card.masked_number
                    out_payload["card_expiry"] = card.expiry
                    if card.brand:
                        out_payload["card_brand"] = card.brand
                    else:
                        out_payload.pop("card_brand", None)
            return out_title, out_site, out_summary, out_payload, out_secret

        if not append_mode:
            title_val, site_val, summary_val, clean_payload, clean_secret = _normalize_kind_payload(
                kind_val, title_val, site_val, summary_val, clean_payload, secret
            )
        else:
            clean_secret = (secret or "").strip()

        agent_label_val = (agent_label or "").strip() or "Agent"
        now = time.time()
        replaced = False
        with self._lock, self._connect(immediate=True) as conn:
            target_id = ""
            if replace_id:
                existing = conn.execute(
                    "SELECT id, kind, status, run_id, title, site, summary, payload_json FROM approval_proposals WHERE id = ?",
                    (replace_id,),
                ).fetchone()
                if not existing:
                    raise KeyError(f"待替换提案不存在: {replace_id}")
                if str(existing["status"]) != "pending":
                    raise ValueError("该提案已处理，无法覆盖替换")
                if str(existing["kind"]) != kind_val:
                    raise ValueError("提案类型不匹配，无法覆盖替换")
                existing_run = str(existing["run_id"] or "").strip()
                if run_id_val and existing_run != run_id_val:
                    raise ValueError("只能覆盖当前会话提交的待审核提案")
                target_id = str(existing["id"])
                if append_mode:
                    prev_payload = self._json_load(existing["payload_json"], {})
                    if kind_val == "source_code":
                        prev_code = str(prev_payload.get("code") or "")
                        add_code = str(clean_payload.get("code") or "")
                        merged_code = (
                            f"{prev_code.rstrip()}\n{add_code.lstrip(chr(10))}"
                            if prev_code.strip() and add_code.strip()
                            else (prev_code + add_code)
                        )
                        merged_payload = dict(prev_payload)
                        for k, v in clean_payload.items():
                            if k == "code":
                                continue
                            if v is not None and v != "" and v != []:
                                merged_payload[k] = v
                        merged_payload["code"] = merged_code
                        title_val = title_val or str(existing["title"] or "")
                        site_val = site_val if site_val else str(existing["site"] or "")
                        summary_val = summary_val if summary_val else str(existing["summary"] or "")
                        scan_hit = find_archive_secret_hit("\n".join((title_val, summary_val, merged_code)))
                        if scan_hit:
                            raise ValueError(
                                f"敏感扫描命中（{scan_hit[0]} 后跟明文赋值），合并后的源码不能包含明文凭据。"
                            )
                        title_val, site_val, summary_val, clean_payload, clean_secret = _normalize_kind_payload(
                            kind_val, title_val, site_val, summary_val, merged_payload, clean_secret
                        )
                    elif kind_val == "document":
                        prev_body = str(prev_payload.get("body_md") or "")
                        add_body = str(clean_payload.get("body_md") or "")
                        merged_body = (
                            f"{prev_body.rstrip()}\n\n{add_body.lstrip()}"
                            if prev_body.strip() and add_body.strip()
                            else (prev_body + add_body)
                        )
                        merged_payload = dict(prev_payload)
                        for k, v in clean_payload.items():
                            if k == "body_md":
                                continue
                            if v is not None and v != "" and v != []:
                                merged_payload[k] = v
                        merged_payload["body_md"] = merged_body
                        title_val = title_val or str(existing["title"] or "")
                        site_val = site_val if site_val else str(existing["site"] or "")
                        summary_val = summary_val if summary_val else str(existing["summary"] or "")
                        ev_hits = find_local_evidence_paths("\n".join((title_val, summary_val, merged_body)))
                        if ev_hits:
                            raise ValueError(
                                f"合并后的文档包含禁止的本地/沙盒证据路径（命中：{'、'.join(ev_hits[:4])}）。"
                            )
                        scan_hit = find_archive_secret_hit("\n".join((title_val, summary_val, merged_body)))
                        if scan_hit:
                            raise ValueError(
                                f"敏感扫描命中（{scan_hit[0]} 后跟明文赋值），合并后的文档不能包含明文凭据。"
                            )
                        title_val, site_val, summary_val, clean_payload, clean_secret = _normalize_kind_payload(
                            kind_val, title_val, site_val, summary_val, merged_payload, clean_secret
                        )
                    else:
                        raise ValueError("当前提案类型不支持追加合并")

            payload_json = json.dumps(clean_payload, ensure_ascii=False, sort_keys=True)
            secret_enc = self.encrypt_secret(clean_secret)
            content_hash = self._proposal_hash(
                kind_val,
                payload_json,
                secret_enc,
                title=title_val,
                site=site_val,
                summary=summary_val,
            )

            if not target_id and dedupe_pending and run_id_val:
                matched = self._find_matching_pending_proposal(
                    conn,
                    run_id=run_id_val,
                    kind=kind_val,
                    title=title_val,
                    site=site_val,
                    summary=summary_val,
                    payload_json=payload_json,
                    secret=clean_secret,
                    content_hash=content_hash,
                )
                if matched:
                    target_id = matched["id"]
                    secret_enc = matched["secret_enc"]
                    content_hash = matched["content_hash"]

            if target_id:
                cur = conn.execute(
                    """
                    UPDATE approval_proposals
                    SET title = ?, site = ?, summary = ?, agent_label = ?, payload_json = ?,
                        secret_enc = ?, content_hash = ?, updated_at = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (
                        title_val,
                        site_val,
                        summary_val,
                        agent_label_val,
                        payload_json,
                        secret_enc,
                        content_hash,
                        now,
                        target_id,
                    ),
                )
                if cur.rowcount != 1:
                    raise ValueError("待替换提案已处理或变更，请重新检查")
                proposal_id = target_id
                replaced = True
                self._insert_audit_in_conn(
                    conn,
                    "approval",
                    "replace",
                    {"proposal_id": proposal_id, "kind": kind_val, "explicit": bool(replace_id)},
                    ts=now,
                )
            else:
                proposal_id = f"prop_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """
                    INSERT INTO approval_proposals (
                        id, kind, title, site, summary, agent_label, run_id, payload_json, secret_enc,
                        content_hash, status, target_id, review_note, created_at, updated_at, reviewed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', '', ?, ?, NULL)
                    """,
                    (
                        proposal_id,
                        kind_val,
                        title_val,
                        site_val,
                        summary_val,
                        agent_label_val,
                        run_id_val,
                        payload_json,
                        secret_enc,
                        content_hash,
                        now,
                        now,
                    ),
                )
                self._insert_audit_in_conn(
                    conn,
                    "approval",
                    "create",
                    {"proposal_id": proposal_id, "kind": kind_val},
                    ts=now,
                )
        created = self.get_proposal(proposal_id)
        assert created is not None
        if replaced:
            created["replaced"] = True
        return created

    def list_proposals(self, status: str = "pending") -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        status_val = (status or "").strip()
        if status_val:
            if status_val not in self.PROPOSAL_STATUSES:
                raise ValueError(f"无效的状态: {status_val}")
            clauses.append("status = ?")
            params.append(status_val)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, kind, title, site, summary, agent_label, run_id, payload_json, secret_enc,
                       content_hash, status, target_id, review_note, created_at, updated_at, reviewed_at
                FROM approval_proposals
                {where_sql}
                ORDER BY updated_at DESC, created_at DESC
                """,
                tuple(params),
            ).fetchall()
        return [self._format_proposal(r) for r in rows]

    def get_proposal(self, proposal_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, kind, title, site, summary, agent_label, run_id, payload_json, secret_enc,
                       content_hash, status, target_id, review_note, created_at, updated_at, reviewed_at
                FROM approval_proposals WHERE id = ?
                """,
                (proposal_id,),
            ).fetchone()
        return self._format_proposal(row) if row else None

    def reveal_proposal_secret(self, proposal_id: str, *, field: str = "all") -> dict[str, Any]:
        """解密单条凭据提案的密钥值供人工核对；调用方必须已做二次确认并写审计。"""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id, kind, site, title, payload_json, secret_enc, status FROM approval_proposals WHERE id = ?",
                (proposal_id,),
            ).fetchone()
        if not row:
            raise KeyError(proposal_id)
        if str(row["kind"]) != "credential":
            raise ValueError("该提案不包含密钥值")
        if str(row["status"]) != "pending":
            raise ValueError("该提案已处理，无法再查看密钥")
        secret_enc = str(row["secret_enc"] or "")
        if not secret_enc:
            raise ValueError("该提案没有可核对的密钥值")
        plain = self.decrypt_secret(secret_enc)
        res: dict[str, Any] = {
            "id": str(row["id"]),
            "site": str(row["site"] or ""),
            "title": str(row["title"] or ""),
            "secret": plain,
        }
        payload_obj = self._json_load(row["payload_json"], {})
        if isinstance(payload_obj, dict) and str(payload_obj.get("kind") or "").strip().lower() == "bank_card":
            try:
                card = parse_bank_card_secret(plain, require_cvv=False)
            except ValueError as exc:
                raise ValueError("银行卡密文数据损坏，无法解析指定字段") from exc
            res["cred_kind"] = "bank_card"
            if field == "card_number":
                res["secret"] = card.card_number
                res["card_secret"] = {
                    "card_number": card.card_number,
                    "card_number_formatted": card.formatted_number,
                    "expiry": card.expiry,
                }
            elif field == "cvv":
                res["secret"] = card.cvv
                res["card_secret"] = {"cvv": card.cvv}
            else:
                res["card_secret"] = {
                    "card_number": card.card_number,
                    "card_number_formatted": card.formatted_number,
                    "expiry": card.expiry,
                    "cvv": card.cvv,
                }
                res["secret"] = f"{card.formatted_number} · {card.expiry} · CVV {card.cvv or '—'}"
        return res

    def update_proposal(
        self,
        proposal_id: str,
        payload: dict[str, Any],
        summary: str | None = None,
        *,
        expected_hash: str | None = None,
    ) -> dict[str, Any]:
        with self._lock, self._connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT kind, title, site, payload_json, secret_enc, content_hash, status, summary FROM approval_proposals WHERE id = ?",
                (proposal_id,),
            ).fetchone()
            if not row:
                raise KeyError(proposal_id)
            if str(row["status"]) != "pending":
                raise ValueError("该提案已处理，无法再编辑")
            current_hash = str(row["content_hash"])
            if expected_hash is not None and not hmac.compare_digest(current_hash, str(expected_hash or "")):
                raise ValueError("提案内容已变更，请刷新后重新核对")
            kind_val = str(row["kind"])
            clean_payload = dict(payload) if isinstance(payload, dict) else {}
            next_title = (
                str(clean_payload.get("title") or "").strip()
                if kind_val in ("document", "source_code")
                else str(clean_payload.get("label") or "").strip()
            ) or str(row["title"])
            next_site = (
                str(clean_payload.get("site") or "").strip()
                if (kind_val == "source_code" and "site" in clean_payload and clean_payload.get("site") is not None)
                else (str(clean_payload.get("site") or "").strip() or str(row["site"]))
            )
            # Distinguish an explicitly cleared summary ("") from an omitted field (None / key absent),
            # and keep row summary + payload["summary"] strictly synchronized as one source of truth.
            if summary is not None:
                next_summary = summary.strip()
            elif kind_val == "document" and "summary" in clean_payload and clean_payload.get("summary") is not None:
                next_summary = str(clean_payload.get("summary") or "").strip()
            elif kind_val == "source_code" and "description" in clean_payload and clean_payload.get("description") is not None:
                next_summary = str(clean_payload.get("description") or "").strip()
            else:
                next_summary = str(row["summary"])
            if kind_val == "document":
                clean_tags = self._normalize_tags(clean_payload.get("tags")) if "tags" in clean_payload else []
                field_errors = validate_document_fields(title=next_title, summary=next_summary, tags=clean_tags)
                if field_errors:
                    raise ValueError("；".join(field_errors))
                if "tags" in clean_payload:
                    clean_payload["tags"] = clean_tags
                if "evidence" in clean_payload and not isinstance(clean_payload.get("evidence"), list):
                    clean_payload["evidence"] = []
                clean_payload["title"] = next_title
                clean_payload["site"] = next_site
                clean_payload["summary"] = next_summary
            if kind_val == "source_code":
                prev_payload = self._json_load(row["payload_json"], {})
                norm_site = normalize_document_site(next_site) if next_site else ""
                next_site = norm_site or next_site[:120]
                raw_lang = str(clean_payload.get("language") or prev_payload.get("language") or "").strip()
                raw_fname = str(clean_payload.get("filename") or prev_payload.get("filename") or "").strip()
                lang = infer_language_from_filename(raw_fname, explicit=raw_lang)
                fname = normalize_source_filename(raw_fname, language=lang, title=next_title)
                code_str = (
                    str(clean_payload["code"])
                    if ("code" in clean_payload and clean_payload["code"] is not None)
                    else str(prev_payload.get("code") or "")
                )
                clean_tags = (
                    self._normalize_tags(clean_payload.get("tags"))
                    if ("tags" in clean_payload and clean_payload.get("tags") is not None)
                    else self._normalize_tags(prev_payload.get("tags"))
                )
                src_errors = validate_source_fields(
                    title=next_title,
                    filename=fname,
                    language=lang,
                    description=next_summary,
                    code=code_str,
                    tags=clean_tags,
                )
                if src_errors:
                    raise ValueError("；".join(src_errors))
                clean_payload["title"] = next_title
                clean_payload["site"] = next_site
                clean_payload["filename"] = fname
                clean_payload["language"] = lang
                clean_payload["description"] = next_summary
                clean_payload["code"] = code_str
                clean_payload["tags"] = clean_tags
                raw_up = clean_payload.get("default_use_proxy")
                clean_payload["default_use_proxy"] = (
                    bool(prev_payload.get("default_use_proxy", True)) if raw_up is None else bool(raw_up)
                )
                clean_payload["default_proxy_region"] = (
                    str(clean_payload.get("default_proxy_region") or prev_payload.get("default_proxy_region") or "any").strip()
                    or "any"
                )
                raw_um = clean_payload.get("default_use_mail")
                clean_payload["default_use_mail"] = (
                    bool(prev_payload.get("default_use_mail", True)) if raw_um is None else bool(raw_um)
                )
                clean_payload["default_mail_provider"] = (
                    str(clean_payload.get("default_mail_provider") or prev_payload.get("default_mail_provider") or "any")
                    .strip()
                    .lower()
                    or "any"
                )
                raw_md = (
                    clean_payload.get("default_mail_domain")
                    if ("default_mail_domain" in clean_payload and clean_payload.get("default_mail_domain") is not None)
                    else prev_payload.get("default_mail_domain")
                )
                clean_payload["default_mail_domain"] = str(raw_md or "").strip().lower()
                preserved_source_id = str(clean_payload.get("source_id") or prev_payload.get("source_id") or "").strip()
                if preserved_source_id:
                    clean_payload["source_id"] = preserved_source_id
                preserved_run_id = str(clean_payload.get("source_run_id") or prev_payload.get("source_run_id") or "").strip()
                if preserved_run_id:
                    clean_payload["source_run_id"] = preserved_run_id
                clean_payload["params_schema"] = inspect_source_parameters(code_str, language=lang)
            if kind_val == "credential":
                for forbidden in ("card_number", "card_cvv", "cvv", "cvc", "security_code", "pan", "secret"):
                    clean_payload.pop(forbidden, None)
                prev_payload = self._json_load(row["payload_json"], {})
                prev_cred_kind = str(prev_payload.get("kind") or "account").strip().lower()
                next_cred_kind = str(clean_payload.get("kind") or prev_cred_kind).strip().lower()
                if next_cred_kind not in self.VAULT_KINDS:
                    raise ValueError(f"无效的凭据类型: {next_cred_kind}")
                if (prev_cred_kind == "bank_card") != (next_cred_kind == "bank_card"):
                    raise ValueError("禁止在审核阶段变更银行卡凭据类型")
                clean_payload["kind"] = next_cred_kind
                if next_cred_kind == "bank_card":
                    sec_plain = self.decrypt_secret(str(row["secret_enc"] or ""))
                    card = parse_bank_card_secret(sec_plain, require_cvv=False)
                    clean_payload["card_masked"] = card.masked_number
                    clean_payload["card_expiry"] = card.expiry
                    if card.brand:
                        clean_payload["card_brand"] = card.brand
                    else:
                        clean_payload.pop("card_brand", None)
            payload_json = json.dumps(clean_payload, ensure_ascii=False, sort_keys=True)
            next_hash = self._proposal_hash(
                kind_val,
                payload_json,
                str(row["secret_enc"]),
                title=next_title,
                site=next_site,
                summary=next_summary,
            )
            now = time.time()
            cur = conn.execute(
                """
                UPDATE approval_proposals
                SET title = ?, site = ?, payload_json = ?, summary = ?, content_hash = ?, updated_at = ?
                WHERE id = ? AND status = 'pending' AND content_hash = ?
                """,
                (
                    next_title,
                    next_site,
                    payload_json,
                    next_summary,
                    next_hash,
                    now,
                    proposal_id,
                    current_hash,
                ),
            )
            if cur.rowcount != 1:
                raise ValueError("提案内容已变更，请刷新后重新核对")
            self._insert_audit_in_conn(conn, "approval", "update", {"proposal_id": proposal_id}, ts=now)
        updated = self.get_proposal(proposal_id)
        assert updated is not None
        return updated

    def approve_proposal(
        self, proposal_id: str, *, expected_hash: str, note: str = ""
    ) -> dict[str, Any]:
        # Acquire SQLite write lock upfront (`BEGIN IMMEDIATE`) before reading the proposal so
        # concurrent connections cannot modify the proposal between SELECT and COMMIT.
        run_id_to_scrub = ""
        kind_val = ""
        with self._lock, self._connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT * FROM approval_proposals WHERE id = ?",
                (proposal_id,),
            ).fetchone()
            if not row:
                raise KeyError(proposal_id)
            if str(row["status"]) != "pending":
                raise ValueError("该提案已处理，无法重复批准")
            current_hash = str(row["content_hash"])
            if not hmac.compare_digest(current_hash, str(expected_hash or "")):
                raise ValueError("提案内容已变更，请刷新后重新核对")

            kind_val = str(row["kind"])
            payload = self._json_load(row["payload_json"], {})
            now = time.time()

            if kind_val == "document":
                raw_evidence = payload.get("evidence")
                # Row summary & payload["summary"] are kept synchronized on create/update;
                # prefer row["summary"] as the canonical reviewed summary when present.
                doc_summary = str(row["summary"] or "").strip()
                target_id, doc_site = self._insert_document_in_conn(
                    conn,
                    site=str(payload.get("site") or row["site"] or ""),
                    title=str(payload.get("title") or row["title"]),
                    summary=doc_summary,
                    body_md=str(payload.get("body_md") or ""),
                    tags=self._normalize_tags(payload.get("tags")),
                    confidence=str(payload.get("confidence") or "medium"),
                    source_run_id=str(row["run_id"] or ""),
                    evidence=list(raw_evidence) if isinstance(raw_evidence, list) else [],
                    now=now,
                )
                self._insert_audit_in_conn(conn, "document", "create", {"doc_id": target_id, "site": doc_site}, ts=now)
            elif kind_val == "source_code":
                src_desc = str(row["summary"] or payload.get("description") or "").strip()
                existing_src_id = str(payload.get("source_id") or "").strip()
                existing_src_row = (
                    conn.execute("SELECT * FROM source_scripts WHERE id = ?", (existing_src_id,)).fetchone()
                    if existing_src_id
                    else None
                )
                if existing_src_row is not None:
                    raw_site = str(payload.get("site") or row["site"] or existing_src_row["site"] or "").strip()
                    src_site = (normalize_document_site(raw_site) or raw_site[:120]) if raw_site else ""
                    title_val = str(payload.get("title") or row["title"] or existing_src_row["title"]).strip()
                    raw_lang = str(payload.get("language") or existing_src_row["language"] or "python").strip()
                    raw_fname = str(payload.get("filename") or existing_src_row["filename"] or "").strip()
                    lang_val = infer_language_from_filename(raw_fname, explicit=raw_lang)
                    fname_val = normalize_source_filename(raw_fname, language=lang_val, title=title_val)
                    code_val = str(payload.get("code") or "")
                    clean_tags = self._normalize_tags(payload.get("tags"))
                    errors = validate_source_fields(
                        title=title_val,
                        filename=fname_val,
                        language=lang_val,
                        description=src_desc,
                        code=code_val,
                        tags=clean_tags,
                    )
                    if errors:
                        raise ValueError("；".join(errors))
                    self._snapshot_source_revision_in_conn(conn, existing_src_row, reason="proposal", now=now)
                    next_ver = int(existing_src_row["version"] or 1) + 1
                    schema = inspect_source_parameters(code_val, language=lang_val)
                    conn.execute(
                        """
                        UPDATE source_scripts
                        SET site = ?, title = ?, filename = ?, language = ?, description = ?, code = ?, tags_json = ?,
                            default_use_proxy = ?, default_proxy_region = ?, default_use_mail = ?,
                            default_mail_provider = ?, default_mail_domain = ?,
                            code_lines = ?, code_bytes = ?, params_count = ?, runtime_hints_json = ?,
                            source_run_id = ?, version = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            src_site,
                            title_val,
                            fname_val,
                            lang_val,
                            src_desc,
                            code_val,
                            json.dumps(clean_tags, ensure_ascii=False),
                            1 if bool(payload.get("default_use_proxy", existing_src_row["default_use_proxy"])) else 0,
                            str(payload.get("default_proxy_region") or existing_src_row["default_proxy_region"] or "any").strip().lower() or "any",
                            1 if bool(payload.get("default_use_mail", existing_src_row["default_use_mail"])) else 0,
                            str(payload.get("default_mail_provider") or existing_src_row["default_mail_provider"] or "any").strip().lower() or "any",
                            str(payload.get("default_mail_domain") if payload.get("default_mail_domain") is not None else existing_src_row["default_mail_domain"] or "").strip().lower(),
                            len(code_val.splitlines()),
                            len(code_val.encode("utf-8")),
                            len(schema.get("params") or []),
                            json.dumps(schema.get("runtime_hints") or {}, ensure_ascii=False),
                            str(row["run_id"] or existing_src_row["source_run_id"] or ""),
                            next_ver,
                            now,
                            existing_src_id,
                        ),
                    )
                    target_id = existing_src_id
                    self._insert_audit_in_conn(
                        conn, "source", "proposal_update", {"source_id": target_id, "site": src_site, "version": next_ver}, ts=now
                    )
                else:
                    target_id, src_site = self._insert_source_script_in_conn(
                        conn,
                        site=str(payload.get("site") or row["site"] or ""),
                        title=str(payload.get("title") or row["title"]),
                        filename=str(payload.get("filename") or ""),
                        language=str(payload.get("language") or "python"),
                        description=src_desc,
                        code=str(payload.get("code") or ""),
                        tags=self._normalize_tags(payload.get("tags")),
                        default_use_proxy=bool(payload.get("default_use_proxy", True)),
                        default_proxy_region=str(payload.get("default_proxy_region") or "any"),
                        default_use_mail=bool(payload.get("default_use_mail", True)),
                        default_mail_provider=str(payload.get("default_mail_provider") or "any"),
                        default_mail_domain=str(payload.get("default_mail_domain") or ""),
                        source_run_id=str(row["run_id"] or ""),
                        now=now,
                    )
                    self._insert_audit_in_conn(
                        conn, "source", "create", {"source_id": target_id, "site": src_site}, ts=now
                    )
            elif kind_val == "credential":
                secret_plain = self.decrypt_secret(str(row["secret_enc"] or ""))
                if not secret_plain:
                    raise ValueError("凭据提案缺少密钥内容")
                target_id, entry_site, entry_source = self._insert_vault_entry_in_conn(
                    conn,
                    site=str(payload.get("site") or row["site"] or ""),
                    kind=str(payload.get("kind") or "account"),
                    label=str(payload.get("label") or row["title"]),
                    account=str(payload.get("account") or ""),
                    secret=secret_plain,
                    note=str(payload.get("note") or ""),
                    status=str(payload.get("status") or "active"),
                    source="agent",
                    now=now,
                )
                self._insert_audit_in_conn(
                    conn, "vault", "create", {"entry_id": target_id, "site": entry_site, "source": entry_source}, ts=now
                )
                run_id_to_scrub = str(row["run_id"] or "").strip()
            else:
                raise ValueError(f"无效的提案类型: {kind_val}")

            cur = conn.execute(
                """
                UPDATE approval_proposals
                SET status = 'approved', target_id = ?, review_note = ?, updated_at = ?, reviewed_at = ?
                WHERE id = ? AND status = 'pending' AND content_hash = ?
                """,
                (target_id, (note or "").strip(), now, now, proposal_id, current_hash),
            )
            if cur.rowcount != 1:
                raise ValueError("提案内容已变更，请刷新后重新核对")
            self._insert_audit_in_conn(
                conn,
                "approval",
                "approve",
                {"proposal_id": proposal_id, "kind": kind_val, "target_id": target_id},
                ts=now,
            )

        if kind_val == "credential":
            self.bump_secrets_version()
            if run_id_to_scrub:
                self.scrub_vault_secrets_from_runs([run_id_to_scrub])
        approved = self.get_proposal(proposal_id)
        assert approved is not None
        return approved

    def reject_proposal(
        self, proposal_id: str, *, note: str = "", expected_hash: str | None = None
    ) -> dict[str, Any]:
        with self._lock, self._connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT status, content_hash FROM approval_proposals WHERE id = ?",
                (proposal_id,),
            ).fetchone()
            if not row:
                raise KeyError(proposal_id)
            if str(row["status"]) != "pending":
                raise ValueError("该提案已处理，无法重复驳回")
            current_hash = str(row["content_hash"])
            if expected_hash is not None and not hmac.compare_digest(current_hash, str(expected_hash or "")):
                raise ValueError("提案内容已变更，请刷新后重新核对")
            now = time.time()
            cur = conn.execute(
                """
                UPDATE approval_proposals
                SET status = 'rejected', review_note = ?, updated_at = ?, reviewed_at = ?
                WHERE id = ? AND status = 'pending' AND content_hash = ?
                """,
                ((note or "").strip(), now, now, proposal_id, current_hash),
            )
            if cur.rowcount != 1:
                raise ValueError("提案内容已变更，请刷新后重新核对")
            self._insert_audit_in_conn(conn, "approval", "reject", {"proposal_id": proposal_id}, ts=now)
        rejected = self.get_proposal(proposal_id)
        assert rejected is not None
        return rejected

    def count_pending_proposals(self) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM approval_proposals WHERE status = 'pending'"
            ).fetchone()
        return int(row[0] if row else 0)

    def get_proposal_baseline(self, proposal_id: str) -> dict[str, Any] | None:
        """Return the closest existing archived document/source version for read-only diff review.

        Always returns None for credential proposals so secrets are never compared or exposed.
        Raises KeyError when the proposal itself does not exist.
        """
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, kind, title, site, payload_json, status, target_id, reviewed_at
                FROM approval_proposals
                WHERE id = ?
                """,
                (proposal_id,),
            ).fetchone()
            if not row:
                raise KeyError(proposal_id)

            kind = str(row["kind"] or "")
            if kind not in ("document", "source_code"):
                return None

            payload = self._json_load(row["payload_json"], {})
            if not isinstance(payload, dict):
                payload = {}
            is_approved = str(row["status"] or "") == "approved"
            exclude_id = str(row["target_id"] or "").strip() if is_approved else ""
            reviewed_cutoff = (
                float(row["reviewed_at"])
                if is_approved and row["reviewed_at"] is not None
                else None
            )
            cutoff_sql = " AND created_at <= ?" if reviewed_cutoff is not None else ""
            cutoff_params: tuple[Any, ...] = (reviewed_cutoff,) if reviewed_cutoff is not None else ()

            raw_site = str(payload.get("site") or row["site"] or "").strip()
            site = normalize_document_site(raw_site) or raw_site

            if kind == "document":
                title = str(payload.get("title") or row["title"] or "").strip()
                doc = None
                match_kind = "exact"
                if title and site:
                    doc = conn.execute(
                        f"""
                        SELECT id, site, title, summary, body_md, tags_json, version, updated_at
                        FROM research_documents
                        WHERE LOWER(site) = LOWER(?) AND LOWER(title) = LOWER(?) AND id != ?{cutoff_sql}
                        ORDER BY updated_at DESC, version DESC
                        LIMIT 1
                        """,
                        (site, title, exclude_id, *cutoff_params),
                    ).fetchone()
                elif title:
                    doc = conn.execute(
                        f"""
                        SELECT id, site, title, summary, body_md, tags_json, version, updated_at
                        FROM research_documents
                        WHERE site = '' AND LOWER(title) = LOWER(?) AND id != ?{cutoff_sql}
                        ORDER BY updated_at DESC, version DESC
                        LIMIT 1
                        """,
                        (title, exclude_id, *cutoff_params),
                    ).fetchone()
                if not doc and site:
                    match_kind = "same_site"
                    doc = conn.execute(
                        f"""
                        SELECT id, site, title, summary, body_md, tags_json, version, updated_at
                        FROM research_documents
                        WHERE LOWER(site) = LOWER(?) AND id != ?{cutoff_sql}
                        ORDER BY updated_at DESC, version DESC
                        LIMIT 1
                        """,
                        (site, exclude_id, *cutoff_params),
                    ).fetchone()
                if not doc:
                    return None
                return {
                    "kind": "document",
                    "match_kind": match_kind,
                    "id": str(doc["id"]),
                    "site": str(doc["site"] or ""),
                    "title": str(doc["title"] or ""),
                    "summary": str(doc["summary"] or ""),
                    "body_md": str(doc["body_md"] or ""),
                    "tags": self._json_load(doc["tags_json"], []),
                    "version": int(doc["version"] or 1),
                    "updated_at": float(doc["updated_at"] or 0.0),
                }

            # kind == "source_code"
            target_source_id = str(payload.get("source_id") or "").strip()
            if target_source_id:
                if is_approved:
                    rev = conn.execute(
                        f"""
                        SELECT source_id, version, title, filename, language, description, code, tags_json, created_at
                        FROM source_revisions
                        WHERE source_id = ?{cutoff_sql}
                        ORDER BY created_at DESC, version DESC
                        LIMIT 1
                        """,
                        (target_source_id, *cutoff_params),
                    ).fetchone()
                    if rev:
                        return {
                            "kind": "source_code",
                            "match_kind": "exact",
                            "id": str(rev["source_id"]),
                            "site": site,
                            "title": str(rev["title"] or ""),
                            "filename": str(rev["filename"] or ""),
                            "language": str(rev["language"] or "python"),
                            "description": str(rev["description"] or ""),
                            "code": str(rev["code"] or ""),
                            "tags": self._json_load(rev["tags_json"], []),
                            "version": int(rev["version"] or 1),
                            "updated_at": float(rev["created_at"] or 0.0),
                        }
                else:
                    direct_src = conn.execute(
                        """
                        SELECT id, site, title, filename, language, description, code, tags_json, version, updated_at
                        FROM source_scripts
                        WHERE id = ?
                        LIMIT 1
                        """,
                        (target_source_id,),
                    ).fetchone()
                    if direct_src:
                        return {
                            "kind": "source_code",
                            "match_kind": "exact",
                            "id": str(direct_src["id"]),
                            "site": str(direct_src["site"] or ""),
                            "title": str(direct_src["title"] or ""),
                            "filename": str(direct_src["filename"] or ""),
                            "language": str(direct_src["language"] or "python"),
                            "description": str(direct_src["description"] or ""),
                            "code": str(direct_src["code"] or ""),
                            "tags": self._json_load(direct_src["tags_json"], []),
                            "version": int(direct_src["version"] or 1),
                            "updated_at": float(direct_src["updated_at"] or 0.0),
                        }

            title = str(payload.get("title") or row["title"] or "").strip()
            filename = str(payload.get("filename") or "").strip()
            is_generic_filename = filename.lower() in self._GENERIC_SOURCE_FILENAMES
            src = None
            match_kind = "exact"
            if site and filename and not is_generic_filename:
                src = conn.execute(
                    f"""
                    SELECT id, site, title, filename, language, description, code, tags_json, version, updated_at
                    FROM source_scripts
                    WHERE LOWER(site) = LOWER(?) AND LOWER(filename) = LOWER(?) AND id != ?{cutoff_sql}
                    ORDER BY updated_at DESC, version DESC
                    LIMIT 1
                    """,
                    (site, filename, exclude_id, *cutoff_params),
                ).fetchone()
            elif filename and not site and not is_generic_filename:
                src = conn.execute(
                    f"""
                    SELECT id, site, title, filename, language, description, code, tags_json, version, updated_at
                    FROM source_scripts
                    WHERE site = '' AND LOWER(filename) = LOWER(?) AND id != ?{cutoff_sql}
                    ORDER BY updated_at DESC, version DESC
                    LIMIT 1
                    """,
                    (filename, exclude_id, *cutoff_params),
                ).fetchone()
            if not src and title and site:
                src = conn.execute(
                    f"""
                    SELECT id, site, title, filename, language, description, code, tags_json, version, updated_at
                    FROM source_scripts
                    WHERE LOWER(site) = LOWER(?) AND LOWER(title) = LOWER(?) AND id != ?{cutoff_sql}
                    ORDER BY updated_at DESC, version DESC
                    LIMIT 1
                    """,
                    (site, title, exclude_id, *cutoff_params),
                ).fetchone()
            elif not src and title and not site:
                src = conn.execute(
                    f"""
                    SELECT id, site, title, filename, language, description, code, tags_json, version, updated_at
                    FROM source_scripts
                    WHERE site = '' AND LOWER(title) = LOWER(?) AND id != ?{cutoff_sql}
                    ORDER BY updated_at DESC, version DESC
                    LIMIT 1
                    """,
                    (title, exclude_id, *cutoff_params),
                ).fetchone()
            if not src and site:
                match_kind = "same_site"
                src = conn.execute(
                    f"""
                    SELECT id, site, title, filename, language, description, code, tags_json, version, updated_at
                    FROM source_scripts
                    WHERE LOWER(site) = LOWER(?) AND id != ?{cutoff_sql}
                    ORDER BY updated_at DESC, version DESC
                    LIMIT 1
                    """,
                    (site, exclude_id, *cutoff_params),
                ).fetchone()
            if not src:
                return None
            return {
                "kind": "source_code",
                "match_kind": match_kind,
                "id": str(src["id"]),
                "site": str(src["site"] or ""),
                "title": str(src["title"] or ""),
                "filename": str(src["filename"] or ""),
                "language": str(src["language"] or "python"),
                "description": str(src["description"] or ""),
                "code": str(src["code"] or ""),
                "tags": self._json_load(src["tags_json"], []),
                "version": int(src["version"] or 1),
                "updated_at": float(src["updated_at"] or 0.0),
            }
