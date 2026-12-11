import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest
from app import backend as backend_module
from app.mcp_server import create_mcp
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastmcp import Client
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Route


@pytest.fixture
def mock_backend_startup(monkeypatch):
    engine = MagicMock()
    engine.begin.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
    engine.begin.return_value.__aexit__ = AsyncMock(return_value=False)
    engine.dispose = AsyncMock()
    pg_engine = MagicMock()
    pg_engine.close = AsyncMock()

    async def build_agent(**kwargs):
        kwargs["retrieval_config"]["document_checker"] = AsyncMock()
        return object()

    monkeypatch.setattr(backend_module, "create_async_engine", lambda *args, **kwargs: engine)
    monkeypatch.setattr(backend_module, "build_vectorstore", AsyncMock(return_value=(object(), pg_engine)))
    monkeypatch.setattr(backend_module, "setup_langfuse", lambda: (None, None))
    monkeypatch.setattr(backend_module, "build_agent", build_agent)
    return engine, pg_engine


@pytest.mark.parametrize(
    "setting,expected", [(None, ["allowed"]), ("[]", []), ('[{"method":"get","path":"/api/retrieval"}]', ["other_method"])]
)
async def test_mcp_allowlist(monkeypatch, setting, expected):
    if setting is None:
        monkeypatch.delenv("MCP_ENDPOINTS", raising=False)
    else:
        monkeypatch.setenv("MCP_ENDPOINTS", setting)
    app = FastAPI()
    for path, method, name in [
        ("/api/retrieval", "POST", "allowed"),
        ("/api/retrieval", "GET", "other_method"),
        ("/api/retrieval/admin", "POST", "other_path"),
    ]:
        app.add_api_route(path, lambda: {}, methods=[method], operation_id=name)
    async with Client(create_mcp(app)) as client:
        assert [tool.name for tool in await client.list_tools()] == expected
        assert await client.list_resources() == []
        assert await client.list_resource_templates() == []


def test_unknown_endpoint(monkeypatch):
    monkeypatch.setenv("MCP_ENDPOINTS", '[{"method":"POST","path":"/missing"}]')
    with pytest.raises(ValueError, match="unknown OpenAPI operation"):
        create_mcp(FastAPI())


@pytest.mark.parametrize("value", ["bad", "{}", '[{"method":"NO","path":"/api/retrieval"}]'])
def test_invalid_setting(monkeypatch, value):
    monkeypatch.setenv("MCP_ENDPOINTS", value)
    with pytest.raises(ValueError, match="MCP_ENDPOINTS"):
        create_mcp(FastAPI())


def test_mcp_mount_runs_middleware_and_preserves_backend_routes(monkeypatch, mock_backend_startup):
    events = []

    async def endpoint(request):
        return JSONResponse({"path": request.url.path})

    @asynccontextmanager
    async def mcp_lifespan(application):
        events.append("started")
        yield
        events.append("stopped")

    mcp_app = Starlette(routes=[Route("/mcp", endpoint)])
    mcp_app.lifespan = mcp_lifespan

    async def marker(request, call_next):
        response = await call_next(request)
        response.headers["X-MCP-Middleware"] = "ran"
        return response

    mcp_app.add_middleware(BaseHTTPMiddleware, dispatch=marker)
    mcp = MagicMock()
    mcp.http_app.return_value = mcp_app
    monkeypatch.setattr(backend_module, "create_mcp", lambda app: mcp)
    app = backend_module.create_app()

    with TestClient(app) as client:
        response = client.get("/mcp")
        assert response.status_code == 200
        assert response.json() == {"path": "/mcp"}
        assert response.headers["X-MCP-Middleware"] == "ran"
        health = client.get("/api/healthz")
        assert health.status_code == 200
        assert "X-MCP-Middleware" not in health.headers
        assert client.post("/api/retrieval", json={}).status_code == 422

    mcp.http_app.assert_called_once_with(path="/mcp", stateless_http=True)
    assert events == ["started", "stopped"]
    engine, pg_engine = mock_backend_startup
    engine.dispose.assert_awaited_once()
    pg_engine.close.assert_awaited_once()


def test_mcp_http_endpoint_initializes(monkeypatch, mock_backend_startup):
    monkeypatch.setenv("MCP_ENDPOINTS", "[]")
    app = backend_module.create_app()

    with TestClient(app, base_url="http://localhost") as client:
        response = client.post(
            "/mcp",
            headers={"Accept": "application/json, text/event-stream"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
            },
        )

    assert response.status_code == 200
    if "text/event-stream" in response.headers["content-type"]:
        payload = json.loads(next(line[5:].strip() for line in response.text.splitlines() if line.startswith("data:")))
    else:
        payload = response.json()
    assert payload["id"] == 1
    assert "serverInfo" in payload["result"]
