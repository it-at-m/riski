import asyncio
import json
from logging import Logger
from typing import Any, Iterable

from app.utils.logging import getLogger
from langchain.tools import ToolException
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_openai import ChatOpenAI
from langfuse.model import TextPromptClient
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.prebuilt.tool_node import ToolInvocationError
from langgraph.types import Send
from openai import APITimeoutError, BadRequestError

from .state import (
    DocumentCheckInput,
    ErrorInfo,
    RelevanceUpdate,
    RiskiAgentState,
    RiskiAgentStateUpdate,
    TrackedDocument,
    TrackedProposal,
)
from .tools import (
    get_agent_capabilities,
    get_paper_time_series,
    latest_time_series_messages,
    retrieve_documents,
)
from .types import (
    AGENT_CAPABILITIES_PROMPT,
    CHECK_DOCUMENT_PROMPT_TEMPLATE,
    CHECK_DOCUMENT_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    DocumentRelevanceVerdict,
    StructuredAgentResponse,
    SuggestionsResponse,
)

logger: Logger = getLogger()


def filter_tracked_proposals(
    proposals: list[TrackedProposal],
    relevant_docs: list[TrackedDocument],
) -> list[TrackedProposal]:
    """Filter proposals to those linked to relevant documents.

    Proposals without ``source_document_ids`` are kept by default.
    """
    if not proposals:
        return []

    relevant_ids = {doc.id for doc in relevant_docs if doc.id}
    if not relevant_ids:
        return []

    filtered: list[TrackedProposal] = []
    for proposal in proposals:
        source_ids = proposal.source_document_ids
        if not source_ids or any(doc_id in relevant_ids for doc_id in source_ids):
            filtered.append(proposal)

    return filtered


NODE_MODEL = "model"
NODE_TOOLS = "tools"
NODE_GUARD = "guard"
NODE_CHECK_DOCUMENT = "check_document"
NODE_COLLECT_RESULTS = "collect_results"


def _extract_user_query(messages: list[AnyMessage]) -> str:
    """Return the content of the first HumanMessage in *messages*, or an empty string."""
    for msg in messages:
        if isinstance(msg, HumanMessage):
            return msg.content if isinstance(msg.content, str) else str(msg.content)
    return ""


def _is_capabilities_answer(messages: list[AnyMessage]) -> bool:
    """Return True if the last AIMessage was generated in response to get_agent_capabilities."""
    # Walk backwards: skip the last AIMessage (the answer), then look for the
    # capabilities ToolMessage as the very next message before it.
    found_last_ai = False
    for msg in reversed(messages):
        if not found_last_ai:
            if isinstance(msg, AIMessage) and not msg.tool_calls:
                found_last_ai = True
            continue
        # First message before the final AIMessage
        return isinstance(msg, ToolMessage) and msg.name == get_agent_capabilities.name
    return False


def _is_content_filter_error(exc: BadRequestError) -> bool:
    """Return True if a BadRequestError was caused by Azure's content filter."""
    try:
        body: dict[str, Any] = exc.body if isinstance(exc.body, dict) else {}  # type: ignore[assignment]
        inner: dict[str, Any] = body.get("innererror") or {}
        if inner.get("code") == "ResponsibleAIPolicyViolation":
            return True
    except Exception:
        pass
    return "ResponsibleAIPolicyViolation" in str(exc) or "content_filter" in str(exc)


def _route_after_model(state: RiskiAgentState) -> str:
    """Route after the model node.

    - error_info set (e.g. content filter) → END immediately
    - tool_calls present → "tools"
    - model just answered a capabilities question → END
    - tracked documents already checked & relevant → END  (final answer done)
    - no tool calls and no prior results → "guard" (will emit no-results)
    """
    if state.has_error:
        return END
    last_message = state["messages"][-1] if state["messages"] else None
    if isinstance(last_message, AIMessage) and last_message.tool_calls:
        return NODE_TOOLS
    if _is_capabilities_answer(state["messages"]):
        return END
    if isinstance(last_message, AIMessage) and latest_time_series_messages(state["messages"][:-1]):
        return END
    if state.has_documents and state.all_checked:
        return END
    return NODE_GUARD


def _route_after_collect(state: RiskiAgentState) -> str:
    """Route after collect_results: back to model if relevant docs exist, else end."""
    if state.has_error:
        return END
    return NODE_MODEL


def _latest_retrieval_messages(messages: list[AnyMessage]) -> list[ToolMessage]:
    """Return document-retrieval results from the current consecutive tool batch."""
    results = []
    for message in reversed(messages):
        if not isinstance(message, ToolMessage):
            break
        if message.name == retrieve_documents.name:
            results.append(message)
    return list(reversed(results))


