"""Attachment class - file attachment with content-addressed storage."""

import mimetypes
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Union

from . import _assets
from .chunk import load_chunk
from .models.base import reserve_writer

if TYPE_CHECKING:
    from .local import LocalStorage


@dataclass
class Attachment:
    """Attachment - file attachment with content-addressed storage."""

    id: Optional[int] = None
    name: str = ""  # Original filename
    mime_type: str = "application/octet-stream"
    size: int = 0
    meta: dict = field(default_factory=dict)
    ctime: datetime = field(default_factory=datetime.now)
    atime: datetime = field(default_factory=datetime.now)

    thumbnail_hash: Optional[str] = None
    _chunk_hash: Optional[str] = field(default=None, repr=False)
    _storage: Optional["LocalStorage"] = field(default=None, repr=False)

    def __repr__(self) -> str:
        return f"Attachment(id={self.id}, name={self.name!r}, mime_type={self.mime_type}, size={self.size})"

    @classmethod
    def create(
        cls,
        storage: "LocalStorage",
        file_path: Union[str, Path],
        name: Optional[str] = None,
        mime_type: Optional[str] = None,
        meta: Optional[dict] = None,
    ) -> "AttachmentRef":
        """Create attachment from file.

        Args:
            storage: LocalStorage instance
            file_path: Path to the file to attach
            name: Original filename (defaults to file_path name)
            mime_type: MIME type (auto-detected if not provided)
            meta: Optional metadata dictionary

        Returns:
            AttachmentRef for the created attachment
        """
        path = Path(file_path)
        actual = name or path.name
        mime = mime_type or mimetypes.guess_type(actual)[0] or "application/octet-stream"
        return cls.create_from_bytes(storage, path.read_bytes(), actual, mime, meta)

    @classmethod
    def create_from_bytes(
        cls,
        storage: "LocalStorage",
        data: bytes,
        name: str,
        mime_type: str,
        meta: Optional[dict] = None,
    ) -> "AttachmentRef":
        """Create attachment from bytes.

        Args:
            storage: LocalStorage instance
            data: File content as bytes
            name: Original filename
            mime_type: MIME type
            meta: Optional metadata dictionary

        Returns:
            AttachmentRef for the created attachment
        """
        from .chunk import save_chunk
        from .models import Attachment as AttachmentModel, get_attachment_by_hash

        storage.require_write()
        preview = _assets.thumbnail(data)
        with storage._get_session() as session:
            reserve_writer(session)
            chunk_path, size = save_chunk(data, base_path=storage.base_path)
            chunk_hash = chunk_path.name
            existing = get_attachment_by_hash(session, chunk_hash)
            if existing:
                return AttachmentRef(existing.id, storage, name=existing.name)
            thumb = save_chunk(preview, base_path=storage.base_path)[0].name if preview else None

            att_model = AttachmentModel(
                name=name,
                mime_type=mime_type,
                chunk_hash=chunk_hash,
                thumbnail_hash=thumb,
                size=size,
                meta=meta or {},
            )
            session.add(att_model)
            session.commit()

            return AttachmentRef(att_model.id, storage, name=name)

    @classmethod
    def load(cls, storage: "LocalStorage", id: int) -> "Attachment":
        """Load attachment from storage.

        Args:
            storage: LocalStorage instance
            id: Attachment ID

        Returns:
            Attachment instance

        Raises:
            KeyError: If attachment not found
        """
        from .models import Attachment as AttachmentModel

        with storage._get_session() as session:
            att_model = session.get(AttachmentModel, id)
            if att_model is None:
                raise KeyError(f"Attachment {id} not found")

            if storage.track_access:
                att_model.atime = datetime.now(timezone.utc)
            result = cls(
                id=att_model.id,
                name=att_model.name,
                mime_type=att_model.mime_type,
                size=att_model.size,
                meta=att_model.meta,
                ctime=att_model.ctime,
                atime=att_model.atime,
                thumbnail_hash=att_model.thumbnail_hash,
                _chunk_hash=att_model.chunk_hash,
                _storage=storage,
            )
            if storage.track_access:
                session.commit()
            return result

    @property
    def ref_count(self) -> int:
        """Number of distinct current owners, even for a previously loaded handle."""
        with self._storage.Session() as session:
            return _assets.references(session, self.id)

    def thumbnail(self) -> bytes | None:
        """Return the PNG preview, or None for unsupported or malformed images."""
        if not self.thumbnail_hash:
            return None
        return load_chunk(self.thumbnail_hash, base_path=self._storage.base_path)

    def read(self) -> bytes:
        """Read attachment data.

        Returns:
            File content as bytes

        Raises:
            RuntimeError: If attachment is not associated with storage
        """
        if self._storage is None:
            raise RuntimeError("Attachment is not associated with a storage")

        if self._chunk_hash is None:
            raise RuntimeError("Attachment has no chunk hash")

        return load_chunk(self._chunk_hash, base_path=self._storage.base_path)

    def save_to_file(self, path: Union[str, Path]) -> None:
        """Save attachment to filesystem.

        Args:
            path: Destination path
        """
        path = Path(path)
        path.write_bytes(self.read())

    def delete(self) -> bool:
        """Delete this attachment (only if no references exist).

        Returns:
            True if deleted, False if still referenced
        """
        if self._storage is None:
            raise RuntimeError("Attachment is not associated with a storage")

        return _assets.delete(self._storage, self.id)


class AttachmentRef:
    """Lightweight reference to an attachment in local storage."""

    def __init__(self, id: int, storage: "LocalStorage", name: str = ""):
        self.id = id
        self.storage = storage
        self.name = name

    def get(self) -> Attachment:
        """Load the full attachment."""
        return Attachment.load(self.storage, self.id)

    def delete(self) -> bool:
        """Delete the attachment."""
        return _assets.delete(self.storage, self.id)

    def __repr__(self) -> str:
        return f"AttachmentRef(id={self.id}, name={self.name!r})"
