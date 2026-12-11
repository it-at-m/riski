from urllib.parse import urlsplit

from pydantic import PostgresDsn
from sqlmodel import Session, SQLModel, create_engine

from src.logtools import getLogger

_engine = None
logger = getLogger()


###########################################################
#############  Create Database Schema #####################
###########################################################
def init_db(db_url: PostgresDsn) -> None:
    """
    Initialize the module-level engine used by sessions.
    Call this from the application before using get_session()/create_db_and_tables().
    """
    global _engine
    if _engine is None:
        logger.info(
            f"########## Initializing DB connection: {db_url.scheme}://<user><pw>@{urlsplit(str(db_url)).hostname}:{urlsplit(str(db_url)).port}{db_url.path} ##########"
        )
        _engine = create_engine(db_url.encoded_string(), echo=False)


def get_engine():
    """
    Return initialized engine. If not available, raises.
    """
    global _engine
    if _engine is None:
        raise RuntimeError("Database engine not initialized. Call init_db(db_url) first.")
    return _engine


def get_session() -> Session:
    """
    Return a new Session instance from the module-level session factory.
    Application must call init_db(db_url) before this.
    Use as context manager: `with get_session() as sess: ...`
    """
    if _engine is None:
        raise RuntimeError("Session factory not initialized. Call init_db(db_url) first.")
    return Session(bind=_engine, expire_on_commit=False)


def create_db_and_tables() -> None:
    """
    Create DB tables.
    """
    SQLModel.metadata.create_all(get_engine())