def _has_retrieved_documents(messages: list[ToolMessage]) -> bool:
    return any(isinstance(msg.artifact, dict) and bool(msg.artifact.get("documents")) for msg in messages)


def _route_after_tools(state: RiskiAgentState) -> str:
    """Route after the tools node.

    - ``has_error`` is set (e.g. timeout) → END immediately, preserving error_info.
    - Mixed statistics and document results → guard when documents exist.
    - Statistics-only or capabilities results → model for the final answer.
    - Otherwise → guard as usual.
    """
    if state.has_error:
        return END
    last_message = state["messages"][-1] if state["messages"] else None
    if latest_time_series_messages(state["messages"]):
        retrieval_messages = _latest_retrieval_messages(state["messages"])
        return NODE_GUARD if _has_retrieved_documents(retrieval_messages) else NODE_MODEL
    if isinstance(last_message, ToolMessage) and last_message.name == get_agent_capabilities.name:
        return NODE_MODEL
    return NODE_GUARD


def _assume_relevant(doc_id: str, reason: str) -> dict[str, list[RelevanceUpdate]]:
    """Return a state update that marks a document as checked and relevant.

    Used as a safe fallback in all ``check_document`` error paths so that a
    single failing check never blocks the rest of the pipeline.
    """
    return {"tracked_documents": [RelevanceUpdate(doc_id=doc_id, is_relevant=True, reason=reason)]}


def _coerce_verdict(verdict_raw: Any, doc_name: str, doc_id: str) -> DocumentRelevanceVerdict:
    """Normalise the raw LLM output to a ``DocumentRelevanceVerdict``.

    ``with_structured_output`` should always return the correct type, but
    occasionally returns a plain dict or an unexpected object.  This helper
    handles all three cases so ``check_document`` stays readable.
    """
    if isinstance(verdict_raw, DocumentRelevanceVerdict):
        return verdict_raw
    if isinstance(verdict_raw, dict):
        logger.debug(
            "check_document: verdict_raw was dict for doc '%s' (id=%s): %r",
            doc_name,
            doc_id,
            verdict_raw,
        )
        return DocumentRelevanceVerdict(
            relevant=bool(verdict_raw.get("relevant", True)),
            reason=str(verdict_raw.get("reason", "Prüfung nicht eindeutig.")),
        )
    logger.warning(
        "check_document: Unexpected verdict_raw type %s for doc '%s' (id=%s): %r. Assuming relevant.",
        type(verdict_raw).__name__,
        doc_name,
        doc_id,
        verdict_raw,
    )
    return DocumentRelevanceVerdict(relevant=True, reason="Prüfung nicht eindeutig.")


