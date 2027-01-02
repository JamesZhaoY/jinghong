"""FastAPI routes for LLM fallback routing, role routing, pricing, and usage/cost analytics."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from ..judge_client import is_judge_only_protocol
from ..llm_routing import (
    get_routing_config,
    get_usage_summary,
    get_usage_timeseries,
    list_custom_pricing,
    list_default_pricing,
    save_routing_config,
    upsert_custom_pricing,
)
from ._ctx import AppContext


class RouteTargetPayload(BaseModel):
    provider_id: str = ""
    model: str = ""
    label: str = ""


class LlmRoutingPayload(BaseModel):
    fallback_enabled: bool = False
    max_fallbacks: int = 2
    fallback_chain: list[RouteTargetPayload] = Field(default_factory=list)
    role_routes: dict[str, RouteTargetPayload | None] = Field(default_factory=dict)


class PricingEntryPayload(BaseModel):
    model_pattern: str = ""
    input_per_1m: float = 0.0
    output_per_1m: float = 0.0
    cached_input_per_1m: float = 0.0
    delete: bool = False


class PricingUpdatePayload(BaseModel):
    entries: list[PricingEntryPayload] = Field(default_factory=list)
    custom: list[PricingEntryPayload] | None = None
    delete_patterns: list[str] = Field(default_factory=list)
    replace_all: bool = False


def _summarize_providers_non_secret(providers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    summaries: list[dict[str, Any]] = []
    for item in providers or []:
        if not isinstance(item, dict):
            continue
        proto = str(item.get("protocol") or "").strip()
        if is_judge_only_protocol(proto):
            continue
        default_model = str(item.get("default_model") or item.get("model") or "").strip()
        raw_models = item.get("models")
        models: list[str] = []
        seen: set[str] = set()
        if isinstance(raw_models, (list, tuple)):
            for m in raw_models:
                ms = str(m or "").strip()
                if ms and ms not in seen:
                    seen.add(ms)
                    models.append(ms)
        if default_model and default_model not in seen:
            models.insert(0, default_model)
        summaries.append(
            {
                "id": str(item.get("id") or ""),
                "name": str(item.get("name") or ""),
                "protocol": proto,
                "model": default_model,
                "models": models,
                "is_default": bool(item.get("is_default", False)),
                "has_api_key": bool(item.get("has_api_key", False)),
            }
        )
    return summaries


def build_llm_analytics_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()
    store = ctx.store

    @router.get("/api/llm/routing")
    async def get_llm_routing() -> dict[str, Any]:
        def _load() -> tuple[dict[str, Any], list[dict[str, Any]]]:
            routing = get_routing_config(store)
            providers = _summarize_providers_non_secret(store.list_providers())
            return routing, providers

        routing, providers = await asyncio.to_thread(_load)
        return {"routing": routing, "providers": providers}

    @router.put("/api/llm/routing")
    async def update_llm_routing(payload: LlmRoutingPayload) -> dict[str, Any]:
        raw_cfg = payload.model_dump()
        try:
            saved = await asyncio.to_thread(save_routing_config, store, raw_cfg)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"routing": saved}

    @router.get("/api/llm/pricing")
    async def get_llm_pricing() -> dict[str, Any]:
        custom = await asyncio.to_thread(list_custom_pricing, store)
        return {"custom": custom, "defaults": list_default_pricing()}

    @router.put("/api/llm/pricing")
    async def update_llm_pricing(payload: PricingUpdatePayload) -> dict[str, Any]:
        raw_entries = (
            [e.model_dump() for e in payload.entries]
            if payload.entries
            else ([e.model_dump() for e in payload.custom] if payload.custom else [])
        )
        try:
            custom = await asyncio.to_thread(
                upsert_custom_pricing,
                store,
                raw_entries,
                delete_patterns=payload.delete_patterns,
                replace_all=payload.replace_all,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"custom": custom}

    @router.get("/api/llm/analytics/summary")
    async def get_llm_analytics_summary(
        days: int = Query(30, ge=1, le=365),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(get_usage_summary, store, days=days)

    @router.get("/api/llm/analytics/timeseries")
    async def get_llm_analytics_timeseries(
        days: int = Query(30, ge=1, le=365),
    ) -> dict[str, Any]:
        series = await asyncio.to_thread(get_usage_timeseries, store, days=days)
        return {"days": days, "series": series}

    return router
