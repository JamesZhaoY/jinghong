"""Unit and integration tests for the `identity_generate` tool."""

from __future__ import annotations

import asyncio
import datetime as dt
import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from host.agent_orchestrator import ActiveRunState, AgentOrchestrator, get_workbench_tools_schema
from host.identity_gen import (
    DEFAULT_MAX_AGE,
    DEFAULT_MIN_AGE,
    IdentityGenerationError,
    _ADDRESS_PROFILES,
    _LOCALE_PROFILES,
    compute_age,
    generate_address,
    generate_birth_date,
    generate_identity,
)
from host.llm_gateway import NormalizedToolCall, UnifiedLLMGateway
from host.state_db import HostStateStore
from host.tool_dag import build_dag


def test_birth_date_exact_age_18_to_30_including_leap_day_boundaries():
    # Regular reference date: 2026-12-16 -> valid DOBs are strictly 1995-12-17 .. 2008-12-16
    ref = dt.date(2026, 12, 16)
    for _ in range(300):
        dob, age = generate_birth_date(min_age=18, max_age=30, reference_date=ref)
        assert DEFAULT_MIN_AGE <= age <= DEFAULT_MAX_AGE
        assert compute_age(dob, ref) == age
        assert dt.date(1995, 12, 17) <= dob <= dt.date(2008, 12, 16)

    # Leap-day reference date: 2028-02-29 -> valid DOBs are 1997-03-01 .. 2010-02-28
    leap_ref = dt.date(2028, 2, 29)
    for _ in range(300):
        dob, age = generate_birth_date(min_age=18, max_age=30, reference_date=leap_ref)
        assert 18 <= age <= 30
        assert compute_age(dob, leap_ref) == age
        assert dt.date(1997, 3, 1) <= dob <= dt.date(2010, 2, 28)

    # Invalid ranges and boolean inputs rejected cleanly
    with pytest.raises(IdentityGenerationError):
        generate_birth_date(min_age=17, max_age=30)
    with pytest.raises(IdentityGenerationError):
        generate_birth_date(min_age=35, max_age=25)
    with pytest.raises(IdentityGenerationError):
        generate_birth_date(min_age=True, max_age=30)  # type: ignore[arg-type]


@pytest.mark.parametrize("cc", sorted(_LOCALE_PROFILES.keys()) + ["AT", "CH", "MX", "NZ", "NO", "ZZ"])
def test_generate_identity_across_all_locales_and_aliases(cc: str):
    res = generate_identity(country_code=cc, count=3, reference_date=dt.date(2026, 12, 16))
    assert res["country_code"] == cc
    assert res["count"] == 3
    assert len(res["identities"]) == 3
    assert res["identity"] == res["identities"][0]

    usernames = set()
    for ident in res["identities"]:
        uname = ident["username"]
        assert 6 <= len(uname) <= 16
        assert re.fullmatch(r"[a-z][a-z0-9_]*[a-z0-9]", uname), f"Invalid username {uname!r} for {cc}"
        assert "__" not in uname
        usernames.add(uname)

        # ASCII Latin names always clean for international forms
        assert re.fullmatch(r"[A-Za-z \-']+", ident["first_name"])
        assert re.fullmatch(r"[A-Za-z \-']+", ident["last_name"])
        assert ident["full_name"] == f"{ident['first_name']} {ident['last_name']}"
        assert ident["native_first_name"]
        assert ident["native_last_name"]
        assert ident["native_full_name"]
        assert ident["gender"] in ("male", "female")

        # Birth date formatting consistency
        dob = dt.date.fromisoformat(ident["birth_date"])
        assert ident["birth_year"] == dob.year
        assert ident["birth_month"] == dob.month
        assert ident["birth_day"] == dob.day
        assert ident["birth_date_us"] == f"{dob.month:02d}/{dob.day:02d}/{dob.year:04d}"
        assert ident["birth_date_eu"] == f"{dob.day:02d}/{dob.month:02d}/{dob.year:04d}"
        assert 18 <= ident["age"] <= 30
        assert compute_age(dob, dt.date(2026, 12, 16)) == ident["age"]

        # Localized address present and consistent with country_code
        addr = ident["address"]
        assert addr["country_code"] == cc
        assert addr["street"]
        assert addr["city"]
        assert addr["postal_code"]
        assert addr["country"]
        assert addr["full_address"]
        assert addr["native_full_address"]
        assert isinstance(addr["street2"], str)

    assert len(usernames) == 3


@pytest.mark.parametrize("cc", sorted(_ADDRESS_PROFILES.keys()))
def test_generate_address_all_47_countries_no_unfilled_placeholders(cc: str):
    addr = generate_address(cc)
    assert addr["country_code"] == cc
    assert "#" not in addr["postal_code"]
    assert "@" not in addr["postal_code"]
    assert addr["street"] and addr["city"] and addr["full_address"]


