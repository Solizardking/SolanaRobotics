"""Solana Robotics MCP server (Streamable HTTP, JSON-RPC 2.0) at /mcp.

POST /mcp   JSON-RPC: initialize, ping, tools/list, tools/call,
            resources/list, resources/read, prompts/list, prompts/get.
GET  /mcp   browsers get the interactive tool cards; other clients get the
            server card JSON. Same card at /.well-known/mcp/server-card.json.

Every tool is read-only or simulated. Nothing here moves funds or actuates a
robot. Paid work goes through /api/pay (x402) and is only described here.
"""
from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from . import pay

router = APIRouter(tags=["mcp"])
PROTOCOL = "2025-06-18"
SUPPORTED = {"2025-06-18", "2025-03-26", "2024-11-05"}
SERVER = {"name": "solana-robotics", "title": "Solana Robotics", "version": "0.1.0"}
SITE = Path(__file__).resolve().parent.parent / "mcp_site" / "index.html"

HARDWARE = [
    {"id": "hardware_wallet", "what": "On-device wallet. Refuses to export the secret and signs only after a physical confirm."},
    {"id": "lcd_status", "what": "Drives the 240x240 round surface through home, review, expired and cancelled."},
    {"id": "robotics_gate", "what": "Applies servo:15 only for a matching Solana confirmation."},
    {"id": "solana_os_check", "what": "Checks the Solana OS 0.4.4 bundle against SHA256SUMS."},
    {"id": "portfolio_preview", "what": "Fixed SOL/USDC quote preview. 10000000 lamports, minimum out 980000."},
]


