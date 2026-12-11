from typing import Any, AsyncGenerator

from ag_ui.core import RunErrorEvent, RunFinishedEvent, StepFinishedEvent
from ag_ui.core.types import RunAgentInput
from ag_ui.encoder import EventEncoder
from ag_ui_langgraph import LangGraphAgent
from ag_ui_langgraph.agent import ProcessedEvents
from app.agent.state import ErrorInfo, RelevanceUpdate, TrackedDocument, TrackedProposal
from app.utils.logging import getLogger
from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from langfuse import observe
from pydantic import ValidationError

router = APIRouter(prefix="/api/ag-ui", tags=["ag-ui"])
logger = getLogger()


def _make_request_agent(request: Request) -> LangGraphAgent:
    """Create a fresh ``LangGraphAgent`` instance for each request.

    ``LangGraphAgent`` stores mutable per-run state (``active_run``,
    ``messages_in_process``) as instance attributes.  Sharing a single
    instance across concurrent requests causes those fields to be
    overwritten by whichever coroutine runs last, leading to corrupted
    event streams and errors.  Creating a lightweight wrapper per request
    is safe because the expensive objects (compiled graph, config) are
    shared by reference from the application-level singleton.
    """
    singleton: LangGraphAgent = request.app.state.agent
    return LangGraphAgent(
        name=singleton.name,
        description=singleton.description,
        graph=singleton.graph,
        config=singleton.config,
    )


@observe(name="ag-ui-agent-run")
async def run_agent_traced(input_data: RunAgentInput, request: Request) -> AsyncGenerator[ProcessedEvents, None]:
    agent = _make_request_agent(request)
    async for event in agent.run(input_data):
        yield event


def encode(encoder, event):
    # raw_event = getattr(event, "event", None)
    # event_name = raw_event.get("event") if isinstance(raw_event, dict) else None
    # tags = raw_event.get("tags") if isinstance(raw_event, dict) else None
    # logger.debug("type=%s event=%s tags=%s", event.type, event_name, tags)
    return encoder.encode(event)


class SnapshotStripper:
    """Stateful snapshot processor that caches ``tracked_documents``.

    ag-ui-langgraph builds its intermediate ``STATE_SNAPSHOT`` by calling
    ``current_graph_state.update(node_output)`` which **replaces**
    ``tracked_documents`` with the raw node return value.  For
    ``check_document`` nodes that means a single ``RelevanceUpdate``
    instead of the full list.

    This class keeps a running copy of the last-known full document list
    and merges any ``RelevanceUpdate`` entries into it – mirroring the
    same logic the LangGraph reducer uses.
    """

    def __init__(self) -> None:
        self._cached_docs: list[TrackedDocument] = []

    def strip(self, event: ProcessedEvents) -> ProcessedEvents:
        """Reduce STATE_SNAPSHOT payload to a lightweight summary."""
        if getattr(event, "type", None) != "STATE_SNAPSHOT":
            return event

        # Drop raw_event entirely to avoid duplicating payloads
        event.raw_event = None

        snapshot: dict[str, Any] | None = getattr(event, "snapshot", None)
        if not isinstance(snapshot, dict):
            return event

        # -- Slim messages (same as before) --
        messages = snapshot.get("messages")
        slim_messages: list[dict[str, Any]] = []
        if isinstance(messages, list):
            for msg in messages:
                if not isinstance(msg, dict):
                    continue
                slim_msg: dict[str, Any] = {
                    "id": msg.get("id") or msg.get("message_id"),
                    "type": msg.get("type"),
                }
                tool_calls = msg.get("tool_calls")
                if isinstance(tool_calls, list):
                    slim_calls: list[dict[str, Any]] = []
                    for call in tool_calls:
                        if isinstance(call, dict):
                            slim_calls.append(
                                {
                                    "id": call.get("id"),
                                    "name": call.get("name"),
                                    "type": call.get("type"),
                                }
                            )
                    if slim_calls:
                        slim_msg["tool_calls"] = slim_calls
                slim_messages.append(slim_msg)

        # -- Merge tracked_documents with cached state -------------------------
        raw_docs = snapshot.get("tracked_documents", [])
        self._merge_docs(raw_docs)
        slim_docs: list[dict[str, Any]] = [doc.to_slim_dict() for doc in self._cached_docs]

        # Snapshots may contain either models or already serialized dictionaries.
        raw_proposals = snapshot.get("tracked_proposals", [])
        tracked_proposals: list[dict[str, Any]] = []
        if isinstance(raw_proposals, list):
            for proposal in raw_proposals:
                if isinstance(proposal, TrackedProposal):
                    tracked_proposals.append(proposal.model_dump())
                elif isinstance(proposal, dict):
                    tracked_proposals.append(proposal)

        # -- error_info pass through (None when no error)
        error_info_raw = snapshot.get("error_info")
        error_info_dict: dict[str, Any] | None = None
        if isinstance(error_info_raw, ErrorInfo):
            error_info_dict = error_info_raw.model_dump()
        elif isinstance(error_info_raw, dict):
            error_info_dict = error_info_raw

        event.snapshot = {
            "messages": slim_messages,
            "tracked_documents": slim_docs,
            "tracked_proposals": tracked_proposals,
            "user_query": snapshot.get("user_query", ""),
            "error_info": error_info_dict,
        }
        return event

    # ------------------------------------------------------------------

    def _merge_docs(self, raw: Any) -> None:
        """Update the internal document cache.

        - Full documents replace the cache; relevance updates patch it.
        - Entries may be models or serialized dictionaries.
        - Mixed / empty lists are handled gracefully.
        """
        if not isinstance(raw, list) or not raw:
            return

        updates: list[RelevanceUpdate] = []
        full_docs: list[TrackedDocument] = []
        for entry in raw:
            if isinstance(entry, dict):
                try:
                    if "doc_id" in entry:
                        entry = RelevanceUpdate.model_validate(entry)
                    elif "id" in entry:
                        entry = TrackedDocument.model_validate(entry)
                except ValidationError:
                    logger.warning("Ignoring invalid tracked document snapshot entry")
                    continue
            if isinstance(entry, RelevanceUpdate):
                updates.append(entry)
            elif isinstance(entry, TrackedDocument):
                full_docs.append(entry)

        if full_docs:
            # Full replacement (e.g. from the tool node or final snapshot)
            self._cached_docs = full_docs

        if updates:
            # Incremental patch – merge relevance results into cached docs
            by_id: dict[str, RelevanceUpdate] = {u.doc_id: u for u in updates}
            patched: list[TrackedDocument] = []
            for doc in self._cached_docs:
                if doc.id in by_id:
                    upd = by_id[doc.id]
                    doc = doc.model_copy(
                        update={
                            "is_checked": True,
                            "is_relevant": upd.is_relevant,
                            "relevance_reason": upd.reason,
                        }
                    )
                patched.append(doc)
            self._cached_docs = patched


