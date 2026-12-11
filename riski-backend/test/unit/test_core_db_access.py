from datetime import date, datetime

import pytest
from core.db.db_access import query_faction_activity, update_object
from core.model.data_models import (
    File,
    LegislativeTerm,
    Organization,
    OrganizationClassificationEnum,
    Paper,
    PaperOriginatorOrgLink,
    PaperTypeEnum,
)
from sqlmodel import Field, Relationship, Session, SQLModel, create_engine, select


class UpdateChild(SQLModel, table=True):
    id: int = Field(primary_key=True)
    parent_id: int | None = Field(default=None, foreign_key="updateparent.db_id")


class UpdateParent(SQLModel, table=True):
    db_id: int = Field(primary_key=True)
    name: str
    created: datetime
    modified: datetime
    children: list[UpdateChild] = Relationship()


class AsyncSessionAdapter:
    """Run SQLModel's exec against SQLite while exercising the async query API."""

    def __init__(self, session: Session):
        self.session = session

    async def exec(self, statement):
        return self.session.exec(statement)


def test_update_replaces_relationships_and_preserves_identity():
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine, tables=[UpdateParent.__table__, UpdateChild.__table__])
    original_time = datetime(2020, 1, 1)

    with Session(engine, expire_on_commit=False) as session:
        parent = UpdateParent(db_id=1, name="old", created=original_time, modified=original_time)
        parent.children = [UpdateChild(id=1)]
        detached = UpdateChild(id=2)
        session.add_all([parent, detached])
        session.commit()
        session.expunge(detached)

        incoming = UpdateParent(db_id=99, name="new", created=datetime(2025, 1, 1), modified=datetime(2025, 1, 1))
        incoming.children = [detached, UpdateChild(id=3)]
        update_object(incoming, parent, session)
        session.commit()
        session.refresh(parent)

        assert (parent.db_id, parent.name, parent.created, parent.modified) == (1, "new", original_time, original_time)
        assert {child.id for child in parent.children} == {2, 3}
        assert session.exec(select(UpdateChild).where(UpdateChild.id == 1)).one().parent_id is None

        incoming.children = []
        update_object(incoming, parent, session)
        session.commit()
        session.refresh(parent)
        assert parent.children == []

    engine.dispose()


def test_update_file_preserves_content_and_size():
    original = File(id="original", accessUrl="https://example.org/old", content=b"saved", size=5)
    incoming = File(id="updated", accessUrl="https://example.org/new", content=b"new", size=3)
    engine = create_engine("sqlite:///:memory:")

    with Session(engine) as session:
        update_object(incoming, original, session)

    assert original.id == "updated"
    assert original.accessUrl == "https://example.org/new"
    assert (original.content, original.size) == (b"saved", 5)
    engine.dispose()


@pytest.mark.asyncio
async def test_faction_query_uses_sqlmodel_exec_and_retains_ties():
    engine = create_engine("sqlite:///:memory:")
    tables = [Organization.__table__, Paper.__table__, PaperOriginatorOrgLink.__table__, LegislativeTerm.__table__]
    SQLModel.metadata.create_all(engine, tables=tables)

    with Session(engine) as session:
        factions = [
            Organization(id=f"https://example.org/{name}", name=name, classification=OrganizationClassificationEnum.FACTION)
            for name in ("A", "B", "C")
        ]
        paper = Paper(id="https://example.org/paper", date=datetime(2025, 1, 31, 23, 59), paper_type=PaperTypeEnum.COUNCIL_PROPOSAL)
        term = LegislativeTerm(id="https://example.org/term", startDate=datetime(2025, 1, 1), endDate=datetime(2025, 1, 31))
        session.add_all([*factions, paper, term])
        session.flush()
        session.add_all([PaperOriginatorOrgLink(paper_id=paper.db_id, organization_id=faction.db_id) for faction in factions[:2]])
        session.commit()

        rows, found_term, start, end = await query_faction_activity(
            AsyncSessionAdapter(session), period="previous_legislative_term", paper_type=PaperTypeEnum.COUNCIL_PROPOSAL, limit=1
        )

        assert [(row.name, row.paper_count) for row in rows] == [("A", 1), ("B", 1)]
        assert found_term.id == term.id
        assert (start, end) == (date(2025, 1, 1), date(2025, 1, 31))

    engine.dispose()
