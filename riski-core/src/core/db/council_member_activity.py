"""Read-only activity statistics based on explicit RIS person originators."""

from datetime import date, datetime, time
from typing import TypedDict

from sqlalchemy import func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from core.model.data_models import Paper, PaperOriginatorPersonLink, PaperTypeEnum, Person


class MemberActivity(TypedDict):
    person_id: str
    name: str
    count: int


class AssociatedPaper(TypedDict):
    id: str
    reference: str | None
    name: str | None
    date: str | None
    paper_type: str | None


class CouncilMemberActivityResult(TypedDict):
    status: str
    person: str | None
    paper_type: str | None
    start_date: str | None
    end_date: str | None
    attribution: str
    members: list[MemberActivity]
    candidates: list[dict[str, str]]
    papers: list[AssociatedPaper]
    papers_requested: bool
    papers_offset: int
    papers_truncated: bool


P = Paper.__table__
PERSON = Person.__table__
LINK = PaperOriginatorPersonLink.__table__


def _paper_conditions(paper_type, start_date, end_date):
    if start_date is not None and end_date is not None and start_date > end_date:
        raise ValueError("start_date must be on or before end_date")
    conditions = [P.c.deleted.is_not(True)]
    if paper_type is not None:
        conditions.append(P.c.paper_type == PaperTypeEnum(paper_type).value)
    else:
        conditions.append(
            P.c.paper_type.in_(
                [
                    PaperTypeEnum.COUNCIL_PROPOSAL.value,
                    PaperTypeEnum.COUNCIL_REQUEST.value,
                    PaperTypeEnum.SUPPLEMENTARY_PROPOSAL.value,
                ]
            )
        )
    if start_date is not None:
        conditions.append(P.c.date >= datetime.combine(start_date, time.min))
    if end_date is not None:
        conditions.append(P.c.date <= datetime.combine(end_date, time.max))
    return conditions


def _name(row):
    return row.name or " ".join(part for part in (row.givenName, row.familyName) if part) or row.id


def _person_query(person):
    full_name = func.trim(func.coalesce(PERSON.c.givenName, "") + " " + func.coalesce(PERSON.c.familyName, ""))
    reverse_name = func.trim(func.coalesce(PERSON.c.familyName, "") + " " + func.coalesce(PERSON.c.givenName, ""))
    # Full name, surname or exact RIS ID; no fuzzy substring merging of people.
    return (
        select(PERSON.c.id, PERSON.c.name, PERSON.c.givenName, PERSON.c.familyName)
        .where(
            PERSON.c.deleted.is_not(True),
            or_(
                PERSON.c.id == person,
                func.lower(PERSON.c.name) == func.lower(person),
                func.lower(PERSON.c.familyName) == func.lower(person),
                func.lower(full_name) == func.lower(person),
                func.lower(reverse_name) == func.lower(person),
            ),
        )
        .distinct()
        .order_by(PERSON.c.id, PERSON.c.name, PERSON.c.givenName, PERSON.c.familyName)
    )


def _matching_papers(conditions, person_id=None):
    query = (
        select(PERSON.c.id.label("person_id"), P.c.id.label("paper_id"), P.c.reference, P.c.name, P.c.date, P.c.paper_type)
        .select_from(PERSON.join(LINK, PERSON.c.db_id == LINK.c.person_id).join(P, P.c.db_id == LINK.c.paper_id))
        .where(PERSON.c.deleted.is_not(True), *conditions)
    )
    if person_id is not None:
        query = query.where(PERSON.c.id == person_id)
    # Deduplicate duplicate storage rows by stable RIS paper URL; deterministic representative.
    return query.add_columns(
        func.row_number()
        .over(
            partition_by=(PERSON.c.id, P.c.id),
            order_by=(P.c.date.desc().nulls_last(), P.c.db_id),
        )
        .label("row_number")
    ).cte("matching_papers")


