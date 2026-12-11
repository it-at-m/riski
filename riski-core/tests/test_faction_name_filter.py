import sqlite3

import pytest
from core.db.db_access import query_faction_activity
from core.model.data_models import Organization, OrganizationClassificationEnum, Paper, PaperOriginatorOrgLink
from sqlmodel import Session, SQLModel, create_engine


class AsyncSessionAdapter:
    def __init__(self, session: Session):
        self.session = session

    async def exec(self, statement):
        return self.session.exec(statement)


@pytest.mark.asyncio
@pytest.mark.parametrize("search", ["  STRAẞE  ", "  GRÜẞE  "])
async def test_faction_filter_uses_database_lower_for_both_operands(search):
    connection = sqlite3.connect(":memory:")
    connection.create_function("lower", 1, lambda value: value.lower() if value is not None else None)
    engine = create_engine("sqlite://", creator=lambda: connection)
    SQLModel.metadata.create_all(engine, tables=[Organization.__table__, Paper.__table__, PaperOriginatorOrgLink.__table__])

    with Session(engine) as session:
        session.add(
            Organization(
                id="https://example.org/faction", name="Straße", shortName="Grüße", classification=OrganizationClassificationEnum.FACTION
            )
        )
        session.commit()
        rows, *_ = await query_faction_activity(AsyncSessionAdapter(session), faction_name=search)

    assert [(row.name, row.short_name) for row in rows] == [("Straße", "Grüße")]
    engine.dispose()
