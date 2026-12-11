import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.agent.riski_agent import build_riski_graph
from app.agent.types import DocumentRelevanceVerdict, StructuredAgentResponse
from langchain.tools import ToolException, tool
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage


def _build_graph(documents, proposals, calls, *, relevant=True, retrieval_fails=False, statistics_fail=False):
    @tool("retrieve_documents", response_format="content_and_artifact")
    async def retrieval(query: str):
        """Retrieve documents."""
        if retrieval_fails:
            raise ToolException("Document retrieval unavailable")
        return "retrieval summary", {"documents": documents, "proposals": proposals}

    @tool("get_paper_time_series", response_format="content_and_artifact")
    async def statistics(aggregation: str):
        """Retrieve paper statistics."""
        if statistics_fail:
            raise ToolException("Date range exceeds 600 periods; use a shorter range")
        result = {"aggregation": aggregation, "total": 3, "series": []}
        return json.dumps(result), result

    chat_model = MagicMock()
    chat_model.bind_tools.return_value.ainvoke = AsyncMock(return_value=AIMessage(content="", tool_calls=calls))
    chat_model.ainvoke = AsyncMock(return_value=AIMessage(content="Statistics answer"))
    structured = MagicMock()
    structured.ainvoke = AsyncMock(return_value=StructuredAgentResponse(response="Combined answer", documents=[], proposals=[]))
    chat_model.with_structured_output.return_value = structured
    relevance = MagicMock()

    async def check(messages):
        is_relevant = relevant and "Rejected document" not in messages[-1].content
        return DocumentRelevanceVerdict(relevant=is_relevant, reason="checked")

    relevance.with_structured_output.return_value.ainvoke = AsyncMock(side_effect=check)
    graph = build_riski_graph(chat_model=chat_model, relevance_check_model=relevance, tools=[retrieval, statistics]).compile()
    return graph, chat_model, structured, relevance


def _calls(order):
    return [
        {"name": name, "id": name, "args": {"query": "test"} if name == "retrieve_documents" else {"aggregation": "year"}} for name in order
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [("retrieve_documents", "get_paper_time_series"), ("get_paper_time_series", "retrieve_documents")])
async def test_mixed_batch_checks_documents_and_combines_results(order):
    documents = [
        {"id": "good", "page_content": "Relevant content", "metadata": {"name": "Relevant document"}},
        {"id": "bad", "page_content": "Unrelated content", "metadata": {"name": "Rejected document"}},
    ]
    proposals = [
        {"identifier": "p1", "name": "Relevant proposal", "source_document_ids": ["good"]},
        {"identifier": "p2", "name": "Rejected proposal", "source_document_ids": ["bad"]},
    ]
    graph, chat_model, structured, relevance = _build_graph(documents, proposals, _calls(order))

    result = await graph.ainvoke({"messages": [HumanMessage(content="Counts and content?")]})

    assert relevance.with_structured_output.return_value.ainvoke.await_count == 2
    assert {message.name for message in result["messages"] if isinstance(message, ToolMessage)} == set(order)
    assert not result.get("error_info")
    assert [proposal.identifier for proposal in result["tracked_proposals"]] == ["p1"]
    payload = json.loads(structured.ainvoke.await_args.args[0][-1].content)
    assert [document["id"] for document in payload["documents"]] == ["good"]
    assert [proposal["identifier"] for proposal in payload["proposals"]] == ["p1"]
    assert json.loads(payload["time_series"][0]["result"])["total"] == 3
    chat_model.ainvoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_statistics_only_keeps_existing_generation_path():
    graph, chat_model, structured, relevance = _build_graph([], [], _calls(["get_paper_time_series"]))

    result = await graph.ainvoke({"messages": [HumanMessage(content="How many?")]})

    assert result["messages"][-1].content == "Statistics answer"
    chat_model.ainvoke.assert_awaited_once()
    structured.ainvoke.assert_not_awaited()
    relevance.with_structured_output.return_value.ainvoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_retrieval_only_keeps_existing_document_path():
    documents = [{"id": "good", "page_content": "Relevant content", "metadata": {"name": "Relevant document"}}]
    graph, chat_model, structured, relevance = _build_graph(documents, [], _calls(["retrieve_documents"]))

    result = await graph.ainvoke({"messages": [HumanMessage(content="What does the document say?")]})

    assert not result.get("error_info")
    assert relevance.with_structured_output.return_value.ainvoke.await_count == 1
    payload = json.loads(structured.ainvoke.await_args.args[0][-1].content)
    assert [document["id"] for document in payload["documents"]] == ["good"]
    assert "time_series" not in payload
    chat_model.ainvoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_statistics_error_is_preserved_with_relevant_documents():
    documents = [{"id": "good", "page_content": "Relevant content", "metadata": {"name": "Relevant document"}}]
    graph, _, structured, relevance = _build_graph(
        documents, [], _calls(["retrieve_documents", "get_paper_time_series"]), statistics_fail=True
    )

    result = await graph.ainvoke({"messages": [HumanMessage(content="Counts and content?")]})

    assert not result.get("error_info")
    assert relevance.with_structured_output.return_value.ainvoke.await_count == 1
    payload = json.loads(structured.ainvoke.await_args.args[0][-1].content)
    assert [document["id"] for document in payload["documents"]] == ["good"]
    assert payload["time_series"][0]["status"] == "error"
    assert "600 periods" in payload["time_series"][0]["result"]


@pytest.mark.asyncio
@pytest.mark.parametrize("documents", [[], [{"id": "bad", "page_content": "Unrelated", "metadata": {"name": "Rejected document"}}]])
async def test_mixed_batch_without_relevant_documents_keeps_statistics(documents):
    graph, chat_model, structured, relevance = _build_graph(
        documents, [], _calls(["get_paper_time_series", "retrieve_documents"]), relevant=False
    )

    result = await graph.ainvoke({"messages": [HumanMessage(content="Counts and content?")]})

    assert not result.get("error_info")
    assert result["messages"][-1].content == "Statistics answer"
    context = chat_model.ainvoke.await_args.args[0][-1].content
    assert "no relevant documents are available" in context
    assert r"\"total\": 3" in context
    assert relevance.with_structured_output.return_value.ainvoke.await_count == len(documents)
    structured.ainvoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_retrieval_is_reported_without_losing_statistics():
    graph, chat_model, structured, _ = _build_graph([], [], _calls(["retrieve_documents", "get_paper_time_series"]), retrieval_fails=True)

    result = await graph.ainvoke({"messages": [HumanMessage(content="Counts and content?")]})

    retrieval = next(message for message in result["messages"] if isinstance(message, ToolMessage) and message.name == "retrieve_documents")
    assert retrieval.status == "error"
    assert result["messages"][-1].content == "Statistics answer"
    context = chat_model.ainvoke.await_args.args[0][-1].content
    assert 'Retrieval statuses: ["error"]' in context
    structured.ainvoke.assert_not_awaited()
