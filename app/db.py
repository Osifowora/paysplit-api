from collections.abc import Iterator

from sqlalchemy import create_engine, inspect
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
# start, and on a fresh database it changes nothing. create_all makes new tables and _add_new_columns
# adds new nullable columns to existing ones, before these run. Optional second item: the only dialect
# it runs on.
MIGRATIONS = [
    # 2026-12: provider statuses normalised to the port's status sets.
    "UPDATE wallets SET provider_status = lower(provider_status) WHERE provider_status IN ('Active', 'Pending', 'Failed')",
    "UPDATE payouts SET status = 'success' WHERE status = 'succeeded'",
    "UPDATE payouts SET status = 'pending' WHERE status = 'processing'",
    "UPDATE kyc_checks SET status = 'approved' WHERE status = 'passed'",
    "UPDATE kyc_checks SET status = 'rejected' WHERE status = 'failed'",
    # 2026-12: balances are derived from ledger lines; the stored balance column is gone.
    ("ALTER TABLE ledger_accounts DROP COLUMN IF EXISTS balance_kobo", "postgresql"),
    # 2026-12 (PRD): rules are draft | active | paused with priorities 1..10; cycles use the PRD statuses;
    # skipped payouts record the funds that were available.
    "UPDATE split_rules SET status = CASE WHEN active THEN 'active' ELSE 'paused' END WHERE status IS NULL",
    "UPDATE split_rules SET priority = 10 WHERE priority > 10",
    "UPDATE split_rules SET priority = 1 WHERE priority < 1",
    "UPDATE pay_cycles SET status = 'pending' WHERE status = 'processing'",
    "UPDATE pay_cycles SET status = 'partially_completed' WHERE status = 'partially_failed'",
    "UPDATE pay_cycles SET status = 'failed' WHERE status = 'completed' AND id IN (SELECT cycle_id FROM payouts) "
    "AND id NOT IN (SELECT cycle_id FROM payouts WHERE status = 'success')",
    "UPDATE pay_cycles SET status = 'partially_completed' WHERE status = 'completed' AND id IN "
    "(SELECT cycle_id FROM payouts WHERE status IN ('skipped', 'failed', 'reversed'))",
    "UPDATE pay_cycles SET status = 'successful' WHERE status = 'completed'",
    # 2026-12 (PRD): accounts that existed before email verification are treated as verified; Nigeria was
    # the only market. Names are split from full_name for the new first/last fields.
    "UPDATE users SET email_verified_at = created_at WHERE email_verified_at IS NULL "
    "AND created_at < '2026-12-11 04:00:00'",
    "UPDATE users SET country = 'NG' WHERE country IS NULL AND created_at < '2026-12-11 04:00:00'",
    "UPDATE pay_ins SET is_test = false WHERE is_test IS NULL",
    "UPDATE wallets SET category = 'savings' WHERE category IS NULL AND kind = 'savings'",
    "UPDATE beneficiaries SET category = 'other' WHERE category IS NULL",
    ("UPDATE users SET first_name = split_part(full_name, ' ', 1), "
     "last_name = NULLIF(regexp_replace(full_name, '^\\S+\\s*', ''), '') WHERE first_name IS NULL", "postgresql"),
    # jsonb, not json: users are selected with DISTINCT, and Postgres has no equality for json
    ("ALTER TABLE users ALTER COLUMN notification_prefs TYPE jsonb USING notification_prefs::jsonb", "postgresql"),
]


def _add_new_columns(conn) -> None:
    """ALTER TABLE ... ADD COLUMN for model columns an existing table lacks (new columns are nullable,
    or get their value from a migration below)."""
    insp = inspect(conn)
    for table in Base.metadata.sorted_tables:
        if not insp.has_table(table.name):
            continue
        have = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name not in have:
                kind = col.type.compile(dialect=conn.dialect)
                conn.exec_driver_sql(f'ALTER TABLE {table.name} ADD COLUMN "{col.name}" {kind}')


def init_db() -> None:
    from app import models  # noqa: F401  (register tables)

    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        _add_new_columns(conn)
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
