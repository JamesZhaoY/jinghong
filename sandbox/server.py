"""Air-gapped Sandbox RPC Server (listens on container port 9500 over internal sandbox_net)."""

from __future__ import annotations

import hmac
import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from .camoufox_driver import CamoufoxManager
from .code_runner import run_python_script
from .path_guard import SANDBOX_ROOT, SandboxBoundaryError, resolve_sandbox_path
from .rea_client import ReaMcpClient

INTERNAL_TOKEN = os.environ.get("WORKBENCH_INTERNAL_TOKEN", "autowb-local-dev-token")

camoufox_mgr = CamoufoxManager()
rea_client = ReaMcpClient()


def verify_token(x_workbench_token: str = Header(default="")) -> None:
    if not x_workbench_token or not hmac.compare_digest(x_workbench_token, INTERNAL_TOKEN):
        raise HTTPException(status_code=401, detail="Unauthorized sandbox RPC call")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    for sub in ("workspace", "workspace/scripts", "artifacts"):
        (SANDBOX_ROOT / sub).mkdir(parents=True, exist_ok=True)
    yield
    await camoufox_mgr.close()
    await rea_client.stop()


app = FastAPI(title="Auto-workbench Air-Gapped Sandbox Runtime", lifespan=lifespan)


class BrowserStartRequest(BaseModel):
    proxy_url: str = ""
    geo_profile: dict[str, Any] = Field(default_factory=dict)
    capture_id: str = ""
    block_heavy_media: bool = False


class BrowserGotoRequest(BaseModel):
    url: str
    wait_until: str = "domcontentloaded"


class BrowserClickRequest(BaseModel):
    target: str


class BrowserTypeRequest(BaseModel):
    target: str
    text: str
    clear: bool = True
    sequential: bool = True
    press_enter: bool = False


class BrowserKeyRequest(BaseModel):
    key: str


class BrowserScrollRequest(BaseModel):
    delta_y: int = 500


class ReaCallRequest(BaseModel):
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ReaEnvBuildRequest(BaseModel):
    har_path: str
    output_dir: str


class FsWriteRequest(BaseModel):
    path: str
    content: str


class ExecPythonRequest(BaseModel):
    code: str = ""
    script_path: str = ""
    args: list[str] = Field(default_factory=list)
    proxy_url: str = ""
    timeout_sec: float = 60.0


@app.get("/health", dependencies=[Depends(verify_token)])
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "sandbox_root": str(SANDBOX_ROOT),
        "browser": camoufox_mgr.status(),
        "rea_evidence_count": len(rea_client.evidence_ledger),
    }


# --- Camoufox Browser Endpoints ---
@app.get("/browser/status", dependencies=[Depends(verify_token)])
async def browser_status() -> dict[str, Any]:
    return camoufox_mgr.status()


