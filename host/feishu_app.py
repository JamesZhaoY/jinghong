"""Feishu / Lark Self-Built App interactive card sender and in-chat callback handler.

Supports both Feishu China (``open.feishu.cn``) and Lark International
(``open.larksuite.com``) with zero extra runtime dependencies (stdlib + ``httpx`` +
``websockets``):

- Outbound Interactive Card 2.0 messages via OpenAPI ``im/v1/messages`` with
  per-credential ``tenant_access_token`` caching.
- Inbound ``card.action.trigger`` v2 (and legacy card action) callbacks via:
  1. **WebSocket Long Connection** (``POST /callback/ws/endpoint`` + ``pbbp2.Frame``
     binary protocol) — ideal for local/self-hosted deployments without a public URL.
  2. **HTTP Callback** (``POST /api/public/feishu/callback``) — supports
     ``url_verification``, ``X-Lark-Signature`` SHA-256 verification, Verification Token
     checking, and AES-256-CBC encrypted event bodies.

All card button actions reuse ``RemoteApprovalManager`` for single-use atomic token
consumption, constant-time HMAC verification, ``request_id``/``event_seq`` binding,
and audit logging. No secret, token, or raw upstream response body is ever leaked
in errors, API responses, or logs.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import inspect
import json
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, urlsplit

import httpx
import websockets

from .notifications import (
    DEFAULT_TIMEOUT_SEC,
    NotificationError,
    _build_safe_transport,
    resolve_public_ips,
)

FEISHU_MODES: tuple[str, ...] = ("webhook", "app")
DEFAULT_FEISHU_MODE = "webhook"

FEISHU_DOMAINS: dict[str, str] = {
    "feishu": "https://open.feishu.cn",
    "lark": "https://open.larksuite.com",
}
DEFAULT_FEISHU_DOMAIN = "lark"

FEISHU_CALLBACK_MODES: tuple[str, ...] = ("long_connection", "webhook")
DEFAULT_FEISHU_CALLBACK_MODE = "long_connection"

FEISHU_RECEIVE_ID_TYPES: tuple[str, ...] = ("chat_id", "open_id", "user_id", "email")
DEFAULT_FEISHU_RECEIVE_ID_TYPE = "open_id"

_APP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,80}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.@+-]{2,128}$")
_OPEN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,80}$")
_MAX_ALLOWED_OPEN_IDS = 32
_MAX_FRAME_BYTES = 2 * 1024 * 1024
_MAX_HEADER_COUNT = 64
_MAX_CHUNKS_CACHE = 32
_CHUNK_TTL_SEC = 30.0


# ---------------------------------------------------------------------------
# Normalizers & Validators
# ---------------------------------------------------------------------------


def normalize_feishu_mode(raw: str) -> str:
    val = (raw or "").strip().lower() or DEFAULT_FEISHU_MODE
    if val not in FEISHU_MODES:
        raise NotificationError("不支持的飞书/Lark 接入模式", code="INVALID_FEISHU_MODE")
    return val


def normalize_feishu_domain(raw: str) -> str:
    val = (raw or "").strip().lower() or DEFAULT_FEISHU_DOMAIN
    if val not in FEISHU_DOMAINS:
        raise NotificationError("不支持的飞书/Lark 区域域名", code="INVALID_FEISHU_DOMAIN")
    return val


def feishu_api_base(domain: str) -> str:
    return FEISHU_DOMAINS[normalize_feishu_domain(domain)]


def normalize_feishu_callback_mode(raw: str) -> str:
    val = (raw or "").strip().lower() or DEFAULT_FEISHU_CALLBACK_MODE
    if val not in FEISHU_CALLBACK_MODES:
        raise NotificationError("不支持的飞书/Lark 回调通道", code="INVALID_FEISHU_CALLBACK_MODE")
    return val


def normalize_feishu_receive_id_type(raw: str) -> str:
    val = (raw or "").strip().lower() or DEFAULT_FEISHU_RECEIVE_ID_TYPE
    if val not in FEISHU_RECEIVE_ID_TYPES:
        raise NotificationError("不支持的接收对象类型", code="INVALID_FEISHU_RECEIVE_ID_TYPE")
    return val


def validate_feishu_app_id(raw: str) -> str:
    val = (raw or "").strip()
    if not val or not _APP_ID_RE.fullmatch(val):
        raise NotificationError("飞书/Lark App ID 格式无效", code="INVALID_FEISHU_APP_ID")
    return val


def validate_feishu_receive_id(raw: str, receive_id_type: str = "") -> str:
    val = (raw or "").strip()
    if not val or not _SAFE_ID_RE.fullmatch(val):
        raise NotificationError("飞书/Lark 接收对象 ID 格式无效", code="INVALID_FEISHU_RECEIVE_ID")
    if receive_id_type == "email" and "@" not in val:
        raise NotificationError("接收邮箱地址格式无效", code="INVALID_FEISHU_RECEIVE_ID")
    return val


def normalize_feishu_allowed_open_ids(raw: Any) -> list[str]:
    if raw is None:
        return []
    items: list[str]
    if isinstance(raw, str):
        items = [part.strip() for part in re.split(r"[\s,;]+", raw) if part.strip()]
    elif isinstance(raw, list):
        items = [str(part or "").strip() for part in raw if str(part or "").strip()]
    else:
        raise NotificationError("允许审批的用户 Open ID 列表格式无效", code="INVALID_ALLOWED_OPEN_IDS")
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not _OPEN_ID_RE.fullmatch(item):
            raise NotificationError("允许审批的用户 Open ID 格式无效", code="INVALID_ALLOWED_OPEN_IDS")
        if item not in seen:
            seen.add(item)
            out.append(item)
        if len(out) >= _MAX_ALLOWED_OPEN_IDS:
            break
    return out


# ---------------------------------------------------------------------------
# Pure-Python AES-256-CBC decryptor (FIPS-197) for optional Encrypt Key
# ---------------------------------------------------------------------------

_AES_SBOX: tuple[int, ...] = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)
_AES_INV_SBOX: list[int] = [0] * 256
for _i, _v in enumerate(_AES_SBOX):
    _AES_INV_SBOX[_v] = _i
_AES_RCON: tuple[int, ...] = (0x00, 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40)


def _gmul(a: int, b: int) -> int:
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1B
        b >>= 1
    return p


def _aes256_expand_key(key: bytes) -> list[list[int]]:
    w = [list(key[i : i + 4]) for i in range(0, 32, 4)]
    for i in range(8, 60):
        temp = list(w[i - 1])
        if i % 8 == 0:
            temp = [
                _AES_SBOX[temp[1]] ^ _AES_RCON[i // 8],
                _AES_SBOX[temp[2]],
                _AES_SBOX[temp[3]],
                _AES_SBOX[temp[0]],
            ]
        elif i % 8 == 4:
            temp = [_AES_SBOX[b] for b in temp]
        prev = w[i - 8]
        w.append([prev[j] ^ temp[j] for j in range(4)])
    return [sum(w[r * 4 : (r + 1) * 4], []) for r in range(15)]


def _aes256_decrypt_block(block: bytes, round_keys: list[list[int]]) -> bytes:
    s = [block[i] ^ round_keys[14][i] for i in range(16)]
    for rnd in range(13, -1, -1):
        # InvShiftRows (column-major state)
        s = [
            s[0], s[13], s[10], s[7],
            s[4], s[1], s[14], s[11],
            s[8], s[5], s[2], s[15],
            s[12], s[9], s[6], s[3],
        ]
        # InvSubBytes
        s = [_AES_INV_SBOX[b] for b in s]
        # AddRoundKey
        rk = round_keys[rnd]
        s = [s[i] ^ rk[i] for i in range(16)]
        if rnd > 0:
            # InvMixColumns
            ns = [0] * 16
            for c in range(0, 16, 4):
                a0, a1, a2, a3 = s[c], s[c + 1], s[c + 2], s[c + 3]
                ns[c] = _gmul(a0, 14) ^ _gmul(a1, 11) ^ _gmul(a2, 13) ^ _gmul(a3, 9)
                ns[c + 1] = _gmul(a0, 9) ^ _gmul(a1, 14) ^ _gmul(a2, 11) ^ _gmul(a3, 13)
                ns[c + 2] = _gmul(a0, 13) ^ _gmul(a1, 9) ^ _gmul(a2, 14) ^ _gmul(a3, 11)
                ns[c + 3] = _gmul(a0, 11) ^ _gmul(a1, 13) ^ _gmul(a2, 9) ^ _gmul(a3, 14)
            s = ns
    return bytes(s)


def decrypt_feishu_event(encrypt_b64: str, encrypt_key: str) -> bytes:
    """Decrypt a Feishu/Lark AES-256-CBC encrypted callback body with strict PKCS#7 unpadding."""
    if not encrypt_key:
        raise ValueError("未配置 Encrypt Key，无法解密回调载荷")
    try:
        raw = base64.b64decode(encrypt_b64, validate=True)
    except Exception as exc:
        raise ValueError("回调密文 Base64 格式无效") from exc
    if len(raw) < 32 or (len(raw) - 16) % 16 != 0:
        raise ValueError("回调密文长度无效")
    key = hashlib.sha256(encrypt_key.encode("utf-8")).digest()
    round_keys = _aes256_expand_key(key)
    prev = raw[:16]
    out = bytearray()
    for offset in range(16, len(raw), 16):
        ct = raw[offset : offset + 16]
        pt_blk = _aes256_decrypt_block(ct, round_keys)
        out.extend(pt_blk[i] ^ prev[i] for i in range(16))
        prev = ct
    pad = out[-1]
    if pad < 1 or pad > 16 or any(b != pad for b in out[-pad:]):
        raise ValueError("回调密文解密失败（Encrypt Key 不匹配或填充无效）")
    return bytes(out[:-pad])


