import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.agent import tools as agent_tools
from langchain.tools import ToolException


@pytest.fixture
def db_context():
    session = object()
    session_cm = MagicMock()
    session_cm.__aenter__ = AsyncMock(return_value=session)
    session_cm.__aexit__ = AsyncMock(return_value=False)
    sessionmaker = MagicMock(return_value=session_cm)
    context = {"db_sessionmaker": sessionmaker, "db_query_total_timeout_seconds": 7}
    return session, sessionmaker, SimpleNamespace(context=context)


async def _call_tool(runtime, **kwargs):
    return await agent_tools.get_faction_activity.coroutine(
        runtime=runtime,
        config={},
        **kwargs,
    )


@pytest.mark.asyncio
async def test_returns_exact_sql_artifact_and_sorts_counts_descending(monkeypatch, db_context):
    session, sessionmaker, runtime = db_context
    query = AsyncMock(
        return_value=(
            [("Fraktion B", "B", 3), ("Fraktion A", "A", 8)],
            None,
            None,
            None,
        )
    )
    monkeypatch.setattr(agent_tools, "query_faction_activity", query)

    content, artifact = await _call_tool(runtime)

    assert [row["count"] for row in artifact["factions"]] == [8, 3]
    assert artifact["source"] == "SQL"
    assert artifact["exact"] is True
    assert json.loads(content) == artifact
    sessionmaker.assert_called_once_with()
    query.assert_awaited_once_with(
        session,
        paper_type=None,
        paper_subtype=None,
        start_date=None,
        end_date=None,
        period=None,
        faction_name=None,
        ranking="descending",
        limit=None,
        timeout=7,
    )


@pytest.mark.asyncio
async def test_ascending_ranking_and_tied_cutoff_include_all_ties(monkeypatch, db_context):
    query = AsyncMock(
        return_value=(
            [
                ("Fraktion A", "A", 5),
                ("Fraktion B", "B", 2),
                ("Fraktion C", "C", 2),
                ("Fraktion D", "D", 1),
            ],
            None,
            None,
            None,
        )
    )
    monkeypatch.setattr(agent_tools, "query_faction_activity", query)

    _, artifact = await _call_tool(db_context[2], ranking="ascending", limit=2)

    assert [(row["faction"], row["count"]) for row in artifact["factions"]] == [
        ("Fraktion D", 1),
        ("Fraktion B", 2),
        ("Fraktion C", 2),
    ]
    assert artifact["ranking"] == "ascending"


@pytest.mark.asyncio
async def test_descending_ranking_keeps_ties_at_limit(monkeypatch, db_context):
    query = AsyncMock(
        return_value=(
            [
                ("Fraktion A", "A", 10),
                ("Fraktion B", "B", 7),
                ("Fraktion C", "C", 7),
                ("Fraktion D", "D", 3),
            ],
            None,
            None,
            None,
        )
    )
    monkeypatch.setattr(agent_tools, "query_faction_activity", query)

    _, artifact = await _call_tool(db_context[2], ranking="descending", limit=2)

    assert [(row["faction"], row["count"]) for row in artifact["factions"]] == [
        ("Fraktion A", 10),
        ("Fraktion B", 7),
        ("Fraktion C", 7),
    ]


@pytest.mark.asyncio
async def test_reports_dates_resolved_by_previous_legislative_term(monkeypatch, db_context):
    start = date(2020, 5, 1)
    end = date(2026, 4, 30)
    query = AsyncMock(return_value=([], SimpleNamespace(name="2020–2026"), start, end))
    monkeypatch.setattr(agent_tools, "query_faction_activity", query)

    _, artifact = await _call_tool(db_context[2], period="previous_legislative_term")

    assert artifact["filters"]["period"] == "previous_legislative_term"
    assert artifact["filters"]["legislative_term"] == "2020–2026"
    assert artifact["filters"]["start_date"] == "2020-05-01"
    assert artifact["filters"]["end_date"] == "2026-04-30"


@pytest.mark.asyncio
async def test_invalid_date_range_fails_before_database_query(monkeypatch, db_context):
    query = AsyncMock()
    monkeypatch.setattr(agent_tools, "query_faction_activity", query)

    with pytest.raises(ToolException, match="start_date must be on or before end_date"):
        await _call_tool(
            db_context[2],
            start_date=date(2025, 2, 1),
            end_date=date(2025, 1, 1),
        )

    query.assert_not_awaited()


@pytest.mark.asyncio
async def test_database_timeout_becomes_tool_timeout(monkeypatch, db_context):
    monkeypatch.setattr(agent_tools, "query_faction_activity", AsyncMock(side_effect=TimeoutError))

    with pytest.raises(ToolException, match="TIMEOUT: database query timed out"):
        await _call_tool(db_context[2])


@pytest.mark.asyncio
async def test_database_error_is_wrapped_as_tool_exception(monkeypatch, db_context):
    monkeypatch.setattr(agent_tools, "query_faction_activity", AsyncMock(side_effect=RuntimeError("db unavailable")))

    with pytest.raises(ToolException, match="Failed to calculate faction activity: db unavailable"):
        await _call_tool(db_context[2])
