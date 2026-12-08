import asyncio
import json
from datetime import date
from logging import Logger
from typing import Literal, TypedDict

from app.utils.logging import getLogger
from core.db.council_member_activity import CouncilMemberActivityResult, query_council_member_activity
from core.model.data_models import File, PaperTypeEnum
from langchain.tools import ToolException, ToolRuntime, tool
from langchain_core.documents import Document
from langchain_core.messages import AnyMessage, ToolMessage
from langchain_core.runnables import RunnableConfig, RunnableLambda
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import defer, selectinload
from sqlmodel import select

from .state import TrackedDocument, TrackedProposal
from .types import AGENT_CAPABILITIES_PROMPT, AgentContext

logger: Logger = getLogger()


class RetrieveDocumentsArgs(BaseModel):
    query: str = Field(description="The search query string.")


class RetrieveDocumentsArtifact(TypedDict):
    """Shape of the artifact returned to the agent (plain dicts for state)."""

    documents: list[dict]
    proposals: list[dict]


async def get_proposals(
    documents: list[Document],
    db_sessionmaker: async_sessionmaker,
    config: RunnableConfig,
    db_query_timeout_seconds: int,
    db_query_total_timeout_seconds: int,
    force_db_timeout: bool = False,
) -> list[TrackedProposal]:
    """Fetch proposals related to the given documents from the database.

    Args:
        documents (list[Document]): List of documents to find related proposals for.
        db_sessionmaker (async_sessionmaker): The async session maker for database access.
        db_query_timeout_seconds (int): Per-statement asyncio timeout for the database query (seconds).
        db_query_total_timeout_seconds (int): Total asyncio timeout including connection overhead (seconds).
        force_db_timeout (bool): If True, immediately raise TimeoutError (for testing).

    Returns:
        list[TrackedProposal]: A list of proposals related to the documents.
    """
    proposals_by_key: dict[tuple[str, str], TrackedProposal] = {}
    if documents:
        file_ids = {doc.id for doc in documents}
        logger.debug(f"Fetching proposals for file IDs: {file_ids}")

        if force_db_timeout:
            raise asyncio.TimeoutError("forced DB timeout for testing")

        async with db_sessionmaker() as db_session:
            try:

                async def call_db(_):
                    result = await asyncio.wait_for(
                        db_session.execute(
                            select(File)
                            .where(File.db_id.in_(file_ids))
                            .options(
                                selectinload(File.papers),
                                defer(File.text),
                                defer(File.content),
                                defer(File.embed),
                            ),  # type: ignore[arg-type, attr-defined]
                        ),
                        timeout=db_query_total_timeout_seconds,
                    )
                    files = result.scalars().all()
                    return files

                files = await RunnableLambda(call_db).ainvoke(None, config)  # type: ignore
            except asyncio.TimeoutError:
                logger.error(
                    f"get_proposals timed out waiting for DB query (timeout={db_query_total_timeout_seconds}s, file_ids={file_ids})"
                )
                raise

            logger.debug(f"Look for proposals in {len(files)} files from db.")
            for f in files:
                if not f.papers:
                    continue
                file_id = str(f.db_id)
                for p in f.papers:
                    if p.paper_type != "Stadtratsantrag":
                        continue
                    key = (str(p.reference or ""), str(p.id or ""))
                    existing = proposals_by_key.get(key)
                    if existing:
                        if file_id not in existing.source_document_ids:
                            existing.source_document_ids.append(file_id)
                    else:
                        proposals_by_key[key] = TrackedProposal(
                            identifier=str(p.reference or ""),
                            name=str(p.name or ""),
                            subject=str(p.subject or ""),
                            date=p.date.isoformat() if p.date else None,
                            risUrl=str(p.id or ""),
                            source_document_ids=[file_id],
                        )
    return list(proposals_by_key.values())


