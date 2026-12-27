"""Expose explicitly selected FastAPI operations using FastMCP."""

import re

from app.core.mcp_settings import get_mcp_endpoints
from fastapi import FastAPI
from fastmcp import FastMCP
from fastmcp.server.providers.openapi import MCPType, RouteMap


def create_mcp(app: FastAPI) -> FastMCP:
    endpoints = get_mcp_endpoints()
    paths = app.openapi()["paths"]
    for method, path in endpoints:
        if method.lower() not in paths.get(path, {}):
            raise ValueError(f"MCP_ENDPOINTS references an unknown OpenAPI operation: {method} {path}")
    return FastMCP.from_fastapi(
        app=app,
        name="RISKI MCP",
        route_maps=[
            *[RouteMap(methods=[method], pattern=f"^{re.escape(path)}$", mcp_type=MCPType.TOOL) for method, path in endpoints],
            RouteMap(pattern=r".*", mcp_type=MCPType.EXCLUDE),
        ],
    )
