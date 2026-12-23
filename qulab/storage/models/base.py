from datetime import datetime, timezone

from sqlalchemy import Engine, create_engine, event, inspect, text
from sqlalchemy.orm import Session, declarative_base, sessionmaker

Base = declarative_base()


def utcnow() -> datetime:
    """Return timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def reserve_writer(session: Session) -> None:
    """Reserve SQLite's writer slot before a read/modify/write in a fresh session."""
    if session.get_bind().dialect.name == "sqlite":
        session.execute(text("BEGIN IMMEDIATE"))


class SessionManager:
    """Manages SQLAlchemy sessions for storage operations."""

    def __init__(self, engine: Engine):
        self.engine = engine
        self.Session = sessionmaker(bind=engine)

    @classmethod
    def from_url(cls, url: str) -> "SessionManager":
        """Create a SessionManager from a database URL."""
        engine = create_engine(url)

        # Enable WAL mode for SQLite to improve concurrent access performance
        @event.listens_for(engine, "connect")
        def set_sqlite_wal_mode(dbapi_conn, connection_record):
            """Enable WAL mode for SQLite database."""
            import sqlite3
            if isinstance(dbapi_conn, sqlite3.Connection):
                dbapi_conn.execute("PRAGMA journal_mode=WAL")

        return cls(engine)

    def get_session(self) -> Session:
        """Get a new session."""
        return self.Session()

    def create_tables(self):
        """Create all tables."""
        Base.metadata.create_all(self.engine)


# Update timestamps on modification
@event.listens_for(Base, "before_update", propagate=True)
def update_mtime(mapper, connection, target):
    """Automatically update mtime before any update."""
    if hasattr(target, "mtime"):
        changed = {attr.key for attr in inspect(target).attrs if attr.history.has_changes()}
        if changed - {"atime"}:
            target.mtime = utcnow()
