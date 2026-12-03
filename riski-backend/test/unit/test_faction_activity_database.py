"""Run the faction-activity SQL against mapped RISKI tables in SQLite memory."""

import uuid
from datetime import date, datetime

import pytest
from core.db.db_access import query_faction_activity
from core.model.data_models import (
    LegislativeTerm,
    Organization,
    OrganizationClassificationEnum,
    OrganizationTypeEnum,
    Paper,
    PaperOriginatorOrgLink,
    PaperSubtypeEnum,
    PaperTypeEnum,
)
from sqlmodel import Session, SQLModel, create_engine


class _AsyncSessionAdapter:
    """Adapt a real synchronous SQLAlchemy session to the query's async API."""

    def __init__(self, session: Session):
        self._session = session

    async def execute(self, statement):
        return self._session.execute(statement)


@pytest.fixture
def faction_db_session():
    """Create the actual mapped tables used by the query and seed test rows."""
    engine = create_engine("sqlite:///:memory:")
    tables = [
        Organization.__table__,
        Paper.__table__,
        PaperOriginatorOrgLink.__table__,
        LegislativeTerm.__table__,
    ]
    SQLModel.metadata.create_all(engine, tables=tables)

    with Session(engine) as session:
        factions = {
            short_name: Organization(
                id=f"https://example.org/organization/{uuid.uuid4()}",
                name=name,
                shortName=short_name,
                organizationType=OrganizationTypeEnum.FACTION if is_faction else OrganizationTypeEnum.PARTY,
                classification=OrganizationClassificationEnum.FACTION if is_faction else OrganizationClassificationEnum.PARTY,
                deleted=deleted,
            )
            for name, short_name, is_faction, deleted in [
                ("Faction A", "A", True, False),
                ("Faction B", "B", True, False),
                ("Faction C", "C", True, False),
                ("Not a faction", "N", False, False),
                ("Deleted faction", "X", True, True),
            ]
        }
        session.add_all(factions.values())
        session.flush()

        papers = {
            key: Paper(
                id=f"https://example.org/paper/{key}/{uuid.uuid4()}",
                name=f"Paper {key}",
                date=paper_date,
                paper_type=paper_type,
                paper_subtype=subtype,
                deleted=deleted,
            )
            for key, paper_date, paper_type, subtype, deleted in [
                ("p1", datetime(2025, 1, 1), PaperTypeEnum.COUNCIL_PROPOSAL, PaperSubtypeEnum.PROPOSAL, False),
                ("p2", datetime(2025, 1, 31, 23, 59, 59), PaperTypeEnum.COUNCIL_PROPOSAL, PaperSubtypeEnum.PROPOSAL, False),
                ("p3", datetime(2025, 2, 1), PaperTypeEnum.COUNCIL_REQUEST, PaperSubtypeEnum.REQUEST, False),
                ("p4", datetime(2025, 1, 15, 12), PaperTypeEnum.COUNCIL_PROPOSAL, PaperSubtypeEnum.PROPOSAL, True),
            ]
        }
        session.add_all(papers.values())
        session.flush()

        links = [
            ("p1", "A"),
            ("p2", "A"),
            ("p2", "B"),
            ("p3", "B"),
            ("p4", "A"),  # Deleted paper must not be counted.
            ("p1", "N"),  # Non-faction originator must not be returned.
            ("p1", "X"),  # Deleted faction must not be returned.
        ]
        session.add_all(
            [
                PaperOriginatorOrgLink(
                    paper_id=papers[paper_key].db_id,
                    organization_id=factions[short_name].db_id,
                )
                for paper_key, short_name in links
            ]
        )

        terms = [
            ("Old term", datetime(2019, 1, 1), datetime(2020, 12, 31), False),
            ("Previous term", datetime(2025, 1, 1), datetime(2025, 1, 31, 23, 59, 59), False),
            ("Deleted newer term", datetime(2025, 2, 1), datetime(2025, 12, 31), True),
        ]
        session.add_all(
            [
                LegislativeTerm(
                    id=f"https://example.org/legislative-term/{uuid.uuid4()}",
                    name=name,
                    startDate=start,
                    endDate=end,
                    deleted=deleted,
                )
                for name, start, end, deleted in terms
            ]
        )
        session.commit()
        yield _AsyncSessionAdapter(session)
    engine.dispose()


@pytest.mark.asyncio
async def test_sql_counts_non_deleted_papers_and_keeps_empty_factions(faction_db_session):
    rows, term, start_date, end_date = await query_faction_activity(faction_db_session)

    assert term is None
    assert start_date is None
    assert end_date is None
    assert rows == [("Faction A", "A", 2), ("Faction B", "B", 2), ("Faction C", "C", 0)]


@pytest.mark.asyncio
async def test_sql_filters_by_type_subtype_dates_and_faction_name(faction_db_session):
    rows, _, start_date, end_date = await query_faction_activity(
        faction_db_session,
        paper_type=PaperTypeEnum.COUNCIL_PROPOSAL,
        paper_subtype=PaperSubtypeEnum.PROPOSAL,
        start_date=date(2025, 1, 1),
        end_date=date(2025, 1, 31),
        faction_name="  b  ",
    )

    assert rows == [("Faction B", "B", 1)]
    assert start_date == date(2025, 1, 1)
    assert end_date == date(2025, 1, 31)


@pytest.mark.asyncio
async def test_sql_ranking_limit_includes_all_ties_at_cutoff(faction_db_session):
    rows, *_ = await query_faction_activity(faction_db_session, ranking="descending", limit=1)

    assert rows == [("Faction A", "A", 2), ("Faction B", "B", 2)]


@pytest.mark.asyncio
async def test_sql_uses_latest_non_deleted_completed_legislative_term(faction_db_session):
    rows, term, start_date, end_date = await query_faction_activity(
        faction_db_session,
        period="previous_legislative_term",
    )

    assert term is not None
    assert term.name == "Previous term"
    assert start_date == date(2025, 1, 1)
    assert end_date == date(2025, 1, 31)
    assert rows == [("Faction A", "A", 2), ("Faction B", "B", 1), ("Faction C", "C", 0)]
