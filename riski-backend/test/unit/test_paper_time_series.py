"""Exercise the shared calendar and aggregation query using a deterministic database fixture."""

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from core.db.paper_time_series import build_paper_time_series_query, get_paper_time_series
from core.db.time_series_calendar import calendar_periods, period_start
from core.model.data_models import (
    Organization,
    OrganizationClassificationEnum,
    OrganizationTypeEnum,
    Paper,
    PaperOriginatorOrgLink,
    PaperOriginatorPersonLink,
    PaperTypeEnum,
    Person,
)
from sqlalchemy import create_engine, event
from sqlalchemy.dialects import postgresql
from sqlmodel import Session


@pytest.mark.parametrize(
    ("aggregation", "expected"),
    [
        ("month", [date(2023, 12, 1), date(2024, 1, 1), date(2024, 2, 1), date(2024, 3, 1), date(2024, 4, 1)]),
        ("quarter", [date(2023, 10, 1), date(2024, 1, 1), date(2024, 4, 1)]),
        ("year", [date(2023, 1, 1), date(2024, 1, 1)]),
    ],
)
def test_calendar_periods(aggregation, expected):
    assert calendar_periods(date(2023, 12, 15), date(2024, 4, 5), aggregation) == expected


def test_calendar_validation():
    with pytest.raises(ValueError, match="start_date"):
        calendar_periods(date(2025, 1, 1), date(2024, 12, 31), "month")
    with pytest.raises(ValueError, match="600"):
        calendar_periods(date(1900, 1, 1), date(2024, 1, 1), "month")
    with pytest.raises(ValueError, match="Unsupported"):
        period_start(date(2024, 1, 1), "week")
    assert calendar_periods(date(2024, 2, 29), date(2024, 2, 29), "month") == [date(2024, 2, 1)]
    assert calendar_periods(date.max, date.max, "year") == [date(9999, 1, 1)]


@pytest.fixture
def paper_session():
    """Use actual project tables; emulate PostgreSQL date_trunc in SQLite only for tests."""
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def register_date_trunc(connection, _):
        def truncate(aggregation, value):
            if value is None:
                return None
            return datetime.combine(period_start(datetime.fromisoformat(value).date(), aggregation), datetime.min.time()).isoformat(" ")

        connection.create_function("date_trunc", 2, truncate, deterministic=True)

    paper = Paper.__table__
    organization = Organization.__table__
    person = Person.__table__
    org_link = PaperOriginatorOrgLink.__table__
    person_link = PaperOriginatorPersonLink.__table__
    for table in (paper, organization, person, org_link, person_link):
        table.create(engine)

    green, green2, spd, party, deleted_org = [uuid4() for _ in range(5)]
    alice, bob, deleted_person = [uuid4() for _ in range(3)]
    motion = PaperTypeEnum.COUNCIL_PROPOSAL.value
    inquiry = PaperTypeEnum.COUNCIL_REQUEST.value
    faction_type = OrganizationTypeEnum.FACTION.value
    faction_class = OrganizationClassificationEnum.FACTION.value

    def org_row(key, name, short, org_type, classification=None, deleted=False):
        return {
            "db_id": key,
            "id": f"https://example.test/organization/{key}",
            "type": "https://schema.oparl.org/1.1/Organization",
            "name": name,
            "shortName": short,
            "organizationType": org_type,
            "classification": classification,
            "deleted": deleted,
        }

    def person_row(key, given, family, deleted=False):
        return {
            "db_id": key,
            "id": f"https://example.test/person/{key}",
            "type": "https://schema.oparl.org/1.1/Person",
            "name": None,
            "givenName": given,
            "familyName": family,
            "deleted": deleted,
            "phone": [],
            "email": [],
            "status": [],
        }

    with engine.begin() as connection:
        connection.execute(
            organization.insert(),
            [
                org_row(green, "Die Grünen", "Grüne", faction_type),
                org_row(green2, "Grüne Fraktion", "GR", None, faction_class),
                org_row(spd, "SPD", "SPD", faction_type),
                org_row(party, "Grüne Partei", "Grüne Partei", OrganizationTypeEnum.PARTY.value),
                org_row(deleted_org, "Grüne Alt", "ALT", faction_type, deleted=True),
            ],
        )
        connection.execute(
            person.insert(),
            [
                person_row(alice, "Alice", "Beispiel"),
                person_row(bob, "Bob", "Muster"),
                person_row(deleted_person, "Alice", "Gelöscht", deleted=True),
            ],
        )

        def insert_paper(number, when, kind=motion, orgs=(), people=(), deleted=False):
            key = uuid4()
            connection.execute(
                paper.insert(),
                {
                    "db_id": key,
                    "id": f"https://example.test/paper/{number}",
                    "type": "https://schema.oparl.org/1.1/Paper",
                    "date": when,
                    "paper_type": kind,
                    "deleted": deleted,
                },
            )
            if orgs:
                connection.execute(org_link.insert(), [{"paper_id": key, "organization_id": org} for org in orgs])
            if people:
                connection.execute(person_link.insert(), [{"paper_id": key, "person_id": who} for who in people])

        insert_paper(1, datetime(2024, 1, 10), orgs=(green,), people=(alice,))
        insert_paper(2, datetime(2024, 1, 31, 23, 59, 59, 999999), orgs=(green, green2), people=(alice, bob))
        insert_paper(3, datetime(2024, 3, 2), kind=inquiry, orgs=(spd,), people=(bob,))
        insert_paper(4, datetime(2024, 4, 3), orgs=(spd,), people=(alice,))
        insert_paper(5, datetime(2024, 5, 3), orgs=(green,), deleted=True)
        insert_paper(6, None, orgs=(green,))
        insert_paper(7, datetime(2024, 2, 1), orgs=(party,))
        insert_paper(8, datetime(2024, 3, 10), orgs=(green,), people=(alice,))
        insert_paper(8, datetime(2024, 3, 10), orgs=(green,), people=(alice,))
        insert_paper(10, datetime(2024, 3, 20), orgs=(deleted_org,), people=(deleted_person,))
        with Session(bind=connection) as session:
            yield SimpleNamespace(exec=AsyncMock(side_effect=session.exec))
    engine.dispose()


