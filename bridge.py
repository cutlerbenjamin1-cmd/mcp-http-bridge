#!/usr/bin/env python3
"""
mcp-http-bridge - serve a stdio MCP server over streamable HTTP.

Point it at any MCP server module that follows the ToolRegistry convention
(a module-level `_TOOL_REGISTRY` exposing get_schemas(), get_dispatch_map(),
and keys()) and it re-serves that server's tools over MCP streamable HTTP at
/mcp, gated by an http_tools.json enable/disable filter so you can expose only
the safe tools over the network.

Built to run in front of shell-0 (https://github.com/cutlerbenjamin1-cmd/shell-0),
but works with any server using the same registry shape.

Usage:
    # from the target server's directory (so `import server` resolves):
    python /path/to/bridge.py
    # then point your HTTP MCP client at http://127.0.0.1:8818/mcp

Environment:
    MCP_SERVER_MODULE   module to import for _TOOL_REGISTRY (default: server)
    MCP_HOST            bind address (default: 127.0.0.1; 0.0.0.0 exposes on LAN)
    MCP_PORT            port (default: 8818)
    HTTP_TOOLS_CONFIG   path to the tool filter json (default: ./http_tools.json)
    MCP_ALLOWED_ORIGINS comma-separated Origin allowlist for browser clients
                        (default: empty = reject all cross-origin browser requests)
    MCP_BRIDGE_TOKEN    optional shared secret required on every request via
                        X-MCP-Token or Authorization: Bearer (default: unset)
    MCP_DEBUG           "true" for stderr debug logging

SECURITY: even on 127.0.0.1 a browser page in any tab can POST to this port
(the DNS-rebinding / CSRF class the MCP spec says local HTTP servers must defend
against), so the bridge validates the Origin header: any request carrying an
Origin not in MCP_ALLOWED_ORIGINS is rejected, and the allowlist is empty by
default. Non-browser MCP clients send no Origin and are unaffected. The default
tool filter also disables fs (arbitrary read/write == RCE) alongside the exec
tools; opt in explicitly via http_tools.json. Set MCP_BRIDGE_TOKEN for a shared
secret even on loopback. Binding to 0.0.0.0 exposes whatever the filter enables
to anyone who can reach the port; stay on 127.0.0.1 unless you really mean it,
and put auth + TLS (a reverse proxy) in front before exposing anything powerful.
"""

import os
import sys
import json
import asyncio
import hmac
import importlib
from pathlib import Path
from typing import Set

# Make the target server importable when the bridge is run from its directory.
sys.path.insert(0, os.getcwd())

MCP_SERVER_MODULE = os.getenv("MCP_SERVER_MODULE", "server")
MCP_HOST = os.getenv("MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.getenv("MCP_PORT", "8818"))
HTTP_TOOLS_CONFIG = os.getenv("HTTP_TOOLS_CONFIG", str(Path.cwd() / "http_tools.json"))
MCP_ALLOWED_ORIGINS = [o.strip() for o in os.getenv("MCP_ALLOWED_ORIGINS", "").split(",") if o.strip()]
MCP_BRIDGE_TOKEN = os.getenv("MCP_BRIDGE_TOKEN", "").strip()
DEBUG = os.getenv("MCP_DEBUG", "false").lower() == "true"


def log(msg: str):
    if DEBUG:
        sys.stderr.write(f"[mcp-http-bridge] {msg}\n")
        sys.stderr.flush()


from mcp.server import Server
from mcp.types import TextContent

# --- import the target server and grab its tool registry -------------------
try:
    _target = importlib.import_module(MCP_SERVER_MODULE)
except Exception as e:
    sys.stderr.write(
        f"[mcp-http-bridge] could not import target module '{MCP_SERVER_MODULE}': {e}\n"
        "Run the bridge from your MCP server's directory, or set MCP_SERVER_MODULE.\n"
    )
    raise SystemExit(1)

_TOOL_REGISTRY = getattr(_target, "_TOOL_REGISTRY", None)
if _TOOL_REGISTRY is None:
    sys.stderr.write(
        f"[mcp-http-bridge] module '{MCP_SERVER_MODULE}' has no _TOOL_REGISTRY. "
        "The bridge expects the ToolRegistry convention (get_schemas/get_dispatch_map/keys).\n"
    )
    raise SystemExit(1)

_DISPATCH = _TOOL_REGISTRY.get_dispatch_map()
# Reuse the target's output hygiene if it exposes it; otherwise no-op.
_truncate_output = getattr(_target, "_truncate_output", lambda payload, tool_name="": payload)
_sanitize_surrogates = getattr(_target, "_sanitize_surrogates", lambda obj: obj)


# --- tool filter: which tools are reachable over HTTP ----------------------
# Auto-generated default disables anything that grants code execution or reaches
# outside the box. Everything else defaults on. Edit http_tools.json to taste.
_DANGEROUS_DEFAULT_OFF = {
    # Code execution / process reach.
    "python_exec", "terminal", "js_exec", "shell", "exec",
    "procmem", "screen", "dumpfile",
    # Arbitrary filesystem read/write/delete is RCE-equivalent (write a startup
    # script, a shell rc, a git hook), so it is off by default too. Opt in via
    # http_tools.json only behind Origin validation + a reverse proxy.
    "fs",
}


def _load_http_tools_config() -> Set[str]:
    """Load the enable/disable filter, generating a safe default if missing."""
    names = list(_TOOL_REGISTRY.keys())
    if not os.path.exists(HTTP_TOOLS_CONFIG):
        defaults = {n: (0 if n in _DANGEROUS_DEFAULT_OFF else 1) for n in names}
        with open(HTTP_TOOLS_CONFIG, "w", encoding="utf-8") as f:
            json.dump(defaults, f, indent=4)
        log(f"generated default tool filter at {HTTP_TOOLS_CONFIG}")

    with open(HTTP_TOOLS_CONFIG, encoding="utf-8") as f:
        config = json.load(f)

    enabled: Set[str] = set()
    for name, val in config.items():
        if name not in _TOOL_REGISTRY:
            log(f"unknown tool '{name}' in filter, skipping")
            continue
        if val in (1, True, "1", "true", "True"):
            enabled.add(name)
    return enabled


_FILTER = _load_http_tools_config()


# --- HTTP-facing MCP server ------------------------------------------------
server = Server(f"{MCP_SERVER_MODULE}-http-bridge")


@server.list_tools()
async def list_tools():
    return [s for s in _TOOL_REGISTRY.get_schemas() if s.name in _FILTER]


@server.call_tool()
async def call_tool(name: str, args: dict):
    if name not in _FILTER:
        return [TextContent(type="text", text=json.dumps(
            {"success": False, "error": f"Tool '{name}' is disabled over HTTP (see http_tools.json)"}))]
    if name not in _DISPATCH:
        return [TextContent(type="text", text=json.dumps(
            {"success": False, "error": f"Unknown tool: {name}"}))]
    try:
        result = await _DISPATCH[name](**args)
    except Exception as e:
        if DEBUG:
            import traceback
            log(traceback.format_exc())
        return [TextContent(type="text", text=json.dumps({"success": False, "error": str(e)}))]
    payload = result if isinstance(result, dict) else {"success": True, "result": result}
    payload = _truncate_output(payload, tool_name=name)
    payload = _sanitize_surrogates(payload)
    return [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))]