def verify_feishu_callback_signature(
    *,
    raw_body: bytes,
    timestamp: str,
    nonce: str,
    signature: str,
    encrypt_key: str,
    max_skew_sec: int = 0,
    now: float | None = None,
) -> bool:
    """Verify Feishu/Lark ``X-Lark-Signature`` SHA-256 header in constant time."""
    ts = (timestamp or "").strip()
    nc = (nonce or "").strip()
    sig = (signature or "").strip().lower()
    if not ts or not nc or not sig or not encrypt_key:
        return False
    if max_skew_sec > 0:
        try:
            ts_int = int(ts)
        except ValueError:
            return False
        cur_ts = time.time() if now is None else float(now)
        if abs(cur_ts - ts_int) > max_skew_sec:
            return False
    digest = hashlib.sha256((ts + nc + encrypt_key).encode("utf-8") + raw_body).hexdigest()
    return hmac.compare_digest(sig, digest)


# ---------------------------------------------------------------------------
# Pure-Python pbbp2.Frame proto2 codec (matches larksuite/oapi-sdk-python)
# ---------------------------------------------------------------------------

FRAME_TYPE_CONTROL = 0
FRAME_TYPE_DATA = 1
MSG_TYPE_EVENT = "event"
MSG_TYPE_CARD = "card"
MSG_TYPE_PING = "ping"
MSG_TYPE_PONG = "pong"

HEADER_TYPE = "type"
HEADER_MESSAGE_ID = "message_id"
HEADER_SUM = "sum"
HEADER_SEQ = "seq"
HEADER_TRACE_ID = "trace_id"
HEADER_BIZ_RT = "biz_rt"


@dataclass
class Pbbp2Frame:
    seq_id: int = 0
    log_id: int = 0
    service: int = 0
    method: int = 0
    headers: list[tuple[str, str]] = field(default_factory=list)
    payload_encoding: str = ""
    payload_type: str = ""
    payload: bytes = b""
    log_id_new: str = ""

    def header_value(self, key: str, default: str = "") -> str:
        for k, v in self.headers:
            if k == key:
                return v
        return default

    def set_header(self, key: str, value: str) -> None:
        self.headers.append((str(key), str(value)))


def _enc_varint(val: int) -> bytes:
    n = val & 0xFFFFFFFFFFFFFFFF
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _dec_varint(buf: memoryview, pos: int) -> tuple[int, int]:
    shift = 0
    val = 0
    end = len(buf)
    while pos < end:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
        if shift > 64:
            raise ValueError("pbbp2 varint overflow")
    raise ValueError("pbbp2 truncated varint")


def _enc_bytes_field(field_num: int, data: bytes) -> bytes:
    tag = _enc_varint((field_num << 3) | 2)
    return tag + _enc_varint(len(data)) + data


def _enc_varint_field(field_num: int, val: int) -> bytes:
    return _enc_varint((field_num << 3) | 0) + _enc_varint(val)


def encode_frame(frame: Pbbp2Frame) -> bytes:
    parts = [
        _enc_varint_field(1, frame.seq_id),
        _enc_varint_field(2, frame.log_id),
        _enc_varint_field(3, frame.service),
        _enc_varint_field(4, frame.method),
    ]
    for k, v in frame.headers:
        hb = _enc_bytes_field(1, k.encode("utf-8")) + _enc_bytes_field(2, v.encode("utf-8"))
        parts.append(_enc_bytes_field(5, hb))
    if frame.payload_encoding:
        parts.append(_enc_bytes_field(6, frame.payload_encoding.encode("utf-8")))
    if frame.payload_type:
        parts.append(_enc_bytes_field(7, frame.payload_type.encode("utf-8")))
    if frame.payload:
        parts.append(_enc_bytes_field(8, frame.payload))
    if frame.log_id_new:
        parts.append(_enc_bytes_field(9, frame.log_id_new.encode("utf-8")))
    return b"".join(parts)


def _decode_header(data: memoryview) -> tuple[str, str]:
    pos = 0
    end = len(data)
    key = ""
    val = ""
    while pos < end:
        tag, pos = _dec_varint(data, pos)
        fnum, wtype = tag >> 3, tag & 0x7
        if wtype == 2:
            ln, pos = _dec_varint(data, pos)
            if pos + ln > end:
                raise ValueError("pbbp2 truncated header field")
            raw = bytes(data[pos : pos + ln])
            pos += ln
            if fnum == 1:
                key = raw.decode("utf-8", errors="replace")
            elif fnum == 2:
                val = raw.decode("utf-8", errors="replace")
        elif wtype == 0:
            _, pos = _dec_varint(data, pos)
        else:
            raise ValueError("pbbp2 unsupported header wire type")
    return key, val


def decode_frame(raw: bytes) -> Pbbp2Frame:
    if len(raw) > _MAX_FRAME_BYTES:
        raise ValueError("pbbp2 frame exceeds size limit")
    buf = memoryview(raw)
    pos = 0
    end = len(buf)
    frame = Pbbp2Frame()
    while pos < end:
        tag, pos = _dec_varint(buf, pos)
        fnum, wtype = tag >> 3, tag & 0x7
        if wtype == 0:
            val, pos = _dec_varint(buf, pos)
            if fnum == 1:
                frame.seq_id = val
            elif fnum == 2:
                frame.log_id = val
            elif fnum == 3:
                frame.service = val if val < (1 << 31) else val - (1 << 32)
            elif fnum == 4:
                frame.method = val if val < (1 << 31) else val - (1 << 32)
        elif wtype == 2:
            ln, pos = _dec_varint(buf, pos)
            if pos + ln > end:
                raise ValueError("pbbp2 truncated field")
            slice_mv = buf[pos : pos + ln]
            pos += ln
            if fnum == 5:
                if len(frame.headers) >= _MAX_HEADER_COUNT:
                    raise ValueError("pbbp2 too many headers")
                frame.headers.append(_decode_header(slice_mv))
            elif fnum == 6:
                frame.payload_encoding = bytes(slice_mv).decode("utf-8", errors="replace")
            elif fnum == 7:
                frame.payload_type = bytes(slice_mv).decode("utf-8", errors="replace")
            elif fnum == 8:
                frame.payload = bytes(slice_mv)
            elif fnum == 9:
                frame.log_id_new = bytes(slice_mv).decode("utf-8", errors="replace")
        elif wtype == 1:
            pos += 8
        elif wtype == 5:
            pos += 4
        else:
            raise ValueError("pbbp2 unsupported wire type")
        if pos > end:
            raise ValueError("pbbp2 buffer overrun")
    return frame


