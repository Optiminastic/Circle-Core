"""Database access boundary.

Wraps the SQLAlchemy engine so the rest of the app depends on a small, stable
surface (connect, session, healthcheck, ensure_tables) instead of SQLAlchemy
internals. Engine creation is lazy and fault-tolerant: a missing/unreachable
database does not crash the process — endpoints degrade to 503 instead.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.errors import RepositoryError
from app.core.logging import get_logger
from app.core.perf import instrument_engine
from app.repositories import identity_outbox_repository as identity_outbox
from app.repositories import job_repository
from app.repositories.base import DocumentRepository
from app.repositories.document_repository import SqlAlchemyDocumentRepository

logger = get_logger("curcle.db")


_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS "{table}" (
    id         TEXT PRIMARY KEY,
    data       JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""

# Indexes that keep reads cheap as tables grow:
#  - created_at: the default list ordering (avoids a full sort).
#  - GIN(jsonb_path_ops): indexed JSONB containment (`data @> '{...}'`) so
#    filtered lookups (e.g. documents by entityId) don't scan every row.
_INDEX_DDL = (
    'CREATE INDEX IF NOT EXISTS "ix_{table}_created_at" ON "{table}" (created_at)',
    'CREATE INDEX IF NOT EXISTS "ix_{table}_data_gin" ON "{table}" USING GIN (data jsonb_path_ops)',
)

# Employee codes ("EMP-1042") are the primary key of the `employees` table, so they
# must be unique. A sequence makes that true by construction; the previous
# client-side `randomId('EMP', 9000, 1000)` picked a random number in 1000-9999 with
# no uniqueness check, which silently overwrites an existing employee on collision
# (~8% likely at 40 staff, a coin flip by ~110).
#
# Candidate ("CAN-"), interview ("INT-") and job ("JOB-") ids had the exact same
# problem (see docs/INCIDENT_ID_COLLISION.md) and get the same fix here, generalized:
# one sequence per (table, prefix), each fast-forwarded past its highest existing
# numeric suffix at every boot so a freshly created sequence can never hand out a
# number already in use.
_EMPLOYEE_CODE_SEQ = "employee_code_seq"

#: (sequence name, table, id prefix). The prefix's length must match across a
#: table's existing ids for the sync query's `substring(id from len(prefix)+1)`
#: to land on the right starting character.
_CODE_SEQUENCES: tuple[tuple[str, str, str], ...] = (
    (_EMPLOYEE_CODE_SEQ, "employees", "EMP-"),
    ("candidate_code_seq", "candidates", "CAN-"),
    ("interview_code_seq", "interviews", "INT-"),
    ("job_code_seq", "jobs", "JOB-"),
)


def _code_seq_ddl(seq_name: str) -> str:
    return f'CREATE SEQUENCE IF NOT EXISTS "{seq_name}" AS bigint MINVALUE 1000 START 1000'


def _code_seq_sync_sql(seq_name: str, table: str, prefix: str) -> str:
    # GREATEST(...) only ever moves forward — re-running this can never rewind
    # the sequence and reissue an id. Safe to run on every boot.
    start = len(prefix) + 1
    return f"""
    SELECT setval(
        '{seq_name}',
        GREATEST(
            (SELECT last_value FROM "{seq_name}"),
            COALESCE((SELECT MAX(substring(id from {start})::bigint)
                        FROM "{table}"
                       WHERE id ~ '^{prefix}[0-9]+$'), 0),
            1000
        ),
        true
    )
    """


class Database:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._engine: Engine | None = None
        self._session_factory: sessionmaker[Session] | None = None

    def connect(self) -> None:
        if not self._settings.has_database:
            logger.warning("DATABASE_URL is not set — the API will start but data endpoints return 503.")
            return
        try:
            # AUTOCOMMIT: every repository operation is a single statement, so
            # skipping the implicit BEGIN + COMMIT/ROLLBACK saves a round trip
            # per request — still worth keeping even now that the deployment
            # is a co-located Postgres, not a remote one.
            #
            # pool_pre_ping=True: re-enabled — see docs/PERFORMANCE_AUDIT.md
            # P1-1/P1-2. It used to be off specifically because a SELECT 1 RTT
            # on every checkout was expensive against a remote serverless DB
            # (Neon); against a same-host container that RTT is sub-millisecond,
            # so there's no longer a reason to skip the safety it buys (a
            # connection killed by local resource pressure, not just a remote
            # pooler's idle timeout, now surfaces before a real query hits it).
            #
            # TCP keepalives keep pooled connections alive through NAT/idle.
            self._engine = create_engine(
                self._settings.sqlalchemy_url,
                isolation_level="AUTOCOMMIT",
                pool_pre_ping=True,
                pool_recycle=self._settings.db_pool_recycle,
                pool_size=self._settings.db_pool_size,
                max_overflow=self._settings.db_max_overflow,
                pool_timeout=self._settings.db_pool_timeout,
                connect_args={
                    "connect_timeout": 10,
                    "keepalives": 1,
                    "keepalives_idle": 30,
                    "keepalives_interval": 10,
                    "keepalives_count": 3,
                },
                future=True,
            )
            # statement_timeout — bounds any single query's worst case
            # server-side; see docs/PERFORMANCE_AUDIT.md P0-4. Applied as a
            # `SET` on every new pooled connection via this `connect` event,
            # NOT as a libpq startup parameter (`options=-c statement_timeout=...`):
            # that form is REJECTED outright by Neon's pooled/PgBouncer
            # endpoint ("unsupported startup parameter in options") — which
            # is exactly what the dev/staging DATABASE_URL in this repo
            # points at. Production's self-hosted, unpooled Postgres would
            # have accepted either form, but a `SET` after connect works
            # everywhere this app actually runs, dev included.
            @event.listens_for(self._engine, "connect")
            def _set_statement_timeout(dbapi_connection: Any, connection_record: Any) -> None:  # noqa: ANN401
                cursor = dbapi_connection.cursor()
                try:
                    cursor.execute(f"SET statement_timeout = {self._settings.db_statement_timeout_ms}")
                finally:
                    cursor.close()
            self._session_factory = sessionmaker(bind=self._engine, expire_on_commit=False, future=True)
            instrument_engine(self._engine)
            logger.info("Database engine initialized.")
        except SQLAlchemyError as exc:  # pragma: no cover - defensive
            logger.exception("Failed to initialize database engine: %s", exc)
            self._engine = None
            self._session_factory = None

    def dispose(self) -> None:
        if self._engine is not None:
            self._engine.dispose()

    @property
    def is_ready(self) -> bool:
        return self._session_factory is not None

    def session(self) -> Session:
        if self._session_factory is None:
            raise RepositoryError("Database is not configured. Set DATABASE_URL and restart.")
        return self._session_factory()

    @contextmanager
    def repository(self) -> Iterator[DocumentRepository]:
        """A short-lived DocumentRepository backed by its own session, closed
        on exit. For a handler that needs explicit control over exactly when
        a pooled connection is released — e.g. around a slow external HTTP
        call — rather than holding one open for FastAPI's whole
        `Depends(get_repository)` request lifecycle. See
        docs/PERFORMANCE_AUDIT.md P1-1 (bgv_ongrid.ongrid_status).

        Deliberately returns the `DocumentRepository` Protocol, not the
        concrete `SqlAlchemyDocumentRepository` — callers (and their tests)
        depend only on the abstraction; this is the one place, the "database
        access boundary" per this module's own docstring, that is allowed to
        know the concrete implementation.
        """
        session = self.session()
        try:
            yield SqlAlchemyDocumentRepository(session)
        finally:
            session.close()

    def healthcheck(self) -> bool:
        if self._engine is None:
            return False
        try:
            with self._engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return True
        except SQLAlchemyError as exc:
            logger.error("Healthcheck failed: %s", exc)
            return False

    def ensure_tables(self, tables: list[str]) -> None:
        if self._engine is None:
            return
        try:
            with self._engine.begin() as conn:
                for table in tables:
                    conn.execute(text(_TABLE_DDL.format(table=table)))
                    for index_ddl in _INDEX_DDL:
                        conn.execute(text(index_ddl.format(table=table)))
            logger.info("Ensured %d resource tables (with indexes) exist.", len(tables))
        except SQLAlchemyError as exc:
            logger.exception("Failed to ensure tables: %s", exc)

    def ensure_code_sequences(self) -> None:
        """Create every managed id sequence and fast-forward each past its
        table's existing ids (employees, candidates, interviews, jobs).

        Must run after ensure_tables — the sync statement reads each table.
        Each sequence is independent: one failing (e.g. a table missing) is
        logged, not raised, and does not stop the others from being ensured.
        """
        if self._engine is None:
            return
        for seq_name, table, prefix in _CODE_SEQUENCES:
            try:
                with self._engine.begin() as conn:
                    conn.execute(text(_code_seq_ddl(seq_name)))
                    last = conn.execute(text(_code_seq_sync_sql(seq_name, table, prefix))).scalar_one()
                logger.info("%s ready (next code will be %s%d).", seq_name, prefix, last + 1)
            except SQLAlchemyError as exc:
                logger.exception("Failed to ensure %s: %s", seq_name, exc)

    def ensure_identity_outbox(self) -> None:
        """Create the id-sync push outbox. Logged, not raised, like the others: the
        app still serves HR without it, and enqueueing reports the failure."""
        if self._engine is None:
            return
        try:
            with self._engine.begin() as conn:
                conn.execute(text(identity_outbox.TABLE_DDL))
                conn.execute(text(identity_outbox.INDEX_DDL))
        except SQLAlchemyError as exc:
            logger.exception("Failed to ensure identity outbox: %s", exc)

    def ensure_job_queue(self) -> None:
        """Create the background job queue table. See
        app/repositories/job_repository.py and
        docs/PERFORMANCE_IMPLEMENTATION_LOG.md Phase 3."""
        if self._engine is None:
            return
        try:
            with self._engine.begin() as conn:
                conn.execute(text(job_repository.TABLE_DDL))
                for index_ddl in job_repository.INDEX_DDL:
                    conn.execute(text(index_ddl))
        except SQLAlchemyError as exc:
            logger.exception("Failed to ensure job queue: %s", exc)
