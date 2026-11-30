"""Shared MCP streamable-HTTP transport — mounted as /mcp on every Open Agents gateway.
Implements the minimal JSON-RPC surface registries probe: initialize, tools/list, tools/call,
ping. Handlers are thin adapters over each product's own local HTTP endpoints (self-proxy),
so behaviour always matches the documented REST API.
"""
from __future__ import annotations

import asyncio
import json
import urllib.request
from typing import Any, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

PROTOCOL_VERSION = "2025-03-26"


def _proxy(base_url: str, path: str, token: str | None = None, payload: dict | None = None,
           timeout: int = 60) -> dict:
    """Call our own REST endpoint on localhost and return parsed JSON (raises on bad status)."""
    body = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(base_url.rstrip("/") + path, data=body, headers=headers)
    raw = urllib.request.urlopen(req, timeout=timeout).read()
    obj = json.loads(raw)
    if isinstance(obj, dict) and obj.get("ok") is False:
        raise ValueError(str(obj.get("error") or obj)[:200])
    return obj


def build_mcp_router(server_name: str, server_version: str, instructions: str,
                     base_port: int, tools: list[dict]) -> APIRouter:
    """tools: [{name, description, inputSchema, handler(input: dict) -> (text | dict)}].
    handler receives parsed 'arguments'; returns a str (plain text) or dict (json-serialised).
    """
    router = APIRouter()
    tool_index = {t["name"]: t for t in tools}

    def _rpc_result(id_, result=None, error=None):
        msg = {"jsonrpc": "2.0", "id": id_}
        if error is not None:
            msg["error"] = error
        else:
            msg["result"] = result
        return msg

    async def _handle_rpc(session_token: str | None, body: dict) -> dict | None:
        method = body.get("method", "")
        id_ = body.get("id")
        params = body.get("params") or {}

        if method == "initialize":
            return _rpc_result(id_, {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": server_name, "version": server_version},
                "instructions": instructions,
            })
        if method == "notifications/initialized" or method.startswith("notifications/"):
            return None  # notification: no response body
        if method == "ping":
            return _rpc_result(id_, {})
        if method == "tools/list":
            return _rpc_result(id_, {"tools": [
                {"name": t["name"], "description": t["description"],
                 "inputSchema": t.get("inputSchema",
                                      {"type": "object", "properties": {}})}
                for t in tools]})
        if method == "tools/call":
            name = params.get("name", "")
            tool = tool_index.get(name)
            if tool is None:
                return _rpc_result(id_, error={"code": -32602, "message": f"Unknown tool: {name}"})
            try:
                out = await asyncio.to_thread(tool["handler"], params.get("arguments") or {})
                if not isinstance(out, str):
                    out = json.dumps(out, indent=1, default=str)
                return _rpc_result(id_, {"content": [{"type": "text", "text": out}],
                                         "isError": False})
            except Exception as exc:  # tool errors are RESULTS in MCP, not rpc errors
                return _rpc_result(id_, {"content": [{"type": "text", "text": f"error: {exc}"}],
                                         "isError": True})
        if id_ is None:
            return None
        return _rpc_result(id_, error={"code": -32601, "message": f"Method not found: {method}"})

    def _base() -> str:
        return f"http://127.0.0.1:{base_port}"

    @router.post("/mcp")
    @router.post("/v1/mcp")
    async def mcp_post(request: Request):
        # Accept bearer (our REST key); registries probing unauthenticated list-tools may omit it.
        auth = request.headers.get("authorization", "")
        token = auth.split(None, 1)[1].strip() if auth.lower().startswith("bearer ") else None
        ctype = request.headers.get("content-type", "")
        accept = request.headers.get("accept", "")
        try:
            if "application/json" in ctype:
                body = await request.json()
            elif "application/json-rpc" in ctype:
                body = json.loads(await request.body())
            else:
                return JSONResponse(status_code=415, content={"error": "unsupported_media_type"})
        except Exception:
            return JSONResponse(status_code=400, content={"error": "invalid_json"})
        if isinstance(body, list):  # batch (legacy) — answer each
            outs = [r for r in (await _handle_rpc(token, b) for b in body) if r]
            return JSONResponse(outs)
        resp = await _handle_rpc(token, body)
        if resp is None:
            return Response(status_code=202)
        # Streamable HTTP clients send Accept: application/json, text/event-stream; plain JSON is legal.
        return JSONResponse(resp, headers={"Mcp-Session-Id": "oa-shared"} if "text/event-stream" in accept else None)

    @router.get("/mcp")
    @router.get("/v1/mcp")
    async def mcp_get():
        # Some validators GET first: identify the server without upgrading to SSE.
        return JSONResponse({
            "server": server_name, "version": server_version,
            "transport": "streamable-http", "endpoint": "/mcp",
            "protocol_version": PROTOCOL_VERSION,
            "tools": [t["name"] for t in tools],
            "manifest": f"{request_base(_base())}/.well-known/mcp-manifest.json",
        })

    return router


def request_base(base: str) -> str:
    return base
