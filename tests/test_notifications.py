"""Unit tests for outbound webhook notifications, SSRF guards, signing, and dispatcher."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sys
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from host.notifications import (  # noqa: E402
    DEFAULT_NOTIFICATION_EVENTS,
    NOTIFICATION_CHANNELS,
    NOTIFICATION_EVENTS,
    NotificationDispatcher,
    NotificationError,
    _PublicIPPinningBackend,
    build_request_spec,
    mask_webhook_url,
    normalize_channel,
    normalize_events,
    normalize_webhook_url,
    resolve_public_ips,
    send_notification,
    validate_telegram_chat_id,
    validate_telegram_token,
)


def _mock_client(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ---------------------------------------------------------------------------
# SSRF & URL normalization
# ---------------------------------------------------------------------------


def test_normalize_webhook_url_accepts_valid_public_https_and_preserves_query() -> None:
    assert (
        normalize_webhook_url("  https://Hooks.Example.COM./v1/notify?key=abc&mode=1  ")
        == "https://hooks.example.com/v1/notify?key=abc&mode=1"
    )
    assert (
        normalize_webhook_url("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=693a91f6-7xxx")
        == "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=693a91f6-7xxx"
    )
    assert (
        normalize_webhook_url("https://oapi.dingtalk.com:443/robot/send?access_token=tok_123")
        == "https://oapi.dingtalk.com:443/robot/send?access_token=tok_123"
    )
    assert normalize_webhook_url("https://hooks.example.com:8443/hook") == "https://hooks.example.com:8443/hook"
    assert normalize_webhook_url("https://1.1.1.1/hook") == "https://1.1.1.1/hook"
    assert normalize_webhook_url("https://[2606:4700:4700::1111]/hook") == "https://[2606:4700:4700::1111]/hook"


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "http://hooks.example.com/notify",
        "ftp://hooks.example.com/notify",
        "file:///etc/passwd",
        "hooks.example.com/notify",
        "https://user:pass@hooks.example.com/notify",
        "https://user@hooks.example.com/notify",
        "https://@hooks.example.com/notify",
        "https://hooks.example.com/notify#frag",
        "https://hooks.example.com/notify#",
        "https://hooks.example.com/notify\nEvil: 1",
        "https://hooks.example.com/with space",
        "https:///missing-host",
        "https://localhost/hook",
        "https://localhost:8443/hook",
        "https://localhost./hook",
        "https://localhost.localdomain/hook",
        "https://api.local/hook",
        "https://service.internal/hook",
        "https://sub.localhost/hook",
        "https://sandbox/hook",
        "https://sandbox:8000/hook",
        "https://proxy-gateway:18080/hook",
        "https://workbench:8000/hook",
        "https://caddy/hook",
        "https://redis:6379/hook",
        "https://postgres:5432/hook",
        "https://singlelabel/hook",
        "https://127.0.0.1/hook",
        "https://127.0.0.1:8443/hook",
        "https://10.0.0.5/hook",
        "https://172.16.0.1/hook",
        "https://192.168.1.2/hook",
        "https://169.254.169.254/latest/meta-data",
        "https://100.64.0.1/hook",
        "https://0.0.0.0/hook",
        "https://224.0.0.1/hook",
        "https://240.0.0.1/hook",
        "https://[::1]/hook",
        "https://[::]/hook",
        "https://[fc00::1]/hook",
        "https://[fe80::1]/hook",
        "https://[ff02::1]/hook",
        "https://[::ffff:127.0.0.1]/hook",
        "https://[::ffff:10.0.0.1]/hook",
        "https://[fe80::1%25eth0]/hook",
        "https://0177.0.0.1/hook",
        "https://127.1/hook",
        "https://[::1",
        "https://[bad]/hook",
        "https://hooks.example.com:0/hook",
        "https://hooks.example.com:70000/hook",
        "https://hooks.example.com:8080/hook",
        "https://hooks.example.com:10000/hook",
    ],
)
def test_normalize_webhook_url_rejects_ssrf_and_invalid_urls(bad_url: str) -> None:
    with pytest.raises(NotificationError) as exc_info:
        normalize_webhook_url(bad_url)
    assert exc_info.value.code != ""


def test_mask_webhook_url_hides_secret_path_tail_and_query_values() -> None:
    feishu_secret = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
    feishu_masked = mask_webhook_url(f"https://open.feishu.cn/open-apis/bot/v2/hook/{feishu_secret}")
    assert feishu_masked == "https://open.feishu.cn/open-apis/bot/v2/hook/***"
    assert feishu_secret not in feishu_masked

    wecom_key = "693a91f6-7xxx-4bc4-97a0-0ec2sifa5aaa"
    wecom_masked = mask_webhook_url(f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={wecom_key}")
    assert wecom_masked.startswith("https://qyapi.weixin.qq.com/")
    assert "?key=***" in wecom_masked
    assert wecom_key not in wecom_masked

    dt_tok = "dingtalk_super_secret_access_token_999"
    dt_masked = mask_webhook_url(f"https://oapi.dingtalk.com/robot/send?access_token={dt_tok}&extra=raw")
    assert dt_masked.startswith("https://oapi.dingtalk.com/")
    assert "access_token=***" in dt_masked
    assert "extra=***" in dt_masked
    assert dt_tok not in dt_masked

    bark_key = "MySuperSecretBarkKey12345"
    bark_masked = mask_webhook_url(f"https://api.day.app/{bark_key}")
    assert bark_masked == "https://api.day.app/***"
    assert bark_key not in bark_masked

    bark_multi = mask_webhook_url(f"https://api.day.app/{bark_key}/push")
    assert bark_multi == "https://api.day.app/***"
    assert bark_key not in bark_multi

    discord_masked = mask_webhook_url("https://discord.com/api/webhooks/123456789012/SecretTokenXYZ")
    assert discord_masked == "https://discord.com/api/webhooks/***"
    assert "123456789012" not in discord_masked
    assert "SecretTokenXYZ" not in discord_masked

    # Embedded credentials in an unvalidated URL must never leak either.
    cred_masked = mask_webhook_url("https://alice:topsecret@hooks.example.com/notify/tok123?k=v#frag")
    assert "topsecret" not in cred_masked
    assert "alice" not in cred_masked
    assert "tok123" not in cred_masked
    assert "frag" not in cred_masked

    assert mask_webhook_url("") == ""
    assert mask_webhook_url("not-a-url") == "***"


def test_telegram_validators() -> None:
    assert validate_telegram_token("123456789:AAH_valid_token_1234567890") == "123456789:AAH_valid_token_1234567890"
    assert validate_telegram_chat_id("123456789") == "123456789"
    assert validate_telegram_chat_id("-1001234567890") == "-1001234567890"
    assert validate_telegram_chat_id("@jinghong_alerts") == "@jinghong_alerts"

    for bad_token in ("", "no-colon", "abc:1234567890", "123456:bad/../../path", "123456:bad?x=1", "123456:short"):
        with pytest.raises(NotificationError) as exc_info:
            validate_telegram_token(bad_token)
        assert exc_info.value.code == "INVALID_TELEGRAM_TOKEN"
        if bad_token:
            assert bad_token not in str(exc_info.value)

    for bad_chat in ("", "not_a_chat", "@ab", "@12345", "12345/evil", "-"):
        with pytest.raises(NotificationError) as exc_info:
            validate_telegram_chat_id(bad_chat)
        assert exc_info.value.code == "INVALID_TELEGRAM_CHAT_ID"


def test_channel_and_event_normalization() -> None:
    assert NOTIFICATION_CHANNELS == ("generic", "feishu", "wecom", "dingtalk", "telegram", "bark")
    assert NOTIFICATION_EVENTS == (
        "waiting_for_human",
        "reference_requested",
        "proposal_created",
        "run_finished",
        "source_exec_failed",
    )
    assert all(DEFAULT_NOTIFICATION_EVENTS[e] is True for e in NOTIFICATION_EVENTS)
    assert normalize_channel(" Feishu ") == "feishu"
    with pytest.raises(NotificationError):
        normalize_channel("slack")
    assert normalize_events({"run_finished": False}) == {
        "waiting_for_human": True,
        "reference_requested": True,
        "proposal_created": True,
        "run_finished": False,
        "source_exec_failed": True,
    }


# ---------------------------------------------------------------------------
# All 6 channel payload & signature formats
# ---------------------------------------------------------------------------


def test_build_request_spec_generic_with_and_without_signature() -> None:
    ts = 1700000123.456
    spec_plain = build_request_spec(
        "generic",
        webhook_url="https://hooks.example.com/events",
        event="waiting_for_human",
        title="需要人工确认",
        summary="请完成验证码",
        run_id="run_42",
        site="example.org",
        status="waiting_for_human",
        timestamp=ts,
    )
    assert spec_plain["url"] == "https://hooks.example.com/events"
    assert "X-Jinghong-Signature" not in spec_plain["headers"]
    assert spec_plain["json_body"] == {
        "event": "waiting_for_human",
        "title": "需要人工确认",
        "summary": "请完成验证码",
        "run_id": "run_42",
        "site": "example.org",
        "status": "waiting_for_human",
        "ts": 1700000123,
        "source": "jinghong",
    }
    assert json.loads(spec_plain["content_bytes"].decode("utf-8")) == spec_plain["json_body"]

    secret = "my-hmac-secret"
    spec_signed = build_request_spec(
        "generic",
        webhook_url="https://hooks.example.com/events",
        signing_secret=secret,
        event="run_finished",
        title="任务完成",
        summary="全部完成",
        run_id="run_99",
        site="example.org",
        status="completed",
        timestamp=ts,
    )
    expected_sig = hmac.new(secret.encode("utf-8"), spec_signed["content_bytes"], hashlib.sha256).hexdigest()
    assert spec_signed["headers"]["X-Jinghong-Signature"] == f"sha256={expected_sig}"


def test_build_request_spec_feishu_v2_signature() -> None:
    ts = 1700000555.0
    secret = "feishu-sign-secret"
    spec = build_request_spec(
        "feishu",
        webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/abc123",
        signing_secret=secret,
        event="proposal_created",
        title="新凭据提案",
        summary="请审核新保存的凭据",
        run_id="run_1",
        site="demo.example",
        status="pending",
        timestamp=ts,
    )
    body = spec["json_body"]
    assert body["msg_type"] == "text"
    assert "新凭据提案" in body["content"]["text"]
    assert "请审核新保存的凭据" in body["content"]["text"]
    assert body["timestamp"] == "1700000555"

    expected_sign = base64.b64encode(
        hmac.new(f"1700000555\n{secret}".encode("utf-8"), msg=b"", digestmod=hashlib.sha256).digest()
    ).decode("ascii")
    assert body["sign"] == expected_sign

    # Without signing_secret, no timestamp/sign keys are added.
    spec_unsigned = build_request_spec(
        "feishu",
        webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/abc123",
        event="proposal_created",
        title="无签名",
        summary="正文",
        timestamp=ts,
    )
    assert "timestamp" not in spec_unsigned["json_body"]
    assert "sign" not in spec_unsigned["json_body"]


def test_build_request_spec_wecom() -> None:
    spec = build_request_spec(
        "wecom",
        webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test-key-123",
        event="reference_requested",
        title="引用授权申请",
        summary="代理请求读取保险库密钥",
        run_id="run_7",
        site="corp.example",
        status="waiting",
    )
    assert spec["url"] == "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test-key-123"
    assert spec["json_body"]["msgtype"] == "markdown"
    content = spec["json_body"]["markdown"]["content"]
    assert "引用授权申请" in content
    assert "代理请求读取保险库密钥" in content
    assert "corp.example" in content


def test_build_request_spec_dingtalk_with_signature() -> None:
    ts = 1700000888.25
    secret = "SECdingtalksecret999"
    spec = build_request_spec(
        "dingtalk",
        webhook_url="https://oapi.dingtalk.com/robot/send?access_token=tok_abc",
        signing_secret=secret,
        event="run_finished",
        title="任务运行结束",
        summary="执行成功",
        run_id="run_8",
        site="shop.example",
        status="done",
        timestamp=ts,
    )
    assert spec["json_body"]["msgtype"] == "markdown"
    assert spec["json_body"]["markdown"]["title"] == "任务运行结束"
    assert "执行成功" in spec["json_body"]["markdown"]["text"]

    parsed = urlsplit(spec["url"])
    qs = parse_qs(parsed.query, strict_parsing=True)
    assert qs["access_token"] == ["tok_abc"]
    expected_ts_ms = str(int(ts * 1000))
    assert qs["timestamp"] == [expected_ts_ms]
    expected_sign = base64.b64encode(
        hmac.new(
            secret.encode("utf-8"),
            f"{expected_ts_ms}\n{secret}".encode("utf-8"),
            digestmod=hashlib.sha256,
        ).digest()
    ).decode("ascii")
    assert qs["sign"] == [expected_sign]


def test_build_request_spec_telegram() -> None:
    spec = build_request_spec(
        "telegram",
        bot_token="123456789:AAH_telegram_token_example",
        chat_id="-1001234567890",
        event="waiting_for_human",
        title="需要人工处理",
        summary="出现图形验证码",
        run_id="run_tg",
        site="bank.example",
    )
    assert spec["url"] == "https://api.telegram.org/bot123456789:AAH_telegram_token_example/sendMessage"
    assert spec["json_body"]["chat_id"] == "-1001234567890"
    assert spec["json_body"]["disable_web_page_preview"] is True
    assert "需要人工处理" in spec["json_body"]["text"]
    assert "出现图形验证码" in spec["json_body"]["text"]


def test_build_request_spec_bark() -> None:
    spec = build_request_spec(
        "bark",
        webhook_url="https://api.day.app/MyBarkDeviceKey",
        event="run_finished",
        title="任务结束",
        summary="已成功归档文档",
        run_id="run_b",
        site="docs.example",
        status="completed",
    )
    assert spec["url"] == "https://api.day.app/MyBarkDeviceKey"
    assert spec["json_body"]["title"] == "任务结束"
    assert spec["json_body"]["group"] == "jinghong"
    assert "已成功归档文档" in spec["json_body"]["body"]


# ---------------------------------------------------------------------------
# Delivery & channel error envelope detection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("channel", "kwargs", "resp_kwargs"),
    [
        ("generic", {"webhook_url": "https://hooks.example.com/a"}, {"text": "ok"}),
        ("feishu", {"webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/abc"}, {"json": {"code": 0}}),
        ("feishu", {"webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/abc"}, {"json": {"StatusCode": 0}}),
        (
            "wecom",
            {"webhook_url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k1"},
            {"json": {"errcode": 0, "errmsg": "ok"}},
        ),
        (
            "dingtalk",
            {"webhook_url": "https://oapi.dingtalk.com/robot/send?access_token=t1"},
            {"json": {"errcode": 0, "errmsg": "ok"}},
        ),
        (
            "telegram",
            {"bot_token": "123456789:AAH_valid_token_1234567890", "chat_id": "998877"},
            {"json": {"ok": True, "result": {"message_id": 1}}},
        ),
        ("bark", {"webhook_url": "https://api.day.app/Key123"}, {"json": {"code": 200, "message": "success"}}),
        ("bark", {"webhook_url": "https://api.day.app/Key123"}, {"json": {"status": "sent"}}),
    ],
)
async def test_send_notification_succeeds_for_valid_envelopes(
    channel: str, kwargs: dict[str, Any], resp_kwargs: dict[str, Any]
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, **resp_kwargs)

    async with _mock_client(handler) as http:
        res = await send_notification(
            channel,
            **kwargs,
            event="run_finished",
            title="Done",
            summary="All good",
            client=http,
        )
    assert res["ok"] is True
    assert res["channel"] == channel
    assert res["status_code"] == 200
    assert isinstance(res["latency_ms"], float)


@pytest.mark.parametrize(
    ("channel", "kwargs", "status_code", "resp_kwargs"),
    [
        ("generic", {"webhook_url": "https://hooks.example.com/a"}, 302, {"headers": {"Location": "http://127.0.0.1"}}),
        ("generic", {"webhook_url": "https://hooks.example.com/a"}, 500, {"text": "internal error"}),
        (
            "feishu",
            {"webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/abc"},
            200,
            {"json": {"code": 19021, "msg": "sign match fail"}},
        ),
        (
            "feishu",
            {"webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/abc"},
            200,
            {"json": {"StatusCode": 19021, "StatusMessage": "bad sign"}},
        ),
        (
            "feishu",
            {"webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/abc"},
            200,
            {"json": {"code": False}},
        ),
        (
            "feishu",
            {"webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/abc"},
            200,
            {"text": "<html>WAF blocked</html>"},
        ),
        (
            "bark",
            {"webhook_url": "https://api.day.app/Key123"},
            200,
            {"text": "<html>502 Proxy</html>"},
        ),
        (
            "wecom",
            {"webhook_url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k1"},
            200,
            {"json": {"errcode": 93000, "errmsg": "invalid webhook url"}},
        ),
        (
            "wecom",
            {"webhook_url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k1"},
            200,
            {"json": {"errcode": False}},
        ),
        (
            "wecom",
            {"webhook_url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k1"},
            200,
            {"text": "not json"},
        ),
        (
            "dingtalk",
            {"webhook_url": "https://oapi.dingtalk.com/robot/send?access_token=t1"},
            200,
            {"json": {"errcode": 310000, "errmsg": "sign not match"}},
        ),
        (
            "dingtalk",
            {"webhook_url": "https://oapi.dingtalk.com/robot/send?access_token=t1"},
            200,
            {"json": {"missing": "errcode"}},
        ),
        (
            "telegram",
            {"bot_token": "123456789:AAH_valid_token_1234567890", "chat_id": "998877"},
            200,
            {"json": {"ok": False, "error_code": 401, "description": "Unauthorized"}},
        ),
        (
            "telegram",
            {"bot_token": "123456789:AAH_valid_token_1234567890", "chat_id": "998877"},
            200,
            {"json": {"ok": 1}},
        ),
        (
            "bark",
            {"webhook_url": "https://api.day.app/Key123"},
            200,
            {"json": {"code": 400, "message": "failed"}},
        ),
        (
            "bark",
            {"webhook_url": "https://api.day.app/Key123"},
            200,
            {"json": {"code": False}},
        ),
    ],
)
async def test_send_notification_rejects_errors_and_redirects(
    channel: str, kwargs: dict[str, Any], status_code: int, resp_kwargs: dict[str, Any]
) -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status_code, **resp_kwargs)

    async with _mock_client(handler) as http:
        with pytest.raises(NotificationError) as exc_info:
            await send_notification(
                channel,
                **kwargs,
                event="test",
                title="Test",
                summary="Test body",
                client=http,
            )
    assert calls == 1  # Redirects are never followed.
    assert exc_info.value.code != ""


async def test_errors_never_leak_webhook_url_bot_token_signing_secret_or_raw_body() -> None:
    webhook_secret = "SUPER_SECRET_WEBHOOK_KEY_999"
    signing_secret = "SIGNING_SECRET_XYZ_888"
    tg_token = "987654321:AAH_SUPER_SECRET_TG_TOKEN_777"
    webhook_url = f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={webhook_secret}"

    # 1) HTTP 500 reflecting raw URL & secrets in body.
    def http_500(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text=f"failed url={webhook_url} sig={signing_secret} raw_leak=YES")

    async with _mock_client(http_500) as http:
        with pytest.raises(NotificationError) as exc1:
            await send_notification(
                "generic",
                webhook_url=webhook_url,
                signing_secret=signing_secret,
                event="test",
                title="t",
                summary="s",
                client=http,
            )
    msg1 = str(exc1.value)
    assert webhook_secret not in msg1
    assert signing_secret not in msg1
    assert "raw_leak" not in msg1
    assert "HTTP 500" in msg1

    # 2) Channel error envelope embedding secrets in both errcode and errmsg.
    def wecom_leak(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"errcode": f"ERR_{webhook_secret}", "errmsg": f"rejected {webhook_url}"},
        )

    async with _mock_client(wecom_leak) as http:
        with pytest.raises(NotificationError) as exc2:
            await send_notification(
                "wecom",
                webhook_url=webhook_url,
                event="test",
                title="t",
                summary="s",
                client=http,
            )
    msg2 = str(exc2.value)
    assert webhook_secret not in msg2
    assert "rejected" not in msg2

    # 3) Transport exception embedding bot token in exception message.
    def tg_transport_err(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot connect to https://api.telegram.org/bot{tg_token}/sendMessage")

    async with _mock_client(tg_transport_err) as http:
        with pytest.raises(NotificationError) as exc3:
            await send_notification(
                "telegram",
                bot_token=tg_token,
                chat_id="12345",
                event="test",
                title="t",
                summary="s",
                client=http,
            )
    msg3 = str(exc3.value)
    assert tg_token not in msg3
    assert "SUPER_SECRET_TG_TOKEN" not in msg3
    assert "ConnectError" not in msg3
    assert exc3.value.code == "DELIVERY_FAILED"

    # 4) Telegram error description embedding bot token.
    def tg_api_leak(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"ok": False, "error_code": 401, "description": f"Bad token {tg_token}"},
        )

    async with _mock_client(tg_api_leak) as http:
        with pytest.raises(NotificationError) as exc4:
            await send_notification(
                "telegram",
                bot_token=tg_token,
                chat_id="12345",
                event="test",
                title="t",
                summary="s",
                client=http,
            )
    msg4 = str(exc4.value)
    assert tg_token not in msg4
    assert "Bad token" not in msg4


# ---------------------------------------------------------------------------
# NotificationDispatcher: filtering, error isolation, test delivery
# ---------------------------------------------------------------------------


async def test_dispatcher_emit_filters_enabled_and_events_and_records_results() -> None:
    sent: list[dict[str, Any]] = []
    results: list[tuple[str, bool, str]] = []

    async def fake_sender(channel: str, **kwargs: Any) -> dict[str, Any]:
        sent.append({"channel": channel, **kwargs})
        return {"ok": True, "channel": channel, "status_code": 200, "latency_ms": 12.0}

    cfg: dict[str, Any] = {
        "enabled": False,
        "channel": "generic",
        "webhook_url": "https://hooks.example.com/notify",
        "signing_secret": "sec-1",
        "events": {
            "waiting_for_human": True,
            "reference_requested": False,
            "proposal_created": True,
            "run_finished": True,
        },
    }
    dispatcher = NotificationDispatcher(
        config_loader=lambda: cfg,
        on_result=lambda ev, ok, detail: results.append((ev, ok, detail)),
        sender=fake_sender,
    )

    # Disabled globally -> does nothing.
    assert dispatcher.emit("waiting_for_human", title="T", summary="S") is None
    assert sent == []

    # Enabled, but reference_requested is toggled off -> skipped.
    cfg["enabled"] = True
    assert dispatcher.emit("reference_requested", title="T", summary="S") is None
    assert sent == []

    # Enabled + subscribed event -> runs asynchronously and invokes on_result.
    task = dispatcher.emit(
        "waiting_for_human",
        title="需要人工确认",
        summary="请处理验证码",
        run_id="run_10",
        site="example.org",
        status="waiting_for_human",
    )
    assert task is not None
    await task
    assert len(sent) == 1
    assert sent[0]["channel"] == "generic"
    assert sent[0]["event"] == "waiting_for_human"
    assert sent[0]["run_id"] == "run_10"
    assert results == [("waiting_for_human", True, "generic")]


async def test_dispatcher_emit_isolates_sender_loader_and_callback_errors() -> None:
    results: list[tuple[str, bool, str]] = []

    async def failing_sender(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise NotificationError("通知发送失败（HTTP 502）", code="HTTP_502")

    dispatcher = NotificationDispatcher(
        config_loader=lambda: {
            "enabled": True,
            "channel": "feishu",
            "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/abc",
            "events": {"run_finished": True},
        },
        on_result=lambda ev, ok, detail: results.append((ev, ok, detail)),
        sender=failing_sender,
    )
    task = dispatcher.emit("run_finished", title="Done", summary="Summary")
    assert task is not None
    await task  # Must NOT raise.
    assert results == [("run_finished", False, "通知发送失败（HTTP 502）")]

    # Unexpected non-NotificationError exception must not leak raw message or crash task.
    results.clear()

    async def crash_sender(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("secret_leak_should_not_appear")

    dispatcher2 = NotificationDispatcher(
        config_loader=lambda: {
            "enabled": True,
            "channel": "generic",
            "webhook_url": "https://hooks.example.com/a",
            "events": {"run_finished": True},
        },
        on_result=lambda ev, ok, detail: results.append((ev, ok, detail)),
        sender=crash_sender,
    )
    task2 = dispatcher2.emit("run_finished", title="Done", summary="Summary")
    assert task2 is not None
    await task2
    assert len(results) == 1
    assert results[0][0] == "run_finished"
    assert results[0][1] is False
    assert "secret_leak" not in results[0][2]
    assert "RuntimeError" not in results[0][2]
    assert "通知发送失败" in results[0][2]

    # Broken config_loader & broken on_result must still never crash caller.
    def bad_loader() -> dict[str, Any]:
        raise OSError("disk error")

    def bad_callback(_ev: str, _ok: bool, _detail: str) -> None:
        raise ValueError("audit log broken")

    dispatcher3 = NotificationDispatcher(config_loader=bad_loader, on_result=bad_callback)
    assert dispatcher3.emit("run_finished", title="T", summary="S") is None


def test_dispatcher_emit_without_running_event_loop_returns_none() -> None:
    dispatcher = NotificationDispatcher(
        config_loader=lambda: {
            "enabled": True,
            "channel": "generic",
            "webhook_url": "https://hooks.example.com/a",
            "events": {"run_finished": True},
        }
    )
    assert dispatcher.emit("run_finished", title="T", summary="S") is None


async def test_dispatcher_send_test_reuses_same_channel_and_blocks_cross_channel_secret_reuse() -> None:
    seen: list[dict[str, Any]] = []
    audit: list[tuple[str, bool, str]] = []

    async def fake_sender(channel: str, **kwargs: Any) -> dict[str, Any]:
        seen.append({"channel": channel, **kwargs})
        if channel == "telegram" and not kwargs.get("bot_token"):
            raise NotificationError("Telegram Bot Token 格式无效", code="INVALID_TELEGRAM_TOKEN")
        if channel != "telegram" and not kwargs.get("webhook_url"):
            raise NotificationError("Webhook 地址不能为空", code="INVALID_URL")
        return {"ok": True, "channel": channel, "status_code": 200, "latency_ms": 5.0}

    saved: dict[str, Any] = {
        "enabled": True,
        "channel": "feishu",
        "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/saved-feishu-hook",
        "signing_secret": "saved-feishu-signing-secret",
        "bot_token": "",
        "telegram_chat_id": "",
        "events": DEFAULT_NOTIFICATION_EVENTS,
    }
    dispatcher = NotificationDispatcher(
        config_loader=lambda: saved,
        on_result=lambda ev, ok, detail: audit.append((ev, ok, detail)),
        sender=fake_sender,
    )

    # 1) Same channel without override uses saved webhook_url + signing_secret.
    res = await dispatcher.send_test()
    assert res["ok"] is True
    assert seen[-1]["channel"] == "feishu"
    assert seen[-1]["webhook_url"] == saved["webhook_url"]
    assert seen[-1]["signing_secret"] == "saved-feishu-signing-secret"
    assert seen[-1]["event"] == "test"
    assert audit[-1] == ("test", True, "feishu")

    # 2) Same channel with a DIFFERENT override webhook_url MUST NOT attach old saved signing_secret.
    await dispatcher.send_test({"channel": "feishu", "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/other"})
    assert seen[-1]["signing_secret"] == ""

    # 3) Switching to another channel without re-entering credentials MUST NOT inherit saved webhook/secret.
    with pytest.raises(NotificationError, match="Webhook 地址不能为空"):
        await dispatcher.send_test({"channel": "wecom"})
    assert seen[-1]["channel"] == "wecom"
    assert seen[-1]["webhook_url"] == ""
    assert seen[-1]["signing_secret"] == ""
    assert audit[-1][0] == "test" and audit[-1][1] is False

    # 4) Switching to another channel WITH explicit new credentials succeeds cleanly.
    res_new = await dispatcher.send_test(
        {"channel": "generic", "webhook_url": "https://hooks.example.com/new", "signing_secret": "new-sec"}
    )
    assert res_new["ok"] is True
    assert seen[-1]["channel"] == "generic"
    assert seen[-1]["webhook_url"] == "https://hooks.example.com/new"
    assert seen[-1]["signing_secret"] == "new-sec"

    # 5) Corrupted saved secret raises clear SECRET_UNREADABLE error before sending.
    saved_corrupt = {
        "enabled": True,
        "channel": "feishu",
        "webhook_url": "",
        "webhook_url_unreadable": True,
        "events": DEFAULT_NOTIFICATION_EVENTS,
    }
    dispatcher_corrupt = NotificationDispatcher(config_loader=lambda: saved_corrupt, sender=fake_sender)
    with pytest.raises(NotificationError) as exc_corrupt:
        await dispatcher_corrupt.send_test()
    assert exc_corrupt.value.code == "SECRET_UNREADABLE"


async def test_resolve_public_ips_and_pinning_block_dns_ssrf() -> None:
    async def _bad_loopback(_host: str, _port: int) -> list[str]:
        return ["127.0.0.1"]

    async def _bad_mixed(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34", "169.254.169.254"]

    async def _bad_v6_mapped(_host: str, _port: int) -> list[str]:
        return ["::ffff:10.0.0.1"]

    async def _empty(_host: str, _port: int) -> list[str]:
        return []

    async def _good(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"]

    for bad_resolver in (_bad_loopback, _bad_mixed, _bad_v6_mapped):
        with pytest.raises(NotificationError) as exc:
            await resolve_public_ips("127.0.0.1.nip.io", 443, dns_resolver=bad_resolver)
        assert exc.value.code == "SSRF_BLOCKED"

    with pytest.raises(NotificationError) as exc_empty:
        await resolve_public_ips("nonexistent.example", 443, dns_resolver=_empty)
    assert exc_empty.value.code == "DNS_FAILED"

    assert await resolve_public_ips("hooks.example.com", 443, dns_resolver=_good) == [
        "93.184.216.34",
        "2606:2800:220:1:248:1893:25c8:1946",
    ]

    # Pinning backend blocks private DNS resolution BEFORE touching any socket, and passes pinned IP.
    backend = _PublicIPPinningBackend(dns_resolver=_bad_loopback)
    with pytest.raises(NotificationError) as exc_pin:
        await backend.connect_tcp("127.0.0.1.nip.io", 443)
    assert exc_pin.value.code == "SSRF_BLOCKED"

    # Non-standard port blocked at connect time too.
    backend_good = _PublicIPPinningBackend(dns_resolver=_good)
    with pytest.raises(NotificationError) as exc_port:
        await backend_good.connect_tcp("hooks.example.com", 10000)
    assert exc_port.value.code == "INVALID_PORT"


async def test_dispatcher_emit_fails_closed_on_unreadable_signing_secret_and_aclose() -> None:
    sent: list[dict[str, Any]] = []
    audit: list[tuple[str, bool, str]] = []

    async def fake_sender(channel: str, **kwargs: Any) -> dict[str, Any]:
        sent.append({"channel": channel, **kwargs})
        return {"ok": True}

    cfg = {
        "enabled": True,
        "channel": "feishu",
        "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/abc",
        "signing_secret": "",
        "signing_secret_unreadable": True,
        "events": DEFAULT_NOTIFICATION_EVENTS,
    }
    disp = NotificationDispatcher(
        config_loader=lambda: cfg,
        on_result=lambda ev, ok, detail: audit.append((ev, ok, detail)),
        sender=fake_sender,
    )
    task = disp.emit("run_finished", title="Done", summary="ok")
    assert task is None
    assert sent == []
    assert audit and audit[-1][1] is False and "无签名" in audit[-1][2]
    await disp.aclose()
    assert disp.emit("run_finished", title="After close", summary="ok") is None