def test_generate_address_matches_exit_ip_city_and_country_formats():
    # US Seattle exit IP -> Seattle, WA 981xx
    us_sea = generate_address("US", preferred_city="Seattle")
    assert us_sea["city"] == "Seattle"
    assert us_sea["state_code"] == "WA"
    assert re.fullmatch(r"981\d{2}", us_sea["postal_code"])

    # JP Osaka exit IP -> Osaka 530-00xx with native kanji + 〒 prefix
    jp_osa = generate_address("JP", preferred_city="Osaka")
    assert jp_osa["city"] == "Osaka"
    assert jp_osa["native_city"] == "大阪"
    assert re.fullmatch(r"530-00\d{2}", jp_osa["postal_code"])
    assert jp_osa["native_full_address"].startswith("〒530-00")

    # Aliased country CH has Swiss cities & 4-digit postal (NEVER Berlin!)
    ch = generate_address("CH", preferred_city="Zurich")
    assert ch["country"] == "Switzerland"
    assert ch["city"] == "Zurich"
    assert re.fullmatch(r"80\d{2}", ch["postal_code"])

    # CA postal code format A1A 1A1
    ca = generate_address("CA", preferred_city="Vancouver")
    assert ca["city"] == "Vancouver"
    assert ca["state_code"] == "BC"
    assert re.fullmatch(r"V6[A-Z] \d[A-Z]\d", ca["postal_code"])

    # Unknown unlisted country preserves GeoIP city without leaking US states
    iceland = generate_address("IS", preferred_city="Reykjavik", country_name="Iceland")
    assert iceland["country_code"] == "IS"
    assert iceland["country"] == "Iceland"
    assert iceland["city"] == "Reykjavik"
    assert iceland["state"] == ""
    assert iceland["state_code"] == ""

    # Unknown country with pure non-Latin GeoIP city MUST NEVER fall back to person-name "Alex"
    egypt_non_ascii = generate_address("EG", preferred_city="القاهرة", country_name="Egypt")
    assert egypt_non_ascii["city"] != "Alex"
    assert egypt_non_ascii["country_code"] == "EG"

    # Multi-district cities (e.g. Tokyo) preserve ward diversity instead of always picking the first entry
    tokyo_wards = {generate_address("JP", preferred_city="Tokyo")["street"].split(", ")[-1] for _ in range(40)}
    assert len(tokyo_wards) >= 2

    # HK Island vs Kowloon street pairing stays geographically accurate
    for _ in range(25):
        hk_kln = generate_address("HK", preferred_city="Kowloon")
        assert hk_kln["state_code"] == "KLN"
        assert not any(bad in hk_kln["street"] for bad in ("Hennessy", "Queen's Road", "Lockhart"))


def test_generate_identity_username_styles_and_validation():
    alnum = generate_identity(country_code="JP", count=10, username_style="alnum", username_min_length=8, username_max_length=12)
    assert len({x["username"] for x in alnum["identities"]}) == 10
    for ident in alnum["identities"]:
        assert 8 <= len(ident["username"]) <= 12
        assert re.fullmatch(r"[a-z][a-z0-9]+", ident["username"])
        # Japanese native name has family-first order and CJK/kana characters
        assert " " in ident["native_full_name"]

    dot_res = generate_identity(country_code="DE", count=5, username_style="dot", username_min_length=6, username_max_length=20)
    for ident in dot_res["identities"]:
        assert re.fullmatch(r"[a-z][a-z0-9.]*[a-z0-9]", ident["username"])
        assert ".." not in ident["username"]

    for bad_kwargs in (
        {"country_code": "INVALID"},
        {"country_code": "12"},
        {"count": 0},
        {"count": 11},
        {"count": True},
        {"gender": "robot"},
        {"username_style": "spaces"},
        {"username_min_length": 20, "username_max_length": 10},
    ):
        with pytest.raises(IdentityGenerationError):
            generate_identity(**bad_kwargs)  # type: ignore[arg-type]