@tool(
    description="Retrieve relevant documents and proposals based on a query.",
    args_schema=RetrieveDocumentsArgs,
    parse_docstring=False,
    # Use content_and_artifact so the raw dict is available in on_tool_end as `artifact`
    response_format="content_and_artifact",
)
async def retrieve_documents(
    query: str, runtime: ToolRuntime[AgentContext], config: RunnableConfig
) -> tuple[str, RetrieveDocumentsArtifact]:
    """
    Retrieve relevant documents and proposals based on a query.

    The artifact carries ``TrackedDocument`` / ``TrackedProposal`` dicts
    so the guard node can write them directly into state without parsing
    message content.
    """
    try:
        logger.info(f"Retrieving documents for query: {query}")
        if runtime.context is None:
            vectorstore = config["configurable"]["vectorstore"]
            db_sessionmaker = config["configurable"]["db_sessionmaker"]
            top_k_docs = config["configurable"]["top_k_docs"]
            db_query_timeout_seconds = config["configurable"]["db_query_timeout_seconds"]
            db_query_total_timeout_seconds = config["configurable"]["db_query_total_timeout_seconds"]
            vectorstore_timeout_seconds = config["configurable"]["vectorstore_timeout_seconds"]
            force_vectorstore_timeout: bool = config["configurable"].get("force_vectorstore_timeout", False)
            force_db_timeout: bool = config["configurable"].get("force_db_timeout", False)
        else:
            vectorstore = runtime.context["vectorstore"]
            db_sessionmaker = runtime.context["db_sessionmaker"]
            top_k_docs = runtime.context["top_k_docs"]
            db_query_timeout_seconds = runtime.context["db_query_timeout_seconds"]
            db_query_total_timeout_seconds = runtime.context["db_query_total_timeout_seconds"]
            vectorstore_timeout_seconds = runtime.context["vectorstore_timeout_seconds"]
            force_vectorstore_timeout = runtime.context.get("force_vectorstore_timeout", False)
            force_db_timeout = runtime.context.get("force_db_timeout", False)
            logger.debug(f"Using context: {runtime.context} of type {type(runtime.context)}")

        # Step 1: Perform similarity search in the vector store
        if force_vectorstore_timeout:
            raise asyncio.TimeoutError("forced vectorstore timeout for testing")
        try:

            async def call_vectorstore(_):
                docs: list[Document] = await asyncio.wait_for(
                    vectorstore.asimilarity_search(query=query, k=top_k_docs),
                    timeout=vectorstore_timeout_seconds,
                )
                return docs

            docs = await RunnableLambda(call_vectorstore).ainvoke(None, config)  # type: ignore
        except asyncio.TimeoutError:
            logger.error(f"retrieve_documents timed out waiting for vector store (timeout={vectorstore_timeout_seconds}s)")
            raise ToolException("TIMEOUT: vector store query timed out")
        logger.debug(f"Retrieved {len(docs)} documents:\n{[doc.metadata for doc in docs]}")

        if not docs:
            logger.info("No documents found for query.")
            empty_artifact: RetrieveDocumentsArtifact = {"documents": [], "proposals": []}
            return json.dumps({"documents": [], "proposals": []}), empty_artifact

        # Step 2: Fetch related proposals from the database
        logger.info("Get proposals for retrieved documents")
        proposals: list[TrackedProposal] = await get_proposals(
            docs,
            db_sessionmaker,
            config,
            db_query_timeout_seconds,
            db_query_total_timeout_seconds,
            force_db_timeout=force_db_timeout,
        )

        # Build TrackedDocument entries (is_checked=False, is_relevant=True by default)
        tracked_docs = [TrackedDocument(id=doc.id or "", page_content=doc.page_content, metadata=doc.metadata) for doc in docs]

        # Artifact carries serialised TrackedDocument / TrackedProposal dicts
        artifact: RetrieveDocumentsArtifact = {
            "documents": [d.model_dump() for d in tracked_docs],
            "proposals": [p.model_dump() for p in proposals],
        }

        # Content is a human-readable summary for the ToolMessage text
        content_summary = json.dumps(
            {
                "documents": [{"id": d.id, "name": d.metadata.get("name", d.id)} for d in tracked_docs],
                "proposals": [{"identifier": p.identifier, "name": p.name} for p in proposals],
            }
        )

        return content_summary, artifact
    except asyncio.TimeoutError:
        logger.error(f"retrieve_documents timed out waiting for DB query (timeout={db_query_total_timeout_seconds}s)")
        raise ToolException("TIMEOUT: database query timed out")
    except Exception as e:
        logger.error(f"Error in retrieve_documents tool: {e}", exc_info=True)
        raise ToolException(f"Failed to retrieve documents: {str(e)}")


class GetAgentCapabilitiesArgs(BaseModel):
    """No arguments needed – the tool returns static capability information."""


