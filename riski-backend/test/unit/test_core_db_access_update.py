from datetime import datetime

from core.db.db_access import update_object
from core.model.data_models import File
from sqlmodel import Field, Relationship, Session, SQLModel, create_engine, select


class UpdateTestChild(SQLModel, table=True):
    id: int = Field(primary_key=True)
    parent_id: int | None = Field(default=None, foreign_key="updatetestparent.db_id")


class UpdateTestParent(SQLModel, table=True):
    db_id: int = Field(primary_key=True)
    name: str
    created: datetime
    modified: datetime
    children: list[UpdateTestChild] = Relationship()


def test_update_replaces_relationships_and_preserves_identity_and_audit_fields():
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine, tables=[UpdateTestParent.__table__, UpdateTestChild.__table__])
    original_time = datetime(2020, 1, 1)

    with Session(engine, expire_on_commit=False) as session:
        parent = UpdateTestParent(db_id=1, name="old", created=original_time, modified=original_time)
        old_child = UpdateTestChild(id=1)
        detached_child = UpdateTestChild(id=2)
        parent.children = [old_child]
        session.add_all([parent, detached_child])
        session.commit()
        session.expunge(detached_child)

        incoming = UpdateTestParent(db_id=99, name="new", created=datetime(2025, 1, 1), modified=datetime(2025, 1, 1))
        incoming.children = [detached_child, UpdateTestChild(id=3)]
        update_object(incoming, parent, session)
        session.commit()
        session.refresh(parent)

        assert (parent.db_id, parent.name, parent.created, parent.modified) == (1, "new", original_time, original_time)
        assert {child.id for child in parent.children} == {2, 3}
        assert session.exec(select(UpdateTestChild).where(UpdateTestChild.id == 1)).one().parent_id is None

        incoming.children = []
        update_object(incoming, parent, session)
        session.commit()
        session.refresh(parent)
        assert parent.children == []

    engine.dispose()


def test_update_file_preserves_content_and_size():
    original = File(id="original", accessUrl="https://example.org/old", content=b"saved", size=5)
    incoming = File(id="updated", accessUrl="https://example.org/new", content=b"new", size=3)

    with Session(create_engine("sqlite:///:memory:")) as session:
        update_object(incoming, original, session)

    assert original.id == "updated"
    assert original.accessUrl == "https://example.org/new"
    assert original.content == b"saved"
    assert original.size == 5
