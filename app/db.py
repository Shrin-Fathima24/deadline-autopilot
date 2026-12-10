"""Database engine and session setup."""

import hashlib
import json
from collections.abc import Generator

from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings


class Base(DeclarativeBase):
    """Base class for SQLAlchemy models."""


def _create_engine(database_url: str):
    """Create an engine with SQLite's per-thread connection check disabled."""
    connect_args = {"check_same_thread": False} if database_url.startswith("sqlite") else {}
    return create_engine(database_url, connect_args=connect_args)


engine = _create_engine(get_settings().database_url)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_db() -> Generator[Session, None, None]:
    """Yield a database session and always close it after the request."""
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def ensure_audit_immutability(bind=engine) -> None:
    """Install SQLite append-only triggers even when audit_events already existed."""
    if bind.dialect.name != "sqlite":
        return
    with bind.begin() as connection:
        connection.execute(
            text(
                "CREATE TRIGGER IF NOT EXISTS audit_events_no_update "
                "BEFORE UPDATE ON audit_events BEGIN "
                "SELECT RAISE(ABORT, 'audit events are append-only'); END"
            )
        )
        connection.execute(
            text(
                "CREATE TRIGGER IF NOT EXISTS audit_events_no_delete "
                "BEFORE DELETE ON audit_events BEGIN "
                "SELECT RAISE(ABORT, 'audit events are append-only'); END"
            )
        )


def ensure_approval_payload_integrity(bind=engine) -> None:
    """Add and backfill execution-payload hashes for databases from earlier Phase 5 runs."""
    if bind.dialect.name != "sqlite":
        return
    with bind.begin() as connection:
        columns = {
            row[1] for row in connection.execute(text("PRAGMA table_info(approval_payloads)"))
        }
        if not columns or "payload_hash" in columns:
            return
        connection.execute(
            text(
                "ALTER TABLE approval_payloads ADD COLUMN payload_hash "
                "VARCHAR(64) NOT NULL DEFAULT ''"
            )
        )
        rows = connection.execute(
            text("SELECT approval_id, args_json FROM approval_payloads")
        ).mappings().all()
        for row in rows:
            args = json.loads(row["args_json"])
            canonical_args = json.dumps(args, sort_keys=True, separators=(",", ":"))
            payload_hash = hashlib.sha256(canonical_args.encode("utf-8")).hexdigest()
            connection.execute(
                text(
                    "UPDATE approval_payloads SET payload_hash = :payload_hash "
                    "WHERE approval_id = :approval_id"
                ),
                {"approval_id": row["approval_id"], "payload_hash": payload_hash},
            )
