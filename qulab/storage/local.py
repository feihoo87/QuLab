"""LocalStorage implementation - file-based storage with SQLite metadata."""

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Iterator, List, Optional, Union

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from .base import Storage
from .backup import backup_storage
from . import _assets, _schema, _compression
from .attachment import AttachmentRef
from ._records import delete_dataset
from ._journal import Transaction

from .models.base import reserve_writer

if TYPE_CHECKING:
    from datetime import datetime

    from .attachment import Attachment
    from .dataset import Dataset
    from .document import Document


class LocalStorage(Storage):
    """Local file storage implementation.

    Stores metadata in SQLite and data in content-addressed chunks on disk.
    """

    def __init__(self, base_path: Union[str, Path], db_url: Optional[str] = None,
                 *, track_access: bool = True, read_only: bool = False,
                 compression: str = "none"):
        """Initialize local storage.

        Args:
            base_path: Base directory for all storage files
            db_url: SQLAlchemy database URL (default: sqlite:///{base_path}/storage.db)
            track_access: Persist access time on object loads (default True).
            read_only: Open an existing local database without initializing or touching it.
            compression: New numeric blocks use none, lz4 or zstd.
        """
        self.compression = _compression.check(compression)
        self.read_only = read_only
        self.track_access = track_access and not read_only
        self.base_path = Path(base_path).resolve()
        self.chunks_path = self.base_path / "chunks"
        if read_only:
            if db_url is not None:
                raise ValueError("Read-only access requires the local SQLite layout")
            if not self.database.is_file():
                raise FileNotFoundError(self.database)
            uri = self.database.as_uri() + "?mode=ro"
            self.engine = create_engine(
                "sqlite://", poolclass=NullPool, creator=lambda: sqlite3.connect(
                    uri, uri=True, timeout=10, check_same_thread=False))
        else:
            self.base_path.mkdir(parents=True, exist_ok=True)
            self.engine = create_engine(db_url or f"sqlite:///{self.database}")
        self.Session = sessionmaker(bind=self.engine)
        if read_only:
            return

        # Enable WAL mode for SQLite to improve concurrent access performance
        @event.listens_for(self.engine, "connect")
        def set_sqlite_wal_mode(dbapi_conn, connection_record):
            """Enable WAL mode for SQLite database."""
            if isinstance(dbapi_conn, sqlite3.Connection):
                dbapi_conn.execute("PRAGMA busy_timeout=10000")
                dbapi_conn.execute("PRAGMA journal_mode=WAL")

        # Initialize tables
        from .models import Base

        if self.engine.dialect.name == "sqlite":
            with self.engine.connect() as conn:
                _schema.check_version(conn)
                existing = {r[1] for r in conn.exec_driver_sql("PRAGMA table_info(datasets)")}
                if existing and "owner_run" not in existing:
                    raise ValueError(
                        "Old layout. Run 'qulab storage migrate SOURCE DESTINATION'."
                    )
        Base.metadata.create_all(self.engine)
        if self.engine.dialect.name == "sqlite":
            _schema.initialize(self)

        for p in [self.documents_path, self.datasets_path, self.chunks_path]:
            p.mkdir(parents=True, exist_ok=True)
        _assets.collect(self)

    @property
    def database(self):
        """Path of the default local metadata database."""
        return self.base_path / "storage.db"

    @property
    def datasets_path(self):
        """Directory for private array streams."""
        return self.base_path / "datasets"

    @property
    def documents_path(self):
        """Local documents directory."""
        return self.base_path / "documents"

    def backup(self, repository, *, compression="zstd"):
        """Capture a deduplicated snapshot of this local SQLite store."""
        if not self.read_only and self.engine.url.database != str(self.database):
            raise ValueError("Backups require the default storage.db layout")
        return backup_storage(self.base_path, repository, compression=compression)

    def require_write(self):
        """Refuse file creation before SQLite can reject read-only metadata writes."""
        if self.read_only:
            raise PermissionError("Storage is read-only")

    @contextmanager
    def transaction(self):
        """Open one SQLite transaction for journal metadata and array ranges."""
        if self.engine.dialect.name != "sqlite":
            raise ValueError("The local journal requires SQLite")
        with self.Session() as session, session.begin(), Transaction(self, session) as tx:
            yield tx

    @property
    def is_remote(self) -> bool:
        return False

    def _get_session(self):
        """Get a new database session."""
        return self.Session()

    # Document API
    def create_document(
        self,
        name: str,
        data: dict,
        state: str = "unknown",
        tags: Optional[List[str]] = None,
        script: Optional[str] = None,
        content: Optional[str] = None,
        content_type: str = "text/markdown",
        attachments: Optional[List[int]] = None,
        **meta,
    ) -> "DocumentRef":
        """Create a new document."""
        from .document import Document

        return Document.create(
            self, name, data, state=state, tags=tags, script=script,
            content=content, content_type=content_type, attachments=attachments, **meta
        )

    def get_document(self, id: int) -> "Document":
        """Get a document by ID."""
        from .document import Document

        return Document.load(self, id)

    def query_documents(
        self,
        name: Optional[str] = None,
        tags: Optional[List[str]] = None,
        state: Optional[str] = None,
        before: Optional["datetime"] = None,
        after: Optional["datetime"] = None,
        offset: int = 0,
        limit: int = 100,
    ) -> Iterator["DocumentRef"]:
        """Query documents with filters."""
        from .models import query_documents

        with self._get_session() as session:
            docs = query_documents(
                session,
                name=name,
                tags=tags,
                state=state,
                before=before,
                after=after,
                offset=offset,
                limit=limit, references_only=True,
            )
        for doc in docs:
            yield DocumentRef(doc.id, self, name=doc.name)

    def count_documents(
        self,
        name: Optional[str] = None,
        tags: Optional[List[str]] = None,
        state: Optional[str] = None,
        before: Optional["datetime"] = None,
        after: Optional["datetime"] = None,
    ) -> int:
        """Count documents matching filters."""
        from .models import count_documents

        with self._get_session() as session:
            return count_documents(
                session, name=name, tags=tags, state=state, before=before, after=after
            )

    def get_latest_document(
        self,
        name: str,
        state: Optional[str] = None,
    ) -> Optional["DocumentRef"]:
        """Get the latest document by name.

        This is the most common query pattern - finding the most
        recent document with a given name.

        Args:
            name: Document name (exact match)
            state: Optional state filter

        Returns:
            DocumentRef to the most recent document, or None if not found
        """
        from .models import get_latest_document

        with self._get_session() as session:
            doc = get_latest_document(session, name=name, state=state)
            if doc is None:
                return None
            return DocumentRef(doc.id, self, name=doc.name)

    # Dataset API
    def create_dataset(
        self,
        name: str,
        description: dict,
        config: Optional[dict] = None,
        script: Optional[str] = None,
        tags: Optional[List[str]] = None,
        content: Optional[str] = None,
        content_type: str = "text/markdown",
        *, machine: Optional[str] = None, sample: Optional[str] = None,
    ) -> "DatasetRef":
        """Create a new dataset."""
        from .dataset import Dataset

        return Dataset.create(
            self, name, description, config=config, script=script, tags=tags,
            content=content, content_type=content_type, machine=machine, sample=sample
        )

    def get_dataset(self, id: int) -> "Dataset":
        """Get a dataset by ID."""
        from .dataset import Dataset

        return Dataset.load(self, id)

    def query_datasets(  # pylint: disable=too-many-arguments
        self,
        name: Optional[str] = None,
        tags: Optional[List[str]] = None,
        before: Optional["datetime"] = None,
        after: Optional["datetime"] = None,
        offset: int = 0,
        limit: int = 100,
        *, machine: Optional[str] = None, sample: Optional[str] = None,
    ) -> Iterator["DatasetRef"]:
        """Query datasets with filters."""
        from .models import query_datasets

        with self._get_session() as session:
            datasets = query_datasets(
                session,
                name=name,
                tags=tags,
                before=before,
                after=after,
                offset=offset,
                limit=limit, references_only=True, machine=machine, sample=sample,
            )
        for ds in datasets:
            yield DatasetRef(ds.id, self, name=ds.name, machine=ds.machine, sample=ds.sample)

    def count_datasets(  # pylint: disable=too-many-arguments
        self,
        name: Optional[str] = None,
        tags: Optional[List[str]] = None,
        before: Optional["datetime"] = None,
        after: Optional["datetime"] = None,
        *, machine: Optional[str] = None, sample: Optional[str] = None,
    ) -> int:
        """Count datasets matching filters."""
        from .models import count_datasets

        with self._get_session() as session:
            return count_datasets(
                session, name=name, tags=tags, before=before, after=after,
                machine=machine, sample=sample
            )

    # Tag editing API for Documents
    def document_add_tags(self, id: int, tags: List[str]) -> None:
        """Add tags to a document.

        Args:
            id: Document ID
            tags: List of tag names to add
        """
        from .models import Document as DocumentModel
        from .models import get_or_create_tag

        with self._get_session() as session:
            doc = session.get(DocumentModel, id)
            if doc is None:
                raise KeyError(f"Document {id} not found")

            for tag_name in tags:
                tag = get_or_create_tag(session, tag_name)
                doc.add_tag(tag)

            session.commit()

    def document_remove_tags(self, id: int, tags: List[str]) -> None:
        """Remove tags from a document.

        Args:
            id: Document ID
            tags: List of tag names to remove
        """
        from .models import Document as DocumentModel
        from .models import Tag

        with self._get_session() as session:
            doc = session.get(DocumentModel, id)
            if doc is None:
                raise KeyError(f"Document {id} not found")

            for tag_name in tags:
                tag = session.query(Tag).filter_by(name=tag_name).first()
                if tag:
                    doc.remove_tag(tag)

            session.commit()

    def document_set_tags(self, id: int, tags: List[str]) -> None:
        """Set tags for a document (replace all existing tags).

        Args:
            id: Document ID
            tags: List of tag names
        """
        from .models import Document as DocumentModel
        from .models import get_or_create_tag

        with self._get_session() as session:
            doc = session.get(DocumentModel, id)
            if doc is None:
                raise KeyError(f"Document {id} not found")

            # Clear existing tags
            doc.tags.clear()

            # Add new tags
            for tag_name in tags:
                tag = get_or_create_tag(session, tag_name)
                doc.tags.append(tag)

            session.commit()

    # Tag editing API for Datasets
    def dataset_add_tags(self, id: int, tags: List[str]) -> None:
        """Add tags to a dataset.

        Args:
            id: Dataset ID
            tags: List of tag names to add
        """
        from .models import Dataset as DatasetModel
        from .models import get_or_create_tag

        with self._get_session() as session:
            ds = session.get(DatasetModel, id)
            if ds is None:
                raise KeyError(f"Dataset {id} not found")

            for tag_name in tags:
                tag = get_or_create_tag(session, tag_name)
                ds.add_tag(tag)

            session.commit()

    def dataset_remove_tags(self, id: int, tags: List[str]) -> None:
        """Remove tags from a dataset.

        Args:
            id: Dataset ID
            tags: List of tag names to remove
        """
        from .models import Dataset as DatasetModel
        from .models import Tag

        with self._get_session() as session:
            ds = session.get(DatasetModel, id)
            if ds is None:
                raise KeyError(f"Dataset {id} not found")

            for tag_name in tags:
                tag = session.query(Tag).filter_by(name=tag_name).first()
                if tag:
                    ds.remove_tag(tag)

            session.commit()

    def dataset_set_tags(self, id: int, tags: List[str]) -> None:
        """Set tags for a dataset (replace all existing tags).

        Args:
            id: Dataset ID
            tags: List of tag names
        """
        from .models import Dataset as DatasetModel
        from .models import get_or_create_tag

        with self._get_session() as session:
            ds = session.get(DatasetModel, id)
            if ds is None:
                raise KeyError(f"Dataset {id} not found")

            # Clear existing tags
            ds.tags.clear()

            # Add new tags
            for tag_name in tags:
                tag = get_or_create_tag(session, tag_name)
                ds.tags.append(tag)

            session.commit()

    # Attachment API
    def create_attachment(
        self,
        file_path: Union[str, Path],
        name: Optional[str] = None,
        mime_type: Optional[str] = None,
        meta: Optional[dict] = None,
    ) -> "AttachmentRef":
        """Create a new attachment from file.

        Args:
            file_path: Path to the file to attach
            name: Original filename (defaults to file_path name)
            mime_type: MIME type (auto-detected if not provided)
            meta: Optional metadata dictionary

        Returns:
            AttachmentRef for the created attachment
        """
        from .attachment import Attachment

        return Attachment.create(self, file_path, name=name, mime_type=mime_type, meta=meta)

    def create_attachment_from_bytes(
        self,
        data: bytes,
        name: str,
        mime_type: str,
        meta: Optional[dict] = None,
    ) -> "AttachmentRef":
        """Create a new attachment from bytes.

        Args:
            data: File content as bytes
            name: Original filename
            mime_type: MIME type
            meta: Optional metadata dictionary

        Returns:
            AttachmentRef for the created attachment
        """
        from .attachment import Attachment

        return Attachment.create_from_bytes(self, data, name, mime_type, meta=meta)

    def get_attachment(self, id: int) -> "Attachment":
        """Get an attachment by ID.

        Args:
            id: Attachment ID

        Returns:
            Attachment instance
        """
        from .attachment import Attachment

        return Attachment.load(self, id)

    def query_attachments(
        self,
        name: Optional[str] = None,
        mime_type: Optional[str] = None,
        offset: int = 0,
        limit: int = 100,
    ) -> Iterator["AttachmentRef"]:
        """Query attachments with filters.

        Args:
            name: Name pattern (supports * wildcard)
            mime_type: MIME type filter (supports * wildcard)
            offset: Query offset
            limit: Maximum results

        Returns:
            Iterator of AttachmentRef objects
        """
        from .models import query_attachments

        with self._get_session() as session:
            attachments = query_attachments(
                session,
                name=name,
                mime_type=mime_type,
                offset=offset,
                limit=limit,
            )
            for att in attachments:
                yield AttachmentRef(att.id, self, name=att.name)

    def count_attachments(
        self,
        name: Optional[str] = None,
        mime_type: Optional[str] = None,
    ) -> int:
        """Count attachments matching filters.

        Args:
            name: Name pattern
            mime_type: MIME type filter

        Returns:
            Number of matching attachments
        """
        from .models import count_attachments

        with self._get_session() as session:
            return count_attachments(
                session, name=name, mime_type=mime_type
            )