def build_guard_nodes(
    chat_model: ChatOpenAI,
    relevance_check_model: ChatOpenAI,
    check_document_prompt_template: str | TextPromptClient = CHECK_DOCUMENT_PROMPT_TEMPLATE,
    snippet_size: int = 10_000,
    force_llm_timeout: bool = False,
):
    """Build and return the three guard-related node functions + fan-out router.

    Parameters
    ----------
    chat_model:
        The LLM to use for relevance checking and suggestion generation.
    check_document_prompt_template:
        Prompt template (str or Langfuse ``TextPromptClient``) for the
        per-document relevance check.
    snippet_size:
        Maximum number of characters from ``page_content`` to include in
        the relevance-check prompt.  Defaults to 10 000 characters.

    Returns
    -------
    tuple of (guard, fan_out_checks, check_document, collect_results)
        Ready to be wired into the main ``StateGraph``.
    """

    # ----- LLM-based suggestion generator -----------------------------------
    async def _generate_suggestions(user_query: str, config: RunnableConfig) -> list[str]:
        """Ask the LLM to suggest 2–3 alternative search queries.

        Uses structured output so the result is a clean list without any
        prompt-engineering needed for list parsing.  The capabilities text
        from the runnable config is included so suggestions stay within the
        agent's actual knowledge scope.
        Returns an empty list on any failure so callers never have to handle errors.
        """
        try:
            capabilities_text: str = config.get("configurable", {}).get("agent_capabilities", AGENT_CAPABILITIES_PROMPT)
            suggestion_model = chat_model.with_structured_output(SuggestionsResponse)
            response = await suggestion_model.ainvoke(
                [
                    SystemMessage(
                        content=(
                            "Du hilfst Nutzern des Rats-Informations-Systems (RIS) der Stadt München "
                            "bessere Suchanfragen zu formulieren. "
                            "Schlage 2 bis 3 alternative, konkretere Suchbegriffe oder Umformulierungen vor, "
                            "die im RIS der Stadt München erfolgreich sein könnten. "
                            "Halte dich dabei strikt an die Fähigkeiten und die Wissensbasis des Agenten:\n\n"
                            f"{capabilities_text}"
                        )
                    ),
                    HumanMessage(
                        content=(
                            f'Die Suche nach "{user_query}" hat keine passenden Dokumente geliefert. Schlage alternative Suchanfragen vor.'
                        )
                    ),
                ]
            )
            if isinstance(response, SuggestionsResponse):
                return response.suggestions[:3]
            return []
        except APITimeoutError:
            logger.warning("_generate_suggestions timed out; returning empty suggestions.")
            return []
        except Exception:
            logger.warning("Could not generate query suggestions.", exc_info=True)
            return []

    # ----- guard node: validate state and extract user query -----
    async def guard(state: RiskiAgentState, config: RunnableConfig) -> dict[str, Any]:
        """Validate that tools were called and documents are present in state.

        ``tracked_documents`` and ``tracked_proposals`` are already written
        by the custom ``run_tools`` node.  This node only:
        1. Handles the edge case where no tool was called.
        2. Handles the edge case where the tool returned zero documents.
        3. Ensures ``user_query`` / ``initial_question`` are set.
        """
        messages = state["messages"]
        has_any_tool_call = any(isinstance(m, ToolMessage) for m in messages)

        # If the only tool called was get_agent_capabilities, the answer was
        # already generated – guard should never be reached in this case, but
        # defend against it here to avoid a false no_tool_call error.
        if has_any_tool_call and all(
            isinstance(m, ToolMessage) and m.name == get_agent_capabilities.name for m in messages if isinstance(m, ToolMessage)
        ):
            logger.warning("Guard reached after get_agent_capabilities – this should not happen. Skipping.")
            return {}

        # Extract user query early – needed for suggestions in all error branches
        user_query = state.get("user_query", "") or state.get("initial_question", "") or _extract_user_query(messages)

        if not has_any_tool_call:
            logger.warning("Guard: Model did not call any tool. Returning no-results response.")
            suggestions = await _generate_suggestions(user_query, config) if user_query else []
            return {
                "error_info": ErrorInfo(
                    error_type="no_tool_call",
                    message="Das Modell hat kein Werkzeug aufgerufen. Bitte versuchen Sie es mit einer konkreteren Frage.",
                    suggestions=suggestions,
                ),
            }

        if not state.tracked_documents:
            logger.info("Guard: Tool returned no documents. Returning no-results response.")
            suggestions = await _generate_suggestions(user_query, config) if user_query else []
            return {
                "error_info": ErrorInfo(
                    error_type="no_documents_found",
                    message="Es wurden leider keine Dokumente zu Ihrer Anfrage gefunden. Versuchen Sie es mit anderen Suchbegriffen.",
                    suggestions=suggestions,
                ),
            }

        return {
            "user_query": user_query,
            "initial_question": user_query,
        }

    # ----- fan-out conditional edge (Send per document) -----
    def fan_out_checks(state: RiskiAgentState) -> list[Send]:
        """Create a ``Send`` per tracked document for parallel relevance checking.

        If the guard already set error_info (no docs / no tool call),
        skip the fan-out and go straight to collect_results.
        """
        if state.has_error:
            return [Send(NODE_COLLECT_RESULTS, state)]

        return [
            Send(
                NODE_CHECK_DOCUMENT,
                DocumentCheckInput(
                    doc_index=i,
                    doc=doc.model_dump(),
                    user_query=state["user_query"],
                ),
            )
            for i, doc in enumerate(state.tracked_documents)
        ]

    # ----- check_document node (runs once per document via Send) -----
    async def check_document(state: DocumentCheckInput) -> dict[str, list[RelevanceUpdate]]:
        """Check a single document for relevance using the LLM.

        Returns a ``RelevanceUpdate`` which the custom reducer on
        ``tracked_documents`` will merge back into the main list.
        """
        # --- Phase 1: unpack state -------------------------------------------
        # Guard against unexpected state shapes (e.g. LangGraph passing a
        # different object type via Send) before any further processing.
        try:
            doc = state["doc"]
            user_query = state["user_query"]
        except Exception:
            logger.error(
                "check_document: Unexpected state shape – could not extract 'doc'/'user_query'. "
                "State type: %s, repr: %r. Assuming relevant.",
                type(state).__name__,
                state,
                exc_info=True,
            )
            return _assume_relevant("", "Unerwartetes State-Format, Dokument wird beibehalten.")

        doc_id: str = doc.get("id", "") if isinstance(doc, dict) else ""
        metadata: dict = doc.get("metadata", {}) if isinstance(doc, dict) else {}
        doc_name: str = metadata.get("name", metadata.get("title", doc_id or "Dokument"))
        page_content: str = doc.get("page_content", "") if isinstance(doc, dict) else ""
        snippet: str = page_content[:snippet_size]

        # --- Phase 2: build the relevance-check prompt -----------------------
        try:
            if isinstance(check_document_prompt_template, TextPromptClient):
                check_prompt: str = check_document_prompt_template.compile(
                    user_query=user_query,
                    doc_name=doc_name,
                    snippet=snippet,
                )
            else:
                check_prompt = check_document_prompt_template.format(
                    user_query=user_query,
                    doc_name=doc_name,
                    snippet=snippet,
                )
        except Exception:
            logger.error(
                "check_document: Failed to compile prompt for doc '%s' (id=%s). Template type: %s, user_query=%r, snippet_len=%d",
                doc_name,
                doc_id,
                type(check_document_prompt_template).__name__,
                user_query,
                len(snippet),
                exc_info=True,
            )
            return _assume_relevant(doc_id, "Prompt-Kompilierung fehlgeschlagen, Dokument wird beibehalten.")

        if not isinstance(check_prompt, str):
            logger.error(
                "check_document: Prompt compilation returned unexpected type %s for doc '%s' (id=%s). repr: %r, template type: %s",
                type(check_prompt).__name__,
                doc_name,
                doc_id,
                check_prompt,
                type(check_document_prompt_template).__name__,
            )
            return _assume_relevant(doc_id, "Prompt-Kompilierung fehlgeschlagen, Dokument wird beibehalten.")

        # --- Phase 3: LLM relevance check ------------------------------------
        relevance_model = relevance_check_model.with_structured_output(DocumentRelevanceVerdict)
        try:
            if force_llm_timeout:
                raise APITimeoutError.__new__(APITimeoutError)
            verdict_raw = await relevance_model.ainvoke(
                [
                    SystemMessage(content=CHECK_DOCUMENT_SYSTEM_PROMPT),
                    HumanMessage(content=check_prompt),
                ]
            )
            verdict = _coerce_verdict(verdict_raw, doc_name, doc_id)
        except APITimeoutError:
            logger.error(
                "check_document: LLM relevance check timed out for doc '%s' (id=%s). Assuming relevant.",
                doc_name,
                doc_id,
            )
            return _assume_relevant(doc_id, "Zeitüberschreitung bei der Relevanzprüfung, Dokument wird beibehalten.")
        except Exception as exc:
            logger.error(
                "check_document: LLM relevance check failed for doc '%s' (id=%s). Exception type: %s, repr: %r. Assuming relevant.",
                doc_name,
                doc_id,
                type(exc).__name__,
                exc,
                exc_info=True,
            )
            return _assume_relevant(doc_id, "Prüfung fehlgeschlagen, Dokument wird beibehalten.")

        # --- Phase 4: emit result --------------------------------------------
        if verdict.relevant:
            logger.debug("check_document: '%s' is relevant: %s", doc_name, verdict.reason)
        else:
            logger.info("check_document: '%s' is NOT relevant: %s", doc_name, verdict.reason)

        return {"tracked_documents": [RelevanceUpdate(doc_id=doc_id, is_relevant=verdict.relevant, reason=verdict.reason)]}

    # ----- collect_results node (convergence after fan-out) -----
    async def collect_results(state: RiskiAgentState, config: RunnableConfig) -> dict[str, Any]:
        """Check tracked documents for relevance results and route accordingly.

        After the reducer has merged all ``RelevanceUpdate`` entries, this
        node simply inspects ``state.tracked_documents`` using the
        convenience properties.
        """
        # If the guard already short-circuited, just pass through
        if state.has_error:
            return {}

        total = len(state.tracked_documents)
        relevant = state.relevant_documents
        logger.info("Guard: %d/%d documents passed relevance check.", len(relevant), total)

        if not relevant:
            if latest_time_series_messages(state["messages"]) and _latest_retrieval_messages(state["messages"]):
                # The statistics are still usable even if no document passed the guard.
                return {"tracked_proposals": []}
            logger.info("Guard: No documents survived relevance check. Returning no-results response.")
            rejection_reasons = [
                {"name": d.metadata.get("name", d.metadata.get("title", d.id or "Dokument")), "reason": d.relevance_reason}
                for d in state.tracked_documents
                if d.is_checked and not d.is_relevant
            ]
            user_query = state.get("user_query", "") or state.get("initial_question", "")
            suggestions = await _generate_suggestions(user_query, config)
            return {
                "error_info": ErrorInfo(
                    error_type="no_relevant_documents",
                    message="Es wurden Dokumente gefunden, aber keines davon war für Ihre Anfrage relevant. Versuchen Sie es mit einer präziseren Frage.",
                    suggestions=suggestions,
                    details={
                        "total_checked": total,
                        "reasons": rejection_reasons,
                    },
                ),
            }

        filtered_proposals = filter_tracked_proposals(state.tracked_proposals, relevant)
        if filtered_proposals != state.tracked_proposals:
            return {"tracked_proposals": filtered_proposals}

        # State already contains the updated tracked_documents with
        # is_checked/is_relevant flags – nothing else to write.
        return {}

    return guard, fan_out_checks, check_document, collect_results


