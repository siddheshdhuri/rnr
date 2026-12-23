from functools import lru_cache

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings


def _database_url() -> str:
    url = get_settings().database_url
    if not url:
        raise RuntimeError("DATABASE_URL is required")
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url.removeprefix("postgres://")
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url.removeprefix("postgresql://")
    elif not url.startswith("postgresql+psycopg://"):
        raise RuntimeError("DATABASE_URL must use PostgreSQL with the psycopg driver")
    return url


def _database_connect_args() -> dict[str, str | int]:
    settings = get_settings()
    connect_args: dict[str, str | int] = {
        "connect_timeout": 5,
        "sslmode": settings.database_sslmode,
    }
    if settings.database_sslrootcert:
        connect_args["sslrootcert"] = settings.database_sslrootcert
    return connect_args


@lru_cache
def get_engine() -> Engine:
    return create_engine(
        _database_url(),
        connect_args=_database_connect_args(),
        pool_pre_ping=True,
        pool_timeout=5,
    )


@lru_cache
def get_session_factory() -> sessionmaker[Session]:
    return sessionmaker(bind=get_engine(), expire_on_commit=False)