class DocumentRef:
    """Lightweight reference to a document in local storage."""

    def __init__(self, id: int, storage: LocalStorage, name: str = ""):
        self.id = id
        self.storage = storage
        self.name = name

    def get(self) -> "Document":
        """Load the full document."""
        from .document import Document

        return Document.load(self.storage, self.id)

    def delete(self) -> bool:
        """Delete the document."""
        from .models import Document as DocumentModel
        from .models.script import decrement_script_ref

        with self.storage._get_session() as session:
            reserve_writer(session)
            doc = session.get(DocumentModel, self.id)
            if doc:
                # Decrement script ref count if applicable
                if doc.script_id:
                    decrement_script_ref(session, doc.script_id)
                session.delete(doc)
                session.commit()
                _assets.collect(self.storage)
                return True
            return False

    def __repr__(self) -> str:
        return f"DocumentRef(id={self.id}, name={self.name!r})"


class DatasetRef:
    """Lightweight reference to a dataset in local storage."""

    def __init__(  # pylint: disable=too-many-arguments
        self, id: int, storage: LocalStorage, name: str = "", *, machine=None, sample=None
    ):
        self.machine, self.sample = machine, sample
        self.id = id
        self.storage = storage
        self.name = name

    def get(self) -> "Dataset":
        """Load the full dataset."""
        from .dataset import Dataset

        return Dataset.load(self.storage, self.id)

    def delete(self) -> bool:
        """Delete the dataset."""
        return delete_dataset(self.storage, self.id)

    def __repr__(self) -> str:
        return f"DatasetRef(id={self.id}, name={self.name!r})"