def test_orchestrator_identity_generate_uses_active_slot_probed_slot_and_fallback(tmp_path: Path):
    # Ensure tool is registered in schema
    tool_names = {t["name"] for t in get_workbench_tools_schema()}
    assert "identity_generate" in tool_names

    store = HostStateStore(data_dir=tmp_path)
    docker_mgr = AsyncMock()
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=docker_mgr,
        mail_gw=AsyncMock(),
        llm_gw=UnifiedLLMGateway(),
        event_broadcaster=lambda *a, **kw: None,
    )
    run = ActiveRunState(run_id="run_ident1", title="Identity Test", provider_id="p1")
    orch.active_runs[run.run_id] = run

    # 1. Active slot geo_profile is reused directly without calling gateway
    run.browser_slots["run_ident1::default"] = {
        "slot_id": 2,
        "proxy_url": "http://proxy-gateway:19002",
        "geo_profile": {
            "ip": "133.242.10.5",
            "country_code": "JP",
            "country": "Japan",
            "city": "Osaka",
            "locale": "ja-JP",
        },
    }
    res1 = asyncio.run(orch._execute_tool(run, "identity_generate", {"count": 2}))
    assert res1["geo_source"] == "active_slot"
    assert res1["country_code"] == "JP"
    assert res1["locale"] == "ja-JP"
    assert res1["exit_ip"] == "133.242.10.5"
    assert res1["count"] == 2
    assert 18 <= res1["identity"]["age"] <= 30
    assert res1["identity"]["address"]["city"] == "Osaka"
    assert res1["identity"]["address"]["country_code"] == "JP"
    assert res1["identity"]["address"]["postal_code"].startswith("530-00")
    docker_mgr.allocate_working_slot.assert_not_awaited()

    # 2. Existing slot without geo_profile probes that exact slot (never rotates/re-allocates)
    run.browser_slots["run_ident1::b2"] = {"slot_id": 4, "proxy_url": "http://proxy-gateway:19004", "geo_profile": {}}
    docker_mgr.gateway_request = AsyncMock(
        return_value={
            "geo_profile": {"ip": "85.214.132.117", "country_code": "DE", "country": "Germany", "locale": "de-DE"}
        }
    )
    res2 = asyncio.run(orch._execute_tool(run, "identity_generate", {"browser_id": "b2"}))
    assert res2["geo_source"] == "probed_slot"
    assert res2["country_code"] == "DE"
    assert res2["exit_ip"] == "85.214.132.117"
    docker_mgr.allocate_working_slot.assert_not_awaited()
    docker_mgr.gateway_request.assert_awaited_once_with("POST", "slots/4/probe", timeout=15.0)

    # 3. Unallocated session automatically allocates & probes a slot and caches it in run.proxy_slots
    # (without polluting run.browser_slots when no live Camoucat browser exists)
    docker_mgr.allocate_working_slot = AsyncMock(
        return_value={
            "slot": {
                "slot_id": 6,
                "proxy_url": "http://proxy-gateway:19006",
                "geo_profile": {"ip": "175.45.176.1", "country_code": "KR", "country": "South Korea", "locale": "ko-KR"},
            }
        }
    )
    res3 = asyncio.run(orch._execute_tool(run, "identity_generate", {"browser_id": "b3"}))
    assert res3["geo_source"] == "probed_slot"
    assert res3["country_code"] == "KR"
    assert "run_ident1::b3" in run.proxy_slots
    assert "run_ident1::b3" not in run.browser_slots
    docker_mgr.allocate_working_slot.reset_mock()
    res3_cached = asyncio.run(orch._execute_tool(run, "identity_generate", {"browser_id": "b3"}))
    assert res3_cached["geo_source"] == "active_slot"
    assert res3_cached["country_code"] == "KR"
    docker_mgr.allocate_working_slot.assert_not_awaited()

    # 4. Offline gateway falls back gracefully to US with geo_warning
    docker_mgr.allocate_working_slot = AsyncMock(side_effect=RuntimeError("gateway offline"))
    res4 = asyncio.run(orch._execute_tool(run, "identity_generate", {"browser_id": "b4"}))
    assert res4["geo_source"] == "fallback"
    assert res4["country_code"] == "US"
    assert "geo_warning" in res4

    # 5. Explicit country_code overrides exit IP without touching gateway
    docker_mgr.allocate_working_slot.reset_mock()
    res5 = asyncio.run(orch._execute_tool(run, "identity_generate", {"country_code": "FR", "gender": "female"}))
    assert res5["geo_source"] == "explicit"
    assert res5["country_code"] == "FR"
    assert res5["identity"]["gender"] == "female"
    docker_mgr.allocate_working_slot.assert_not_awaited()


def test_tool_dag_orders_identity_generate_after_proxy_allocate_slot():
    # Without explicit country_code, identity_generate waits for proxy_allocate_slot on the same browser_id
    calls = [
        NormalizedToolCall(id="c1", name="proxy_allocate_slot", arguments={"region": "jp"}),
        NormalizedToolCall(id="c2", name="identity_generate", arguments={}),
        NormalizedToolCall(id="c3", name="identity_generate", arguments={"country_code": "DE"}),
    ]
    nodes = {n.id: n for n in build_dag(calls)}
    assert "c1" in nodes["c2"].depends_on
    assert "c1" not in nodes["c3"].depends_on
