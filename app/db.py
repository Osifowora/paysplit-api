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


# Migrations, applied in order at start-up. Each statement must be idempotent: it runs on every cold
# start, and on a fresh database it changes nothing. (create_all makes new tables.) Optional second
# item: the only dialect it runs on.
MIGRATIONS = [
    # 2026-12: provider statuses normalised to the port's status sets.
    "UPDATE wallets SET provider_status = lower(provider_status) WHERE provider_status IN ('Active', 'Pending', 'Failed')",
    "UPDATE payouts SET status = 'success' WHERE status = 'succeeded'",
    "UPDATE payouts SET status = 'pending' WHERE status = 'processing'",
    "UPDATE kyc_checks SET status = 'approved' WHERE status = 'passed'",
    "UPDATE kyc_checks SET status = 'rejected' WHERE status = 'failed'",
    # 2026-12: balances are derived from ledger lines; the stored balance column is gone.
    ("ALTER TABLE ledger_accounts DROP COLUMN IF EXISTS balance_kobo", "postgresql"),
]


def init_db() -> None:
    from app import models  # noqa: F401  (register tables)

    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        for step in MIGRATIONS:
            sql, dialect = (step, None) if isinstance(step, str) else step
            if dialect in (None, engine.dialect.name):
                conn.exec_driver_sql(sql)


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