@pytest.mark.asyncio
async def test_monthly_faction_person_and_type_filters(paper_session):
    result = await get_paper_time_series(
        paper_session,
        "month",
        start_date=date(2024, 1, 1),
        end_date=date(2024, 4, 30),
        paper_type=PaperTypeEnum.COUNCIL_PROPOSAL,
        faction="grüne",
        person="Alice Beispiel",
    )
    assert result["series"] == [
        {"period_start": "2024-01-01", "count": 2},
        {"period_start": "2024-02-01", "count": 0},
        {"period_start": "2024-03-01", "count": 1},
        {"period_start": "2024-04-01", "count": 0},
    ]
    assert result["total"] == 3
    assert result["date_field"] == "Paper.date"


@pytest.mark.asyncio
async def test_quarterly_yearly_and_inferred_bounds(paper_session):
    quarterly = await get_paper_time_series(paper_session, "quarter")
    assert quarterly["series"] == [{"period_start": "2024-01-01", "count": 6}, {"period_start": "2024-04-01", "count": 1}]
    assert quarterly["start_date"] == "2024-01-10"
    assert quarterly["end_date"] == "2024-04-03"
    yearly = await get_paper_time_series(paper_session, "year", paper_type=PaperTypeEnum.COUNCIL_REQUEST)
    assert yearly["series"] == [{"period_start": "2024-01-01", "count": 1}]


@pytest.mark.asyncio
async def test_inclusive_dates_and_empty_periods(paper_session):
    one_day = await get_paper_time_series(paper_session, "month", start_date=date(2024, 1, 31), end_date=date(2024, 1, 31))
    assert one_day["series"] == [{"period_start": "2024-01-01", "count": 1}]
    empty = await get_paper_time_series(paper_session, "month", start_date=date(2024, 5, 1), end_date=date(2024, 6, 30))
    assert empty["series"] == [{"period_start": "2024-05-01", "count": 0}, {"period_start": "2024-06-01", "count": 0}]
    unknown = await get_paper_time_series(paper_session, "year", faction="Does not exist")
    assert unknown["series"] == [] and unknown["total"] == 0
    assert unknown["start_date"] is None and unknown["end_date"] is None


@pytest.mark.asyncio
async def test_filter_literal_wildcards_and_single_filter(paper_session):
    assert (await get_paper_time_series(paper_session, "year", faction="%"))["total"] == 0
    assert (await get_paper_time_series(paper_session, "year", person="Bob Muster"))["total"] == 2
    assert (await get_paper_time_series(paper_session, "year", faction="Grüne"))["total"] == 3


def test_postgresql_compilation_uses_bound_filters_and_distinct():
    unsafe_input = "Robert'); DROP TABLE paper;--"
    query = build_paper_time_series_query("quarter", faction="Grüne", person=unsafe_input)
    compiled = query.compile(dialect=postgresql.dialect())
    sql = str(compiled)
    assert "date_trunc('quarter'" in sql
    assert "count(DISTINCT" in sql
    assert sql.count("EXISTS") == 2
    assert unsafe_input not in sql
    assert unsafe_input in compiled.params.values()
    assert "ORDER BY" in sql
