"""Database per service. Each service process imports only its own models,
so create_all only creates that service's tables plus the shared infrastructure
tables below (outbox, processed events, audit, failed work)."""
from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, Integer, String, Text, create_engine, event, text
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.orm.decl_base import _declarative_constructor

from .telemetry import instrument_engine


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    type_annotation_map = {dict: JSON, list: JSON}

    def __init__(self, **kwargs):
        # SQLAlchemy applies column defaults only at flush time; apply constant
        # and simple callable defaults now so new objects are usable before they are saved.
        for col in self.__table__.columns:
            d = col.default
            if col.key in kwargs or d is None:
                continue
            if d.is_scalar:
                kwargs[col.key] = d.arg
            elif d.is_callable:  # e.g. created_at=utcnow (SQLAlchemy wraps it to take a context)
                kwargs[col.key] = d.arg(None)
        _declarative_constructor(self, **kwargs)


class Outbox(Base):
    __tablename__ = "outbox"
    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    topic: Mapped[str] = mapped_column(String(64))
    event_type: Mapped[str] = mapped_column(String(64))
    payload: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ProcessedEvent(Base):
    __tablename__ = "processed_events"
    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    event_type: Mapped[str] = mapped_column(String(64))
    processed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AuditLog(Base):
    """Append-only audit trail: who, role, what, when, why, from where."""
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    actor: Mapped[str] = mapped_column(String(64))
    role: Mapped[str] = mapped_column(String(32))
    action: Mapped[str] = mapped_column(String(32))
    resource_type: Mapped[str] = mapped_column(String(32))
    resource_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    patient_ref: Mapped[str | None] = mapped_column(String(32), nullable=True)
    purpose: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    correlation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    allowed: Mapped[bool] = mapped_column(Boolean, default=True)


class FailedWork(Base):
    """Work that needs follow-up (dead-lettered events, failed notifications,
    expired approvals) with a re-drive endpoint (Phase 15)."""
    __tablename__ = "failed_work"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(32))
    reference: Mapped[str] = mapped_column(String(64))
    error_code: Mapped[str] = mapped_column(String(32))
    payload: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="open")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Database:
    def __init__(self, url: str | None = None, service: str = "service") -> None:
        url = url or os.environ.get("DATABASE_URL") or f"sqlite:///./data_{service}.db"
        kwargs: dict = {"pool_pre_ping": True}
        if url.startswith("sqlite"):
            kwargs = {"connect_args": {"check_same_thread": False, "timeout": 30}}
        else:
            kwargs.update(pool_size=5, max_overflow=10)
        self.url = url
        self.engine = create_engine(url, **kwargs)
        if url.startswith("sqlite"):
            with self.engine.connect() as c:
                c.execute(text("PRAGMA journal_mode=WAL"))

            @event.listens_for(self.engine, "connect")
            def _sqlite_fk(dbapi_conn, _record):  # enforce foreign keys like Postgres does
                dbapi_conn.execute("PRAGMA foreign_keys=ON")
        instrument_engine(self.engine)
        self.SessionLocal = sessionmaker(bind=self.engine, expire_on_commit=False)

    def create_all(self) -> None:
        Base.metadata.create_all(self.engine)

    @contextmanager
    def session(self):
        s: Session = self.SessionLocal()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    def ping(self) -> None:
        with self.engine.connect() as c:
            c.execute(text("SELECT 1"))


_db: Database | None = None


def init_db(service: str, url: str | None = None) -> Database:
    global _db
    _db = Database(url, service)
    return _db


def get_db() -> Database:
    assert _db is not None, "init_db() not called"
    return _db


def get_session():
    """FastAPI dependency: one transaction per request."""
    with get_db().session() as s:
        yield s