# ---------------------------------------------------------------------------
# Interactive Card 2.0 builders
# ---------------------------------------------------------------------------


def _md_escape(text: Any, limit: int = 300) -> str:
    s = str(text or "").strip()
    if len(s) > limit:
        s = s[: limit - 1] + "…"
    return s.replace("<", "＜").replace(">", "＞")


def _card_shell(*, title: str, template: str, elements: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "width_mode": "default",
        },
        "header": {
            "title": {"tag": "plain_text", "content": str(title or "Jinghong 通知")[:120]},
            "template": template,
        },
        "body": {
            "elements": elements,
        },
    }


def _meta_markdown(*, event: str, run_id: str = "", site: str = "", status: str = "") -> str:
    bits: list[str] = []
    if event:
        bits.append(f"**事件**：`{_md_escape(event, 64)}`")
    if site:
        bits.append(f"**站点**：{_md_escape(site, 120)}")
    if status:
        bits.append(f"**状态**：`{_md_escape(status, 64)}`")
    if run_id:
        bits.append(f"**运行 ID**：`{_md_escape(run_id, 64)}`")
    return " · ".join(bits)


def build_notification_card(
    *,
    event: str,
    title: str,
    summary: str,
    run_id: str = "",
    site: str = "",
    status: str = "",
    action_url: str = "",
    card_ctx: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a Feishu/Lark Interactive Card 2.0 payload with optional in-chat approval actions."""
    ctx = card_ctx if isinstance(card_ctx, dict) else {}
    token = str(ctx.get("token") or "").strip()
    mode = str(ctx.get("mode") or "").strip()
    safe_https_url = action_url if action_url.startswith("https://") else ""

    if mode == "reference" and token:
        ref_kind = str(ctx.get("ref_kind") or "vault")
        is_cvv = bool(ctx.get("is_cvv"))
        is_watchdog = bool(ctx.get("is_watchdog"))
        allow_session = bool(ctx.get("allow_session_scope", True)) and not is_cvv and not is_watchdog
        target_label = _md_escape(ctx.get("target_label") or "-", 120)
        ref_site = _md_escape(ctx.get("site") or site or "通用", 120)
        req_id = str(ctx.get("request_id") or "").strip()
        if is_cvv:
            header_title = "银行卡 CVV 一次性授权"
            header_tpl = "orange"
            kind_lbl = "银行卡安全码（CVV）"
            desc_text = "AI 请求一次性读取银行卡安全码（CVV），审批仅本次生效。"
        elif is_watchdog:
            header_title = "看门狗高风险动作确认"
            header_tpl = "red"
            kind_lbl = "系统看门狗"
            wd_rule = str(ctx.get("rule_id") or "").strip()
            wd_level = str(ctx.get("risk_level") or "").strip()
            wd_note = str(ctx.get("risk_note") or "").strip()
            wd_reason = str(ctx.get("reason_text") or "").strip()
            if wd_note:
                prefix = f"规则 `{_md_escape(wd_rule, 64)}`" if wd_rule else "高风险动作"
                if wd_level:
                    prefix += f"（{_md_escape(wd_level, 24)}）"
                desc_text = f"{prefix}：{_md_escape(wd_note, 400)}\n本次确认仅对当前动作生效。"
            elif wd_reason:
                desc_text = _md_escape(wd_reason, 400)
            else:
                desc_text = "检测到高风险动作，需人工确认后仅本次放行。"
            action_target = _md_escape(ctx.get("action_target") or "", 160)
            if action_target and action_target != target_label:
                target_label = f"{target_label}（{action_target}）"
        else:
            header_title = "引用授权确认"
            header_tpl = "blue"
            kind_lbl = (
                "保险库凭据"
                if ref_kind == "vault"
                else ("源码库脚本" if ref_kind == "source" else "研究文档")
            )
            desc_text = _md_escape(summary or "AI 请求在当前任务中受控引用该条目。", 400)

        elements: list[dict[str, Any]] = [
            {
                "tag": "markdown",
                "content": (
                    f"**任务**：{_md_escape(title, 160)}\n"
                    f"{desc_text}\n"
                    f"**类型**：{kind_lbl}　|　**目标**：{target_label}　|　**站点**：{ref_site}"
                ),
            },
        ]
        meta_line = _meta_markdown(event=event, run_id=run_id, status=status)
        if meta_line:
            elements.append({"tag": "markdown", "content": meta_line})
        elements.append({"tag": "hr"})

        btn_list: list[dict[str, Any]] = [
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "仅本次允许（推荐）"},
                "type": "primary",
                "value": {
                    "jh_token": token,
                    "jh_mode": "reference",
                    "jh_decision": "approve",
                    "jh_scope": "once",
                    "jh_request_id": req_id,
                    "jh_title": str(title or "")[:80],
                },
            }
        ]
        if allow_session:
            btn_list.append(
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "本会话内允许"},
                    "type": "default",
                    "value": {
                        "jh_token": token,
                        "jh_mode": "reference",
                        "jh_decision": "approve",
                        "jh_scope": "session",
                        "jh_request_id": req_id,
                        "jh_title": str(title or "")[:80],
                    },
                }
            )
        btn_list.append(
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "拒绝访问"},
                "type": "danger",
                "value": {
                    "jh_token": token,
                    "jh_mode": "reference",
                    "jh_decision": "deny",
                    "jh_scope": "once",
                    "jh_request_id": req_id,
                    "jh_title": str(title or "")[:80],
                },
            }
        )
        elements.append(
            {
                "tag": "column_set",
                "flex_mode": "flow",
                "horizontal_spacing": "small",
                "columns": [
                    {"tag": "column", "width": "auto", "elements": [btn]}
                    for btn in btn_list
                ],
            }
        )
        if safe_https_url:
            elements.append(
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "在网页端打开处理"},
                    "type": "default",
                    "behaviors": [{"type": "open_url", "default_url": safe_https_url}],
                }
            )
        elements.append(
            {
                "tag": "markdown",
                "content": "<font color='grey'>15 分钟内单次有效，点击后卡片状态将自动锁定。</font>",
            }
        )
        return _card_shell(title=header_title, template=header_tpl, elements=elements)

    if mode == "human_wait" and ctx.get("secret"):
        return _card_shell(
            title="需要人工介入处理", template="wathet",
            elements=[{
                "tag": "markdown",
                "content": f"**任务**：{_md_escape(title, 160)}\n请返回 Jinghong 工作台输入敏感内容，不要在飞书中回复。",
            }],
        )
    if mode == "human_wait" and token:
        msg_text = _md_escape(ctx.get("message") or summary or "任务暂停，等待人工确认或输入。", 500)
        hitl_kind = str(ctx.get("hitl_kind") or "").strip().lower()
        is_multi = hitl_kind == "multi_choice"
        allow_custom = bool(ctx.get("allow_custom", True))
        allow_skip = bool(ctx.get("allow_skip", True))
        skip_label = str(ctx.get("skip_label") or "跳过此步").strip()[:40] or "跳过此步"
        cancel_label = str(ctx.get("cancel_label") or "取消").strip()[:40] or "取消"
        submit_label = str(ctx.get("submit_label") or "提交并继续").strip()[:40] or "提交并继续"
        options = ctx.get("options") if isinstance(ctx.get("options"), list) else []
        valid_opts = [
            o for o in options[:12] if isinstance(o, dict) and str(o.get("value") or "").strip()
        ]
        elements = [
            {
                "tag": "markdown",
                "content": f"**任务**：{_md_escape(title, 160)}\n{msg_text}",
            },
        ]
        meta_line = _meta_markdown(event=event, run_id=run_id, site=site, status=status)
        if meta_line:
            elements.append({"tag": "markdown", "content": meta_line})
        elements.append({"tag": "hr"})

        if valid_opts and not is_multi:
            opt_cols = [
                {
                    "tag": "column",
                    "width": "auto",
                    "elements": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": str(o.get("label") or o.get("value") or "")[:40]},
                            "type": "default",
                            "value": {
                                "jh_token": token,
                                "jh_mode": "human_wait",
                                "jh_action": "submit",
                                "jh_selected": str(o.get("value") or "")[:200],
                                "jh_title": str(title or "")[:80],
                            },
                        }
                    ],
                }
                for o in valid_opts[:12]
            ]
            elements.append(
                {
                    "tag": "column_set",
                    "flex_mode": "flow",
                    "horizontal_spacing": "small",
                    "columns": opt_cols,
                }
            )

        form_elements: list[dict[str, Any]] = []
        if valid_opts and is_multi:
            form_elements.append(
                {
                    "tag": "multi_select_static",
                    "name": "selected_multi",
                    "placeholder": {"tag": "plain_text", "content": "请选择一项或多项"},
                    "options": [
                        {
                            "text": {"tag": "plain_text", "content": str(o.get("label") or o.get("value") or "")[:40]},
                            "value": str(o.get("value") or "")[:200],
                        }
                        for o in valid_opts
                    ],
                }
            )
        options_redacted_all = bool(ctx.get("options_redacted_all", False))
        if options_redacted_all and not allow_custom:
            elements.append(
                {
                    "tag": "markdown",
                    "content": "⚠️ 选项包含敏感信息，已在外部卡片中隐藏；请返回 Jinghong 工作台处理此步骤。",
                }
            )
        elif allow_custom or not valid_opts:
            placeholder = "输入验证码、回复内容或补充说明（可选）"
            form_elements.append(
                {
                    "tag": "input",
                    "name": "human_input",
                    "placeholder": {"tag": "plain_text", "content": placeholder},
                    "default_value": "",
                    "width": "fill",
                }
            )
        if form_elements:
            form_elements.append(
                {
                    "tag": "button",
                    "name": "jh_submit_btn",
                    "text": {"tag": "plain_text", "content": submit_label},
                    "type": "primary",
                    "form_action_type": "submit",
                    "value": {
                        "jh_token": token,
                        "jh_mode": "human_wait",
                        "jh_action": "submit",
                        "jh_title": str(title or "")[:80],
                    },
                }
            )
            elements.append(
                {
                    "tag": "form",
                    "name": "jh_hitl_form",
                    "elements": form_elements,
                }
            )

        action_cols: list[dict[str, Any]] = []
        if allow_skip:
            action_cols.append(
                {
                    "tag": "column",
                    "width": "auto",
                    "elements": [
                        {
                            "tag": "button",
                            "name": "jh_skip_btn",
                            "text": {"tag": "plain_text", "content": skip_label},
                            "type": "default",
                            "value": {
                                "jh_token": token,
                                "jh_mode": "human_wait",
                                "jh_action": "skip",
                                "jh_title": str(title or "")[:80],
                            },
                        }
                    ],
                }
            )
        action_cols.append(
            {
                "tag": "column",
                "width": "auto",
                "elements": [
                    {
                        "tag": "button",
                        "name": "jh_cancel_btn",
                        "text": {"tag": "plain_text", "content": cancel_label},
                        "type": "danger",
                        "value": {
                            "jh_token": token,
                            "jh_mode": "human_wait",
                            "jh_action": "cancel",
                            "jh_title": str(title or "")[:80],
                        },
                    }
                ],
            }
        )
        elements.append(
            {
                "tag": "column_set",
                "flex_mode": "flow",
                "horizontal_spacing": "small",
                "columns": action_cols,
            }
        )
        if safe_https_url:
            elements.append(
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "打开移动端网页处理"},
                    "type": "default",
                    "behaviors": [{"type": "open_url", "default_url": safe_https_url}],
                }
            )
        elements.append(
            {
                "tag": "markdown",
                "content": "<font color='grey'>15 分钟内单次有效，点击后任务将在 Jinghong 内立即恢复。</font>",
            }
        )
        return _card_shell(title="需要人工介入处理", template="wathet", elements=elements)

    # Generic informational card (proposal_created / run_finished / source_exec_failed / test)
    tpl_map = {
        "proposal_created": "indigo",
        "source_exec_failed": "red",
        "run_finished": "green" if status == "completed" else ("red" if status == "error" else "grey"),
        "test": "blue",
    }
    elements = []
    if summary:
        elements.append({"tag": "markdown", "content": _md_escape(summary, 1000)})
    meta_line = _meta_markdown(event=event, run_id=run_id, site=site, status=status)
    if meta_line:
        elements.append({"tag": "markdown", "content": meta_line})
    if safe_https_url:
        elements.append(
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "打开移动端页面"},
                "type": "primary",
                "behaviors": [{"type": "open_url", "default_url": safe_https_url}],
            }
        )
    return _card_shell(
        title=title or "Jinghong 通知",
        template=tpl_map.get(event, "blue"),
        elements=elements or [{"tag": "markdown", "content": "来自 Jinghong 的通知"}],
    )


def build_resolved_card(
    *,
    title: str,
    outcome_label: str,
    outcome_detail: str = "",
    template: str = "green",
    operator_label: str = "",
) -> dict[str, Any]:
    lines = [f"**{ _md_escape(outcome_label, 120) }**"]
    if outcome_detail:
        lines.append(_md_escape(outcome_detail, 300))
    if operator_label:
        lines.append(f"<font color='grey'>操作人：{_md_escape(operator_label, 64)}</font>")
    return _card_shell(
        title=title or "Jinghong 审批结果",
        template=template,
        elements=[{"tag": "markdown", "content": "\n".join(lines)}],
    )


# ---------------------------------------------------------------------------
# OpenAPI Interactive Card Sender (with tenant_access_token cache)
# ---------------------------------------------------------------------------


class FeishuAppClient:
    """Sends Interactive Card 2.0 messages using Feishu/Lark Self-Built App OpenAPI."""

    def __init__(self, *, client: httpx.AsyncClient | None = None) -> None:
        self._injected_client = client
        self._token_cache: dict[tuple[str, str, str], tuple[str, float]] = {}
        self._token_lock = asyncio.Lock()

    async def _get_tenant_access_token(
        self,
        http: httpx.AsyncClient,
        *,
        domain: str,
        app_id: str,
        app_secret: str,
        timeout_sec: float,
    ) -> str:
        secret_fp = hashlib.sha256(app_secret.encode("utf-8")).hexdigest()[:16]
        cache_key = (domain, app_id, secret_fp)
        async with self._token_lock:
            now = time.monotonic()
            cached = self._token_cache.get(cache_key)
            if cached and cached[1] > now + 60.0:
                return cached[0]
            self._token_cache.clear()
            token, expire = await self._fetch_tenant_token(http, domain, app_id, app_secret, timeout_sec)
            self._token_cache[cache_key] = (token, now + min(expire, 7200.0))
            return token

    @staticmethod
    async def _fetch_tenant_token(
        http: httpx.AsyncClient, domain: str, app_id: str, app_secret: str, timeout_sec: float,
    ) -> tuple[str, float]:
        api_base = feishu_api_base(domain)
        url = f"{api_base}/open-apis/auth/v3/tenant_access_token/internal"
        try:
            resp = await http.post(
                url,
                json={"app_id": app_id, "app_secret": app_secret},
                headers={"User-Agent": "jinghong-notifier/1.0"},
                timeout=timeout_sec,
                follow_redirects=False,
            )
        except httpx.TimeoutException:
            raise NotificationError("获取飞书/Lark 访问令牌超时", code="FEISHU_AUTH_TIMEOUT") from None
        except httpx.HTTPError:
            raise NotificationError("获取飞书/Lark 访问令牌失败，请检查网络连通性", code="FEISHU_AUTH_FAILED") from None

        if not (200 <= resp.status_code < 300):
            raise NotificationError(
                f"获取飞书/Lark 访问令牌失败（HTTP {resp.status_code}）",
                code=f"HTTP_{resp.status_code}",
            )
        try:
            data = resp.json()
        except ValueError:
            raise NotificationError("飞书/Lark 鉴权接口返回了非 JSON 响应", code="FEISHU_INVALID_RESPONSE") from None
        if not isinstance(data, dict) or data.get("code") != 0:
            code_val = data.get("code") if isinstance(data, dict) else "invalid"
            raise NotificationError(f"飞书/Lark 鉴权失败（code={code_val}）", code="FEISHU_AUTH_ERROR")
        token = str(data.get("tenant_access_token") or "").strip()
        if not token:
            raise NotificationError("飞书/Lark 未返回有效的 tenant_access_token", code="FEISHU_AUTH_ERROR")
        return token, float(data.get("expire", 3600))

    async def send_card(
        self,
        *,
        domain: str,
        app_id: str,
        app_secret: str,
        receive_id_type: str,
        receive_id: str,
        card: dict[str, Any],
        timeout_sec: float = DEFAULT_TIMEOUT_SEC,
        dns_resolver: Callable[[str, int], Awaitable[list[str]]] | None = None,
    ) -> dict[str, Any]:
        norm_domain = normalize_feishu_domain(domain)
        clean_app_id = validate_feishu_app_id(app_id)
        clean_secret = (app_secret or "").strip()
        if not clean_secret:
            raise NotificationError("飞书/Lark App Secret 不能为空", code="INVALID_FEISHU_APP_SECRET")
        norm_id_type = normalize_feishu_receive_id_type(receive_id_type)
        clean_recv_id = validate_feishu_receive_id(receive_id, norm_id_type)

        owns_client = self._injected_client is None
        if owns_client:
            http = httpx.AsyncClient(
                transport=_build_safe_transport(dns_resolver=dns_resolver),
                timeout=timeout_sec,
                follow_redirects=False,
                trust_env=False,
            )
        else:
            http = self._injected_client

        started = time.monotonic()
        try:
            tenant_token = await self._get_tenant_access_token(
                http,
                domain=norm_domain,
                app_id=clean_app_id,
                app_secret=clean_secret,
                timeout_sec=timeout_sec,
            )
            api_base = feishu_api_base(norm_domain)
            msg_url = f"{api_base}/open-apis/im/v1/messages?receive_id_type={norm_id_type}"
            body = {
                "receive_id": clean_recv_id,
                "msg_type": "interactive",
                "content": json.dumps(card, ensure_ascii=False, separators=(",", ":")),
            }
            try:
                resp = await http.post(
                    msg_url,
                    json=body,
                    headers={
                        "Authorization": f"Bearer {tenant_token}",
                        "Content-Type": "application/json; charset=utf-8",
                        "User-Agent": "jinghong-notifier/1.0",
                    },
                    timeout=timeout_sec,
                    follow_redirects=False,
                )
            except httpx.TimeoutException:
                raise NotificationError("飞书/Lark 卡片发送超时", code="DELIVERY_TIMEOUT") from None
            except httpx.HTTPError:
                raise NotificationError("飞书/Lark 卡片发送失败，请检查网络连通性", code="DELIVERY_FAILED") from None

            if not (200 <= resp.status_code < 300):
                raise NotificationError(
                    f"飞书/Lark 卡片发送失败（HTTP {resp.status_code}）",
                    code=f"HTTP_{resp.status_code}",
                )
            try:
                data = resp.json()
            except ValueError:
                raise NotificationError("飞书/Lark 返回了非 JSON 响应", code="FEISHU_INVALID_RESPONSE") from None
            if not isinstance(data, dict) or data.get("code") != 0:
                code_val = data.get("code") if isinstance(data, dict) else "invalid"
                # Invalidate cached token if Feishu reports token expired/invalid.
                if code_val in (99991663, 99991664, 99991661):
                    secret_fp = hashlib.sha256(clean_secret.encode("utf-8")).hexdigest()[:16]
                    cache_key = (norm_domain, clean_app_id, secret_fp)
                    cached = self._token_cache.get(cache_key)
                    if cached and cached[0] == tenant_token:
                        self._token_cache.pop(cache_key, None)
                raise NotificationError(f"飞书/Lark 卡片发送失败（code={code_val}）", code="FEISHU_ERROR")

            return {
                "ok": True,
                "channel": "feishu",
                "mode": "app",
                "status_code": resp.status_code,
                "latency_ms": round((time.monotonic() - started) * 1000, 1),
            }
        finally:
            if owns_client:
                await http.aclose()


# ---------------------------------------------------------------------------
# Callback dispatcher (HTTP Webhook & WebSocket Long Connection)
# ---------------------------------------------------------------------------


def _toast(kind: str, content: str) -> dict[str, Any]:
    return {"toast": {"type": kind, "content": str(content or "")[:200]}}


def _card_response(
    *,
    toast_type: str,
    toast_content: str,
    title: str,
    outcome_label: str,
    outcome_detail: str = "",
    template: str = "green",
    operator_label: str = "",
) -> dict[str, Any]:
    return {
        "toast": {"type": toast_type, "content": str(toast_content or "")[:200]},
        "card": {
            "type": "raw",
            "data": build_resolved_card(
                title=title,
                outcome_label=outcome_label,
                outcome_detail=outcome_detail,
                template=template,
                operator_label=operator_label,
            ),
        },
    }


class FeishuCallbackService:
    """Processes Feishu/Lark card button actions via ``RemoteApprovalManager``."""

    def __init__(
        self,
        *,
        remote_approval: Any,
        store: Any = None,
        orchestrator: Any = None,
    ) -> None:
        self._remote_approval = remote_approval
        self._store = store
        self._orchestrator = orchestrator
        self._seen_nonces: dict[str, float] = {}

    def _record_feishu_failure(self, client_ip: str) -> None:
        try:
            self._remote_approval.record_failure(client_ip, bucket="feishu")
        except TypeError:
            self._remote_approval.record_failure(client_ip)

    def _check_and_mark_nonce(self, ts: str, nonce: str) -> bool:
        """Return False if ``(ts, nonce)`` was already seen within the replay window."""
        now = time.time()
        if len(self._seen_nonces) > 2048:
            cutoff = now - 600.0
            self._seen_nonces = {k: v for k, v in self._seen_nonces.items() if v >= cutoff}
            if len(self._seen_nonces) > 4096:
                for k, _ in sorted(self._seen_nonces.items(), key=lambda kv: kv[1])[: len(self._seen_nonces) - 2048]:
                    self._seen_nonces.pop(k, None)
        key = f"{ts}:{nonce}"[:160]
        prev = self._seen_nonces.get(key)
        if prev is not None and (now - prev) < 600.0:
            return False
        self._seen_nonces[key] = now
        return True

    async def handle_http_callback(
        self,
        raw_body: bytes,
        headers: dict[str, str],
        cfg: dict[str, Any],
        *,
        client_ip: str = "",
    ) -> tuple[int, dict[str, Any]]:
        """Validate and process an HTTP webhook callback from Feishu/Lark.

        Returns ``(http_status, json_body)``. Fails closed when neither Verification Token
        nor Encrypt Key is configured.
        """
        if not cfg.get("enabled") or str(cfg.get("channel") or "") != "feishu":
            return 403, {"detail": "飞书/Lark 通知渠道未启用"}
        if str(cfg.get("feishu_mode") or "webhook") != "app":
            return 403, {"detail": "当前未启用自建应用卡片模式"}
        if str(cfg.get("feishu_callback_mode") or "long_connection") != "webhook":
            return 403, {"detail": "当前未启用 HTTP 回调通道"}
        if cfg.get("feishu_verification_token_unreadable") or cfg.get("feishu_encrypt_key_unreadable"):
            return 503, {"detail": "已保存的回调凭据无法解密"}

        ver_token = str(cfg.get("feishu_verification_token") or "").strip()
        enc_key = str(cfg.get("feishu_encrypt_key") or "").strip()
        if not ver_token and not enc_key:
            return 403, {"detail": "未配置 Verification Token 或 Encrypt Key，已拒绝回调"}

        try:
            body = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return 400, {"detail": "回调请求体不是合法 JSON"}
        if not isinstance(body, dict):
            return 400, {"detail": "回调请求体格式无效"}

        low_headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        if enc_key:
            if "encrypt" not in body:
                self._record_feishu_failure(client_ip)
                return 403, {"detail": "已启用 Encrypt Key，拒绝未加密回调载荷"}
            try:
                plain_bytes = decrypt_feishu_event(str(body.get("encrypt") or ""), enc_key)
                body = json.loads(plain_bytes.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._record_feishu_failure(client_ip)
                return 403, {"detail": "回调密文解密失败"}
            if not isinstance(body, dict):
                return 400, {"detail": "解密后载荷格式无效"}
            ts_hdr = low_headers.get("x-lark-request-timestamp", "")
            nc_hdr = low_headers.get("x-lark-request-nonce", "")
            sig_hdr = low_headers.get("x-lark-signature", "")
            is_challenge = body.get("type") == "url_verification"
            # Feishu's initial encrypted `url_verification` handshake omits X-Lark-Signature;
            # authenticate via AES decryption + Verification Token (and still verify signature if supplied).
            if not is_challenge or sig_hdr:
                ok_sig = verify_feishu_callback_signature(
                    raw_body=raw_body,
                    timestamp=ts_hdr,
                    nonce=nc_hdr,
                    signature=sig_hdr,
                    encrypt_key=enc_key,
                    max_skew_sec=300,
                )
                if not ok_sig:
                    self._record_feishu_failure(client_ip)
                    return 403, {"detail": "回调签名校验失败或时间戳已过期"}
                if not is_challenge and not self._check_and_mark_nonce(ts_hdr, nc_hdr):
                    self._record_feishu_failure(client_ip)
                    return 403, {"detail": "检测到重复回调请求，已拒绝重放"}
        elif "encrypt" in body:
            return 403, {"detail": "收到加密回调但未配置 Encrypt Key"}

        # Check Verification Token whenever configured (strict constant-time match).
        if ver_token:
            header_obj = body.get("header") if isinstance(body.get("header"), dict) else {}
            given_tok = str(body.get("token") or header_obj.get("token") or "").strip()
            if not given_tok or not hmac.compare_digest(given_tok, ver_token):
                self._record_feishu_failure(client_ip)
                return 403, {"detail": "Verification Token 校验失败"}

        if body.get("type") == "url_verification":
            return 200, {"challenge": str(body.get("challenge") or "")}

        resp = await self._process_event_dict(body, cfg, client_ip=client_ip or "feishu:webhook")
        return 200, resp

    async def handle_ws_event_payload(
        self,
        payload_bytes: bytes,
        cfg: dict[str, Any],
    ) -> dict[str, Any]:
        """Process an authenticated event payload received over Feishu/Lark WebSocket."""
        try:
            body = json.loads(payload_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return _toast("error", "无效的卡片回调载荷")
        if not isinstance(body, dict):
            return _toast("error", "无效的卡片回调格式")
        return await self._process_event_dict(body, cfg, client_ip="feishu:ws")

    async def _process_event_dict(
        self,
        body: dict[str, Any],
        cfg: dict[str, Any],
        *,
        client_ip: str,
    ) -> dict[str, Any]:
        # Strictly accept Card Action Trigger v2 (`schema: "2.0"`) and require App ID match when configured.
        if body.get("schema") != "2.0":
            return {}
        header = body.get("header") if isinstance(body.get("header"), dict) else {}
        configured_app_id = str(cfg.get("feishu_app_id") or "").strip()
        ev_app_id = str(header.get("app_id") or "").strip()
        if configured_app_id and (not ev_app_id or not hmac.compare_digest(ev_app_id, configured_app_id)):
            return _toast("error", "应用 App ID 不匹配")

        ev_type = str(header.get("event_type") or "").strip()
        if ev_type != "card.action.trigger":
            return {}
        event_obj = body.get("event") if isinstance(body.get("event"), dict) else {}
        action_obj = event_obj.get("action") if isinstance(event_obj.get("action"), dict) else {}
        operator = event_obj.get("operator") if isinstance(event_obj.get("operator"), dict) else {}
        operator_open_id = str(operator.get("open_id") or "").strip()

        raw_val = action_obj.get("value")
        if isinstance(raw_val, str):
            try:
                raw_val = json.loads(raw_val)
            except ValueError:
                return _toast("error", "按钮载荷无效")
        val = raw_val if isinstance(raw_val, dict) else {}
        jh_token = str(val.get("jh_token") or "").strip()
        jh_mode = str(val.get("jh_mode") or "").strip()
        jh_title = str(val.get("jh_title") or "Jinghong 审批").strip()[:120]
        if not jh_token or jh_mode not in ("reference", "human_wait"):
            return _toast("warning", "非 Jinghong 审批操作")

        # Operator authorization (fail closed!):
        # 1. If `feishu_allowed_open_ids` is configured, enforce membership strictly.
        # 2. Else if direct DM recipient (`receive_id_type == "open_id"`), bind strictly to `feishu_receive_id`.
        # 3. For `chat_id`, `email`, `user_id`, or unset recipients without an allowlist, reject by default.
        allowed_ids = cfg.get("feishu_allowed_open_ids")
        allowed_list = [str(x).strip() for x in allowed_ids] if isinstance(allowed_ids, list) else []
        recv_type = str(cfg.get("feishu_receive_id_type") or "").strip()
        recv_id = str(cfg.get("feishu_receive_id") or "").strip()
        if allowed_list:
            if not operator_open_id or operator_open_id not in allowed_list:
                return _toast("error", "你不在允许审批的成员列表中")
        elif recv_type == "open_id" and recv_id:
            if not operator_open_id or not hmac.compare_digest(operator_open_id, recv_id):
                return _toast("error", "仅接收该审批消息的本人可操作")
        else:
            return _toast("error", "未配置允许审批的成员 Open ID，已拒绝操作")

        op_label = f"...{operator_open_id[-6:]}" if len(operator_open_id) > 8 else operator_open_id
        actor_ip = f"{client_ip}:{operator_open_id[:24]}" if operator_open_id else client_ip

        form_value = action_obj.get("form_value") if isinstance(action_obj.get("form_value"), dict) else {}
        if jh_mode == "reference":
            decision = str(val.get("jh_decision") or "").strip().lower()
            scope = str(val.get("jh_scope") or "once").strip().lower()
            req_id = str(val.get("jh_request_id") or "").strip()
            payload = {"decision": decision, "scope": scope, "request_id": req_id}
        else:
            action = str(val.get("jh_action") or "submit").strip().lower()
            selected_list: list[str] = []
            selected_raw = str(val.get("jh_selected") or "").strip()
            if selected_raw:
                selected_list.append(selected_raw)
            multi_raw = form_value.get("selected_multi")
            if isinstance(multi_raw, list):
                if len(multi_raw) > 12:
                    return _toast("error", "最多允许选择 12 个选项")
                for item in multi_raw:
                    s_item = str(item or "").strip()
                    if s_item and s_item not in selected_list:
                        selected_list.append(s_item)
            elif isinstance(multi_raw, str) and multi_raw.strip():
                if multi_raw.strip() not in selected_list:
                    selected_list.append(multi_raw.strip())
            human_input = str(form_value.get("human_input") or "").strip()[:500]
            payload = {
                "action": action,
                "note": human_input,
                "selected": selected_list,
            }

        try:
            submit_out = await self._remote_approval.submit_action(
                jh_token,
                payload,
                orchestrator=self._orchestrator,
                store=self._store,
                client_ip=actor_ip,
            )
        except PermissionError as exc:
            return _card_response(
                toast_type="warning",
                toast_content=str(exc),
                title=jh_title,
                outcome_label="链接已失效或已处理",
                outcome_detail=str(exc),
                template="grey",
            )
        except ValueError as exc:
            # Retryable input validation errors MUST NOT replace the interactive card;
            # keep original buttons/form so the operator can fix input and resubmit.
            from .remote_approval import RemoteActionValidationError

            if isinstance(exc, RemoteActionValidationError):
                return _toast("warning", str(exc))
            return _card_response(
                toast_type="warning",
                toast_content=str(exc),
                title=jh_title,
                outcome_label="无需重复操作",
                outcome_detail=str(exc),
                template="grey",
            )
        except Exception:
            return _toast("error", "审批提交失败，请稍后重试")

        if jh_mode == "reference":
            eff_res = submit_out.get("result") if isinstance(submit_out, dict) and isinstance(submit_out.get("result"), dict) else {}
            eff_decision = str(eff_res.get("decision") or payload["decision"])
            eff_scope = str(eff_res.get("scope") or "once")
            if eff_decision == "approve":
                scope_lbl = "本会话内允许" if eff_scope == "session" else "仅本次允许"
                return _card_response(
                    toast_type="success",
                    toast_content=f"已批准（{scope_lbl}），任务正在继续",
                    title=jh_title,
                    outcome_label=f"✅ 已批准（{scope_lbl}）",
                    outcome_detail="授权已同步回 Jinghong，任务正在继续执行。",
                    template="green",
                    operator_label=op_label,
                )
            return _card_response(
                toast_type="info",
                toast_content="已拒绝访问",
                title=jh_title,
                outcome_label="🚫 已拒绝访问",
                outcome_detail="已阻止本次引用请求。",
                template="red",
                operator_label=op_label,
            )

        act = payload["action"]
        if act == "skip":
            return _card_response(
                toast_type="info",
                toast_content="已跳过此步，任务正在继续",
                title=jh_title,
                outcome_label="⏭ 已跳过此步",
                outcome_detail="已通知 Jinghong 跳过当前人工等待步骤。",
                template="grey",
                operator_label=op_label,
            )
        if act == "cancel":
            return _card_response(
                toast_type="info",
                toast_content="已取消当前操作",
                title=jh_title,
                outcome_label="🛑 已取消操作",
                outcome_detail="已通知 Jinghong 取消当前步骤。",
                template="orange",
                operator_label=op_label,
            )
        sel_text = "、".join(payload["selected"])
        detail = f"已提交选择：{sel_text}" if sel_text else ("已提交输入内容，任务正在继续。" if payload["note"] else "已确认继续。")
        return _card_response(
            toast_type="success",
            toast_content="已提交并恢复任务",
            title=jh_title,
            outcome_label="✅ 已提交人工回复",
            outcome_detail=detail,
            template="green",
            operator_label=op_label,
        )


# ---------------------------------------------------------------------------
# WebSocket Long Connection Worker (no public URL required)
# ---------------------------------------------------------------------------


class FeishuLongConnectionManager:
    """Maintains an outbound Feishu/Lark WebSocket long connection for card callbacks."""

    def __init__(
        self,
        *,
        config_loader: Callable[[], dict[str, Any]],
        callback_service: FeishuCallbackService,
    ) -> None:
        self._config_loader = config_loader
        self._callback = callback_service
        self._task: asyncio.Task[None] | None = None
        self._config_sig: str = ""
        self._state: str = "stopped"  # stopped | connecting | connected | error
        self._last_error: str = ""
        self._last_connected_at: float | None = None
        self._last_event_at: float | None = None
        self._reconnect_attempts: int = 0
        self._ping_interval: int = 120
        self._reconnect_interval: int = 120
        self._reconnect_nonce: int = 30
        self._chunks: dict[str, tuple[float, int, dict[int, bytes]]] = {}
        self._lock = asyncio.Lock()

    def status(self) -> dict[str, Any]:
        return {
            "state": self._state,
            "connected": self._state == "connected",
            "last_error": self._last_error,
            "last_connected_at": self._last_connected_at,
            "last_event_at": self._last_event_at,
            "reconnect_attempts": self._reconnect_attempts,
        }

    @staticmethod
    def _is_active_config(cfg: dict[str, Any]) -> bool:
        return bool(
            cfg.get("enabled")
            and str(cfg.get("channel") or "") == "feishu"
            and str(cfg.get("feishu_mode") or "webhook") == "app"
            and str(cfg.get("feishu_callback_mode") or "long_connection") == "long_connection"
            and str(cfg.get("feishu_app_id") or "").strip()
            and str(cfg.get("feishu_app_secret") or "").strip()
            and not cfg.get("feishu_app_secret_unreadable")
        )

    @staticmethod
    def _cfg_signature(cfg: dict[str, Any]) -> str:
        raw = json.dumps(
            {
                "enabled": bool(cfg.get("enabled")),
                "channel": cfg.get("channel"),
                "mode": cfg.get("feishu_mode"),
                "cb": cfg.get("feishu_callback_mode"),
                "domain": cfg.get("feishu_domain"),
                "app_id": cfg.get("feishu_app_id"),
                "sec_fp": hashlib.sha256(str(cfg.get("feishu_app_secret") or "").encode("utf-8")).hexdigest()[:16],
            },
            sort_keys=True,
        )
        return raw

    async def reconcile(self) -> None:
        """Start, restart, or stop the WS worker to match current saved notification settings."""
        async with self._lock:
            try:
                cfg = self._config_loader()
            except Exception:
                cfg = {}
            if not isinstance(cfg, dict) or not self._is_active_config(cfg):
                await self._stop_unlocked()
                self._config_sig = ""
                self._state = "stopped"
                self._last_error = ""
                return
            sig = self._cfg_signature(cfg)
            if self._task is not None and not self._task.done() and sig == self._config_sig:
                return
            await self._stop_unlocked()
            self._config_sig = sig
            self._reconnect_attempts = 0
            self._last_error = ""
            self._state = "connecting"
            self._task = asyncio.create_task(self._run_loop(cfg), name="feishu-ws-long-conn")

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_unlocked()
            self._state = "stopped"

    async def _stop_unlocked(self) -> None:
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._chunks.clear()

    def _apply_client_config(self, conf: dict[str, Any]) -> None:
        if not isinstance(conf, dict):
            return
        if isinstance(conf.get("PingInterval"), (int, float)):
            self._ping_interval = max(15, min(int(conf["PingInterval"]), 300))
        if isinstance(conf.get("ReconnectInterval"), (int, float)):
            self._reconnect_interval = max(5, min(int(conf["ReconnectInterval"]), 300))
        if isinstance(conf.get("ReconnectNonce"), (int, float)):
            self._reconnect_nonce = max(0, min(int(conf["ReconnectNonce"]), 60))

    def _combine_chunk(self, msg_id: str, total: int, seq: int, payload: bytes) -> bytes | None:
        now = time.time()
        expired = [k for k, (ts, _, _) in self._chunks.items() if now - ts > _CHUNK_TTL_SEC]
        for k in expired:
            self._chunks.pop(k, None)
        if total <= 1 or total > 64 or seq < 0 or seq >= total:
            return None
        if msg_id not in self._chunks:
            if len(self._chunks) >= _MAX_CHUNKS_CACHE:
                oldest = min(self._chunks.items(), key=lambda kv: kv[1][0])[0]
                self._chunks.pop(oldest, None)
            self._chunks[msg_id] = (now, total, {})
        ts, expected_total, parts = self._chunks[msg_id]
        if expected_total != total:
            self._chunks.pop(msg_id, None)
            return None
        parts[seq] = payload
        if sum(len(v) for v in parts.values()) > _MAX_FRAME_BYTES:
            self._chunks.pop(msg_id, None)
            return None
        if len(parts) < total:
            return None
        self._chunks.pop(msg_id, None)
        return b"".join(parts[i] for i in range(total))

    async def _fetch_ws_endpoint(self, cfg: dict[str, Any]) -> tuple[str, int]:
        domain = normalize_feishu_domain(str(cfg.get("feishu_domain") or DEFAULT_FEISHU_DOMAIN))
        app_id = validate_feishu_app_id(str(cfg.get("feishu_app_id") or ""))
        app_secret = str(cfg.get("feishu_app_secret") or "").strip()
        url = f"{feishu_api_base(domain)}/callback/ws/endpoint"
        async with httpx.AsyncClient(
            transport=_build_safe_transport(),
            timeout=10.0,
            follow_redirects=False,
            trust_env=False,
        ) as http:
            resp = await http.post(
                url,
                headers={"locale": "zh", "User-Agent": "jinghong-notifier/1.0"},
                json={"AppID": app_id, "AppSecret": app_secret},
            )
        if resp.status_code != 200:
            raise NotificationError(f"获取长连接地址失败（HTTP {resp.status_code}）", code="FEISHU_WS_HTTP_ERROR")
        try:
            data = resp.json()
        except ValueError:
            raise NotificationError("长连接握手返回了非 JSON 响应", code="FEISHU_WS_INVALID") from None
        if not isinstance(data, dict):
            raise NotificationError("长连接握手响应无效", code="FEISHU_WS_INVALID")
        code = data.get("code")
        if code != 0:
            code_lbl = str(code) if (isinstance(code, int) and not isinstance(code, bool)) else "unknown"
            # Note: 1000040350 (EXCEED_CONN_LIMIT) can occur transiently on container restart, so retry with backoff.
            if code in (403, 514, 1000040344):
                raise NotificationError(f"长连接鉴权或权限被拒绝（code={code_lbl}）", code="FEISHU_WS_AUTH_ERROR")
            raise NotificationError(f"长连接握手失败（code={code_lbl}）", code="FEISHU_WS_ERROR")
        ep = data.get("data") if isinstance(data.get("data"), dict) else {}
        ws_url = str(ep.get("URL") or "").strip()
        if not ws_url:
            raise NotificationError("长连接握手未返回 WebSocket 地址", code="FEISHU_WS_INVALID")
        parsed = urlsplit(ws_url)
        try:
            ws_port = parsed.port
        except ValueError:
            raise NotificationError("长连接地址端口格式无效", code="FEISHU_WS_INSECURE") from None
        if parsed.scheme.lower() != "wss" or not parsed.hostname or ws_port not in (None, 443, 8443):
            raise NotificationError("长连接地址协议或端口不安全（仅允许 wss:// 443/8443）", code="FEISHU_WS_INSECURE")
        await resolve_public_ips(parsed.hostname, ws_port or 443)
        qs = parse_qs(parsed.query)
        try:
            service_id = int((qs.get("service_id") or ["0"])[0] or "0")
        except ValueError:
            service_id = 0
        if isinstance(ep.get("ClientConfig"), dict):
            self._apply_client_config(ep["ClientConfig"])
        return ws_url, service_id

    async def _run_loop(self, initial_cfg: dict[str, Any]) -> None:
        backoff = 2.0
        while True:
            try:
                latest_cfg = self._config_loader()
            except Exception:
                latest_cfg = initial_cfg
            if not isinstance(latest_cfg, dict) or not self._is_active_config(latest_cfg):
                self._state = "stopped"
                return
            self._state = "connecting"
            try:
                ws_url, service_id = await self._fetch_ws_endpoint(latest_cfg)
                ws_kwargs: dict[str, Any] = {"max_size": _MAX_FRAME_BYTES}
                if "proxy" in inspect.signature(websockets.connect).parameters:
                    ws_kwargs["proxy"] = None
                async with websockets.connect(ws_url, **ws_kwargs) as conn:
                    self._state = "connected"
                    self._last_connected_at = time.time()
                    self._last_error = ""
                    self._reconnect_attempts = 0
                    backoff = 2.0
                    ping_task = asyncio.create_task(self._ping_loop(conn, service_id))
                    frame_tasks: set[asyncio.Task[Any]] = set()
                    try:
                        async for message in conn:
                            if not isinstance(message, (bytes, bytearray)):
                                continue
                            ft = asyncio.create_task(self._handle_raw_frame(conn, bytes(message)))
                            frame_tasks.add(ft)
                            ft.add_done_callback(frame_tasks.discard)
                    finally:
                        ping_task.cancel()
                        for ft in list(frame_tasks):
                            ft.cancel()
                        await asyncio.gather(ping_task, *list(frame_tasks), return_exceptions=True)
            except asyncio.CancelledError:
                raise
            except NotificationError as exc:
                self._state = "error"
                self._last_error = str(exc)
                if exc.code in ("FEISHU_WS_AUTH_ERROR", "FEISHU_WS_INSECURE"):
                    return
            except Exception:
                self._state = "error"
                self._last_error = "WebSocket 长连接断开，等待重连"
            self._reconnect_attempts += 1
            jitter = random.uniform(0.0, min(5.0, float(self._reconnect_nonce)))
            wait_sec = min(backoff + jitter, float(self._reconnect_interval))
            backoff = min(backoff * 2.0, float(self._reconnect_interval))
            await asyncio.sleep(wait_sec)

    async def _ping_loop(self, conn: Any, service_id: int) -> None:
        while True:
            await asyncio.sleep(self._ping_interval)
            ping_frame = Pbbp2Frame(
                seq_id=0,
                log_id=0,
                service=service_id,
                method=FRAME_TYPE_CONTROL,
                headers=[(HEADER_TYPE, MSG_TYPE_PING)],
            )
            await conn.send(encode_frame(ping_frame))

    async def _handle_raw_frame(self, conn: Any, raw: bytes) -> None:
        try:
            frame = decode_frame(raw)
        except ValueError:
            return
        msg_type = frame.header_value(HEADER_TYPE)
        if frame.method == FRAME_TYPE_CONTROL:
            if msg_type == MSG_TYPE_PONG and frame.payload:
                try:
                    conf = json.loads(frame.payload.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    return
                self._apply_client_config(conf)
            return
        if frame.method != FRAME_TYPE_DATA:
            return
        msg_id = frame.header_value(HEADER_MESSAGE_ID)
        try:
            total = int(frame.header_value(HEADER_SUM, "1") or "1")
            seq = int(frame.header_value(HEADER_SEQ, "0") or "0")
        except ValueError:
            return
        payload = frame.payload
        if total > 1:
            if not msg_id:
                return
            combined = self._combine_chunk(msg_id, total, seq, payload)
            if combined is None:
                return
            payload = combined
        if msg_type != MSG_TYPE_EVENT:
            return
        self._last_event_at = time.time()
        started_ms = int(round(time.time() * 1000))
        try:
            cfg = self._config_loader()
            result = await self._callback.handle_ws_event_payload(payload, cfg if isinstance(cfg, dict) else {})
            resp_obj: dict[str, Any] = {"code": 200}
            if result:
                resp_obj["data"] = base64.b64encode(
                    json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                ).decode("ascii")
        except Exception:
            resp_obj = {"code": 500}
        ended_ms = int(round(time.time() * 1000))
        frame.set_header(HEADER_BIZ_RT, str(max(0, ended_ms - started_ms)))
        frame.payload = json.dumps(resp_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            await conn.send(encode_frame(frame))
        except Exception:
            return
