"""Retained tool results for oversized tool output.

Replacing a huge tool result with a bare truncation breaks the model's input: it gets half
a JSON document and no way to ask for the rest. This store keeps the full serialized result
on disk and hands the model a structural summary plus an evidence id it can page through.

Kept in the host data dir (never the sandbox) and pruned by age, so a long-running install
cannot grow without bound.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

_EVIDENCE_RE = re.compile(r"^ev_[A-Za-z0-9]{8,40}$")
_MAX_AGE_SECONDS = 7 * 24 * 3600
_MAX_FILES_PER_RUN = 200


def _safe_run_dir(root: Path, run_id: str) -> Path:
    """Resolve the per-run directory, refusing anything that could escape `root`."""
    clean = re.sub(r"[^A-Za-z0-9_-]+", "_", run_id or "").strip("._-") or "unknown"
    target = (root / clean).resolve()
    root_resolved = root.resolve()
    if not str(target).startswith(str(root_resolved) + os.sep):
        raise ValueError("非法的 run_id")
    return target


def summarize(value: Any, *, depth: int = 0, max_keys: int = 24) -> Any:
    """Describe the shape of a value without reproducing it.

    For a HAR-like structure the model needs to know "network.entries has 120 items, each
    about 400 chars" far more than it needs the bytes themselves.
    """
    if depth >= 3:
        return _describe_scalar(value)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= max_keys:
                out["…"] = f"还有 {len(value) - max_keys} 个键未列出"
                break
            out[str(k)] = summarize(v, depth=depth + 1, max_keys=max_keys)
        return out
    if isinstance(value, list):
        if not value:
            return {"type": "array", "length": 0}
        sizes = [len(json.dumps(item, ensure_ascii=False)) for item in value[:50]]
        return {
            "type": "array",
            "length": len(value),
            "item_chars_avg": round(sum(sizes) / len(sizes)) if sizes else 0,
            "first_item": summarize(value[0], depth=depth + 1, max_keys=max_keys),
        }
    return _describe_scalar(value)


def _describe_scalar(value: Any) -> Any:
    if isinstance(value, str):
        return {"type": "string", "chars": len(value)}
    if isinstance(value, bool):
        return {"type": "bool"}
    if isinstance(value, (int, float)):
        return {"type": "number"}
    if value is None:
        return {"type": "null"}
    return {"type": type(value).__name__}


def _dig(value: Any, path: str) -> Any:
    """Walk a dotted path with numeric list indexes, e.g. `network.entries.3`."""
    cur = value
    if not path:
        return cur
    for part in path.split("."):
        if part == "":
            continue
        if isinstance(cur, dict):
            if part not in cur:
                raise KeyError(f"路径不存在：{part}")
            cur = cur[part]
        elif isinstance(cur, list):
            try:
                idx = int(part)
            except ValueError as exc:
                raise KeyError(f"列表索引必须是数字：{part}") from exc
            if idx < 0 or idx >= len(cur):
                raise KeyError(f"索引越界：{part}（长度 {len(cur)}）")
            cur = cur[idx]
        else:
            raise KeyError(f"路径无法继续深入：{part}（当前是 {type(cur).__name__}）")
    return cur


class EvidenceStore:
    """Stores oversized tool results and serves pages of them back to the agent."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _run_dir(self, run_id: str) -> Path:
        return _safe_run_dir(self.root, run_id)

    def put(self, run_id: str, payload: Any, *, tool: str) -> dict[str, Any]:
        """Persist one oversized result and return the reference the model receives."""
        run_dir = self._run_dir(run_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        ev_id = f"ev_{uuid.uuid4().hex[:16]}"
        serialized = json.dumps(payload, ensure_ascii=False)
        record = {
            "evidence_id": ev_id,
            "tool": tool,
            "created_at": time.time(),
            "chars": len(serialized),
            "sha256": hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:16],
            "payload": payload,
        }
        (run_dir / f"{ev_id}.json").write_text(
            json.dumps(record, ensure_ascii=False), encoding="utf-8"
        )
        self._prune(run_dir)
        return {
            "truncated": True,
            "evidence_id": ev_id,
            "tool": tool,
            "total_chars": len(serialized),
            "summary": summarize(payload),
            "hint": (
                "完整结果已保存在服务端。用 result_read(evidence_id, path) 按路径取具体字段，"
                "例如 path='network.entries.3'；先用 summary 判断该取哪一块，不要整份读取。"
            ),
        }

    def read(
        self,
        run_id: str,
        evidence_id: str,
        *,
        path: str = "",
        offset: int = 0,
        limit: int = 8000,
    ) -> dict[str, Any]:
        if not _EVIDENCE_RE.match(evidence_id or ""):
            raise ValueError("非法的 evidence_id")
        fp = self._run_dir(run_id) / f"{evidence_id}.json"
        if not fp.is_file():
            raise KeyError(f"证据不存在或已过期：{evidence_id}")
        record = json.loads(fp.read_text(encoding="utf-8"))
        node = _dig(record.get("payload"), path)
        if isinstance(node, str):
            text = node
        else:
            text = json.dumps(node, ensure_ascii=False, indent=2)
        total = len(text)
        start = max(0, int(offset or 0))
        span = max(1, min(int(limit or 8000), 40000))
        chunk = text[start : start + span]
        result: dict[str, Any] = {
            "evidence_id": evidence_id,
            "path": path,
            "offset": start,
            "returned_chars": len(chunk),
            "total_chars": total,
            "content": chunk,
        }
        if start + len(chunk) < total:
            result["next_offset"] = start + len(chunk)
            result["note"] = f"还有 {total - start - len(chunk)} 字符，继续读取请用 offset={start + len(chunk)}。"
        return result

    def _prune(self, run_dir: Path) -> None:
        cutoff = time.time() - _MAX_AGE_SECONDS
        files: list[Path] = []
        try:
            for fp in run_dir.glob("ev_*.json"):
                try:
                    if fp.stat().st_mtime < cutoff:
                        fp.unlink(missing_ok=True)
                        continue
                except OSError:
                    continue
                files.append(fp)
        except OSError:
            return
        if len(files) <= _MAX_FILES_PER_RUN:
            return
        files.sort(key=lambda p: p.stat().st_mtime)
        for fp in files[: len(files) - _MAX_FILES_PER_RUN]:
            try:
                fp.unlink(missing_ok=True)
            except OSError:
                pass

    def purge_run(self, run_id: str) -> None:
        """Drop everything retained for a run that was deleted."""
        run_dir = self._run_dir(run_id)
        if not run_dir.is_dir():
            return
        for fp in run_dir.glob("ev_*.json"):
            try:
                fp.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            run_dir.rmdir()
        except OSError:
            pass