def _sanitize_messages(messages: list[AnyMessage]) -> list[AnyMessage]:
    """Remove any ToolMessages that are not preceded by an AIMessage with matching tool_calls.

    OpenAI rejects a message sequence where a ``ToolMessage`` appears without a
    directly preceding ``AIMessage`` that contains the corresponding ``tool_call_id``.
    This can happen when the message history is reconstructed across turns (e.g.
    after the generation pass strips ToolMessages but leaves AIMessages with
    tool_calls, or vice-versa).
    """
    # Collect all tool_call_ids that are covered by an AIMessage in the list
    covered_ids: set[str] = set()
    for msg in messages:
        if isinstance(msg, AIMessage):
            for tc in msg.tool_calls or []:
                if tc.get("id"):
                    covered_ids.add(str(tc["id"]))

    sanitized: list[AnyMessage] = []
    for msg in messages:
        if isinstance(msg, ToolMessage):
            if msg.tool_call_id not in covered_ids:
                logger.debug("Dropping orphan ToolMessage (tool_call_id=%s)", msg.tool_call_id)
                continue
        sanitized.append(msg)

    # Also drop AIMessages whose tool_calls have no matching ToolMessage response
    # (avoids the reverse problem: AIMessage with tool_calls but no ToolMessage)
    tool_message_ids: set[str] = {msg.tool_call_id for msg in sanitized if isinstance(msg, ToolMessage)}
    result: list[AnyMessage] = []
    for msg in sanitized:
        if isinstance(msg, AIMessage) and msg.tool_calls:
            missing = [tc["id"] for tc in msg.tool_calls if tc["id"] not in tool_message_ids]
            if missing:
                logger.debug("Dropping AIMessage with unmatched tool_call_ids: %s", missing)
                continue
        result.append(msg)
    return result


