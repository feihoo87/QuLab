"""Document class - unified document storage for workflow reports and general documents."""

import lzma
import pickle
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, List, Optional

from .models.base import reserve_writer
from . import _assets

if TYPE_CHECKING:
    from .attachment import AttachmentRef
    from .dataset import Dataset
    from .local import DocumentRef, LocalStorage


@dataclass
class Document:
    """Document - unified storage for workflow reports and general documents.

    This class replaces the previous Report concept from executor.storage
    with a more general document storage system.

    The `data` attribute is lazy-loaded from chunk storage on first access.
    """

    id: Optional[int] = None
    name: str = ""
    meta: dict = field(default_factory=dict)
    ctime: datetime = field(default_factory=datetime.now)
    mtime: datetime = field(default_factory=datetime.now)
    atime: datetime = field(default_factory=datetime.now)
    tags: List[str] = field(default_factory=list)

    # State fields (from Report's in_spec, bad_data, etc.)
    state: str = "unknown"  # 'ok', 'error', 'warning', 'unknown'
    version: int = 1
    parent_id: Optional[int] = None  # Version chain

    # Related datasets (not loaded by default)
    _dataset_ids: Optional[List[int]] = field(default=None, repr=False)

    # Script cache (lazy loaded)
    _script: Optional[str] = field(default=None, repr=False)
    _script_hash: Optional[str] = field(default=None, repr=False)

    # Data cache (lazy loaded from chunk storage)
    _data: Optional[dict] = field(default=None, repr=False)
    _chunk_hash: Optional[str] = field(default=None, repr=False)

    # Content cache (lazy loaded from chunk storage for long text)
    _content: Optional[str] = field(default=None, repr=False)
    _content_hash: Optional[str] = field(default=None, repr=False)
    _content_type: Optional[str] = field(default=None, repr=False)

    # Attachment IDs (lazy loaded)
    _attachment_ids: Optional[List[int]] = field(default=None, repr=False)

    # Storage reference (needed for lazy loading)
    _storage: Optional["LocalStorage"] = field(default=None, repr=False)

    def __repr__(self) -> str:
        return f"Document(id={self.id}, name={self.name!r}, state={self.state})"

    @property
    def data(self) -> dict:
        """Get document data (lazy loaded from chunk storage)."""
        if self._data is None and self._chunk_hash is not None and self._storage is not None:
            from .chunk import load_chunk

            data_bytes = load_chunk(self._chunk_hash, base_path=self._storage.base_path)
            self._data = pickle.loads(lzma.decompress(data_bytes))
        return self._data if self._data is not None else {}

    @data.setter
    def data(self, value: dict):
        """Set document data."""
        self._data = value

    @property
    def dataset_ids(self) -> List[int]:
        """Get the IDs of datasets this document is derived from."""
        if self._dataset_ids is None:
            return []
        return self._dataset_ids

    @property
    def script(self) -> Optional[str]:
        """Get document script code (lazy loaded from content-addressed storage)."""
        if self._script is None and self._script_hash is not None:
            from .models import load_script

            self._script = load_script(self._script_hash, self._storage.base_path)
        return self._script

    @property
    def script_hash(self) -> Optional[str]:
        """Get script hash (SHA1 identifier)."""
        return self._script_hash

    @property
    def content(self) -> Optional[str]:
        """Get document content - long text (lazy loaded from chunk storage)."""
        if self._content is None and self._content_hash is not None and self._storage is not None:
            from .chunk import load_chunk

            content_bytes = load_chunk(self._content_hash, base_path=self._storage.base_path)
            self._content = content_bytes.decode("utf-8")
        return self._content

    @content.setter
    def content(self, value: Optional[str]) -> None:
        """Set document content."""
        self._content = value

    @property
    def content_hash(self) -> Optional[str]:
        """Get content hash (SHA1 identifier)."""
        return self._content_hash

    @property
    def content_type(self) -> Optional[str]:
        """Get content MIME type."""
        return self._content_type

    @property
    def attachment_ids(self) -> List[int]:
        """Get the IDs of attachments associated with this document."""
        if self._attachment_ids is None:
            if self._storage is None:
                return []
            from .models import Document as DocumentModel

            with self._storage._get_session() as session:
                doc_model = session.get(DocumentModel, self.id)
                if doc_model:
                    self._attachment_ids = [att.id for att in doc_model.attachments]
        return self._attachment_ids if self._attachment_ids is not None else []

    def get_datasets(self, storage: "LocalStorage") -> List["Dataset"]:
        """Load and return the related datasets.

        Args:
            storage: LocalStorage instance

        Returns:
            List of Dataset objects
        """
        if self._dataset_ids is None:
            return []
        return [storage.get_dataset(ds_id) for ds_id in self._dataset_ids]

    @classmethod
    def create(
        cls,
        storage: "LocalStorage",
        name: str,
        data: dict,
        state: str = "unknown",
        tags: Optional[List[str]] = None,
        parent_id: Optional[int] = None,
        datasets: Optional[List[int]] = None,
        script: Optional[str] = None,
        content: Optional[str] = None,
        content_type: str = "text/markdown",
        attachments: Optional[List[int]] = None,
        **extra_meta,
    ) -> "DocumentRef":
        """Create a new document in storage.

        Args:
            storage: LocalStorage instance
            name: Document name
            data: Document data dictionary
            state: Document state
            tags: List of tags
            parent_id: Parent document ID for versioning
            datasets: List of dataset IDs this document is derived from
            script: Optional script code string
            content: Optional long text content (e.g., markdown)
            content_type: MIME type for content (default: text/markdown)
            attachments: List of attachment IDs to associate
            **extra_meta: Additional metadata

        Returns:
            DocumentRef for the created document
        """
        from .chunk import save_chunk
        from .local import DocumentRef
        from .models import Attachment as AttachmentModel
        from .models import Dataset as DatasetModel
        from .models import Document as DocumentModel
        from .models import get_or_create_script, get_or_create_tag

        storage.require_write()
        # Serialize and compress data
        data_bytes = lzma.compress(pickle.dumps(data))
        with storage._get_session() as session:
            reserve_writer(session)
            chunk_path, size = save_chunk(data_bytes, base_path=storage.base_path)
            chunk_hash = chunk_path.name
            content_hash = (
                save_chunk(content.encode("utf-8"), base_path=storage.base_path)[0].name
                if content is not None else None
            )
            # Determine version - if parent_id provided, increment parent's version
            parent = session.get(DocumentModel, parent_id) if parent_id is not None else None
            version = parent.version + 1 if parent else 1

            # Create document model
            doc = DocumentModel(
                name=name,
                state=state,
                chunk_hash=chunk_hash,
                chunk_size=size,
                content_hash=content_hash,
                content_type=content_type,
                meta=extra_meta,
                parent_id=parent_id,
                version=version,
            )

            # Handle script if provided
            if script is not None:
                script_model = get_or_create_script(session, script, storage.base_path)
                session.flush()  # Flush to get the script ID
                doc.script_id = script_model.id
                script_model.ref_count += 1

            session.add(doc)
            session.flush()  # Flush to get the document ID

            # Add tags
            if tags:
                for tag_name in tags:
                    tag = get_or_create_tag(session, tag_name)
                    doc.tags.append(tag)

            # Add related datasets
            if datasets:
                for ds_id in datasets:
                    ds = session.get(DatasetModel, ds_id)
                    if ds:
                        doc.datasets.append(ds)

            if content:
                _assets.mentions(session, "document", doc.id, content)
            if attachments:
                for att_id in dict.fromkeys(attachments):
                    att = session.get(AttachmentModel, att_id)
                    if att:
                        doc.attachments.append(att)

            session.commit()

            return DocumentRef(doc.id, storage, name=name)

    @classmethod
    def load(cls, storage: "LocalStorage", id: int) -> "Document":
        """Load a document from storage.

        Args:
            storage: LocalStorage instance
            id: Document ID

        Returns:
            Document instance

        Raises:
            KeyError: If document not found
        """
        from .models import Document as DocumentModel

        with storage._get_session() as session:
            doc_model = session.get(DocumentModel, id)
            if doc_model is None:
                raise KeyError(f"Document {id} not found")

            if storage.track_access:
                doc_model.atime = datetime.now(timezone.utc)

            # Get script hash if available
            script_hash = doc_model.script.script_hash if doc_model.script else None

            result = cls(
                id=doc_model.id,
                name=doc_model.name,
                meta=doc_model.meta,
                ctime=doc_model.ctime,
                mtime=doc_model.mtime,
                atime=doc_model.atime,
                tags=[t.name for t in doc_model.tags],
                state=doc_model.state,
                version=doc_model.version,
                parent_id=doc_model.parent_id,
                _dataset_ids=[ds.id for ds in doc_model.datasets],
                _script_hash=script_hash,
                _chunk_hash=doc_model.chunk_hash,
                _content_hash=doc_model.content_hash,
                _content_type=doc_model.content_type,
                _attachment_ids=[att.id for att in doc_model.attachments],
                _storage=storage,
            )
            if storage.track_access:
                session.commit()
            return result

    def save(self, storage: "LocalStorage") -> "DocumentRef":
        """Save this document as a new version.

        Returns:
            DocumentRef for the new version
        """
        return self.create(
            storage,
            self.name,
            self.data,
            state=self.state,
            tags=self.tags,
            parent_id=self.id,
            datasets=self.dataset_ids,
            attachments=self.attachment_ids,
            content=self.content,
            content_type=self.content_type,
            script=self.script,
            **self.meta,
        )

    def add_tag(self, tag: str) -> None:
        """Add a tag to this document.

        Args:
            tag: Tag name to add
        """
        if self._storage is None:
            raise RuntimeError("Document is not associated with a storage")

        from .models import Document as DocumentModel
        from .models import get_or_create_tag

        with self._storage._get_session() as session:
            doc_model = session.get(DocumentModel, self.id)
            if doc_model is None:
                raise KeyError(f"Document {self.id} not found")

            tag_model = get_or_create_tag(session, tag)
            doc_model.add_tag(tag_model)
            session.commit()

            # Update local cache
            if tag not in self.tags:
                self.tags.append(tag)

    def remove_tag(self, tag: str) -> None:
        """Remove a tag from this document.

        Args:
            tag: Tag name to remove
        """
        if self._storage is None:
            raise RuntimeError("Document is not associated with a storage")

        from .models import Document as DocumentModel
        from .models import Tag

        with self._storage._get_session() as session:
            doc_model = session.get(DocumentModel, self.id)
            if doc_model is None:
                raise KeyError(f"Document {self.id} not found")

            # Find and remove the tag
            tag_model = session.query(Tag).filter_by(name=tag).first()
            if tag_model:
                doc_model.remove_tag(tag_model)
                session.commit()

            # Update local cache
            if tag in self.tags:
                self.tags.remove(tag)

    def set_tags(self, tags: List[str]) -> None:
        """Set tags for this document (replace all existing tags).

        Args:
            tags: List of tag names
        """
        if self._storage is None:
            raise RuntimeError("Document is not associated with a storage")

        from .models import Document as DocumentModel
        from .models import get_or_create_tag

        with self._storage._get_session() as session:
            doc_model = session.get(DocumentModel, self.id)
            if doc_model is None:
                raise KeyError(f"Document {self.id} not found")

            # Clear existing tags
            doc_model.tags.clear()

            # Add new tags
            for tag_name in tags:
                tag_model = get_or_create_tag(session, tag_name)
                doc_model.tags.append(tag_model)

            session.commit()

            # Update local cache
            self.tags = list(tags)

    def add_attachment(self, attachment_id: int) -> None:
        """Add an attachment to this document.

        Args:
            attachment_id: Attachment ID to add
        """
        if self._storage is None:
            raise RuntimeError("Document is not associated with a storage")

        from .models import Attachment as AttachmentModel
        from .models import Document as DocumentModel

        with self._storage._get_session() as session:
            reserve_writer(session)
            doc_model = session.get(DocumentModel, self.id)
            if doc_model is None:
                raise KeyError(f"Document {self.id} not found")

            att_model = session.get(AttachmentModel, attachment_id)
            if att_model is None:
                raise KeyError(f"Attachment {attachment_id} not found")

            if att_model not in doc_model.attachments:
                doc_model.attachments.append(att_model)
                session.commit()

            # Update local cache
            if self._attachment_ids is None:
                self._attachment_ids = []
            if attachment_id not in self._attachment_ids:
                self._attachment_ids.append(attachment_id)

    def remove_attachment(self, attachment_id: int) -> None:
        """Remove an attachment from this document.

        Args:
            attachment_id: Attachment ID to remove
        """
        if self._storage is None:
            raise RuntimeError("Document is not associated with a storage")

        from .models import Attachment as AttachmentModel
        from .models import Document as DocumentModel

        with self._storage._get_session() as session:
            reserve_writer(session)
            doc_model = session.get(DocumentModel, self.id)
            if doc_model is None:
                raise KeyError(f"Document {self.id} not found")

            att_model = session.get(AttachmentModel, attachment_id)
            if att_model is None:
                raise KeyError(f"Attachment {attachment_id} not found")

            if att_model in doc_model.attachments:
                doc_model.attachments.remove(att_model)
                session.commit()
                _assets.collect(self._storage)

            # Update local cache
            if self._attachment_ids and attachment_id in self._attachment_ids:
                self._attachment_ids.remove(attachment_id)

    def get_attachments(self) -> list["AttachmentRef"]:
        """Get all attachments associated with this document.

        Returns:
            List of AttachmentRef objects
        """
        if self._storage is None:
            return []

        from .attachment import AttachmentRef
        from .models import Document as DocumentModel

        with self._storage._get_session() as session:
            doc_model = session.get(DocumentModel, self.id)
            if doc_model is None:
                return []

            return [
                AttachmentRef(att.id, self._storage, name=att.name)
                for att in doc_model.attachments
            ]

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary representation."""
        return {
            "id": self.id,
            "name": self.name,
            "data": self.data,
            "content": self.content,
            "content_hash": self._content_hash,
            "content_type": self._content_type,
            "meta": self.meta,
            "ctime": self.ctime.isoformat(),
            "mtime": self.mtime.isoformat(),
            "atime": self.atime.isoformat(),
            "tags": self.tags,
            "state": self.state,
            "version": self.version,
            "parent_id": self.parent_id,
            "script_hash": self._script_hash,
            "attachment_ids": self.attachment_ids,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Document":
        """Create from dictionary representation."""
        return cls(
            id=data.get("id"),
            name=data.get("name", ""),
            meta=data.get("meta", {}),
            ctime=datetime.fromisoformat(data["ctime"]),
            mtime=datetime.fromisoformat(data["mtime"]),
            atime=datetime.fromisoformat(data["atime"]),
            tags=data.get("tags", []),
            state=data.get("state", "unknown"),
            version=data.get("version", 1),
            parent_id=data.get("parent_id"),
            _data=data.get("data", {}),
            _content=data.get("content"),
            _content_hash=data.get("content_hash") or data.get("_content_hash"),
            _content_type=data.get("content_type") or data.get("_content_type"),
            _script_hash=data.get("script_hash") or data.get("_script_hash"),
            _dataset_ids=data.get("dataset_ids") or data.get("_dataset_ids"),
            _attachment_ids=data.get("attachment_ids") or data.get("_attachment_ids"),
            _script=data.get("script") or data.get("_script"),
        )
