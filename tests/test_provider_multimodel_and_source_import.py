"""Tests for single-provider multi-model selection, visual multi-key pool management, and source code import."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import stat
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from host import llm_gateway as lg
from host.app import create_workbench_app
from host.backup_manager import _remap_provider_ref, export_encrypted_backup, import_encrypted_backup
from host.llm_key_pool import provider_key_id
from host.state_db import HostStateStore


def _ok_chat(content: str = "ok") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "model": "test-model",
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        },
        headers={"content-type": "application/json"},
    )


def _patch_client(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    real_client = httpx.AsyncClient

    def _factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)
        kwargs.pop("proxy", None)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(lg.httpx, "AsyncClient", _factory)


def test_single_provider_multi_model_and_role_routing(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    saved = store.upsert_provider(
        name="Aggregator",
        protocol="openai_chat",
        base_url="https://api.agg.test/v1",
        model="deepseek-v4.1-flash",
        models=["deepseek-v4.1-flash", "kimi-k3.2-flash", "hy4.1-flash"],
        model_configs={
            "deepseek-v4.1-flash": {"label": "DeepSeek V4.1 Flash", "context_window": 1_000_000, "free": True},
            "kimi-k3.2-flash": {
                "label": "Kimi K3.2 Flash",
                "context_window": 1_000_000,
                "max_output_tokens": 16384,
                "reasoning_efforts": ["low", "high"],
            },
            "hy4.1-flash": {"label": "Hy4.1 flash", "context_window": 256_000, "free": True},
        },
        api_keys=["sk-agg-111111", "sk-agg-222222"],
        is_default=True,
        is_vision=True,
        vision_model="hy4.1-flash",
        is_utility=True,
        utility_model="deepseek-v4.1-flash",
        is_judge=True,
        judge_model="kimi-k3.2-flash",
    )
    pid = saved["id"]
    assert saved["model"] == "deepseek-v4.1-flash"
    assert saved["models"] == ["deepseek-v4.1-flash", "kimi-k3.2-flash", "hy4.1-flash"]
    assert saved["vision_model"] == "hy4.1-flash"
    assert saved["utility_model"] == "deepseek-v4.1-flash"
    assert saved["judge_model"] == "kimi-k3.2-flash"

    # Composite reference resolves per-model metadata while sharing base provider ID & key pool
    kimi = store.get_provider(f"{pid}::kimi-k3.2-flash", include_secret=True)
    assert kimi is not None
    assert kimi["id"] == pid
    assert kimi["selection_id"] == f"{pid}::kimi-k3.2-flash"
    assert kimi["model"] == "kimi-k3.2-flash"
    assert kimi["default_model"] == "deepseek-v4.1-flash"
    assert kimi["context_window"] == 1_000_000
    assert kimi["max_tokens"] == 16384
    assert kimi["reasoning_efforts"] == ["low", "high"]
    assert kimi["api_keys"] == ["sk-agg-111111", "sk-agg-222222"]

    # Role getters honor distinct models on the SAME provider
    vision = store.get_vision_provider(include_secret=True)
    utility = store.get_utility_provider(include_secret=True)
    judge = store.get_judge_provider(include_secret=True)
    assert vision is not None and vision["id"] == pid and vision["model"] == "hy4.1-flash"
    assert utility is not None and utility["id"] == pid and utility["model"] == "deepseek-v4.1-flash"
    assert judge is not None and judge["id"] == pid and judge["model"] == "kimi-k3.2-flash"

    # Switching default model promotes model without dropping the other enabled models
    # and keeps context_window strictly bound to each model (never leaking across models).
    assert store.set_default_provider(pid, model="kimi-k3.2-flash") is True
    refreshed = store.get_provider(pid)
    assert refreshed is not None
    assert refreshed["is_default"] is True
    assert refreshed["model"] == "kimi-k3.2-flash"
    assert refreshed["context_window"] == 1_000_000
    assert set(refreshed["models"]) == {"deepseek-v4.1-flash", "kimi-k3.2-flash", "hy4.1-flash"}

    # Switching default to hy4.1-flash (256k) updates primary context_window to 256k without touching deepseek/kimi
    assert store.set_default_provider(pid, model="hy4.1-flash") is True
    hy = store.get_provider(pid)
    assert hy is not None and hy["model"] == "hy4.1-flash" and hy["context_window"] == 256_000
    ds = store.get_provider(f"{pid}::deepseek-v4.1-flash")
    assert ds is not None and ds["context_window"] == 1_000_000

    # Auto-backfilling context_window for a specific secondary model writes only to that model
    store.upsert_provider(
        provider_id=pid,
        name="Aggregator",
        protocol="openai_chat",
        base_url="https://api.agg.test/v1",
        model="hy4.1-flash",
        models=["hy4.1-flash", "new-auto-model"],
        model_configs={"hy4.1-flash": {"context_window": 256_000}},
    )
    assert store.update_provider_context_window(pid, 512_000, model="new-auto-model", only_if_unset=True) is True
    auto_m = store.get_provider(f"{pid}::new-auto-model")
    hy_after = store.get_provider(pid)
    assert auto_m is not None and auto_m["context_window"] == 512_000
    assert hy_after is not None and hy_after["context_window"] == 256_000


def test_visual_multi_key_crud_and_masking_and_gateway_scoping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path)

    with TestClient(app) as client:
        r_create = client.post(
            "/api/providers",
            json={
                "name": "KeyPoolProvider",
                "protocol": "openai_chat",
                "base_url": "https://api.keys.test/v1",
                "model": "model-a",
                "models": ["model-a", "model-b"],
                "api_keys": ["thk_secret_alpha_1111", "thk_secret_beta_2222"],
            },
        )
        assert r_create.status_code == 200
        prov = r_create.json()["provider"]
        pid = prov["id"]

        # GET /api/providers/{id}/keys returns structured masked items, never raw secrets
        r_list = client.get(f"/api/providers/{pid}/keys")
        assert r_list.status_code == 200
        raw_text = r_list.text
        assert "thk_secret_alpha_1111" not in raw_text
        assert "thk_secret_beta_2222" not in raw_text
        keys = r_list.json()["keys"]
        assert len(keys) == 2
        k1_id = provider_key_id("thk_secret_alpha_1111")
        k2_id = provider_key_id("thk_secret_beta_2222")
        assert [k["id"] for k in keys] == [k1_id, k2_id]

        # POST /api/providers/{id}/keys appends a third key & skips duplicate
        r_add = client.post(
            f"/api/providers/{pid}/keys",
            json={
                "keys": [
                    {"api_key": "thk_secret_beta_2222", "note": "dup"},
                    {
                        "api_key": "thk_secret_gamma_3333",
                        "note": "Kimi专用",
                        "is_primary": True,
                        "allowed_models": ["model-b"],
                        "max_concurrency": 4,
                        "balance_note": "$25",
                        "spend_limit": 50.0,
                    },
                ]
            },
        )
        assert r_add.status_code == 200
        add_data = r_add.json()
        assert add_data["added"] == 1
        assert add_data["skipped"] == 1
        assert "thk_secret_gamma_3333" not in r_add.text
        k3_id = provider_key_id("thk_secret_gamma_3333")

        # PATCH key 1 -> disable it and add note
        r_patch = client.patch(
            f"/api/providers/{pid}/keys/{k1_id}",
            json={"enabled": False, "note": "已暂停"},
        )
        assert r_patch.status_code == 200
        items_by_id = {it["id"]: it for it in r_patch.json()["provider"]["key_items"]}
        assert items_by_id[k1_id]["enabled"] is False
        assert items_by_id[k1_id]["note"] == "已暂停"
        assert items_by_id[k3_id]["is_primary"] is True
        assert items_by_id[k3_id]["allowed_models"] == ["model-b"]
        assert items_by_id[k3_id]["max_concurrency"] == 4
        assert items_by_id[k3_id]["balance_note"] == "$25"
        assert items_by_id[k3_id]["spend_limit"] == 50.0

        # Gateway honors: k1 disabled, k3 primary + allowed_models=[model-b], k2 fallback for all models
        seen_auth: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            seen_auth.append((body.get("model", ""), request.headers.get("authorization", "")))
            return _ok_chat("ok")

        _patch_client(monkeypatch, handler)
        store = HostStateStore(data_dir=tmp_path)
        gw = lg.UnifiedLLMGateway()

        async def _run_calls() -> None:
            prov_a = store.get_provider(f"{pid}::model-a", include_secret=True)
            prov_b = store.get_provider(f"{pid}::model-b", include_secret=True)
            assert prov_a is not None and prov_b is not None
            await gw.complete(prov_a, system_prompt="", messages=[{"role": "user", "content": "hi"}])
            await gw.complete(prov_b, system_prompt="", messages=[{"role": "user", "content": "hi"}])

        asyncio.run(_run_calls())
        # model-a skips disabled k1 and model-b-only k3 -> MUST use k2
        # model-b prefers primary k3 -> MUST use k3
        assert seen_auth == [
            ("model-a", "Bearer thk_secret_beta_2222"),
            ("model-b", "Bearer thk_secret_gamma_3333"),
        ]

        # DELETE key 2 and disable key 3 -> all keys disabled raises clean ValueError
        r_del = client.delete(f"/api/providers/{pid}/keys/{k2_id}")
        assert r_del.status_code == 200
        assert len(r_del.json()["provider"]["key_items"]) == 2
        r_dis = client.patch(f"/api/providers/{pid}/keys/{k3_id}", json={"enabled": False})
        assert r_dis.status_code == 200
        prov_none = store.get_provider(f"{pid}::model-b", include_secret=True)
        assert prov_none is not None
        with pytest.raises(ValueError, match="没有可用的启用密钥"):
            asyncio.run(gw.complete(prov_none, system_prompt="", messages=[{"role": "user", "content": "hi"}]))

        # Reset cooldown endpoint works cleanly
        r_reset = client.post(f"/api/providers/{pid}/keys/{k3_id}/reset-cooldown")
        assert r_reset.status_code == 200
        assert r_reset.json()["ok"] is True


def test_backup_roundtrip_preserves_multimodel_and_key_meta_and_remaps_composite_ref(tmp_path: Path) -> None:
    src_dir = tmp_path / "src_data"
    dst_dir = tmp_path / "dst_data"
    src_store = HostStateStore(data_dir=src_dir)
    saved = src_store.upsert_provider(
        name="MultiBackup",
        protocol="openai_chat",
        base_url="https://api.backup.test/v1",
        model="m-primary",
        models=["m-primary", "m-secondary"],
        model_configs={"m-secondary": {"label": "Secondary", "context_window": 512_000}},
        api_keys=["sk-bak-1111", "sk-bak-2222"],
        is_default=True,
        is_vision=True,
        vision_model="m-secondary",
    )
    k2_id = provider_key_id("sk-bak-2222")
    src_store.update_provider_key(
        saved["id"],
        k2_id,
        {"note": "backup-note", "allowed_models": ["m-secondary"], "is_primary": True},
    )

    exported = export_encrypted_backup(src_store, password="test-password-123")
    dst_store = HostStateStore(data_dir=dst_dir)
    report = import_encrypted_backup(
        dst_store,
        bundle=exported["bundle"],
        password="test-password-123",
        mode="replace",
    )
    assert report.get("restored") is not None

    restored_list = dst_store.list_providers()
    assert len(restored_list) == 1
    restored = restored_list[0]
    assert restored["models"] == ["m-primary", "m-secondary"]
    assert restored["model_configs"]["m-secondary"]["context_window"] == 512_000
    assert restored["vision_model"] == "m-secondary"
    assert restored["key_meta"][k2_id]["note"] == "backup-note"
    assert restored["key_meta"][k2_id]["allowed_models"] == ["m-secondary"]
    assert restored["key_meta"][k2_id]["is_primary"] is True

    # Composite provider_id::model remapping helper
    assert _remap_provider_ref("prov_old::m-secondary", {"prov_old": "prov_new"}) == "prov_new::m-secondary"
    assert _remap_provider_ref("prov_old", {"prov_old": "prov_new"}) == "prov_new"
    assert _remap_provider_ref("prov_other::m-secondary", {"prov_old": "prov_new"}) is None


def test_source_library_import_multifile_zip_json_and_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path)

    py_code_v1 = (
        "import argparse\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--count', type=int, default=3)\n"
        "args = p.parse_args()\n"
        "print(args.count)\n"
    )
    py_code_v2 = (
        "import argparse\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--count', type=int, default=10)\n"
        "p.add_argument('--target', type=str, required=True)\n"
        "args = p.parse_args()\n"
        "print(args.count, args.target)\n"
    )
    sh_code = "#!/usr/bin/env bash\necho hello\n"

    with TestClient(app) as client:
        # 1. Multi-file import
        r1 = client.post(
            "/api/sources/import",
            json={
                "items": [
                    {"filename": "register_bot.py", "code": py_code_v1},
                    {"filename": "helper.sh", "code": sh_code, "title": "辅助脚本"},
                ],
                "default_site": "example.com",
                "default_tags": ["导入", "自动化"],
                "default_use_proxy": True,
                "default_use_mail": False,
                "conflict_mode": "rename",
            },
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["created_count"] == 2
        assert d1["error_count"] == 0
        py_src = next(s for s in d1["created"] if s["filename"] == "register_bot.py")
        assert py_src["language"] == "python"
        assert py_src["site"] == "example.com"
        assert py_src["params_count"] == 1
        assert py_src["default_use_mail"] is False

        # 2. Conflict modes: rename, skip, overwrite (creates revision)
        r_rename = client.post(
            "/api/sources/import",
            json={
                "items": [{"filename": "register_bot.py", "code": py_code_v2}],
                "default_site": "example.com",
                "conflict_mode": "rename",
            },
        )
        assert r_rename.status_code == 200
        assert r_rename.json()["created"][0]["filename"] == "register_bot_2.py"

        r_skip = client.post(
            "/api/sources/import",
            json={
                "items": [{"filename": "register_bot.py", "code": py_code_v2}],
                "default_site": "example.com",
                "conflict_mode": "skip",
            },
        )
        assert r_skip.status_code == 200
        assert r_skip.json()["skipped_count"] == 1
        assert r_skip.json()["created_count"] == 0

        r_over = client.post(
            "/api/sources/import",
            json={
                "items": [{"filename": "register_bot.py", "code": py_code_v2, "title": "升级注册脚本"}],
                "default_site": "example.com",
                "conflict_mode": "overwrite",
            },
        )
        assert r_over.status_code == 200
        d_over = r_over.json()
        assert d_over["updated_count"] == 1
        assert d_over["updated"][0]["id"] == py_src["id"]
        assert d_over["updated"][0]["params_count"] == 2
        revs = client.get(f"/api/sources/{py_src['id']}/revisions").json()["revisions"]
        assert len(revs) >= 1

        # 3. ZIP archive with safe filtering (__MACOSX, traversal, symlink, binary skipped) + dry_run
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("scripts/check_ip.py", "print('ip ok')\n")
            zf.writestr("__MACOSX/._check_ip.py", "junk")
            zf.writestr("../escape.py", "print('bad')")
            zf.writestr("scripts/image.bin", b"\x00\x01\x02\x03binary")
            symlink_info = zipfile.ZipInfo("scripts/link.py")
            symlink_info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(symlink_info, "/etc/passwd")
        zip_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

        # Dry run previews without writing
        r_dry = client.post(
            "/api/sources/import",
            json={"zip_b64": zip_b64, "default_site": "zip.test", "dry_run": True},
        )
        assert r_dry.status_code == 200
        d_dry = r_dry.json()
        assert d_dry["dry_run"] is True
        assert d_dry["created_count"] == 0
        assert len(d_dry["preview"]) == 1
        assert d_dry["preview"][0]["filename"] == "check_ip.py"
        assert d_dry["error_count"] >= 2  # traversal + symlink/binary recorded safely

        # Actual ZIP import writes only check_ip.py
        r_zip = client.post(
            "/api/sources/import",
            json={"zip_b64": zip_b64, "default_site": "zip.test", "dry_run": False},
        )
        assert r_zip.status_code == 200
        d_zip = r_zip.json()
        assert d_zip["created_count"] == 1
        assert d_zip["created"][0]["filename"] == "check_ip.py"
        assert d_zip["created"][0]["site"] == "zip.test"

        # 4. JSON bundle import
        bundle_text = json.dumps(
            {
                "sources": [
                    {
                        "title": "JSON 导入脚本",
                        "filename": "from_bundle.py",
                        "site": "bundle.test",
                        "code": "print('bundle ok')\n",
                        "tags": ["json"],
                    }
                ]
            },
            ensure_ascii=False,
        )
        r_json = client.post(
            "/api/sources/import",
            json={"items": [{"filename": "export.json", "code": bundle_text}]},
        )
        assert r_json.status_code == 200
        d_json = r_json.json()
        assert d_json["created_count"] == 1
        assert d_json["created"][0]["filename"] == "from_bundle.py"
        assert d_json["created"][0]["site"] == "bundle.test"
