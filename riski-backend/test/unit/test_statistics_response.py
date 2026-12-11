import json
from unittest.mock import AsyncMock, MagicMock

from app.agent.riski_agent import build_riski_graph
from app.agent.types import StructuredAgentResponse
from langchain_core.messages import HumanMessage, ToolMessage


async def test_statistics_response_prompt_uses_natural_context_without_technical_details():
    statistics = {
        "factions": [{"faction": "Fraktion A", "short_name": "A", "count": 3}],
        "filters": {"paper_type": "Stadtratsantrag", "start_date": "2026-04-01", "end_date": "2026-05-01"},
        "ranking": "descending",
        "exact": True,
        "source": "SQL",
    }
    chat_model = MagicMock()
    structured_model = MagicMock()
    structured_model.ainvoke = AsyncMock(
        return_value=StructuredAgentResponse(
            response="Fraktion A stellte vom 1. April bis 1. Mai 2026 drei Stadtratsanträge.",
            documents=[],
            proposals=[],
        )
    )
    chat_model.with_structured_output.return_value = structured_model
    graph = build_riski_graph(chat_model=chat_model, relevance_check_model=MagicMock(), tools=[]).compile()

    result = await graph.ainvoke(
        {
            "messages": [
                HumanMessage(content="Wie viele Stadtratsanträge stellte Fraktion A?"),
                ToolMessage(content=json.dumps(statistics), tool_call_id="call-1", artifact=statistics),
            ],
            "statistics": [statistics],
            "statistics_checked": True,
        }
    )

    messages = structured_model.ainvoke.await_args.args[0]
    instruction = messages[-2].content
    assert "copy counts exactly" in instruction
    assert "document type, date range" in instruction
    assert "without technical filter syntax or internal field names" in instruction
    assert "Do not mention SQL" in instruction
    assert json.loads(messages[-1].content)["statistics"] == [statistics]
    assert json.loads(result["messages"][-1].content)["response"].startswith("Fraktion A")