@tool(
    description=(
        "Return information about the RISKI agent's current knowledge base, capabilities, and the topics it can answer questions about."
    ),
    args_schema=GetAgentCapabilitiesArgs,
    parse_docstring=False,
    response_format="content_and_artifact",
)
async def get_agent_capabilities(config: RunnableConfig) -> tuple[str, dict]:
    """
    Return a description of the agent's knowledge and capabilities.

    The content is sourced from a Langfuse prompt so it can be updated
    without redeploying the service.  A plain-text fallback is used when
    the prompt is not available via context.
    """
    try:
        capabilities_text: str = config.get("configurable", {}).get("agent_capabilities", AGENT_CAPABILITIES_PROMPT)

        logger.info("Returning agent capabilities.")
        artifact: dict = {"capabilities": capabilities_text}
        return capabilities_text, artifact
    except Exception as e:
        logger.error(f"Error in get_agent_capabilities tool: {e}", exc_info=True)
        raise ToolException(f"Failed to retrieve agent capabilities: {str(e)}")


class CouncilMemberActivityArgs(BaseModel):
    person: str | None = Field(
        default=None, min_length=1, max_length=300, description="Full name, surname or exact RIS person URL. Omit for ranking."
    )
    paper_type: PaperTypeEnum | None = Field(
        default=None, description="Exact RIS paper type. Omit for council motions, inquiries and supplementary motions."
    )
    start_date: date | None = Field(default=None, description="Inclusive ISO start date.")
    end_date: date | None = Field(default=None, description="Inclusive ISO end date.")
    ranking: Literal["descending", "ascending"] = Field(
        default="descending", description="Sort ranking by count; descending for most active."
    )
    limit: int = Field(default=10, ge=1, le=100, description="Number of ranked persons; includes ties at the boundary.")
    include_papers: bool = Field(default=False, description="Return associated papers for a specific person when requested.")
    papers_offset: int = Field(default=0, ge=0, description="Offset for subsequent pages of associated papers.")
    papers_limit: int = Field(default=100, ge=1, le=100, description="Maximum papers per page; exact total is always returned.")

    @model_validator(mode="after")
    def validate_request(self):
        if self.person is not None and not self.person.strip():
            raise ValueError("person must not be blank")
        if self.include_papers and self.person is None:
            raise ValueError("Paper lists require a specific person")
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValueError("start_date must be on or before end_date")
        return self


@tool(
    description=(
        "Get exact RIS council member activity counts, ranked persons, or papers submitted by an individual. "
        "Use for who submitted the most motions, how many motions or inquiries a person submitted, and which papers. "
        "Set paper_type to Stadtratsantrag for motions and Stadtratsanfrage for inquiries. "
        "Use the full name or RIS person URL; ask for clarification if status is ambiguous_person. "
        "Set include_papers when asked which papers; use papers_offset for further pages. "
        "Counts reflect explicit RIS person originators, not verified council membership. "
        "Omit dates for all available records; use concrete inclusive dates for relative periods."
    ),
    args_schema=CouncilMemberActivityArgs,
    parse_docstring=False,
    response_format="content_and_artifact",
)
async def get_council_member_activity(
    runtime: ToolRuntime[AgentContext],
    config: RunnableConfig,
    person: str | None = None,
    paper_type: PaperTypeEnum | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    ranking: Literal["descending", "ascending"] = "descending",
    limit: int = 10,
    include_papers: bool = False,
    papers_offset: int = 0,
    papers_limit: int = 100,
) -> tuple[str, CouncilMemberActivityResult]:
    context = runtime.context if runtime.context is not None else config["configurable"]

    async def execute() -> CouncilMemberActivityResult:
        async with context["db_sessionmaker"]() as session:
            return await query_council_member_activity(
                session,
                person=person,
                paper_type=paper_type,
                start_date=start_date,
                end_date=end_date,
                ranking=ranking,
                limit=limit,
                include_papers=include_papers,
                papers_offset=papers_offset,
                papers_limit=papers_limit,
            )

    try:
        if context.get("force_db_timeout", False):
            raise asyncio.TimeoutError("forced DB timeout for testing")
        result = await asyncio.wait_for(execute(), timeout=context["db_query_total_timeout_seconds"])
    except asyncio.TimeoutError as exc:
        logger.warning("Council member activity database query timed out")
        raise ToolException("TIMEOUT: database query timed out") from exc
    except ValueError as exc:
        raise ToolException(str(exc)) from exc
    except Exception as exc:
        logger.exception("Council member activity database query failed")
        raise ToolException("Failed to retrieve council member activity") from exc
    return json.dumps(result, ensure_ascii=False), result


def latest_activity_messages(messages: list[AnyMessage]) -> list[ToolMessage]:
    """Find statistics results in the latest consecutive tool-call batch only."""
    results = []
    for message in reversed(messages):
        if not isinstance(message, ToolMessage):
            break
        if message.name == get_council_member_activity.name:
            results.append(message)
    return list(reversed(results))