def build_riski_graph(
    chat_model: ChatOpenAI,
    relevance_check_model: ChatOpenAI,
    tools: Iterable[Any],
    system_prompt: str = SYSTEM_PROMPT,
    check_document_prompt_template: str | TextPromptClient = CHECK_DOCUMENT_PROMPT_TEMPLATE,
    snippet_size: int = 10_000,
    force_llm_timeout: bool = False,
) -> StateGraph:
    """Build the RISKI agent graph with core nodes and guard pipeline."""
    tools = list(tools)
    model_with_tools = chat_model.bind_tools(tools)
    if any(getattr(tool, "name", None) == get_paper_time_series.name for tool in tools):
        system_prompt += (
            "\n\nFor questions about paper counts, trends, or time series, use get_paper_time_series "
            "instead of retrieve_documents. For questions requiring both statistics and content, call both tools. "
            "This overrides any earlier requirement to always retrieve documents for statistics-only questions. "
            "Use Stadtratsantrag for council motions and Stadtratsanfrage for council inquiries. "
            "For relative date ranges use concrete inclusive dates; do not guess an ambiguous legislative term. "
            "The time series counts stored RIS paper dates, not independently verified submission dates."
        )
    system_message = SystemMessage(content=system_prompt)

    # -- Node: call the model --
    async def call_model(state: RiskiAgentState) -> RiskiAgentStateUpdate:
        """Invoke the LLM.

        When relevant documents are available in state (after the guard),
        they are injected directly into the prompt — no ToolMessage parsing.
        On the first call (no documents yet) the model decides which tool to call.
        """
        relevant_docs = state.relevant_documents

        # Database statistics are already grounded; they do not need document relevance checks.
        time_series_messages = latest_time_series_messages(state["messages"])
        retrieval_messages = _latest_retrieval_messages(state["messages"])
        has_checked_documents = bool(
            retrieval_messages and _has_retrieved_documents(retrieval_messages) and state.all_checked and relevant_docs
        )
        if time_series_messages and not has_checked_documents:
            history = [
                msg
                for msg in _sanitize_messages(state["messages"])
                if not isinstance(msg, (ToolMessage, AIMessage)) or (isinstance(msg, AIMessage) and not msg.tool_calls)
            ]
            statistics = [{"status": getattr(msg, "status", "success"), "result": msg.content} for msg in time_series_messages]
            retrieval_context = ""
            if retrieval_messages:
                retrieval_statuses = [getattr(msg, "status", "success") for msg in retrieval_messages]
                retrieval_context = (
                    "Document retrieval was also requested but no relevant documents are available. "
                    "Report failed searches as failures, not as successful searches with no results. "
                    f"Retrieval statuses: {json.dumps(retrieval_statuses)}. "
                )
            statistics_message = HumanMessage(
                content=(
                    "Answer the statistical part of the user's question using only the following database results. "
                    "Do not invent numbers, document links or claims about database completeness. "
                    "Zero counts mean no matching stored records, not proof of no real-world activity. "
                    "If a tool failed, explain its error and how to correct the request when possible. "
                    "Use the user's language. Return a concise answer, optionally with a Markdown table.\n"
                    + retrieval_context
                    + json.dumps(statistics, ensure_ascii=False)
                )
            )
            try:
                if force_llm_timeout:
                    raise APITimeoutError.__new__(APITimeoutError)
                response = await chat_model.ainvoke([system_message, *history, statistics_message])
            except APITimeoutError:
                logger.warning("call_model: paper time-series generation timed out.")
                return {
                    "messages": [],
                    "error_info": ErrorInfo(
                        error_type="timeout",
                        message="Die Anfrage hat zu lange gedauert. Bitte versuchen Sie es in Kürze erneut.",
                    ),
                }
            return {"messages": [response]}

        # -- Capabilities pass: model was routed back after get_agent_capabilities --
        # With add_messages the full history is intact, so state["messages"] already
        # contains the correct [... HumanMessage, AIMessage(tool_calls), ToolMessage]
        # sequence that OpenAI expects.
        last_message = state["messages"][-1] if state["messages"] else None
        if isinstance(last_message, ToolMessage) and last_message.name == get_agent_capabilities.name:
            # The capabilities ToolMessage is already in state["messages"] (added by run_tools via
            # add_messages).  _sanitize_messages ensures no orphan tool-call pairs exist before
            # we hand the history to the LLM.
            caps_messages: list[AnyMessage] = [system_message, *_sanitize_messages(state["messages"])]
            logger.debug(
                "Capabilities pass message sequence: %s",
                [type(m).__name__ for m in caps_messages],
            )
            try:
                if force_llm_timeout:
                    raise APITimeoutError.__new__(APITimeoutError)
                response = await chat_model.ainvoke(caps_messages)
            except APITimeoutError:
                logger.warning("call_model: capabilities-pass LLM call timed out.")
                return {
                    "messages": [],
                    "error_info": ErrorInfo(
                        error_type="timeout",
                        message="Die Anfrage hat zu lange gedauert. Bitte versuchen Sie es in Kürze erneut.",
                    ),
                }
            return {"messages": [response]}
        if relevant_docs:
            # -- Generation pass: we have guard-filtered documents --
            # Build a clean prompt: keep only non-ToolMessages from history
            # (OpenAI rejects AIMessage(tool_calls) without a matching ToolMessage
            # if that pair is mixed with injected document messages), then append
            # the retrieved documents as a synthetic context message.
            synthetic_context = HumanMessage(
                content="Nutze die folgenden gefilterten Dokumente und Vorschläge, um die Nutzerfrage zu beantworten."
            )
            docs_payload = {
                "documents": [d.model_dump(mode="json", exclude={"is_checked", "is_relevant", "relevance_reason"}) for d in relevant_docs],
                "proposals": [p.model_dump(mode="json") for p in state.tracked_proposals],
            }
            if time_series_messages and retrieval_messages:
                docs_payload["time_series"] = [
                    {"status": getattr(msg, "status", "success"), "result": msg.content} for msg in time_series_messages
                ]
                synthetic_context = HumanMessage(
                    content=(
                        "Answer using the relevant documents and time-series results below. "
                        "Copy counts exactly, explain tool errors and possible corrections, and do not invent numbers or document links. "
                        "Zero counts mean no matching stored records, not proof of no real-world activity. "
                        "Do not claim database completeness or infer submission dates from stored paper dates."
                    )
                )
            docs_message = HumanMessage(content=json.dumps(docs_payload))

            # Strip AIMessage(tool_calls)/ToolMessage pairs — they are no longer
            # meaningful and would make the sequence invalid for the generation call.
            # _sanitize_messages is applied first to remove any orphan tool-call pairs
            # (e.g. from multi-turn conversations stored in the checkpointer), then we
            # additionally drop all ToolMessages and AIMessages that still carry tool_calls
            # so the generation prompt is a clean human/assistant dialogue.
            base_messages = [
                msg
                for msg in _sanitize_messages(state["messages"])
                if not isinstance(msg, (ToolMessage, AIMessage)) or (isinstance(msg, AIMessage) and not msg.tool_calls)
            ]

            messages = [system_message, *base_messages, synthetic_context, docs_message]
            structured_model = chat_model.with_structured_output(StructuredAgentResponse)
            try:
                if force_llm_timeout:
                    raise APITimeoutError.__new__(APITimeoutError)
                response = await structured_model.ainvoke(messages)
                try:
                    if isinstance(response, StructuredAgentResponse):
                        content = json.dumps(response.model_dump())
                    elif isinstance(response, dict):
                        content = json.dumps(response)
                    elif isinstance(response, str):
                        content = response
                    else:
                        content = json.dumps({"response": str(response)})
                except (TypeError, ValueError):
                    logger.warning(
                        "Structured generation parse failed, returning raw response.",
                        exc_info=True,
                    )
                    content = str(response)
            except APITimeoutError:
                logger.warning("call_model: structured generation timed out.")
                return {
                    "error_info": ErrorInfo(
                        error_type="timeout",
                        message="Die Anfrage hat zu lange gedauert. Bitte versuchen Sie es in Kürze erneut.",
                    )
                }
            except Exception:
                logger.warning(
                    "Structured generation failed, returning safe response.",
                    exc_info=True,
                )
                content = json.dumps(
                    {
                        "error": "structured_generation_failed",
                        "response": "Antwort konnte nicht strukturiert erzeugt werden.",
                    }
                )

            ai_msg = AIMessage(content=content)
            return {"messages": [ai_msg]}

        # -- First pass: extract user query and let the model decide which tool(s) to call --
        user_query = state.get("user_query", "") or state.get("initial_question", "") or _extract_user_query(state["messages"])

        messages = [system_message, *_sanitize_messages(state["messages"])]
        try:
            if force_llm_timeout:
                raise APITimeoutError.__new__(APITimeoutError)
            response = await model_with_tools.ainvoke(messages)
        except APITimeoutError:
            logger.warning("call_model: first-pass LLM call timed out.")
            return {
                "error_info": ErrorInfo(
                    error_type="timeout",
                    message="Die Anfrage hat zu lange gedauert. Bitte versuchen Sie es in Kürze erneut.",
                )
            }
        except BadRequestError as e:
            if _is_content_filter_error(e):
                logger.warning("Content policy violation for user query.", exc_info=True)
                return {
                    "error_info": ErrorInfo(
                        error_type="content_policy_violation",
                        message=(
                            "Ihre Anfrage konnte aufgrund der Inhaltsrichtlinien nicht verarbeitet werden. "
                            "Bitte stellen Sie eine andere Frage."
                        ),
                    )
                }
            raise

        result = RiskiAgentStateUpdate(messages=[response])
        if user_query:
            result["user_query"] = user_query
            result["initial_question"] = user_query
        return result

    # -- Node: run tools and write tracked state directly --
    def handle_tool_error(error: ToolException) -> str:
        if isinstance(error, ToolInvocationError) and error.tool_name == get_paper_time_series.name:
            # ToolNode filters model-level validation errors, including the range limit.
            messages = [detail["msg"] for detail in error.source.errors(include_input=False, include_url=False) if not detail["loc"]]
            if messages:
                return f"{error.message}\n" + "\n".join(messages)
        return str(error)

    tool_node = ToolNode(tools, handle_tool_errors=handle_tool_error)

    async def run_tools(state: RiskiAgentState) -> RiskiAgentStateUpdate:
        """Run tools via ToolNode and extract tracked state from the artifact.

        This replaces the plain ``ToolNode`` so that ``tracked_documents``
        and ``tracked_proposals`` are written to state immediately —
        no extra guard parsing step needed.

        Special case: if ``get_agent_capabilities`` was called, the capabilities
        text is used to synthesize a final ``AIMessage`` directly — no second
        LLM call is required and the message history stays clean.
        """
        # Delegate actual tool execution to the standard ToolNode.
        # Wrap in try/except because ToolNode's built-in error handler for
        # content_and_artifact tools can itself raise when it receives a
        # ToolException, letting the raw exception escape ainvoke.
        try:
            result: dict[str, Any] = await tool_node.ainvoke(state)
        except asyncio.TimeoutError:
            logger.error("run_tools: tool raised TimeoutError outside ToolNode error handler.")
            return {
                "messages": [],
                "error_info": ErrorInfo(
                    error_type="timeout",
                    message="Die Anfrage hat zu lange gedauert. Bitte versuchen Sie es in Kürze erneut.",
                ),
            }
        except Exception as exc:
            # ToolNode's error handler for content_and_artifact tools can itself
            # raise (known LangGraph bug).  Detect a TIMEOUT: ToolException by
            # inspecting the exception message; treat everything else as a hard error.
            exc_str = str(exc)
            if "TIMEOUT:" in exc_str:
                logger.error("run_tools: ToolException with TIMEOUT escaped ToolNode: %s", exc_str)
                return {
                    "messages": [],
                    "error_info": ErrorInfo(
                        error_type="timeout",
                        message="Die Anfrage hat zu lange gedauert. Bitte versuchen Sie es in Kürze erneut.",
                    ),
                }
            raise
        tool_messages: list[ToolMessage] = result.get("messages", [])

        # -- Check for timeout errors signalled by the tool -------------------
        for msg in tool_messages:
            if isinstance(msg, ToolMessage) and isinstance(msg.content, str) and msg.content.startswith("TIMEOUT:"):
                logger.warning("Tool '%s' timed out: %s", msg.name, msg.content)
                return {
                    "messages": tool_messages,
                    "error_info": ErrorInfo(
                        error_type="timeout",
                        message=("Die Anfrage hat zu lange gedauert. Bitte versuchen Sie es in Kürze erneut."),
                    ),
                }

        # -- Short-circuit for get_agent_capabilities -------------------------
        for msg in tool_messages:
            if isinstance(msg, ToolMessage) and msg.name == get_agent_capabilities.name and not latest_time_series_messages(tool_messages):
                # Return only the ToolMessage – the model node will do the final LLM call
                return {"messages": [msg]}

        # -- Normal path: extract tracked state from the artifact(s) ----------
        tracked_docs: list[TrackedDocument] = []
        tracked_proposals: list[TrackedProposal] = []

        for msg in tool_messages:
            if not isinstance(msg, ToolMessage) or not isinstance(msg.artifact, dict):
                continue
            for d in msg.artifact.get("documents", []):
                if isinstance(d, dict):
                    tracked_docs.append(TrackedDocument(**d))
            for p in msg.artifact.get("proposals", []):
                if isinstance(p, dict):
                    tracked_proposals.append(TrackedProposal(**p))

        state_update: RiskiAgentStateUpdate = {"messages": tool_messages}
        if tracked_docs:
            state_update["tracked_documents"] = tracked_docs
        if tracked_proposals:
            state_update["tracked_proposals"] = tracked_proposals

        return state_update

    # -- Build the guard nodes --
    guard, fan_out_checks, check_document, collect_results = build_guard_nodes(
        chat_model,
        relevance_check_model,
        check_document_prompt_template=check_document_prompt_template,
        snippet_size=snippet_size,
        force_llm_timeout=force_llm_timeout,
    )

    graph = StateGraph(RiskiAgentState)

    graph.add_node(NODE_MODEL, call_model)
    graph.add_node(NODE_TOOLS, run_tools)
    graph.add_node(NODE_GUARD, guard)
    graph.add_node(NODE_CHECK_DOCUMENT, check_document)
    graph.add_node(NODE_COLLECT_RESULTS, collect_results)

    graph.add_edge(START, NODE_MODEL)
    graph.add_conditional_edges(NODE_MODEL, _route_after_model, {NODE_TOOLS: NODE_TOOLS, NODE_GUARD: NODE_GUARD, END: END})
    graph.add_conditional_edges(NODE_TOOLS, _route_after_tools, {NODE_MODEL: NODE_MODEL, NODE_GUARD: NODE_GUARD, END: END})
    graph.add_conditional_edges(NODE_GUARD, fan_out_checks, [NODE_CHECK_DOCUMENT, NODE_COLLECT_RESULTS])
    graph.add_edge(NODE_CHECK_DOCUMENT, NODE_COLLECT_RESULTS)
    graph.add_conditional_edges(NODE_COLLECT_RESULTS, _route_after_collect, {NODE_MODEL: NODE_MODEL, END: END})

    return graph
