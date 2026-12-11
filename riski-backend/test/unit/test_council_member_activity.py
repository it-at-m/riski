"""Exercise SQLModel queries against the existing SQLite paper fixture."""

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from core.db.council_member_activity import query_council_member_activity
from core.model.data_models import Paper, PaperOriginatorPersonLink, PaperTypeEnum, Person
from sqlalchemy import create_engine
from sqlmodel import Session


@pytest.fixture
def paper_session():
    engine = create_engine("sqlite://")
    paper = Paper.__table__
    person = Person.__table__
    link = PaperOriginatorPersonLink.__table__
    for table in (paper, person, link):
        table.create(engine)
    alice, bob, deleted_person = [uuid4() for _ in range(3)]
    motion = PaperTypeEnum.COUNCIL_PROPOSAL.value
    inquiry = PaperTypeEnum.COUNCIL_REQUEST.value
    with engine.begin() as connection:
        for key, given, family, deleted in (
            (alice, "Alice", "Beispiel", False),
            (bob, "Bob", "Muster", False),
            (deleted_person, "Alice", "Gelöscht", True),
        ):
            connection.execute(
                person.insert().values(
                    db_id=key,
                    id=f"https://example.test/person/{key}",
                    givenName=given,
                    familyName=family,
                    deleted=deleted,
                    phone=[],
                    email=[],
                    status=[],
                )
            )

        def insert_paper(number, when, kind=motion, people=(), deleted=False):
            key = uuid4()
            connection.execute(
                paper.insert().values(
                    db_id=key,
                    id=f"https://example.test/paper/{number}",
                    date=when,
                    paper_type=kind,
                    deleted=deleted,
                )
            )
            if people:
                connection.execute(link.insert(), [{"paper_id": key, "person_id": who} for who in people])

        insert_paper(1, datetime(2024, 1, 10), people=(alice,))
        insert_paper(2, datetime(2024, 1, 31, 23, 59, 59, 999999), people=(alice, bob))
        insert_paper(3, datetime(2024, 3, 2), kind=inquiry, people=(bob,))
        insert_paper(4, datetime(2024, 4, 3), people=(alice,))
        insert_paper(5, datetime(2024, 5, 3), people=(alice,), deleted=True)
        insert_paper(8, datetime(2024, 3, 10), people=(alice,))
        insert_paper(8, datetime(2024, 3, 10), people=(alice,))
        insert_paper(10, datetime(2024, 3, 20), people=(deleted_person,))
        with Session(bind=connection) as session:
            yield SimpleNamespace(exec=AsyncMock(side_effect=session.exec), execute=AsyncMock(side_effect=connection.execute))
    engine.dispose()


@pytest.mark.asyncio
async def test_person_counts_and_deduplication(paper_session):
    result = await query_council_member_activity(
        paper_session, person="alice beispiel", paper_type=PaperTypeEnum.COUNCIL_PROPOSAL, include_papers=True
    )
    assert result["status"] == "ok"
    assert result["members"][0]["count"] == 4
    assert len(result["papers"]) == 4
    assert len({p["id"] for p in result["papers"]}) == 4
    assert not result["papers_truncated"]


@pytest.mark.asyncio
async def test_ranking_and_ties(paper_session):
    result = await query_council_member_activity(paper_session, paper_type=PaperTypeEnum.COUNCIL_PROPOSAL, limit=1)
    assert [r["name"] for r in result["members"]] == ["Alice Beispiel"]
    tied = await query_council_member_activity(paper_session, start_date=date(2024, 1, 31), end_date=date(2024, 1, 31), limit=1)
    assert {r["name"] for r in tied["members"]} == {"Alice Beispiel", "Bob Muster"}
    assert all(r["count"] == 1 for r in tied["members"])


@pytest.mark.asyncio
async def test_inquiry_and_zero(paper_session):
    result = await query_council_member_activity(paper_session, person="Bob Muster", paper_type=PaperTypeEnum.COUNCIL_REQUEST)
    assert result["members"][0]["count"] == 1
    zero = await query_council_member_activity(
        paper_session, person="Alice Beispiel", paper_type=PaperTypeEnum.COUNCIL_REQUEST, include_papers=True
    )
    assert zero["members"][0]["count"] == 0 and zero["papers"] == []
    missing = await query_council_member_activity(paper_session, person="unknown")
    assert missing["status"] == "person_not_found" and missing["members"] == []


@pytest.mark.asyncio
async def test_pagination(paper_session):
    result = await query_council_member_activity(paper_session, person="Alice Beispiel", include_papers=True, papers_limit=1)
    assert result["members"][0]["count"] == 4
    assert len(result["papers"]) == 1 and result["papers_truncated"]
    empty = await query_council_member_activity(paper_session, person="Alice Beispiel", include_papers=True, papers_offset=10)
    assert empty["members"][0]["count"] == 4 and empty["papers"] == []


@pytest.mark.asyncio
async def test_ambiguous_names(paper_session):
    from uuid import uuid4

    await paper_session.execute(
        Person.__table__.insert().values(
            db_id=uuid4(), id="https://example.test/person/another", givenName="Other", familyName="Beispiel", phone=[], email=[], status=[]
        )
    )
    result = await query_council_member_activity(paper_session, person="Beispiel")
    assert result["status"] == "ambiguous_person" and len(result["candidates"]) == 2


@pytest.mark.asyncio
async def test_invalid_args(paper_session):
    with pytest.raises(ValueError):
        await query_council_member_activity(paper_session, include_papers=True)
    with pytest.raises(ValueError):
        await query_council_member_activity(paper_session, start_date=date(2025, 1, 1), end_date=date(2024, 1, 1))
