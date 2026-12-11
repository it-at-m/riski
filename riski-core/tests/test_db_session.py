import pytest
from core.db import db
from pydantic import PostgresDsn
from sqlmodel import Session, create_engine, select


def test_get_session_requires_initialization(monkeypatch):
    monkeypatch.setattr(db, "_engine", None)

    with pytest.raises(RuntimeError, match="Call init_db"):
        db.get_session()


def test_initialized_sessions_use_sqlmodel_and_do_not_expire_on_commit(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    monkeypatch.setattr(db, "_engine", None)
    monkeypatch.setattr(db, "create_engine", lambda *_args, **_kwargs: engine)
    db.init_db(PostgresDsn("postgresql://user:password@localhost:5432/test"))

    with db.get_session() as first, db.get_session() as second:
        assert isinstance(first, Session)
        assert first is not second
        assert first.get_bind() is engine
        assert first.expire_on_commit is False
        assert first.exec(select(1)).one() == 1
        first.commit()

    engine.dispose()
