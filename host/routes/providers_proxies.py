"""Custom AI providers and multi-protocol proxy pool routes."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException

from ..judge_client import is_judge_only_protocol, scrub_judge_text
from ..llm_gateway import _scrub_keys_from_text
from ..log_utils import log_exception
from ..state_common import to_container_proxy_url
from ..state_db import parse_api_keys

from ..api_models import (
    ProviderPayload,
    ProviderDefaultPayload,
    ProviderTestPayload,
    ProviderKeysAddPayload,
    ProviderKeyPatchPayload,
    ProviderFetchModelsPayload,
    ProxyImportPayload,
    ProxyClearPayload,
    ProxyAllocatePayload,
)
from ..state_providers import PROVIDER_MODEL_SEP, build_provider_key_items

# Hot updates run the app from an overlay code root (`JINGHONG_CODE_ROOT`, exported by
# run-service.sh). Static assets must follow that root too, otherwise the Python side comes
# from the overlay while the UI is still served from the baked-in image copy.
from ._ctx import AppContext


def build_providers_proxies_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()
    store = ctx.store
    docker_mgr = ctx.docker_mgr
    llm_gw = ctx.llm_gw

    def _attach_live_key_state(item: dict[str, Any], raw_keys: list[str]) -> dict[str, Any]:
        pid = str(item.get("id") or "")
        kmeta = item.get("key_meta") if isinstance(item.get("key_meta"), dict) else {}
        statuses = llm_gw.key_pool.key_statuses(pid, raw_keys) if raw_keys else {}
        item["key_items"] = build_provider_key_items(raw_keys, kmeta, pool_statuses=statuses)
        if len(raw_keys) > 0:
            item["key_pool_health"] = llm_gw.key_pool.pool_health(pid, raw_keys, key_meta=kmeta)
        return item

    # --- Custom AI Providers ---
    @router.get("/api/providers")
    async def list_providers() -> dict[str, Any]:
        items = await asyncio.to_thread(store.list_providers, include_key_list=True)
        for item in items:
            keys = item.pop("_keys_internal", [])
            _attach_live_key_state(item, keys)
        return {"providers": items}

    @router.post("/api/providers")
    async def save_provider(payload: ProviderPayload) -> dict[str, Any]:
        def _do_save() -> tuple[dict[str, Any], list[str] | None]:
            item = store.upsert_provider(
                provider_id=payload.id,
                name=payload.name,
                protocol=payload.protocol,
                base_url=payload.base_url,
                model=payload.model,
                models=payload.models,
                model_configs=payload.model_configs,
                api_key=payload.api_key,
                api_keys=payload.api_keys,
                key_meta=payload.key_meta,
                extra_headers=payload.extra_headers,
                proxy_url=payload.proxy_url,
                max_tokens=payload.max_tokens,
                context_window=payload.context_window,
                input_price_per_1m=payload.input_price_per_1m,
                output_price_per_1m=payload.output_price_per_1m,
                is_default=payload.is_default,
                is_vision=payload.is_vision,
                vision_model=payload.vision_model,
                is_utility=payload.is_utility,
                utility_model=payload.utility_model,
                is_judge=payload.is_judge,
                judge_model=payload.judge_model,
                reasoning_effort=payload.reasoning_effort,
                reasoning_efforts=payload.reasoning_efforts,
            )
            raw_keys: list[str] | None = None
            try:
                _, raw_keys = store.list_provider_keys(str(item.get("id") or ""))
            except Exception:
                raw_keys = None
            return item, raw_keys

        try:
            item, raw_keys = await asyncio.to_thread(_do_save)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if parse_api_keys([*(payload.api_keys or []), payload.api_key]):
            llm_gw.key_pool.clear_provider(str(item.get("id") or ""))
        if raw_keys is not None:
            try:
                _attach_live_key_state(item, raw_keys)
            except Exception:
                pass
        return {"provider": item}

    @router.post("/api/providers/fetch-models")
    async def fetch_provider_models(payload: ProviderFetchModelsPayload) -> dict[str, Any]:
        draft_keys = parse_api_keys([*(payload.api_keys or []), payload.api_key])
        using_draft = bool(draft_keys)
        resolved_keys = list(draft_keys)
        resolved_key = resolved_keys[0] if resolved_keys else ""
        resolved_key_meta: dict[str, Any] = {}
        effective_proxy = (payload.proxy_url or "").strip()
        effective_headers = dict(payload.extra_headers or {})
        if not using_draft and payload.id:
            saved = await asyncio.to_thread(store.get_provider, payload.id, include_secret=True)
            if saved:
                req_base = (payload.base_url or "").strip().rstrip("/")
                saved_base = str(saved.get("base_url") or "").strip().rstrip("/")
                req_proto = (payload.protocol or "").strip().lower()
                saved_proto = str(saved.get("protocol") or "").strip().lower()
                saved_proxy = str(saved.get("proxy_url") or "").strip()
                saved_headers = dict(saved.get("extra_headers") or {})
                proxy_changed = bool(effective_proxy) and effective_proxy != saved_proxy
                headers_changed = bool(effective_headers) and effective_headers != saved_headers
                if req_base != saved_base or req_proto != saved_proto or proxy_changed or headers_changed:
                    raise HTTPException(
                        status_code=400,
                        detail="已修改 Base URL、协议类型、代理地址或自定义请求头，请重新输入 API Key 后再拉取模型，以防密钥发送至新地址。",
                    )
                resolved_key = str(saved.get("api_key") or "")
                resolved_keys = list(saved.get("api_keys") or [])
                resolved_key_meta = dict(saved.get("key_meta") or {})
                effective_proxy = saved_proxy
                effective_headers = saved_headers
        try:
            models = await llm_gw.fetch_models(
                {
                    "id": "" if using_draft else payload.id,
                    "protocol": payload.protocol,
                    "base_url": payload.base_url,
                    "api_key": resolved_key,
                    "api_keys": resolved_keys,
                    "key_meta": resolved_key_meta,
                    "extra_headers": effective_headers,
                    "proxy_url": effective_proxy,
                },
                mutate_pool=not using_draft,
            )
            return {"count": len(models), "models": models}
        except Exception as exc:
            safe_detail = _scrub_keys_from_text(str(exc), resolved_keys)
            raise HTTPException(status_code=502, detail=safe_detail) from exc

    @router.post("/api/providers/{provider_id}/test")
    async def test_provider(provider_id: str, payload: ProviderTestPayload | None = None) -> dict[str, Any]:
        req_model = str(payload.model or "").strip() if payload else ""
        ref = f"{provider_id}{PROVIDER_MODEL_SEP}{req_model}" if req_model else provider_id
        prov = await asyncio.to_thread(store.get_provider, ref, include_secret=True)
        if not prov:
            raise HTTPException(status_code=404, detail="Provider not found")
        try:
            res = await llm_gw.test_provider(prov)
        except Exception as exc:
            safe_detail = scrub_judge_text(
                str(exc),
                list(prov.get("api_keys") or []),
                proxy_url=str(prov.get("proxy_url") or ""),
            )
            raise HTTPException(status_code=502, detail=safe_detail) from exc
        # Best-effort auto-backfill of `context_window` from upstream `/models` when currently 0 (auto)
        backfill_ctx = 0
        target_mid = str(prov.get("model") or "").strip()
        if not is_judge_only_protocol(prov.get("protocol")) and int(prov.get("context_window") or 0) <= 0:
            try:
                catalog = await llm_gw.fetch_models(prov, timeout=8.0, mutate_pool=False)
                matched_m = next((m for m in catalog if m.get("id") == target_mid), None)
                if matched_m and int(matched_m.get("context_window") or 0) >= 1024:
                    backfill_ctx = int(matched_m["context_window"])
            except Exception:
                pass

        def _do_post_test() -> tuple[dict[str, Any] | None, list[str] | None]:
            if backfill_ctx >= 1024:
                try:
                    store.update_provider_context_window(
                        str(prov["id"]),
                        backfill_ctx,
                        model=target_mid,
                        only_if_unset=True,
                    )
                except Exception:
                    pass
            updated = store.get_provider(str(prov["id"]), include_secret=False)
            raw_keys: list[str] | None = None
            if updated:
                try:
                    _, raw_keys = store.list_provider_keys(str(prov["id"]))
                except Exception:
                    raw_keys = None
            return updated, raw_keys

        updated_prov, raw_keys = await asyncio.to_thread(_do_post_test)
        if updated_prov and raw_keys is not None:
            try:
                _attach_live_key_state(updated_prov, raw_keys)
            except Exception:
                pass
        return {**res, "provider": updated_prov}

    @router.post("/api/providers/{provider_id}/default")
    async def set_default_provider(provider_id: str, payload: ProviderDefaultPayload | None = None) -> dict[str, Any]:
        try:
            ok = await asyncio.to_thread(
                store.set_default_provider,
                provider_id,
                model=(payload.model if payload else ""),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not ok:
            raise HTTPException(status_code=404, detail="Provider not found")
        return {"ok": True}

    @router.get("/api/providers/{provider_id}/keys")
    async def list_provider_keys(provider_id: str) -> dict[str, Any]:
        def _do_list() -> tuple[list[str], dict[str, Any]]:
            _, raw_keys = store.list_provider_keys(provider_id)
            prov = store.get_provider(provider_id, include_secret=False) or {}
            return raw_keys, prov

        try:
            raw_keys, prov = await asyncio.to_thread(_do_list)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        kmeta = prov.get("key_meta") if isinstance(prov.get("key_meta"), dict) else {}
        statuses = llm_gw.key_pool.key_statuses(str(prov.get("id") or provider_id), raw_keys)
        enriched = build_provider_key_items(raw_keys, kmeta, pool_statuses=statuses)
        return {
            "provider_id": str(prov.get("id") or provider_id),
            "keys": enriched,
            "health": llm_gw.key_pool.pool_health(str(prov.get("id") or provider_id), raw_keys, key_meta=kmeta),
        }

    @router.post("/api/providers/{provider_id}/keys")
    async def add_provider_keys(provider_id: str, payload: ProviderKeysAddPayload) -> dict[str, Any]:
        entries_data = [k.model_dump() for k in payload.keys]

        def _do_add() -> tuple[dict[str, Any], list[str] | None]:
            res = store.add_provider_keys(
                provider_id,
                entries=entries_data,
                raw_keys=payload.raw_keys,
            )
            prov = res.get("provider")
            raw_keys: list[str] | None = None
            if isinstance(prov, dict):
                _, raw_keys = store.list_provider_keys(str(prov["id"]))
            return res, raw_keys

        try:
            res, raw_keys = await asyncio.to_thread(_do_add)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        prov = res.get("provider")
        if isinstance(prov, dict) and raw_keys is not None:
            _attach_live_key_state(prov, raw_keys)
        return res

    @router.patch("/api/providers/{provider_id}/keys/{key_id}")
    async def update_provider_key(
        provider_id: str, key_id: str, payload: ProviderKeyPatchPayload
    ) -> dict[str, Any]:
        patch_dict = payload.model_dump(exclude_unset=True)

        def _do_update() -> tuple[dict[str, Any], list[str] | None]:
            res = store.update_provider_key(provider_id, key_id, patch_dict)
            prov = res.get("provider")
            raw_keys: list[str] | None = None
            if isinstance(prov, dict):
                _, raw_keys = store.list_provider_keys(str(prov["id"]))
            return res, raw_keys

        try:
            res, raw_keys = await asyncio.to_thread(_do_update)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if patch_dict.get("api_key"):
            llm_gw.key_pool.reset_key_cooldown(provider_id, key_id)
        prov = res.get("provider")
        if isinstance(prov, dict) and raw_keys is not None:
            _attach_live_key_state(prov, raw_keys)
        return res

    @router.delete("/api/providers/{provider_id}/keys/{key_id}")
    async def delete_provider_key(provider_id: str, key_id: str) -> dict[str, Any]:
        def _do_delete() -> tuple[dict[str, Any], list[str] | None]:
            res = store.delete_provider_key(provider_id, key_id)
            prov = res.get("provider")
            raw_keys: list[str] | None = None
            if isinstance(prov, dict):
                _, raw_keys = store.list_provider_keys(str(prov["id"]))
            return res, raw_keys

        try:
            res, raw_keys = await asyncio.to_thread(_do_delete)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        llm_gw.key_pool.reset_key_cooldown(provider_id, key_id)
        prov = res.get("provider")
        if isinstance(prov, dict) and raw_keys is not None:
            _attach_live_key_state(prov, raw_keys)
        return res

    @router.post("/api/providers/{provider_id}/keys/{key_id}/reset-cooldown")
    async def reset_provider_key_cooldown(provider_id: str, key_id: str) -> dict[str, Any]:
        llm_gw.key_pool.reset_key_cooldown(provider_id, key_id)

        def _do_load() -> tuple[dict[str, Any] | None, list[str] | None]:
            prov = store.get_provider(provider_id, include_secret=False)
            raw_keys: list[str] | None = None
            if prov:
                _, raw_keys = store.list_provider_keys(str(prov["id"]))
            return prov, raw_keys

        prov, raw_keys = await asyncio.to_thread(_do_load)
        if prov and raw_keys is not None:
            _attach_live_key_state(prov, raw_keys)
        return {"ok": True, "provider": prov}

    @router.post("/api/providers/{provider_id}/keys/{key_id}/test")
    async def test_provider_single_key(
        provider_id: str, key_id: str, payload: ProviderTestPayload | None = None
    ) -> dict[str, Any]:
        req_model = str(payload.model or "").strip() if payload else ""
        try:
            scoped = await asyncio.to_thread(
                store.get_provider_for_single_key,
                provider_id,
                key_id,
                model=req_model,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if not scoped:
            raise HTTPException(status_code=404, detail="Provider not found")
        single_key = str(scoped.get("api_key") or "")
        try:
            res = await llm_gw.test_provider(scoped)
            llm_gw.key_pool.mark_success(scoped, single_key, mutate_pool=True)
        except Exception as exc:
            safe_detail = scrub_judge_text(
                str(exc),
                [single_key],
                proxy_url=str(scoped.get("proxy_url") or ""),
            )
            raise HTTPException(status_code=502, detail=safe_detail) from exc

        def _do_reload() -> tuple[dict[str, Any] | None, list[str] | None]:
            prov = store.get_provider(str(scoped["id"]), include_secret=False)
            raw_keys: list[str] | None = None
            if prov:
                _, raw_keys = store.list_provider_keys(str(scoped["id"]))
            return prov, raw_keys

        prov, raw_keys = await asyncio.to_thread(_do_reload)
        if prov and raw_keys is not None:
            _attach_live_key_state(prov, raw_keys)
        return {**res, "key_id": key_id, "provider": prov}

    @router.delete("/api/providers/{provider_id}")
    async def remove_provider(provider_id: str) -> dict[str, Any]:
        llm_gw.key_pool.clear_provider(provider_id)
        return {"deleted": await asyncio.to_thread(store.delete_provider, provider_id)}

    # --- Multi-Protocol Custom Proxy Pool ---
    @router.get("/api/proxies")
    async def list_proxies() -> dict[str, Any]:
        slots: list[dict[str, Any]] = []
        direct_egress: dict[str, Any] = {}
        try:
            s_res = await docker_mgr.gateway_request("GET", "slots", timeout=4.0)
            if isinstance(s_res, dict):
                slots = s_res.get("slots", [])
                raw_de = s_res.get("direct_egress")
                if isinstance(raw_de, dict):
                    direct_egress = raw_de
        except Exception as exc:
            log_exception("list_proxies: gateway slots", exc)
            slots = []
            direct_egress = {}

        def _load_local() -> tuple[Any, Any]:
            return store.list_proxies(), store.get_settings()

        proxies, settings = await asyncio.to_thread(_load_local)
        return {
            "proxies": proxies,
            "slots": slots,
            "direct_egress": direct_egress,
            "settings": settings,
        }

    @router.get("/api/proxies/network")
    async def proxy_network() -> dict[str, Any]:
        settings = await asyncio.to_thread(store.get_settings)
        chain_mode = str(settings.get("proxy_chain_mode") or "auto").strip().lower()
        chain_url = str(settings.get("proxy_chain_url") or "").strip()
        params = {"via_proxy_url": to_container_proxy_url(chain_url)} if chain_url else None
        try:
            health = await docker_mgr.gateway_request("GET", "network/health", params=params, timeout=5.0)
        except Exception as exc:
            raise HTTPException(502, "Network diagnostics unavailable") from exc
        if not isinstance(health, dict):
            health = {}
        host_port = int(health.get("host_port") or 0)
        chain_active = (
            (chain_mode == "always" and (bool(chain_url) or host_port > 0))
            or (chain_mode == "auto" and health.get("dns") == "fake_ip" and health.get("host_tcp") == "reachable")
        )
        return {
            **health,
            "proxy_chain_mode": chain_mode,
            "proxy_chain_url": chain_url,
            "chain_active": chain_active,
        }

    @router.post("/api/proxies/import")
    async def import_proxies(payload: ProxyImportPayload) -> dict[str, Any]:
        return await asyncio.to_thread(
            store.add_proxy_entries_bulk,
            payload.raw_text,
            region_default=payload.region_default,
            default_protocol=payload.default_protocol,
        )

    @router.post("/api/proxies/check-batch")
    async def check_proxies_batch(
        limit: int = 0,
        concurrency: int = 6,
        only_untested: bool = False,
    ) -> dict[str, Any]:
        """Kick off a background sweep over the pool (`limit=0` means every node)."""
        try:
            return await docker_mgr.start_proxy_batch(
                limit=max(0, limit),
                concurrency=max(1, min(concurrency, 16)),
                only_untested=only_untested,
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.get("/api/proxies/check-batch/status")
    async def check_proxies_batch_status() -> dict[str, Any]:
        return docker_mgr.proxy_batch_status()

    @router.post("/api/proxies/clear")
    async def clear_proxies(payload: ProxyClearPayload) -> dict[str, Any]:
        removed = await asyncio.to_thread(store.clear_proxies, only_failed=payload.only_failed)
        return {"removed": removed}

    @router.post("/api/proxies/dedupe-exit-ip")
    async def dedupe_proxies_by_exit_ip(dry_run: bool = False) -> dict[str, Any]:
        if not dry_run and docker_mgr.proxy_batch_status().get("running"):
            raise HTTPException(status_code=409, detail="正在全量测活中，请待测活完成后再执行出口 IP 去重。")
        protected_ids: set[str] = set()
        try:
            s_res = await docker_mgr.gateway_request("GET", "slots", timeout=4.0)
            for slot in s_res.get("slots", []) if isinstance(s_res, dict) else []:
                if isinstance(slot, dict):
                    kid = str(slot.get("key_id") or "").strip()
                    if kid:
                        protected_ids.add(kid)
        except Exception as exc:
            log_exception("dedupe_proxies_by_exit_ip: gateway slots", exc)
        return await asyncio.to_thread(
            store.dedupe_proxies_by_exit_ip,
            protected_ids=protected_ids,
            dry_run=dry_run,
        )

    @router.post("/api/proxies/{proxy_id}/check")
    async def check_proxy(proxy_id: str) -> dict[str, Any]:
        try:
            return await docker_mgr.check_proxy_entry(proxy_id)
        except KeyError as exc:
            detail = str(exc.args[0]) if exc.args else "Not found"
            raise HTTPException(status_code=404, detail=detail) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.post("/api/proxies/allocate")
    async def allocate_proxy_slot(payload: ProxyAllocatePayload) -> dict[str, Any]:
        try:
            return await docker_mgr.allocate_working_slot(
                slot_id=payload.slot_id,
                proxy_id=payload.proxy_id,
                region=payload.region,
                sticky_session=payload.sticky_session,
                allow_direct_fallback=payload.allow_direct_fallback,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/api/proxies/{proxy_id}")
    async def remove_proxy(proxy_id: str) -> dict[str, Any]:
        return {"deleted": await asyncio.to_thread(store.delete_proxy, proxy_id)}

    return router
