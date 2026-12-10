from collections.abc import Iterator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import NullPool

from app.config import get_settings


class Base(DeclarativeBase):
    pass


def _make_engine(url: str):
    kwargs = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    else:
        # Transaction-mode poolers (Supabase Supavisor, Neon's PgBouncer) don't support the
        # server-side prepared statements psycopg creates automatically, so turn them off.
        kwargs["connect_args"] = {"prepare_threshold": None}
        if get_settings().is_serverless:
            # Serverless instances freeze between requests; don't hold connections open.
            # Pooling happens server-side through the provider's pooled connection string.
            kwargs["poolclass"] = NullPool
            kwargs.pop("pool_pre_ping")
    return create_engine(url, **kwargs)


engine = _make_engine(get_settings().sqlalchemy_url)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_db() -> None:
    from app import models  # noqa: F401  (register tables)

    Base.metadata.create_all(engine)


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
