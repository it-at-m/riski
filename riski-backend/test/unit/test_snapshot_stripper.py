import json

from ag_ui.core import RunFinishedEvent, StateSnapshotEvent
from ag_ui.encoder import EventEncoder
from app.agent.state import ErrorInfo, RelevanceUpdate, TrackedDocument, TrackedProposal
from app.api.routers.ag_ui import SnapshotStripper


def test_serialized_and_model_proposals_are_kept_and_encoded():
    proposal = TrackedProposal(identifier="p1", name="Antrag", risUrl="https://example.org/1")
    serialized = {"identifier": "p2", "name": "Antrag 2", "risUrl": "https://example.org/2"}
    event = StateSnapshotEvent(
        snapshot={"tracked_proposals": [proposal, serialized], "error_info": ErrorInfo(error_type="timeout", message="Timeout")},
        raw_event={"internal": "data"},
    )

    result = SnapshotStripper().strip(event)

    assert result.snapshot["tracked_proposals"] == [proposal.model_dump(), serialized]
    assert result.snapshot["error_info"]["error_type"] == "timeout"
    assert result.raw_event is None
    assert "Antrag 2" in EventEncoder().encode(result)


def test_serialized_documents_and_relevance_updates_are_merged_and_slimmed():
    stripper = SnapshotStripper()
    doc = TrackedDocument(id="doc-1", page_content="private document content", metadata={"name": "Document"})
    other_doc = TrackedDocument(id="doc-2", page_content="other content")
    first = StateSnapshotEvent(snapshot={"tracked_documents": [doc.model_dump(), other_doc]})

    stripper.strip(first)
    update = RelevanceUpdate(doc_id="doc-1", is_relevant=False, reason="Not relevant")
    second = StateSnapshotEvent(snapshot={"tracked_documents": [update.model_dump()]})
    stripper.strip(second)

    docs = second.snapshot["tracked_documents"]
    assert [item["id"] for item in docs] == ["doc-1", "doc-2"]
    assert docs[0]["is_checked"] is True
    assert docs[0]["is_relevant"] is False
    assert docs[0]["relevance_reason"] == "Not relevant"
    assert all("page_content" not in item for item in docs)
    assert "private document content" not in json.dumps(second.snapshot)

    third = StateSnapshotEvent(snapshot={"tracked_documents": [RelevanceUpdate(doc_id="doc-2", is_relevant=True, reason="Relevant")]})
    stripper.strip(third)
    assert third.snapshot["tracked_documents"][1]["is_checked"] is True


def test_empty_or_malformed_entries_do_not_break_snapshots():
    stripper = SnapshotStripper()
    event = StateSnapshotEvent(
        snapshot={"tracked_documents": [{"doc_id": "doc-1"}, {"unexpected": "entry"}], "tracked_proposals": [None, {"name": "ok"}]}
    )

    stripper.strip(event)

    assert event.snapshot["tracked_documents"] == []
    assert event.snapshot["tracked_proposals"] == [{"name": "ok"}]
    empty = StateSnapshotEvent(snapshot={"tracked_documents": None, "tracked_proposals": None})
    stripper.strip(empty)
    assert empty.snapshot["tracked_documents"] == []
    assert empty.snapshot["tracked_proposals"] == []


def test_non_snapshot_events_are_unchanged():
    event = RunFinishedEvent(thread_id="thread", run_id="run")
    assert SnapshotStripper().strip(event) is event