def _bearer_token(auth_header: str) -> str:
    parts = auth_header.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return ""


async def _reject(send, status: int, message: str):
    body = json.dumps({"success": False, "error": message}).encode("utf-8")
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
        ],
    })
    await send({"type": "http.response.body", "body": body})


class _SecurityGate:
    """ASGI gate run outermost: enforce the optional shared secret and validate
    the Origin header against MCP_ALLOWED_ORIGINS. Browsers always attach Origin
    on cross-origin / non-simple requests and cannot forge it, so rejecting
    unknown origins blocks the DNS-rebinding / CSRF class the MCP spec warns
    about. A request with no Origin header (a normal non-browser MCP client)
    passes the origin check.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        if MCP_BRIDGE_TOKEN:
            provided = headers.get("x-mcp-token") or _bearer_token(headers.get("authorization", ""))
            if not hmac.compare_digest(provided.encode("utf-8"), MCP_BRIDGE_TOKEN.encode("utf-8")):
                await _reject(send, 401, "missing or invalid bridge token")
                return
        origin = headers.get("origin")
        if origin is not None and origin not in MCP_ALLOWED_ORIGINS:
            await _reject(send, 403, f"origin '{origin}' is not allowed (set MCP_ALLOWED_ORIGINS)")
            return
        await self.app(scope, receive, send)


async def main():
    from contextlib import asynccontextmanager
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from starlette.applications import Starlette
    from starlette.routing import Mount
    from starlette.middleware.cors import CORSMiddleware
    import uvicorn

    disabled = sorted(set(_TOOL_REGISTRY.keys()) - _FILTER)
    sys.stderr.write(
        f"[mcp-http-bridge] serving '{MCP_SERVER_MODULE}' at http://{MCP_HOST}:{MCP_PORT}/mcp\n"
        f"[mcp-http-bridge] enabled over HTTP: {sorted(_FILTER)}\n"
        f"[mcp-http-bridge] disabled over HTTP: {disabled}\n"
        f"[mcp-http-bridge] allowed origins: {MCP_ALLOWED_ORIGINS or '(none - browser cross-origin rejected)'}\n"
        f"[mcp-http-bridge] shared secret: {'on' if MCP_BRIDGE_TOKEN else 'off'}\n"
    )
    sys.stderr.flush()

    session_manager = StreamableHTTPSessionManager(app=server, stateless=True)

    @asynccontextmanager
    async def lifespan(app):
        async with session_manager.run():
            yield

    app = Starlette(routes=[Mount("/mcp", app=session_manager.handle_request)], lifespan=lifespan)

    # CORS only for explicitly allowlisted browser origins. Empty allowlist =>
    # no browser origin is granted CORS. Never wildcard - that is the hole.
    if MCP_ALLOWED_ORIGINS:
        app = CORSMiddleware(
            app,
            allow_origins=MCP_ALLOWED_ORIGINS,
            allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
            allow_headers=["*"],
            expose_headers=["Mcp-Session-Id"],
        )

    # Outermost: reject disallowed Origins and enforce the optional shared
    # secret before anything reaches the MCP app.
    app = _SecurityGate(app)

    config = uvicorn.Config(app, host=MCP_HOST, port=MCP_PORT, log_level="info")
    await uvicorn.Server(config).serve()


def run():
    """Console-script entry point."""
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    run()
