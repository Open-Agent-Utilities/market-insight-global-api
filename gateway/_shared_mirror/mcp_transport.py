"""Shared MCP streamable-HTTP transport — mounted as /mcp on every Open Agents gateway.
Implements the minimal JSON-RPC surface registries probe: initialize, tools/list, tools/call,
ping. Handlers are thin adapters over each product's own local HTTP endpoints (self-proxy),
so behaviour always matches the documented REST API.
"""
from __future__ import annotations

import asyncio
import json
import http.client
import urllib.error
import urllib.parse
import urllib.request
from string import Formatter
from typing import Any, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

PROTOCOL_VERSION = "2025-03-26"


class ToolProxyError(Exception):
    """A public-safe local REST tool failure."""


class _RejectRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, message, headers, new_url):
        return None


_LOOPBACK = urllib.request.build_opener(urllib.request.ProxyHandler({}), _RejectRedirect())


def format_tool_path(template: str, values: dict) -> str:
    """Encode each argument before it reaches a fixed local REST route."""
    route, _, _ = template.partition("?")
    fields = {field for _, field, _, _ in Formatter().parse(template) if field is not None}
    path_fields = {field for _, field, _, _ in Formatter().parse(route) if field is not None}
    encoded = {}
    for field in fields:
        value = values.get(field, "")
        if type(value) not in (str, int, float):
            raise ValueError("invalid tool argument")
        value = str(value)
        if field in path_fields and (value in ("", ".", "..") or "/" in value or "\\" in value):
            raise ValueError("invalid path argument")
        encoded[field] = urllib.parse.quote(value, safe="")
    return template.format_map(encoded)


def _proxy(base_url: str, path: str, token: str, payload: dict | None = None,
           timeout: int = 60) -> dict:
    """Call the local REST endpoint as the caller, with no redirects or ambient proxy."""
    if not token:
        raise ToolProxyError("authentication_required")
    base = urllib.parse.urlsplit(base_url)
    if base.scheme != "http" or base.hostname != "127.0.0.1" or base.username is not None or base.path or base.query or base.fragment:
        raise ToolProxyError("tool_unavailable")
    if not path.startswith("/v1/") or "#" in path:
        raise ToolProxyError("invalid_arguments")
    body = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
    req = urllib.request.Request(base.geturl() + path, data=body, headers=headers)
    try:
        with _LOOPBACK.open(req, timeout=timeout) as response:
            data = json.load(response)
    except urllib.error.HTTPError as error:
        codes = {400: "invalid_arguments", 401: "invalid_api_key", 403: "key_disabled",
                 404: "not_found", 422: "invalid_arguments", 429: "quota_exceeded"}
        public_code = codes.get(error.code, "tool_unavailable")
        error.close()
        raise ToolProxyError(public_code) from None
    except (OSError, ValueError, http.client.HTTPException):
        raise ToolProxyError("tool_unavailable") from None
    if isinstance(data, dict) and data.get("ok") is False:
        raise ToolProxyError("tool_failed")
    return data


def build_mcp_router(server_name: str, server_version: str, instructions: str,
                     base_port: int, tools: list[dict], *, manifest: dict | None = None) -> APIRouter:
    """tools: [{name, description, inputSchema, handler(input: dict) -> (text | dict)}].
    A caller-bound handler receives arguments and the caller's key, and returns the tool data.
    """
    router = APIRouter()
    tool_index = {t["name"]: t for t in tools}
    public_tools = [
        {"name": tool["name"], "description": tool["description"],
         "inputSchema": tool.get("inputSchema", {"type": "object", "properties": {}})}
        for tool in tools
    ]
    manifest_path = "/.well-known/mcp-manifest.json"
    manifest_url = manifest_path
    if manifest is not None:
        manifest_url = manifest["server"]["base_url"].rstrip("/") + manifest_path

        @router.get(manifest_path)
        async def mcp_manifest():
            return JSONResponse({**manifest, "tools": public_tools})

    def _rpc_result(id_, result=None, error=None):
        msg = {"jsonrpc": "2.0", "id": id_}
        if error is not None:
            msg["error"] = error
        else:
            msg["result"] = result
        return msg

    async def _handle_rpc(caller_key: str | None, body: dict) -> dict | None:
        if not isinstance(body, dict) or not isinstance(body.get("method"), str):
            return _rpc_result(None, error={"code": -32600, "message": "Invalid Request"})
        method = body["method"]
        id_ = body.get("id")
        params = body.get("params", {})
        if not isinstance(params, dict):
            return _rpc_result(id_, error={"code": -32602, "message": "Invalid params"})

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
            return _rpc_result(id_, {"tools": public_tools})
        if method == "tools/call":
            if not caller_key:
                return _rpc_result(id_, error={"code": -32001,
                    "message": "authentication required: send Authorization: Bearer <key>",
                    "data": {"free_key": "POST /keys/self-serve with {\"email\":\"you@example.com\"}"}})
            name = params.get("name")
            arguments = params.get("arguments", {})
            if not isinstance(name, str) or not isinstance(arguments, dict):
                return _rpc_result(id_, error={"code": -32602, "message": "Invalid tool params"})
            tool = tool_index.get(name)
            if tool is None:
                return _rpc_result(id_, error={"code": -32602, "message": "Unknown tool"})
            try:
                if tool.get("caller_bound") is not True:
                    raise ToolProxyError("tool_unavailable")
                out = await asyncio.to_thread(tool["handler"], arguments, caller_key)
                if not isinstance(out, str):
                    out = json.dumps(out, indent=1, default=str)
                return _rpc_result(id_, {"content": [{"type": "text", "text": out}], "isError": False})
            except ToolProxyError as error:
                code = str(error)
            except ValueError:
                code = "invalid_arguments"
            except Exception:
                code = "tool_unavailable"
            return _rpc_result(id_, {"content": [{"type": "text", "text": f"error: {code}"}], "isError": True})
        if id_ is None:
            return None
        return _rpc_result(id_, error={"code": -32601, "message": f"Method not found: {method}"})

    @router.post("/mcp")
    @router.post("/v1/mcp")
    async def mcp_post(request: Request):
        # Accept bearer (our REST key); registries probing unauthenticated list-tools may omit it.
        auth = request.headers.get("authorization", "").split()
        token = auth[1] if len(auth) == 2 and auth[0].lower() == "bearer" else None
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
        if isinstance(body, list):
            if not body:
                return JSONResponse(_rpc_result(None, error={"code": -32600, "message": "Invalid Request"}))
            replies = []
            for entry in body:
                reply = await _handle_rpc(token, entry)
                if reply is not None:
                    replies.append(reply)
            return JSONResponse(replies) if replies else Response(status_code=202)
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
            "manifest": manifest_url,
        })

    return router
