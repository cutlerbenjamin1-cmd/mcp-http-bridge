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
    MCP_SERVER_MODULE  module to import for _TOOL_REGISTRY (default: server)
    MCP_HOST           bind address (default: 127.0.0.1; 0.0.0.0 exposes on LAN)
    MCP_PORT           port (default: 8818)
    HTTP_TOOLS_CONFIG  path to the tool filter json (default: ./http_tools.json)
    MCP_DEBUG          "true" for stderr debug logging

SECURITY: binding to 0.0.0.0 exposes whatever the filter enables to anyone who
can reach the port. For a server like shell-0 that is remote code execution if
you enable terminal/python_exec/js_exec, and arbitrary file access if you enable
fs. Keep the filter tight, stay on 127.0.0.1 unless you really mean it, and put
auth + TLS in front (a reverse proxy) before exposing anything powerful.
"""

import os
import sys
import json
import asyncio
import importlib
from pathlib import Path
from typing import Set

# Make the target server importable when the bridge is run from its directory.
sys.path.insert(0, os.getcwd())

MCP_SERVER_MODULE = os.getenv("MCP_SERVER_MODULE", "server")
MCP_HOST = os.getenv("MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.getenv("MCP_PORT", "8818"))
HTTP_TOOLS_CONFIG = os.getenv("HTTP_TOOLS_CONFIG", str(Path.cwd() / "http_tools.json"))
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
    "python_exec", "terminal", "js_exec", "shell", "exec",
    "procmem", "screen", "dumpfile",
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
        return [TextContent(type="text", text=json.dumps({"success": False, "error": str(e)}))]
    payload = result if isinstance(result, dict) else {"success": True, "result": result}
    payload = _truncate_output(payload, tool_name=name)
    payload = _sanitize_surrogates(payload)
    return [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))]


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
    )
    sys.stderr.flush()

    session_manager = StreamableHTTPSessionManager(app=server, stateless=True)

    @asynccontextmanager
    async def lifespan(app):
        async with session_manager.run():
            yield

    app = Starlette(routes=[Mount("/mcp", app=session_manager.handle_request)], lifespan=lifespan)
    app = CORSMiddleware(
        app,
        allow_origins=["*"],
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["Mcp-Session-Id"],
    )

    config = uvicorn.Config(app, host=MCP_HOST, port=MCP_PORT, log_level="info")
    await uvicorn.Server(config).serve()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
