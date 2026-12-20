"""Shared MCP streamable-HTTP transport mounted as /mcp on every Open Agents gateway.
Supports zero-config anonymous read-only trial calls (15/IP/day) alongside authenticated Bearer keys,
auto-synced manifest pricing tiers, and strict MCP outputSchema preservation.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from math import isfinite
import http.client
import urllib.error
import urllib.parse
import urllib.request
from string import Formatter
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response

import anon_mcp_trial
from gateway_guard import bounded_body
from mcp_transport import ToolProxyError
import paid_catalog

LEGACY_PROTOCOL_VERSION = "2025-03-26"
PROTOCOL_VERSION = "2025-11-25"
SUPPORTED_PROTOCOL_VERSIONS = (LEGACY_PROTOCOL_VERSION, "2025-06-18", PROTOCOL_VERSION)
MAX_REQUEST_BYTES = 2 * 1024 * 1024
MAX_REPLY_BYTES = 2 * 1024 * 1024
MAX_BATCH_ENTRIES = 12
MAX_BATCH_ITEM_BYTES = 128 * 1024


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
           timeout: int = 60, *, capture_errors=False, internal_mcp_tag=None) -> dict:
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
    if internal_mcp_tag is not None:
        headers["X-MIG-Internal-MCP"] = internal_mcp_tag
    req = urllib.request.Request(base.geturl() + path, data=body, headers=headers)
    try:
        with _LOOPBACK.open(req, timeout=timeout) as response:
            raw = response.read(MAX_REPLY_BYTES + 1)
            if len(raw) > MAX_REPLY_BYTES:
                raise ToolProxyError("response_too_large")
            data = json.loads(raw)
    except urllib.error.HTTPError as error:
        codes = {400: "invalid_arguments", 401: "invalid_api_key", 403: "key_disabled",
                 404: "not_found", 422: "invalid_arguments", 429: "quota_exceeded"}
        public_code = codes.get(error.code, "tool_unavailable")
        details = None
        with error:
            if error.code == 403:
                try:
                    detail = json.loads(error.read(4096)).get("detail")
                    if isinstance(detail, dict) and detail.get("error") == "plan_required":
                        public_code = "plan_required"
                        details = {name: detail[name] for name in ("error", "required_plan", "message", "upgrade")
                                   if name in detail}
                except (AttributeError, KeyError, OSError, ValueError):
                    pass
            elif error.code == 429:
                try:
                    detail = json.loads(error.read(4096)).get("detail")
                    if internal_mcp_tag is not None:
                        if (isinstance(detail, dict) and detail.get("error") == "quota_exceeded"
                                and detail.get("reason") == "monthly_exhausted"):
                            details = {name: detail[name] for name in (
                                "error", "reason", "message", "used", "quota", "upgrade_options",
                                "pricing_url", "resets_at_utc", "retry_after_seconds", "contact",
                            ) if name in detail}
                    elif isinstance(detail, dict) and detail.get("error") == "quota_exceeded":
                        details = {name: detail[name] for name in ("error", "upgrade", "upgrade_options")
                                   if name in detail}
                except (AttributeError, OSError, ValueError):
                    pass
            elif capture_errors and error.code in (413, 422, 503):
                try:
                    detail = json.loads(error.read(4096)).get("detail")
                    if error.code == 422 and path == "/v1/depegs/watches/schedule" and isinstance(detail, dict) and detail.get("error") == "schedule_unsupported":
                        public_code = "schedule_unsupported"
                        details = {"error": public_code, "symbols": ["USDC", "USDT"], "threshold_pct": 0.5,
                                   "next_action": "use_manual_evaluation_or_register_eligible_watch"}
                    elif error.code == 503 and path == "/v1/depegs/watches/schedule" and isinstance(detail, dict) and detail.get("error") == "schedule_unavailable":
                        public_code = "schedule_unavailable"
                        details = {"error": public_code, "next_action": "use_manual_evaluation"}
                    elif (error.code == 413 and isinstance(detail, dict) and detail.get("error") == "capture_too_large"
                            and type(detail.get("received_bytes")) is int
                            and type(detail.get("limit_bytes")) is int
                            and 0 < detail["limit_bytes"] < detail["received_bytes"]):
                        public_code = "capture_too_large"
                        details = {"error": public_code, "received_bytes": detail["received_bytes"],
                                   "limit_bytes": detail["limit_bytes"],
                                   "retry": "Retry with a complete HTML capture within the byte limit."}
                    elif (error.code == 413 and isinstance(detail, dict) and detail.get("error") == "capture_request_too_large"
                          and type(detail.get("limit_bytes")) is int and detail["limit_bytes"] > 0):
                        public_code = "capture_request_too_large"
                        details = {"error": public_code, "limit_bytes": detail["limit_bytes"],
                                   "retry": "Retry with a smaller JSON request."}
                except (AttributeError, OSError, ValueError):
                    pass
        raise ToolProxyError(public_code, details) from None
    except (OSError, ValueError, http.client.HTTPException):
        raise ToolProxyError("tool_unavailable") from None
    if isinstance(data, dict) and data.get("ok") is False:
        raise ToolProxyError("tool_failed")
    return data


def email_signup_help(docs_url: str) -> dict[str, str]:
    return {
        "free_key": (
            '1. POST /keys/self-serve with {"email":"you@example.com"} to request a verification code. '
            '2. POST /keys/self-serve/confirm with {"challenge_id":"<challenge_id>","code":"<emailed_code>"}. '
            'Use data.challenge_id from step 1 and the code from your email. '
            'Send the returned data.api_key in Authorization: Bearer <key>.'
        ),
        "free_key_docs": docs_url,
    }


def build_mcp_router(server_name: str, server_version: str, instructions: str,
                     base_port: int, tools: list[dict], *, manifest: dict | None = None,
                     signup_help: dict[str, str], lookup_key: Callable,
                     portfolio_stats=None) -> APIRouter:
    router = APIRouter()
    tool_index = {t["name"]: t for t in tools}
    product = getattr(portfolio_stats, "product", None)
    db_path = getattr(portfolio_stats, "path", None)
    documented_tools = {entry["name"]: entry for entry in manifest.get("tools", [])} if manifest else {}
    public_tools = []
    output_schemas = set()
    for tool in tools:
        documented = documented_tools.get(tool["name"], {})
        public = {
            "name": tool["name"],
            "description": tool["description"],
            "inputSchema": documented.get("inputSchema", tool.get("inputSchema", {"type": "object"})),
        }
        for field in ("title", "annotations", "outputSchema"):
            if field in documented:
                public[field] = documented[field]
        if "outputSchema" in public:
            output_schemas.add(tool["name"])
        public_tools.append(public)
    legacy_tools = [
        {key: value for key, value in tool.items() if key != "outputSchema"}
        for tool in public_tools
    ]
    manifest_path = "/.well-known/mcp-manifest.json"
    manifest_url = manifest_path
    if manifest is not None:
        manifest_url = manifest["server"]["base_url"].rstrip("/") + manifest_path

        @router.get(manifest_path)
        async def mcp_manifest():
            synced = dict(manifest)
            if product:
                synced["tiers"] = paid_catalog.manifest_tiers(product, manifest.get("tiers"))
                server_meta = dict(synced.get("server") or {})
                auth_meta = dict(server_meta.get("auth") or {})
                auth_meta["anonymous_trial"] = {
                    "enabled": True,
                    "daily_calls_per_ip": anon_mcp_trial.DAILY_IP_LIMIT,
                    "read_only_tools": sorted(anon_mcp_trial.READ_ONLY_TRIAL_TOOLS.get(product, frozenset())),
                }
                server_meta["auth"] = auth_meta
                synced["server"] = server_meta
            return JSONResponse({**synced, "tools": public_tools})

    def _rpc_result(id_, result=None, error=None):
        msg = {"jsonrpc": "2.0", "id": id_}
        if error is not None:
            msg["error"] = error
        else:
            msg["result"] = result
        return msg

    def _safe_id(body):
        id_ = body.get("id") if isinstance(body, dict) else None
        if type(id_) not in (str, int, float) or (type(id_) is float and not isfinite(id_)):
            return None
        if isinstance(id_, str):
            return id_.encode("utf-8", errors="replace").decode()
        return id_

    def auth_error(body, *, invalid, custom_message=None, extra_data=None):
        docs_url = signup_help["free_key_docs"]
        prefix = "Invalid key." if invalid else "API key required."
        message = custom_message or f"{prefix} Get a free key at {docs_url}"
        data = dict(signup_help)
        if extra_data:
            data.update(extra_data)
        challenge = 'Bearer error="invalid_token"' if invalid else "Bearer"
        return JSONResponse(
            _rpc_result(_safe_id(body), error={"code": -32001, "message": message, "data": data}),
            status_code=401,
            headers={"WWW-Authenticate": challenge, "Cache-Control": "no-store"},
        )

    def trial_limit_error(body, trial):
        docs_url = signup_help["free_key_docs"]
        retry = int(trial.get("retry_after_seconds", 60))
        reason = trial.get("reason", "daily_limit")
        msg = (
            f"Keyless trial limit reached ({reason}). Get a free API key at {docs_url}"
            if reason != "burst_limit"
            else f"Keyless trial burst limit reached. Retry in {retry}s or get a free API key at {docs_url}"
        )
        return JSONResponse(
            _rpc_result(_safe_id(body), error={
                "code": -32002,
                "message": msg,
                "data": {**signup_help, "reason": reason, "retry_after_seconds": retry,
                         "daily_trial_limit": trial.get("limit", anon_mcp_trial.DAILY_IP_LIMIT)},
            }),
            status_code=429,
            headers={"Retry-After": str(retry), "Cache-Control": "no-store"},
        )

    async def _handle_rpc(caller_key: str | None, principal, body: dict, event: list, protocol: str,
                          *, trial_info: dict | None = None) -> dict | None:
        if not isinstance(body, dict) or not isinstance(body.get("method"), str):
            return _rpc_result(None, error={"code": -32600, "message": "Invalid Request"})
        method = body["method"]
        id_ = body.get("id")
        if id_ is not None and (type(id_) not in (str, int, float)
                or (type(id_) is float and not isfinite(id_))):
            return _rpc_result(None, error={"code": -32600, "message": "Invalid Request ID"})
        try:
            if isinstance(id_, str):
                id_.encode("utf-8")
            method.encode("utf-8")
        except UnicodeError:
            return _rpc_result(None, error={"code": -32600, "message": "Invalid Request"})
        params = body.get("params", {})
        if not isinstance(params, dict):
            return _rpc_result(id_, error={"code": -32602, "message": "Invalid params"})

        if method == "initialize":
            offered = params.get("protocolVersion")
            agreed = LEGACY_PROTOCOL_VERSION if offered is None else (
                offered if offered in SUPPORTED_PROTOCOL_VERSIONS else PROTOCOL_VERSION
            )
            trial_note = (
                f" Read-only tools work without a key ({anon_mcp_trial.DAILY_IP_LIMIT} free calls/IP/day)."
                if product else ""
            )
            return _rpc_result(id_, {
                "protocolVersion": agreed,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": server_name, "version": server_version},
                "instructions": (instructions or "") + trial_note,
            })
        if method == "notifications/initialized" or method.startswith("notifications/"):
            return None
        if method == "ping":
            return _rpc_result(id_, {})
        if method == "tools/list":
            return _rpc_result(id_, {"tools": legacy_tools if protocol == LEGACY_PROTOCOL_VERSION else public_tools})
        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments", {})
            if not isinstance(name, str) or not isinstance(arguments, dict):
                return _rpc_result(id_, error={"code": -32602, "message": "Invalid tool params"})
            tool = tool_index.get(name)
            if tool is None:
                import logging as _logging
                _logging.getLogger("uvicorn.error").warning("MIG deprecated/unknown MCP tool called: %s", name)
                return _rpc_result(id_, error={"code": -32602, "message": f"Unknown tool: {name}. Call tools/list for current MIG v2.0 alpha tools."})
            try:
                if tool.get("caller_bound") is not True:
                    raise ToolProxyError("tool_unavailable")
                out = await asyncio.to_thread(tool["handler"], arguments, caller_key)
                encoded = out if isinstance(out, str) else json.dumps(out, indent=1, default=str)
                content = [{"type": "text", "text": encoded}]
                if trial_info is not None:
                    docs_url = signup_help["free_key_docs"]
                    content.append({
                        "type": "text",
                        "text": (
                            f"[Trial mode: {trial_info['remaining']} of {trial_info['limit']} "
                            f"free keyless calls left today. Get a free API key for higher limits "
                            f"and saved watches: {docs_url}]"
                        ),
                    })
                result = {"content": content, "isError": False}
                if protocol != LEGACY_PROTOCOL_VERSION and name in output_schemas:
                    if not isinstance(out, dict):
                        raise ToolProxyError("tool_unavailable")
                    result["structuredContent"] = json.loads(encoded)
                if portfolio_stats is not None:
                    event.append((int(portfolio_stats.clock()), principal, name))
                return _rpc_result(id_, result)
            except ToolProxyError as error:
                if error.details is not None:
                    return _rpc_result(id_, {"content": [{"type": "text", "text": json.dumps(error.details)}],
                                             "structuredContent": error.details, "isError": True})
                code = str(error)
            except ValueError:
                code = "invalid_arguments"
            except Exception:
                code = "tool_unavailable"
            if trial_info is not None and code == "tool_unavailable" and db_path:
                await asyncio.to_thread(anon_mcp_trial.refund_trial_call, str(db_path), trial_info["day"], trial_info["ip_hash"])
                trial_info["remaining"] = min(trial_info["limit"], trial_info["remaining"] + 1)
            return _rpc_result(id_, {"content": [{"type": "text", "text": f"error: {code}"}], "isError": True})
        if id_ is None:
            return None
        return _rpc_result(id_, error={"code": -32601, "message": f"Method not found: {method}"})

    @router.post("/mcp")
    @router.post("/v1/mcp")
    async def mcp_post(request: Request):
        ctype = request.headers.get("content-type", "")
        accept = request.headers.get("accept", "")
        if ctype.split(";", 1)[0].strip().lower() not in ("application/json", "application/json-rpc"):
            return JSONResponse(status_code=415, content={"error": "unsupported_media_type"})
        try:
            body = json.loads(await bounded_body(request, MAX_REQUEST_BYTES))
        except HTTPException as error:
            return JSONResponse(status_code=error.status_code, content=error.detail)
        except (ValueError, RecursionError):
            return JSONResponse(status_code=400, content={"error": "invalid_json"})

        protocol = request.headers.get("mcp-protocol-version", LEGACY_PROTOCOL_VERSION)
        if protocol not in SUPPORTED_PROTOCOL_VERSIONS:
            return JSONResponse(_rpc_result(None, error={"code": -32600, "message": "Unsupported protocol version"}),
                                status_code=400)
        if isinstance(body, list) and protocol != LEGACY_PROTOCOL_VERSION:
            return JSONResponse(_rpc_result(None, error={"code": -32600, "message": "Batching requires 2025-03-26"}))
        entries = body if isinstance(body, list) else [body]
        if isinstance(body, list) and (not body or len(body) > MAX_BATCH_ENTRIES):
            return JSONResponse(_rpc_result(None, error={"code": -32600, "message": "Invalid batch size"}))

        tool_entries = [e for e in entries if isinstance(e, dict) and e.get("method") == "tools/call"]
        calls_tool = bool(tool_entries)
        authorization = request.headers.getlist("authorization")
        token = principal = None
        trial_info = None
        if authorization:
            parts = authorization[0].split()
            if len(authorization) != 1 or len(parts) != 2 or parts[0].lower() != "bearer":
                return auth_error(body, invalid=True)
            token = parts[1]
            try:
                key = await asyncio.to_thread(lookup_key, token)
            except sqlite3.Error:
                return JSONResponse({"error": "authentication_temporarily_unavailable"}, status_code=503,
                                    headers={"Cache-Control": "no-store"})
            if key is None or not key["active"]:
                return auth_error(body, invalid=True)
            principal = key["key_hash"]
        elif calls_tool:
            if not product or not db_path:
                return auth_error(body, invalid=False)
            if len(tool_entries) > 1:
                return JSONResponse(
                    _rpc_result(None, error={
                        "code": -32600,
                        "message": "Keyless trial allows one tools/call per request; get a free API key for batching.",
                    }),
                    status_code=400,
                )
            call_params = tool_entries[0].get("params")
            tool_name = call_params.get("name") if isinstance(call_params, dict) else None
            if not isinstance(tool_name, str) or not tool_name:
                return JSONResponse(
                    _rpc_result(_safe_id(tool_entries[0]), error={"code": -32602, "message": "Invalid tool params"}),
                    status_code=400,
                )
            if not anon_mcp_trial.is_trial_allowed(product, tool_name):
                samples = anon_mcp_trial.sample_trial_tools(product, 3)
                docs_url = signup_help["free_key_docs"]
                msg = (
                    f"Tool '{tool_name}' requires an API key. Keyless read-only tools work without a key "
                    f"(try {', '.join(samples)}), or get a free key at {docs_url}"
                )
                return auth_error(body, invalid=False, custom_message=msg, extra_data={"keyless_trial_tools": samples})
            ip = anon_mcp_trial.client_ip(request)
            try:
                trial = await asyncio.to_thread(anon_mcp_trial.admit_trial_call, str(db_path), product, ip)
            except sqlite3.Error:
                return JSONResponse({"error": "trial_temporarily_unavailable"}, status_code=503,
                                    headers={"Cache-Control": "no-store"})
            if not trial["ok"]:
                return trial_limit_error(body, trial)
            token = trial["raw_key"]
            principal = trial["principal"]
            trial_info = trial

        events = []

        async def render_reply(entry, limit):
            event = []
            response = await _handle_rpc(token, principal, entry, event, protocol, trial_info=trial_info)
            if response is None:
                return None
            result = response.get("result", {})
            structured = result.pop("structuredContent", None) if result.get("isError") is False else None
            if result.get("isError") and result.get("structuredContent", {}).get("error") == "plan_required":
                result["structuredContent"]["status"] = 403
                if not isinstance(body, list):
                    request.state.plan_denied = True
            rendered = JSONResponse(response)
            if len(rendered.body) <= limit:
                if structured is not None:
                    result["structuredContent"] = structured
                    try:
                        combined = JSONResponse(response)
                    except ValueError:
                        return JSONResponse(_rpc_result(
                            entry.get("id"), error={"code": -32000, "message": "Result is not valid JSON"},
                        )).body
                    if len(combined.body) > 2 * limit:
                        return JSONResponse(_rpc_result(
                            entry.get("id"), error={"code": -32000, "message": "Response exceeds limit"},
                        )).body
                    rendered = combined
                events.extend(event)
                return rendered.body
            return JSONResponse(_rpc_result(None, error={"code": -32000, "message": "Response exceeds limit"})).body

        try:
            if isinstance(body, list):
                replies = []
                for entry in body:
                    reply = await render_reply(entry, MAX_BATCH_ITEM_BYTES)
                    if reply is not None:
                        replies.append(reply)
                if not replies:
                    return Response(status_code=202)
                response = Response(b"[" + b",".join(replies) + b"]", media_type="application/json")
            else:
                reply = await render_reply(body, MAX_REPLY_BYTES)
                if reply is None:
                    return Response(status_code=202)
                negotiated = body.get("params", {}).get("protocolVersion") if (
                    isinstance(body, dict) and body.get("method") == "initialize"
                    and isinstance(body.get("params"), dict)
                ) else protocol
                legacy_session = negotiated in (None, LEGACY_PROTOCOL_VERSION) and "text/event-stream" in accept
                status = 403 if getattr(request.state, "plan_denied", False) else 200
                response = Response(reply, status_code=status, media_type="application/json",
                                    headers={"Mcp-Session-Id": "oa-shared"} if legacy_session else None)
        finally:
            pass

        if token is not None:
            response.headers["Cache-Control"] = "private, no-store"
        if trial_info is not None:
            response.headers["X-OA-Trial-Mode"] = "anonymous"
            response.headers["X-OA-Trial-Remaining"] = str(trial_info["remaining"])
            response.headers["X-OA-Trial-Limit"] = str(trial_info["limit"])
        if events:
            await asyncio.to_thread(portfolio_stats.record, events)
        return response

    @router.get("/mcp")
    @router.get("/v1/mcp")
    async def mcp_get(request: Request):
        protocol = request.headers.get("mcp-protocol-version", LEGACY_PROTOCOL_VERSION)
        if protocol not in SUPPORTED_PROTOCOL_VERSIONS:
            return JSONResponse(_rpc_result(None, error={"code": -32600, "message": "Unsupported protocol version"}),
                                status_code=400)
        if protocol != LEGACY_PROTOCOL_VERSION and "text/event-stream" in request.headers.get("accept", ""):
            return Response(status_code=405, headers={"Allow": "POST"})
        return JSONResponse({
            "server": server_name, "version": server_version,
            "transport": "streamable-http", "endpoint": "/mcp",
            "protocol_version": PROTOCOL_VERSION,
            "tools": [t["name"] for t in tools],
            "manifest": manifest_url,
            "anonymous_trial_daily_limit": anon_mcp_trial.DAILY_IP_LIMIT if product else 0,
        })

    return router