def _obj(props: dict[str, Any] | None = None, required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": props or {}, "required": required or [], "additionalProperties": False}


JOB_ENUM = {"type": "string", "enum": list(pay.JOBS), "description": "Robot job id"}
TOOLS: list[dict[str, Any]] = [
    {"name": "list_robot_jobs", "title": "List robot jobs",
     "description": "Jobs the robots sell, with USDC prices (6 decimals).",
     "inputSchema": _obj(), "annotations": {"readOnlyHint": True}},
    {"name": "get_payment_requirements", "title": "Get x402 payment requirements",
     "description": "What a buyer must pay for a job: scheme, network, asset, amount. Does not pay.",
     "inputSchema": _obj({"job": JOB_ENUM}, ["job"]), "annotations": {"readOnlyHint": True}},
    {"name": "run_simulated_job", "title": "Run a job in simulation",
     "description": "Runs a job with a simulated payment on the chosen rail. No funds move; no motion.",
     "inputSchema": _obj({"job": JOB_ENUM, "rail": {"type": "string", "enum": ["x402", "ap2", "mpp"]}}, ["job"]),
     "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}},
    {"name": "get_earnings", "title": "Robot earnings ledger",
     "description": "Earnings per robot and recent ledger entries.",
     "inputSchema": _obj(), "annotations": {"readOnlyHint": True}},
    {"name": "robot_telemetry", "title": "Simulated joint telemetry",
     "description": "One sample of illustrative CLAWD ASV-1 telemetry. Concept data, not live hardware.",
     "inputSchema": _obj(), "annotations": {"readOnlyHint": True}},
    {"name": "list_hardware", "title": "Hardware kit programs",
     "description": "Host programs in the Solana Hardware Kit and what each does.",
     "inputSchema": _obj(), "annotations": {"readOnlyHint": True}},
]

RESOURCES = [
    {"uri": "robotics://rails", "name": "Payment rails", "mimeType": "application/json",
     "description": "x402, x402.wtf, AP2 and MPP status."},
    {"uri": "robotics://design", "name": "Design tokens", "mimeType": "application/json",
     "description": "Solana Robotics palette."},
]
PROMPTS = [{"name": "hire_a_robot", "description": "Plan and price a robot job, then pay over x402.",
            "arguments": [{"name": "task", "description": "What you need done", "required": True}]}]


def _telemetry() -> dict[str, Any]:
    t = time.time()
    return {"robot": "CLAWD-ASV-1", "mode": "simulation", "physical_motion": "disabled",
            "battery_pct": round(94 - (t % 600) / 600, 2), "load_pct": round(32 + 6 * math.sin(t / 3), 1),
            "joints_deg": {f"j{i}": round(30 * math.sin(t / 2 + i), 1) for i in range(1, 7)},
            "note": "Concept telemetry, not live hardware data."}


def _call(name: str, a: dict[str, Any]) -> Any:
    if name == "list_robot_jobs":
        return pay.jobs()
    if name == "get_payment_requirements":
        job = a.get("job")
        if job not in pay.JOBS:
            raise ValueError("unknown job")
        if not pay._cfg()["pay_to"]:
            raise ValueError("pay_to_not_configured")
        return pay._requirement(job, f"/api/pay/jobs/{job}/run")
    if name == "run_simulated_job":
        r = pay.demo_run({"job": a.get("job"), "rail": a.get("rail", "x402")})
        body = json.loads(r.body)
        if r.status_code != 200:
            raise ValueError(body.get("error", "failed"))
        return body
    if name == "get_earnings":
        return pay.ledger()
    if name == "robot_telemetry":
        return _telemetry()
    if name == "list_hardware":
        return {"programs": HARDWARE}
    raise KeyError(name)


def _handle(msg: dict[str, Any]) -> dict[str, Any] | None:
    mid, method, p = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:  # notification
        return None

    def ok(result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def err(code: int, text: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": text}}

    if method == "initialize":
        v = p.get("protocolVersion")
        return ok({"protocolVersion": v if v in SUPPORTED else PROTOCOL,
                   "capabilities": {"tools": {"listChanged": False}, "resources": {}, "prompts": {}},
                   "serverInfo": SERVER,
                   "instructions": "Robots sell jobs priced in USDC over x402. All tools are simulated or read-only."})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        try:
            data = _call(str(p.get("name")), p.get("arguments") or {})
        except KeyError:
            return err(-32602, f"Unknown tool: {p.get('name')}")
        except ValueError as e:
            return ok({"isError": True, "content": [{"type": "text", "text": str(e)}]})
        return ok({"content": [{"type": "text", "text": json.dumps(data, indent=2)}], "structuredContent": data})
    if method == "resources/list":
        return ok({"resources": RESOURCES})
    if method == "resources/read":
        uri = p.get("uri")
        if uri == "robotics://rails":
            data = pay.status()
        elif uri == "robotics://design":
            data = {"purple": "#9945FF", "green": "#14F195", "carbon": "#090909",
                    "graphite": "#12151B", "silver": "#DBDBDB", "white": "#F5F7FA"}
        else:
            return err(-32602, "Unknown resource")
        return ok({"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(data)}]})
    if method == "prompts/list":
        return ok({"prompts": PROMPTS})
    if method == "prompts/get" and p.get("name") == "hire_a_robot":
        task = (p.get("arguments") or {}).get("task", "")
        return ok({"messages": [{"role": "user", "content": {"type": "text", "text":
                   f"I need this done by a robot: {task}\nUse list_robot_jobs, pick the closest job, "
                   "call get_payment_requirements, then run_simulated_job and report the receipt."}}]})
    return err(-32601, f"Method not found: {method}")


def _card() -> dict[str, Any]:
    return {"serverInfo": SERVER, "protocolVersion": PROTOCOL, "transport": {"type": "streamable-http", "endpoint": "/mcp"},
            "capabilities": {"tools": True, "resources": True, "prompts": True},
            "tools": [{"name": t["name"], "title": t["title"], "description": t["description"]} for t in TOOLS]}


@router.post("/mcp")
async def mcp_post(request: Request) -> Response:
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, status_code=400)
    if isinstance(body, list):
        out = [r for r in (_handle(m) for m in body if isinstance(m, dict)) if r]
        return JSONResponse(out) if out else Response(status_code=202)
    if not isinstance(body, dict):
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}, status_code=400)
    res = _handle(body)
    return JSONResponse(res) if res else Response(status_code=202)


@router.get("/mcp")
def mcp_get(request: Request) -> Response:
    if "text/html" in request.headers.get("accept", "") and SITE.is_file():
        return FileResponse(SITE)
    return JSONResponse(_card())


@router.get("/.well-known/mcp/server-card.json")
def server_card() -> JSONResponse:
    return JSONResponse(_card())


@router.get("/mcp/brand.css")
def mcp_brand_css() -> Response:
    f = SITE.parent / "brand.css"
    return FileResponse(f, media_type="text/css") if f.is_file() else Response(status_code=404)
