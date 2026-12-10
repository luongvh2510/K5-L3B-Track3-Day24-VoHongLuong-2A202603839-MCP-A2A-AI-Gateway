"""Minimal local MCP Apps Host for interactive demo & browser preview.

Connects in-process to `case-review` via `mcp.Client`, serves the `ui://case-review/review.html`
resource inside a sandboxed iframe, and relays JSON-RPC messages over `postMessage`.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from mcp import Client
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from .server import REVIEW_URI, build_case_review_server

HOST_HTML_PATH = Path(__file__).resolve().with_name("host.html")


def build_demo_host_app(root: Path | None = None) -> Starlette:
    server = build_case_review_server(root or Path.cwd())
    host_html = HOST_HTML_PATH.read_text(encoding="utf-8")

    async def index(_: Request) -> HTMLResponse:
        return HTMLResponse(host_html)

    async def ui_resource(_: Request) -> HTMLResponse:
        async with Client(server) as client:
            result = await client.read_resource(REVIEW_URI)
            html = result.contents[0].text
            return HTMLResponse(html, media_type="text/html; charset=utf-8")

    async def call_tool(request: Request) -> JSONResponse:
        body: dict[str, Any] = await request.json()
        name = str(body.get("name", ""))
        arguments = dict(body.get("arguments") or {})
        async with Client(server) as client:
            res = await client.call_tool(name, arguments)
            return JSONResponse(
                {
                    "isError": bool(res.is_error),
                    "content": [
                        {"type": "text", "text": getattr(c, "text", "")} for c in res.content
                    ],
                    "structuredContent": res.structured_content,
                }
            )

    return Starlette(
        routes=[
            Route("/", index),
            Route("/api/ui-resource", ui_resource),
            Route("/api/tools/call", call_tool, methods=["POST"]),
        ]
    )


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="Run local MCP Apps Host demo for case-review")
    parser.add_argument("--root", default=".")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8012)
    args = parser.parse_args()
    print(f"MCP Apps Demo Host: http://{args.host}:{args.port}")
    uvicorn.run(
        build_demo_host_app(Path(args.root)),
        host=args.host,
        port=args.port,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
