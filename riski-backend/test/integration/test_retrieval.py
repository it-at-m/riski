from unittest.mock import AsyncMock

from app.api.routers import retrieval
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain.tools import ToolException


def test_retrieval(monkeypatch):
    app = FastAPI()
    app.include_router(retrieval.router)
    app.state.retrieval_config = {}
    search = AsyncMock(
        return_value=(
            "",
            {
                "documents": [
                    {"id": "1", "metadata": {"name": "Test", "id": "https://example.org/doc", "size": 42}, "page_content": "Text"}
                ],
                "proposals": [],
            },
        )
    )
    monkeypatch.setattr(retrieval, "search_documents", search)
    client = TestClient(app)
    for mode, text in [("minimal", None), ("full", "Text")]:
        response = client.post("/api/retrieval", json={"query": " Test ", "result": mode, "check_documents": False})
        assert response.status_code == 200
        assert response.json()["documents"][0]["page_content"] == text
        search.assert_awaited_with("Test", {})
    assert client.post("/api/retrieval", json={"query": " "}).status_code == 422
    search.side_effect = ToolException("TIMEOUT: vector store query timed out")
    assert client.post("/api/retrieval", json={"query": "Test", "check_documents": False}).status_code == 504


def test_checked_retrieval(monkeypatch):
    from app.agent.state import RelevanceUpdate

    app = FastAPI()
    app.include_router(retrieval.router)
    app.state.retrieval_config = {}
    docs = [{"id": i, "metadata": {"name": i}, "page_content": "Text"} for i in ("1", "2")]
    proposals = [
        {"identifier": "both", "source_document_ids": ["1", "2"]},
        {"identifier": "excluded", "source_document_ids": ["2"]},
    ]
    monkeypatch.setattr(retrieval, "search_documents", AsyncMock(return_value=("", {"documents": docs, "proposals": proposals})))

    async def check(state):
        assert state["user_query"] == "Test"
        doc_id = state["doc"]["id"]
        return {"tracked_documents": [RelevanceUpdate(doc_id=doc_id, is_relevant=doc_id == "1", reason="Test verdict")]}

    checker = AsyncMock(side_effect=check)
    app.state.document_checker = checker
    client = TestClient(app)
    response = client.post("/api/retrieval", json={"query": "Test", "result": "full"})
    assert response.status_code == 200
    data = response.json()
    assert data["candidate_count"] == 2
    assert data["excluded_count"] == 1
    assert data["relevance_check_requested"] is True
    assert [d["id"] for d in data["documents"]] == ["1"]
    assert data["documents"][0]["is_checked"] is True
    assert data["documents"][0]["relevance_reason"] == "Test verdict"
    assert [p["identifier"] for p in data["proposals"]] == ["both"]
    assert data["proposals"][0]["source_document_ids"] == ["1"]
    assert checker.await_count == 2
    checker.reset_mock()
    raw = client.post("/api/retrieval", json={"query": "Test", "check_documents": False}).json()
    assert raw["excluded_count"] == 0
    assert len(raw["documents"]) == 2
    checker.assert_not_awaited()
    del app.state.document_checker
    assert client.post("/api/retrieval", json={"query": "Test"}).status_code == 503