@app.post("/browser/start", dependencies=[Depends(verify_token)])
async def browser_start(req: BrowserStartRequest) -> dict[str, Any]:
    try:
        return await camoufox_mgr.start_or_reset_session(
            proxy_url=req.proxy_url,
            geo_profile=req.geo_profile,
            capture_id=req.capture_id,
            block_heavy_media=req.block_heavy_media,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/close", dependencies=[Depends(verify_token)])
async def browser_close() -> dict[str, Any]:
    await camoufox_mgr.close()
    return {"closed": True}


@app.post("/browser/goto", dependencies=[Depends(verify_token)])
async def browser_goto(req: BrowserGotoRequest) -> dict[str, Any]:
    try:
        return await camoufox_mgr.goto(req.url, wait_until=req.wait_until)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/back", dependencies=[Depends(verify_token)])
async def browser_back() -> dict[str, Any]:
    try:
        return await camoufox_mgr.go_back()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/forward", dependencies=[Depends(verify_token)])
async def browser_forward() -> dict[str, Any]:
    try:
        return await camoufox_mgr.go_forward()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/reload", dependencies=[Depends(verify_token)])
async def browser_reload() -> dict[str, Any]:
    try:
        return await camoufox_mgr.reload()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/browser/snapshot", dependencies=[Depends(verify_token)])
async def browser_snapshot() -> dict[str, Any]:
    try:
        return await camoufox_mgr.snapshot()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/click", dependencies=[Depends(verify_token)])
async def browser_click(req: BrowserClickRequest) -> dict[str, Any]:
    try:
        return await camoufox_mgr.click(req.target)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/type", dependencies=[Depends(verify_token)])
async def browser_type(req: BrowserTypeRequest) -> dict[str, Any]:
    try:
        return await camoufox_mgr.type_text(
            req.target,
            req.text,
            clear=req.clear,
            sequential=req.sequential,
            press_enter=req.press_enter,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/press", dependencies=[Depends(verify_token)])
async def browser_press(req: BrowserKeyRequest) -> dict[str, Any]:
    try:
        return await camoufox_mgr.press_key(req.key)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/scroll", dependencies=[Depends(verify_token)])
async def browser_scroll(req: BrowserScrollRequest) -> dict[str, Any]:
    try:
        return await camoufox_mgr.scroll(req.delta_y)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/screenshot", dependencies=[Depends(verify_token)])
async def browser_screenshot() -> dict[str, Any]:
    try:
        return await camoufox_mgr.screenshot()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/export-artifacts", dependencies=[Depends(verify_token)])
async def browser_export_artifacts() -> dict[str, Any]:
    try:
        return await camoufox_mgr.export_artifacts()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


# --- REA Reverse Engineering Endpoints ---
@app.get("/rea/tools", dependencies=[Depends(verify_token)])
async def rea_list_tools(keyword: str = "") -> dict[str, Any]:
    tools = await rea_client.list_tools(keyword=keyword)
    return {"count": len(tools), "tools": tools}


@app.get("/rea/schema/{tool_name}", dependencies=[Depends(verify_token)])
async def rea_tool_schema(tool_name: str) -> dict[str, Any]:
    try:
        return await rea_client.get_tool_schema(tool_name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/rea/ledger", dependencies=[Depends(verify_token)])
async def rea_ledger() -> dict[str, Any]:
    return {"ledger": list(reversed(rea_client.evidence_ledger))}


@app.post("/rea/call", dependencies=[Depends(verify_token)])
async def rea_call(req: ReaCallRequest) -> dict[str, Any]:
    try:
        return await rea_client.call_tool(req.tool_name, req.arguments)
    except SandboxBoundaryError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/rea/environment-build", dependencies=[Depends(verify_token)])
async def rea_env_build(req: ReaEnvBuildRequest) -> dict[str, Any]:
    try:
        return await rea_client.build_environment_from_har(req.har_path, req.output_dir)
    except SandboxBoundaryError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


# --- Sandbox Virtual Filesystem & Script Execution ---
@app.get("/fs/list", dependencies=[Depends(verify_token)])
async def fs_list(path: str = "") -> dict[str, Any]:
    try:
        target = resolve_sandbox_path(path or SANDBOX_ROOT)
    except SandboxBoundaryError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if not target.exists():
        raise HTTPException(status_code=404, detail=f"Path not found: {path}")
    if target.is_file():
        st = target.stat()
        return {
            "path": str(target),
            "is_dir": False,
            "entries": [{"name": target.name, "path": str(target), "is_dir": False, "size": st.st_size}],
        }
    entries = []
    for child in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
        try:
            st = child.stat()
            entries.append(
                {
                    "name": child.name,
                    "path": str(child),
                    "rel_path": str(child.relative_to(SANDBOX_ROOT)),
                    "is_dir": child.is_dir(),
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                }
            )
        except OSError:
            continue
    return {"path": str(target), "rel_path": str(target.relative_to(SANDBOX_ROOT)), "is_dir": True, "entries": entries}


@app.get("/fs/read", dependencies=[Depends(verify_token)])
async def fs_read(path: str, max_bytes: int = 131072) -> dict[str, Any]:
    try:
        target = resolve_sandbox_path(path, allow_root=False)
    except SandboxBoundaryError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if not target.is_file():
        raise HTTPException(status_code=404, detail=f"File not found: {path}")
    raw = target.read_bytes()
    truncated = len(raw) > max_bytes
    return {
        "path": str(target),
        "size": len(raw),
        "truncated": truncated,
        "content": raw[:max_bytes].decode("utf-8", errors="replace"),
    }


@app.post("/fs/write", dependencies=[Depends(verify_token)])
async def fs_write(req: FsWriteRequest) -> dict[str, Any]:
    try:
        # Resolve parent first in case target file does not exist yet
        raw_p = SANDBOX_ROOT / req.path.lstrip("/") if not req.path.startswith("/sandbox") else req.path
        parent = resolve_sandbox_path(os.path.dirname(str(raw_p)) or SANDBOX_ROOT)
        parent.mkdir(parents=True, exist_ok=True)
        target = resolve_sandbox_path(os.path.join(str(parent), os.path.basename(str(raw_p))), allow_root=False)
    except SandboxBoundaryError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    target.write_text(req.content, encoding="utf-8")
    return {"path": str(target), "bytes_written": len(req.content.encode("utf-8"))}


@app.post("/exec/python", dependencies=[Depends(verify_token)])
async def exec_python(req: ExecPythonRequest) -> dict[str, Any]:
    try:
        return await run_python_script(
            code=req.code,
            script_path=req.script_path,
            args=req.args,
            proxy_url=req.proxy_url,
            timeout_sec=req.timeout_sec,
        )
    except SandboxBoundaryError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
