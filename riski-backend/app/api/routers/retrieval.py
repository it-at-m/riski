"""Read-only RIS document retrieval for REST and MCP clients."""

import asyncio
from typing import Literal

from app.agent.riski_agent import filter_tracked_proposals
from app.agent.state import DocumentCheckInput, TrackedDocument, TrackedProposal
from app.agent.tools import search_documents
from fastapi import APIRouter, HTTPException, Request
from langchain.tools import ToolException
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api", tags=["retrieval"])


class RetrievalRequest(BaseModel):
    query: str = Field(min_length=1, max_length=4000, description="Self-contained search query about Munich's RIS.")
    check_documents: bool = Field(
        default=True,
        description="Check document relevance with RISKI's LLM before returning results. Disable for raw similarity candidates.",
    )
    result: Literal["minimal", "full"] = Field(default="minimal", description="Use full to include document text.")


class RetrievedDocument(BaseModel):
    id: str
    name: str
    risUrl: str
    size: int = 0
    page_content: str | None = None
    is_checked: bool = False
    relevance_reason: str = ""


class RetrievalResponse(BaseModel):
    documents: list[RetrievedDocument]
    proposals: list[TrackedProposal]
    relevance_check_requested: bool
    candidate_count: int
    excluded_count: int


@router.post("/retrieval", operation_id="retrieve_munich_ris_documents", response_model=RetrievalResponse)
async def retrieve_munich_ris_documents(body: RetrievalRequest, request: Request) -> RetrievalResponse:
    """Search public Munich council documents and related Stadtratsanträge.

    Use result='full' for document text and cite source URLs. By default RISKI
    checks relevance; on checker errors it retains candidates with an explanatory
    reason. Set check_documents=false for raw similarity candidates. Counts
    describe this retrieval only, not the entire RIS. No generated answer.
    """
    query = body.query.strip()
    if not query:
        raise HTTPException(status_code=422, detail="Query must not be blank.")
    config = getattr(request.app.state, "retrieval_config", None)
    if config is None:
        raise HTTPException(status_code=503, detail="Retrieval is not initialized.")
    checker = getattr(request.app.state, "document_checker", None)
    if body.check_documents and checker is None:
        raise HTTPException(status_code=503, detail="Document checker is not initialized.")
    try:
        _, artifact = await search_documents(query, config)
    except ToolException as exc:
        if str(exc).startswith("TIMEOUT:"):
            raise HTTPException(status_code=504, detail="Retrieval timed out.") from exc
        raise HTTPException(status_code=502, detail="Retrieval failed.") from exc
    candidates = [TrackedDocument.model_validate(doc) for doc in artifact["documents"]]
    proposals = [TrackedProposal.model_validate(p) for p in artifact["proposals"]]
    selected = candidates
    if body.check_documents:

        async def check_one(index: int, doc: TrackedDocument) -> TrackedDocument:
            update = await checker(DocumentCheckInput(doc_index=index, doc=doc.model_dump(), user_query=query))
            verdict = update["tracked_documents"][0]
            return doc.model_copy(
                update={
                    "is_checked": True,
                    "is_relevant": verdict.is_relevant,
                    "relevance_reason": verdict.reason,
                }
            )

        checked = await asyncio.gather(*(check_one(i, doc) for i, doc in enumerate(candidates)))
        selected = [doc for doc in checked if doc.is_relevant]
        proposals = filter_tracked_proposals(proposals, selected)
        # Do not expose links to excluded document IDs in the response.
        selected_ids = {doc.id for doc in selected}
        proposals = [
            p.model_copy(update={"source_document_ids": [i for i in p.source_document_ids if i in selected_ids]}) for p in proposals
        ]

    documents = [
        RetrievedDocument(
            id=doc.id,
            name=str(doc.metadata.get("name") or doc.id),
            risUrl=str(doc.metadata.get("id") or ""),
            size=int(doc.metadata.get("size") or 0),
            page_content=doc.page_content if body.result == "full" else None,
            is_checked=doc.is_checked,
            relevance_reason=doc.relevance_reason,
        )
        for doc in selected
    ]
    return RetrievalResponse(
        documents=documents,
        proposals=proposals,
        relevance_check_requested=body.check_documents,
        candidate_count=len(candidates),
        excluded_count=len(candidates) - len(selected),
    )