def _get_langgraph_node(event: Any) -> str | None:
    """Return the ``langgraph_node`` metadata value for a raw event, or ``None``."""
    raw_event = getattr(event, "raw_event", None)
    if not isinstance(raw_event, dict):
        return None
    metadata = raw_event.get("metadata")
    if not isinstance(metadata, dict):
        return None
    return metadata.get("langgraph_node")


def _is_check_document_node(event: Any) -> bool:
    """Return True for non-snapshot events from check_document nodes.

    We want to suppress ``STEP_STARTED`` / ``STEP_FINISHED`` for
    ``check_document`` (they create UI noise) but we must **not** suppress
    ``STATE_SNAPSHOT`` events – the ``SnapshotStripper`` needs them to
    accumulate each ``RelevanceUpdate`` incrementally.
    """
    if getattr(event, "type", None) == "STATE_SNAPSHOT":
        return False
    return _get_langgraph_node(event) == "check_document"


_TEXT_MESSAGE_TYPES = {"TEXT_MESSAGE_START", "TEXT_MESSAGE_CONTENT", "TEXT_MESSAGE_END"}

# Only text messages from the ``model`` node after a tool call are meaningful.
# - First model pass (no tool call yet): may stream text before routing to guard → suppress.
# - Guard node (e.g. ``_generate_suggestions``): internal LLM call → suppress.
# - Capabilities / final model pass after a tool call: real answer → allow.
_TEXT_MESSAGE_ALLOWED_NODES = {"model"}


@router.post("/riskiagent", response_class=StreamingResponse)
async def invoke_riski_agent(input_data: RunAgentInput, request: Request) -> StreamingResponse:
    """Stream LangGraph events back to AG-UI clients."""

    encoder = EventEncoder(accept=request.headers.get("accept", ""))
    allowed_types = {
        "RUN_STARTED",
        "RUN_FINISHED",
        "STEP_STARTED",
        "STEP_FINISHED",
        "TOOL_CALL_START",
        "TOOL_CALL_ARGS",
        "TOOL_CALL_END",
        "STATE_SNAPSHOT",
        "TEXT_MESSAGE_CONTENT",
        "TEXT_MESSAGE_START",
        "TEXT_MESSAGE_END",
        "RUN_ERROR",
    }
    text_message_types = {"TEXT_MESSAGE_CONTENT", "TEXT_MESSAGE_START", "TEXT_MESSAGE_END"}
    strip_raw_event_types = {*text_message_types, "TOOL_CALL_ARGS"}

    snapshot_stripper = SnapshotStripper()

    async def event_generator() -> AsyncGenerator[bytes, None]:
        tool_call_seen = False
        run_finished_sent = False

        try:
            async for event in run_agent_traced(input_data, request):
                if event.type == "TOOL_CALL_START":
                    tool_call_seen = True
                run_finished_sent |= event.type == "RUN_FINISHED"

                if _is_check_document_node(event) or (
                    getattr(event, "type", None) in _TEXT_MESSAGE_TYPES
                    and (not tool_call_seen or _get_langgraph_node(event) not in _TEXT_MESSAGE_ALLOWED_NODES)
                ):
                    continue
                if event.type in allowed_types:
                    if event.type == "STATE_SNAPSHOT":
                        event = snapshot_stripper.strip(event)
                    if event.type in strip_raw_event_types:
                        event.raw_event = None
                    yield encode(encoder=encoder, event=event)
        except Exception as e:
            logger.error("Error in agent run: %s", e, exc_info=True)
            yield encode(encoder=encoder, event=RunErrorEvent(message="Ein interner Fehler ist aufgetreten."))
            return

        if not run_finished_sent:
            logger.warning("Stream ended without RUN_FINISHED for run_id=%s", input_data.run_id)

            yield encode(
                encoder=encoder,
                event=StepFinishedEvent(
                    type="STEP_FINISHED",
                    step_name="model",
                ),
            )

            yield encode(
                encoder=encoder,
                event=RunFinishedEvent(
                    type="RUN_FINISHED",
                    thread_id=input_data.thread_id,
                    run_id=input_data.run_id,
                ),
            )

    return StreamingResponse(event_generator(), media_type=encoder.get_content_type())