async def query_council_member_activity(
    session: AsyncSession,
    *,
    person: str | None = None,
    paper_type: PaperTypeEnum | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    ranking: str = "descending",
    limit: int = 10,
    include_papers: bool = False,
    papers_offset: int = 0,
    papers_limit: int = 100,
) -> CouncilMemberActivityResult:
    """Count distinct RIS papers per originator. Rankings include boundary ties.

    Without a paper type, scope is council motions, inquiries and supplementary motions.
    Rankings include people with matching papers, not an independently verified council roster.
    Undated papers count only when no date bound excludes them. Individual paper lists are paginated.
    """
    if ranking not in ("ascending", "descending") or not 1 <= limit <= 100:
        raise ValueError("Invalid ranking or limit (1–100)")
    if not 1 <= papers_limit <= 100 or papers_offset < 0:
        raise ValueError("Invalid paper pagination")
    if person is not None:
        person = " ".join(person.split())
        if not person:
            raise ValueError("person must not be blank")
    if include_papers and person is None:
        raise ValueError("Paper lists require a specific person")
    conditions = _paper_conditions(paper_type, start_date, end_date)
    result: CouncilMemberActivityResult = {
        "status": "ok",
        "person": person,
        "paper_type": PaperTypeEnum(paper_type).value if paper_type is not None else None,
        "start_date": start_date.isoformat() if start_date else None,
        "end_date": end_date.isoformat() if end_date else None,
        "attribution": "Explicit RIS person originators; no inferred authorship or verified council membership. "
        "Default types: Stadtratsantrag, Stadtratsanfrage, Ergänzungsantrag. Dates use Paper.date.",
        "members": [],
        "candidates": [],
        "papers": [],
        "papers_requested": include_papers,
        "papers_offset": papers_offset,
        "papers_truncated": False,
    }
    if person is not None:
        rows = (await session.execute(_person_query(person))).all()
        by_id = {row.id: row for row in rows}
        if len(by_id) != 1:
            result["status"] = "ambiguous_person" if by_id else "person_not_found"
            result["candidates"] = [{"person_id": row.id, "name": _name(row)} for row in by_id.values()]
            return result
        row = next(iter(by_id.values()))
        papers = _matching_papers(conditions, row.id)
        filtered = select(papers).where(papers.c.row_number == 1).cte("distinct_papers")
        # Count and page in one database statement; even an empty page retains the total.
        total = select(func.count()).select_from(filtered).scalar_subquery()
        if include_papers:
            page = (
                select(filtered)
                .order_by(filtered.c.date.desc().nulls_last(), filtered.c.paper_id)
                .offset(papers_offset)
                .limit(papers_limit)
                .cte("paper_page")
            )
            totals = select(total.label("total")).cte("totals")
            statement = (
                select(totals.c.total, page)
                .select_from(totals.outerjoin(page, true()))
                .order_by(page.c.date.desc().nulls_last(), page.c.paper_id)
            )
            page_rows = (await session.execute(statement)).all()
            count = int(page_rows[0].total)
            result["papers"] = [
                {
                    "id": p.paper_id,
                    "reference": p.reference,
                    "name": p.name,
                    "date": p.date.isoformat() if p.date else None,
                    "paper_type": p.paper_type,
                }
                for p in page_rows
                if p.paper_id is not None
            ]
            result["papers_truncated"] = papers_offset + len(result["papers"]) < count
        else:
            count = int((await session.execute(select(total))).scalar_one())
        result["members"] = [{"person_id": row.id, "name": _name(row), "count": count}]
        return result

    papers = _matching_papers(conditions)
    counts = (
        select(papers.c.person_id, func.count().label("count"))
        .where(papers.c.row_number == 1)
        .group_by(papers.c.person_id)
        .cte("member_counts")
    )
    order = counts.c.count.desc() if ranking == "descending" else counts.c.count.asc()
    top = select(counts.c.count).order_by(order).limit(limit).subquery()
    cutoff = select(func.min(top.c.count) if ranking == "descending" else func.max(top.c.count)).scalar_subquery()
    # One deterministic display name per stable person ID.
    names = (
        select(
            PERSON.c.id,
            PERSON.c.name,
            PERSON.c.givenName,
            PERSON.c.familyName,
            func.row_number().over(partition_by=PERSON.c.id, order_by=PERSON.c.db_id).label("rn"),
        )
        .where(PERSON.c.deleted.is_not(True))
        .cte("person_names")
    )
    statement = (
        select(names.c.id, names.c.name, names.c.givenName, names.c.familyName, counts.c.count)
        .select_from(counts.join(names, counts.c.person_id == names.c.id))
        .where(names.c.rn == 1, counts.c.count >= cutoff if ranking == "descending" else counts.c.count <= cutoff)
        .order_by(order, counts.c.person_id)
    )
    result["members"] = [
        {"person_id": row.id, "name": _name(row), "count": int(row.count)} for row in (await session.execute(statement)).all()
    ]
    return result
