import pytest
from app.mcp_server import create_mcp
from fastapi import FastAPI
from fastmcp import Client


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
