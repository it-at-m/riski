"""Read-only aggregation over RIS paper metadata, not vector-search results."""

from datetime import date, datetime, time
from typing import TypedDict

from sqlmodel import DateTime, distinct, func, literal_column, or_, select
from sqlmodel.ext.asyncio.session import AsyncSession

from core.db.time_series_calendar import Aggregation, calendar_periods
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


class PaperTimeSeriesPoint(TypedDict):
    period_start: str
    count: int


class PaperTimeSeriesResult(TypedDict):
    aggregation: Aggregation
    start_date: str | None
    end_date: str | None
    paper_type: str | None
    faction: str | None
    person: str | None
    date_field: str
    attribution: str
    total: int
    series: list[PaperTimeSeriesPoint]


def _normalize_filter(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if not value:
        raise ValueError("Faction and person filters must not be blank")
    return value


def build_paper_time_series_query(
    aggregation: Aggregation,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    paper_type: PaperTypeEnum | None = None,
    faction: str | None = None,
    person: str | None = None,
):
    """Build a PostgreSQL aggregate query with correlated originator filters.

    EXISTS avoids multiplying counts for papers with multiple originators.
    Faction/person filters are ANDed; each matches an explicit paper originator.
    Names are literal case-insensitive substrings; RIS URLs match exactly.
    """
    sql_period = {"month": "'month'", "quarter": "'quarter'", "year": "'year'"}.get(aggregation)
    if sql_period is None:
        raise ValueError(f"Unsupported aggregation: {aggregation}")
    if start_date is not None and end_date is not None:
        calendar_periods(start_date, end_date, aggregation)
    faction = _normalize_filter(faction)
    person = _normalize_filter(person)

    # Use Core table expressions: no ORM object loading or relationship hydration.
    paper = Paper.__table__
    organization = Organization.__table__
    person_table = Person.__table__
    org_link = PaperOriginatorOrgLink.__table__
    person_link = PaperOriginatorPersonLink.__table__
    # The only SQL literal comes from the fixed whitelist above. User input is bound.
    bucket = func.date_trunc(literal_column(sql_period), paper.c.date, type_=DateTime)
    statement = (
        select(
            bucket.label("period_start"),
            func.count(distinct(paper.c.id)).label("count"),
            func.min(paper.c.date).label("first_date"),
            func.max(paper.c.date).label("last_date"),
        )
        .select_from(paper)
        .where(paper.c.date.is_not(None), paper.c.deleted.is_not(True))
    )
    if start_date is not None:
        statement = statement.where(paper.c.date >= datetime.combine(start_date, time.min))
    if end_date is not None:
        statement = statement.where(paper.c.date <= datetime.combine(end_date, time.max))
    if paper_type is not None:
        statement = statement.where(paper.c.paper_type == PaperTypeEnum(paper_type).value)
    if faction is not None:
        faction_matches = or_(
            organization.c.id == faction,
            organization.c.name.icontains(faction, autoescape=True),
            organization.c.shortName.icontains(faction, autoescape=True),
        )
        statement = statement.where(
            select(1)
            .select_from(org_link)
            .join(organization, organization.c.db_id == org_link.c.organization_id)
            .where(
                org_link.c.paper_id == paper.c.db_id,
                organization.c.deleted.is_not(True),
                or_(
                    organization.c.organizationType == OrganizationTypeEnum.FACTION.value,
                    organization.c.classification == OrganizationClassificationEnum.FACTION.value,
                ),
                faction_matches,
            )
            .exists()
        )
    if person is not None:
        full_name = func.trim(func.coalesce(person_table.c.givenName, "") + " " + func.coalesce(person_table.c.familyName, ""))
        reverse_name = func.trim(func.coalesce(person_table.c.familyName, "") + " " + func.coalesce(person_table.c.givenName, ""))
        statement = statement.where(
            select(1)
            .select_from(person_link)
            .join(person_table, person_table.c.db_id == person_link.c.person_id)
            .where(
                person_link.c.paper_id == paper.c.db_id,
                person_table.c.deleted.is_not(True),
                or_(
                    person_table.c.id == person,
                    person_table.c.name.icontains(person, autoescape=True),
                    person_table.c.givenName.icontains(person, autoescape=True),
                    person_table.c.familyName.icontains(person, autoescape=True),
                    full_name.icontains(person, autoescape=True),
                    reverse_name.icontains(person, autoescape=True),
                ),
            )
            .exists()
        )
    return statement.group_by(bucket).order_by(bucket)


async def get_paper_time_series(
    session: AsyncSession,
    aggregation: Aggregation,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    paper_type: PaperTypeEnum | None = None,
    faction: str | None = None,
    person: str | None = None,
) -> PaperTimeSeriesResult:
    """Return JSON-ready counts and zero-filled calendar periods.

    Both dates are inclusive. An omitted bound is inferred from the first/last
    matching paper date; if no rows exist and a bound is missing, series is empty.
    No publication/submission date is inferred from creation or modification dates.
    """
    faction = _normalize_filter(faction)
    person = _normalize_filter(person)
    statement = build_paper_time_series_query(
        aggregation,
        start_date=start_date,
        end_date=end_date,
        paper_type=paper_type,
        faction=faction,
        person=person,
    )
    rows = (await session.exec(statement)).all()
    counts = {bucket.date(): int(count) for bucket, count, _, _ in rows}
    first = start_date if start_date is not None else min((first.date() for _, _, first, _ in rows), default=None)
    last = end_date if end_date is not None else max((last.date() for _, _, _, last in rows), default=None)
    periods = calendar_periods(first, last, aggregation) if first is not None and last is not None else []
    series: list[PaperTimeSeriesPoint] = [{"period_start": period.isoformat(), "count": counts.get(period, 0)} for period in periods]
    return {
        "aggregation": aggregation,
        "start_date": first.isoformat() if first is not None else None,
        "end_date": last.isoformat() if last is not None else None,
        "paper_type": PaperTypeEnum(paper_type).value if paper_type is not None else None,
        "faction": faction,
        "person": person,
        "date_field": "Paper.date",
        "attribution": "Explicit paper originators; name matches may include multiple people or factions.",
        "total": sum(counts.values()),
        "series": series,
    }
