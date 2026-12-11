"""Backend registration, direct routing and tool boundary tests."""

from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.agent import tools as module
from app.agent.riski_agent import NODE_GUARD, NODE_MODEL, _route_after_model, _route_after_tools, build_riski_graph
from app.agent.state import RiskiAgentState
from langchain.tools import ToolException
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.graph import END
from pydantic import ValidationError


def test_schema_validation():
    args = module.PaperTimeSeriesArgs(aggregation="quarter", start_date="2024-01-01", end_date="2024-12-31", paper_type="Stadtratsantrag")
    assert args.start_date == date(2024, 1, 1)
    for invalid in [
        {"aggregation": "week"},
        {"aggregation": "month", "start_date": "2025-01-01", "end_date": "2024-01-01"},
        {"aggregation": "year", "faction": "   "},
        {"aggregation": "year", "paper_type": "unknown"},
    ]:
        with pytest.raises(ValidationError):
            module.PaperTimeSeriesArgs(**invalid)


def test_statistics_skip_document_guard_and_end_after_answer():
    call_id = "series-call"
    messages = [
        HumanMessage(content="Wie viele Anträge pro Jahr?"),
        AIMessage(content="", tool_calls=[{"name": module.get_paper_time_series.name, "args": {"aggregation": "year"}, "id": call_id}]),
        ToolMessage(content='{"total": 0, "series": []}', name=module.get_paper_time_series.name, tool_call_id=call_id),
    ]
    assert _route_after_tools(RiskiAgentState(messages=messages)) == NODE_MODEL
    answered = messages + [AIMessage(content="Keine passenden Vorgänge.")]
    assert _route_after_model(RiskiAgentState(messages=answered)) == END
    # A previous statistical result must not bypass the guard on a new turn.
    later = answered + [HumanMessage(content="Andere Frage"), AIMessage(content="Ohne Tool-Aufruf")]
    assert _route_after_model(RiskiAgentState(messages=later)) == NODE_GUARD


def test_multi_tool_batch_preserves_statistics_detection():
    stats = ToolMessage(content="{}", name=module.get_paper_time_series.name, tool_call_id="1")
    retrieval = ToolMessage(content="{}", name="retrieve_documents", tool_call_id="2")
    assert module.latest_time_series_messages([stats, retrieval]) == [stats]
    assert _route_after_tools(RiskiAgentState(messages=[stats, retrieval])) == NODE_MODEL
    assert module.latest_time_series_messages([stats, HumanMessage(content="Next")]) == []
    assert _route_after_tools(RiskiAgentState(messages=[retrieval])) == NODE_GUARD


@pytest.mark.asyncio
async def test_tool_passes_filters_and_returns_identical_json_artifact(monkeypatch):
    import json

    session = object()
    result = {"aggregation": "year", "total": 1, "series": [{"period_start": "2024-01-01", "count": 1}]}
    query = AsyncMock(return_value=result)
    monkeypatch.setattr(module, "query_paper_time_series", query)

    @asynccontextmanager
    async def sessionmaker():
        yield session

    config = {"configurable": {"db_sessionmaker": sessionmaker, "db_query_total_timeout_seconds": 1}}
    runtime = SimpleNamespace(context=None)
    content, artifact = await module.get_paper_time_series.coroutine("year", runtime, config, faction="Grüne")
    assert json.loads(content) == artifact == result
    query.assert_awaited_once_with(session, "year", start_date=None, end_date=None, paper_type=None, faction="Grüne", person=None)

    config["configurable"]["force_db_timeout"] = True
    with pytest.raises(ToolException, match="TIMEOUT:"):
        await module.get_paper_time_series.coroutine("year", runtime, config)
    assert query.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_dates", [False, True])
async def test_range_limit_error_is_returned_to_the_model(monkeypatch, explicit_dates):
    query = AsyncMock(side_effect=ValueError("Date range exceeds 600 periods; use a coarser aggregation or shorter range"))
    monkeypatch.setattr(module, "query_paper_time_series", query)

    @asynccontextmanager
    async def sessionmaker():
        yield object()

    args = {"aggregation": "month"}
    if explicit_dates:
        args.update({"start_date": "1900-01-01", "end_date": "2000-01-01"})
    chat = MagicMock()
    chat.bind_tools.return_value.ainvoke = AsyncMock(
        return_value=AIMessage(content="", tool_calls=[{"name": "get_paper_time_series", "args": args, "id": "series"}])
    )
    chat.ainvoke = AsyncMock(return_value=AIMessage(content="Please choose a shorter range or a coarser aggregation."))
    graph = build_riski_graph(chat_model=chat, relevance_check_model=MagicMock(), tools=[module.get_paper_time_series]).compile()

    result = await graph.ainvoke(
        {"messages": [HumanMessage(content="Show monthly statistics")]},
        config={"configurable": {"db_sessionmaker": sessionmaker, "db_query_total_timeout_seconds": 1}},
    )

    error = next(message for message in result["messages"] if isinstance(message, ToolMessage))
    assert error.status == "error"
    assert "600 periods" in error.content
    assert "600 periods" in chat.ainvoke.await_args.args[0][-1].content
    assert result["messages"][-1].content.startswith("Please choose a shorter range")
    assert not result.get("error_info")


@pytest.mark.asyncio
async def test_tool_timeout_still_returns_timeout_error(monkeypatch):
    query = AsyncMock()
    monkeypatch.setattr(module, "query_paper_time_series", query)
    chat = MagicMock()
    chat.bind_tools.return_value.ainvoke = AsyncMock(
        return_value=AIMessage(content="", tool_calls=[{"name": "get_paper_time_series", "args": {"aggregation": "year"}, "id": "series"}])
    )
    chat.ainvoke = AsyncMock()
    graph = build_riski_graph(chat_model=chat, relevance_check_model=MagicMock(), tools=[module.get_paper_time_series]).compile()

    result = await graph.ainvoke(
        {"messages": [HumanMessage(content="Show yearly statistics")]},
        config={"configurable": {"db_sessionmaker": MagicMock(), "db_query_total_timeout_seconds": 1, "force_db_timeout": True}},
    )

    assert result["error_info"].error_type == "timeout"
    query.assert_not_awaited()
    chat.ainvoke.assert_not_awaited()
