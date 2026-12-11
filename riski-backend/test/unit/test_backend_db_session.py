from unittest.mock import AsyncMock, MagicMock

import pytest
from app import backend as backend_module
from sqlmodel.ext.asyncio.session import AsyncSession


@pytest.mark.asyncio
async def test_backend_supplies_sqlmodel_async_sessions(monkeypatch):
    engine = MagicMock()
    engine.begin.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
    engine.begin.return_value.__aexit__ = AsyncMock(return_value=False)
    engine.dispose = AsyncMock()
    pg_engine = MagicMock()
    pg_engine.close = AsyncMock()
    build_agent = AsyncMock(return_value=object())
    monkeypatch.setattr(backend_module, "create_async_engine", lambda *args, **kwargs: engine)
    monkeypatch.setattr(backend_module, "build_vectorstore", AsyncMock(return_value=(object(), pg_engine)))
    monkeypatch.setattr(backend_module, "setup_langfuse", lambda: (None, None))
    monkeypatch.setattr(backend_module, "build_agent", build_agent)

    app = backend_module.create_app()
    async with app.router.lifespan_context(app):
        sessionmaker = build_agent.await_args.kwargs["db_sessionmaker"]
        assert sessionmaker.class_ is AsyncSession
        assert sessionmaker.kw["expire_on_commit"] is False

    engine.dispose.assert_awaited_once()
    pg_engine.close.assert_awaited_once()
