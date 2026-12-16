"""Database engine and session factory.

G-25: this module supports SQLite (default for dev/test) and PostgreSQL
(intended for production). Selection is driven by the ``DATABASE_URL`` env var.

Supported URL forms:
  * ``sqlite:///./evalops.db`` (default) — relative paths are normalised to be
    absolute relative to ``apps/api`` so tests do not depend on CWD.
  * ``sqlite:////absolute/path.db``
  * ``postgresql+psycopg://user:pass@host:port/dbname`` — preferred prod driver.
  * ``postgresql+asyncpg://...`` — accepted but transparently rewritten to
    ``postgresql+psycopg`` since the project uses sync SQLAlchemy.
  * ``postgresql://...`` — accepted; SQLAlchemy chooses the default driver.

The ``psycopg`` driver is a regular dependency in ``pyproject.toml``.

Schema management (Phase 7A): production targets opt into Alembic by setting
``EVALOPS_USE_ALEMBIC=1``; the FastAPI lifespan then runs
``alembic upgrade head`` at startup. SQLite dev/test continues to use
``Base.metadata.create_all`` because the test suite recreates the database
by deleting ``evalops.db*`` between runs, which is incompatible with
Alembic's ``alembic_version`` bookkeeping. See
``docs/ops/database-migrations.md``.
"""
from collections.abc import Generator
import os

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session, declarative_base, sessionmaker

from app.broken_unicode import loads


def _normalize_database_url(url: str) -> str:
    if url.startswith("sqlite:///./"):
        api_root = os.path.dirname(os.path.dirname(__file__))
        rel_path = url.removeprefix("sqlite:///./")
        abs_path = os.path.abspath(os.path.join(api_root, rel_path))
        return f"sqlite:///{abs_path.replace(os.sep, '/')}"
    if url.startswith("postgresql+asyncpg://"):
        return url.replace("postgresql+asyncpg://", "postgresql+psycopg://", 1)
    return url


DATABASE_URL = _normalize_database_url(os.getenv("DATABASE_URL", "sqlite:///./evalops.db"))

connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, future=True, pool_pre_ping=True, connect_args=connect_args, json_deserializer=loads)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
Base = declarative_base()


def is_postgres() -> bool:
    """Return True if the configured engine targets PostgreSQL."""
    return engine.dialect.name == "postgresql"


def is_sqlite() -> bool:
    return engine.dialect.name == "sqlite"


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def ensure_schema_compatibility() -> None:
    """
    Lightweight compatibility fix for local/dev databases created before
    later schema migrations were introduced.
    """
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())

    if "organizations" in tables:
        org_cols = {col["name"] for col in inspector.get_columns("organizations")}
        if "membership_version" not in org_cols:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE organizations ADD COLUMN membership_version INTEGER NOT NULL DEFAULT 0"))
        if "archived_at" not in org_cols:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE organizations ADD COLUMN archived_at DATETIME"))

    if "users" in tables:
        user_cols = {col["name"] for col in inspector.get_columns("users")}
        if "password_hash" not in user_cols:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE users ADD COLUMN password_hash VARCHAR(512)"))

        if "credential_version" not in user_cols:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE users ADD COLUMN credential_version INTEGER NOT NULL DEFAULT 0"))

    if "api_keys" in tables:
        key_cols = {col["name"] for col in inspector.get_columns("api_keys")}
        if "expires_at" not in key_cols:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE api_keys ADD COLUMN expires_at DATETIME"))

    if "projects" in tables:
        project_cols = {col["name"] for col in inspector.get_columns("projects")}
        if "default_environment" not in project_cols:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE projects ADD COLUMN default_environment VARCHAR(16) NOT NULL DEFAULT 'prod'"))
        if "trace_retention_days" not in project_cols:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE projects ADD COLUMN trace_retention_days INTEGER CONSTRAINT ck_projects_trace_retention_days CHECK (trace_retention_days BETWEEN 1 AND 36500)"))

    if "usage_counters" in tables:
        counter_cols = {col["name"] for col in inspector.get_columns("usage_counters")}
        if "purged_evaluation_cost_usd" not in counter_cols:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE usage_counters ADD COLUMN purged_evaluation_cost_usd NUMERIC(12, 6) NOT NULL DEFAULT 0"))
