"""Dataset class - unified dataset storage for scan data.

This module provides the new unified Dataset class. The old Dataset class
remains in dataset.py for backward compatibility.
"""

from __future__ import annotations

from datetime import datetime
from threading import RLock
from pathlib import Path
from uuid import uuid4
from typing import TYPE_CHECKING, Any, Optional

import numpy as np

from . import _assets, _records
from .array import Array
from .array_utils import lossless_pattern
from .models.base import reserve_writer, utcnow

if TYPE_CHECKING:
    from .attachment import AttachmentRef
    from .document import Document
    from .local import DatasetRef, LocalStorage


class Dataset:
    """Dataset - unified storage for scan/experiment data.

    This class unifies the previous Record concept from scan.record
    with a more general dataset storage system.
    """

    def __init__(
        self,
        id: Optional[int],
        storage: "LocalStorage",
        name: str = "",
    ):
        self.id = id
        self.storage = storage
        self.name = name
        self.machine = self.sample = self.owner_run = None
        self._description: Optional[dict] = None
        self._arrays: dict[str, "Array"] = {}
        # Config and script caches (lazy loaded)
        self._config: Optional[dict] = None
        self._config_hash: Optional[str] = None
        self._script: Optional[str] = None
        self._script_hash: Optional[str] = None
        # Content cache (lazy loaded)
        self._content: Optional[str] = None
        self._content_hash: Optional[str] = None
        self._content_type: Optional[str] = None
        # Timestamp caches
        self._ctime: Optional[datetime] = None
        self._mtime: Optional[datetime] = None
        self._atime: Optional[datetime] = None
        # Attributes cache for scalar metadata
        self._attrs: Optional[dict] = None
        self.write_lock = RLock()

    @property
    def attrs(self) -> dict:
        """Get dataset attributes (scalar metadata).

        Returns:
            Dictionary of attributes
        """
        if self._attrs is None:
            from .models import Dataset as DatasetModel

            with self.storage._get_session() as session:
                ds_model = session.get(DatasetModel, self.id)
                if ds_model:
                    self._attrs = ds_model.attrs or {}
                else:
                    self._attrs = {}
        return self._attrs

    def set_attr(self, key: str, value: Any) -> None:
        """Set a scalar attribute.

        Args:
            key: Attribute name
            value: Attribute value (must be JSON serializable)
        """
        with self.storage._get_session() as session:
            ds_model = _records.lock_dataset(session, self.id, self.ctime)

            # SQLAlchemy JSON values require assignment to mark a change.
            attrs = dict(ds_model.attrs or {})
            attrs[key] = value
            ds_model.attrs = attrs
            ds_model.mtime = utcnow()
            session.commit()
            self._attrs = attrs

    def __repr__(self) -> str:
        return f"Dataset(id={self.id}, name={self.name!r}, arrays={self.keys()})"

    @classmethod
    def create(
        cls,
        storage: "LocalStorage",
        name: str,
        description: dict,
        config: Optional[dict] = None,
        script: Optional[str] = None,
        tags: Optional[list[str]] = None,
        content: Optional[str] = None,
        content_type: str = "text/markdown",
        *, machine: Optional[str] = None, sample: Optional[str] = None,
    ) -> "DatasetRef":
        """Create a new dataset in storage.

        Args:
            storage: LocalStorage instance
            name: Dataset name
            description: Dataset description dictionary
            config: Optional configuration dictionary
            script: Optional script code string
            tags: Optional list of tags
            content: Optional long text content (e.g., markdown)
            content_type: MIME type for content (default: text/markdown)

        Returns:
            DatasetRef for the created dataset
        """
        from .chunk import save_chunk
        from .local import DatasetRef
        from .models import Dataset as DatasetModel
        from .models import (get_or_create_config, get_or_create_script,
                             get_or_create_tag)

        storage.require_write()
        with storage._get_session() as session:
            if config is not None or script is not None or content is not None:
                reserve_writer(session)
            ds = DatasetModel(name=name, description=description, machine=machine, sample=sample)

            # Handle config if provided
            if config is not None:
                config_model = get_or_create_config(session, config,
                                                    storage.base_path)
                session.flush()  # Flush to get the config ID
                ds.config_id = config_model.id
                config_model.ref_count += 1

            # Handle script if provided
            if script is not None:
                script_model = get_or_create_script(session, script,
                                                    storage.base_path)
                session.flush()  # Flush to get the script ID
                ds.script_id = script_model.id
                script_model.ref_count += 1

            # Handle content if provided
            if content is not None:
                content_bytes = content.encode("utf-8")
                chunk_path, _ = save_chunk(content_bytes, base_path=storage.base_path)
                ds.content_hash = chunk_path.name
                ds.content_type = content_type

            session.add(ds)
            session.flush()  # Flush to get the dataset ID
            if content:
                _assets.mentions(session, "dataset", ds.id, content)

            # Add tags
            if tags:
                for tag_name in tags:
                    tag = get_or_create_tag(session, tag_name)
                    ds.tags.append(tag)

            session.commit()
            return DatasetRef(ds.id, storage, name=name, machine=machine, sample=sample)

    @classmethod
    def load(cls, storage: "LocalStorage", id: int) -> "Dataset":
        """Load a dataset from storage.

        Args:
            storage: LocalStorage instance
            id: Dataset ID

        Returns:
            Dataset instance

        Raises:
            KeyError: If dataset not found
        """

        from .models import Dataset as DatasetModel

        with storage._get_session() as session:
            ds_model = session.get(DatasetModel, id)
            if ds_model is None:
                raise KeyError(f"Dataset {id} not found")

            if storage.track_access:
                ds_model.atime = utcnow()

            ds = cls(ds_model.id, storage, ds_model.name)
            ds.machine, ds.sample = ds_model.machine, ds_model.sample
            ds.owner_run = ds_model.owner_run
            ds._description = ds_model.description

            # Store config/script hash references for lazy loading
            if ds_model.config:
                ds._config_hash = ds_model.config.config_hash
            if ds_model.script:
                ds._script_hash = ds_model.script.script_hash

            # Store content hash for lazy loading
            ds._content_hash = ds_model.content_hash
            ds._content_type = ds_model.content_type

            # Cache timestamps
            ds._ctime = ds_model.ctime
            ds._mtime = ds_model.mtime
            ds._atime = ds_model.atime
            if storage.track_access:
                session.commit()

            return ds

    @property
    def description(self) -> dict:
        """Get dataset description."""
        if self._description is None:

            from .models import Dataset as DatasetModel

            with self.storage._get_session() as session:
                ds_model = session.get(DatasetModel, self.id)
                if ds_model:
                    self._description = ds_model.description
                    if self.storage.track_access:
                        ds_model.atime = utcnow()
                        session.commit()
        return self._description or {}

    @property
    def config(self) -> Optional[dict]:
        """Get dataset configuration (lazy loaded from content-addressed storage)."""
        if self._config is None and self._config_hash is not None:
            from .models import load_config

            self._config = load_config(self._config_hash,
                                       self.storage.base_path)
        return self._config

    @property
    def config_hash(self) -> Optional[str]:
        """Get config hash (SHA1 identifier)."""
        return self._config_hash

    @property
    def script(self) -> Optional[str]:
        """Get dataset script code (lazy loaded from content-addressed storage)."""
        if self._script is None and self._script_hash is not None:
            from .models import load_script

            self._script = load_script(self._script_hash,
                                       self.storage.base_path)
        return self._script

    @property
    def script_hash(self) -> Optional[str]:
        """Get script hash (SHA1 identifier)."""
        return self._script_hash

    @property
    def content(self) -> Optional[str]:
        """Get dataset content (lazy loaded from content-addressed storage)."""
        if self._content is None and self._content_hash is not None:
            from .chunk import load_chunk

            content_bytes = load_chunk(
                self._content_hash, base_path=self.storage.base_path
            )
            self._content = content_bytes.decode("utf-8")
        return self._content

    @content.setter
    def content(self, value: Optional[str]) -> None:
        """Set dataset content."""
        self._content = value
        # Note: content is not persisted until save() is called

    @property
    def content_hash(self) -> Optional[str]:
        """Get content hash (SHA1 identifier)."""
        return self._content_hash

    @property
    def content_type(self) -> Optional[str]:
        """Get content MIME type."""
        return self._content_type

    def save_content(self, content: str, content_type: str = "text/markdown") -> None:
        """Save content to storage.

        Args:
            content: Content text to save
            content_type: MIME type for content
        """
        from .chunk import save_chunk

        self.storage.require_write()
        content_bytes = content.encode("utf-8")
        with self.storage._get_session() as session:
            ds_model = _records.lock_dataset(session, self.id, self.ctime)
            chunk_path, _ = save_chunk(content_bytes, base_path=self.storage.base_path)
            _assets.mentions(session, "dataset", self.id, content)
            ds_model.content_hash = chunk_path.name
            ds_model.content_type = content_type
            ds_model.mtime = utcnow()
            session.commit()

            _assets.collect(self.storage)
            # Update cache
            self._content = content
            self._content_hash = chunk_path.name
            self._content_type = content_type

    @property
    def ctime(self) -> Optional[datetime]:
        """Get creation time."""
        if self._ctime is None:
            from .models import Dataset as DatasetModel
            with self.storage._get_session() as session:
                ds_model = session.get(DatasetModel, self.id)
                if ds_model:
                    self._ctime = ds_model.ctime
        return self._ctime

    @property
    def mtime(self) -> Optional[datetime]:
        """Get modification time."""
        if self._mtime is None:
            from .models import Dataset as DatasetModel
            with self.storage._get_session() as session:
                ds_model = session.get(DatasetModel, self.id)
                if ds_model:
                    self._mtime = ds_model.mtime
        return self._mtime

    @property
    def atime(self) -> Optional[datetime]:
        """Get access time."""
        if self._atime is None:
            from .models import Dataset as DatasetModel
            with self.storage._get_session() as session:
                ds_model = session.get(DatasetModel, self.id)
                if ds_model:
                    self._atime = ds_model.atime
        return self._atime

    @property
    def tags(self) -> list[str]:
        """Get dataset tags."""
        from .models import Dataset as DatasetModel

        with self.storage._get_session() as session:
            ds_model = session.get(DatasetModel, self.id)
            if ds_model is None:
                return []
            return [t.name for t in ds_model.tags]

    def keys(self) -> list[str]:
        """Get all array keys in this dataset."""
        from .models import Array as ArrayModel

        with self.storage._get_session() as session:
            query = session.query(ArrayModel.name).filter_by(dataset_id=self.id)
            return [name for name, in query.order_by(ArrayModel.id)]

    def get_array(self, key: str) -> "Array":
        """Get an array by key.

        Args:
            key: Array name

        Returns:
            Array instance

        Raises:
            KeyError: If array not found
        """
        if key not in self._arrays:
            from .models import Array as ArrayModel

            with self.storage._get_session() as session:
                arr_model = (session.query(ArrayModel).filter_by(
                    dataset_id=self.id, name=key).first())
                if arr_model is None:
                    raise KeyError(
                        f"Array {key} not found in dataset {self.id}")

                self._arrays[key] = Array.load(
                    self.storage,
                    self.id,
                    key,
                    arr_model.file_path,
                    arr_model.lu or (),
                    arr_model.rd or (),
                    arr_model.inner_shape or (),
                    pattern=arr_model.pattern,
                    storage_type=arr_model.storage_type or "data",
                )
                self._arrays[key].bind(self, arr_model.id, arr_model.committed_end)

        return self._arrays[key]

    def create_array(self, key: str, inner_shape: tuple = ()) -> "Array":
        """Create a new array in this dataset.

        Args:
            key: Array name
            inner_shape: Inner shape for nested arrays

        Returns:
            Array instance
        """
        from .models import Array as ArrayModel

        with self.write_lock, self.storage._get_session() as session:
            _records.lock_dataset(session, self.id, self.ctime)
            if session.query(ArrayModel.id).filter_by(dataset_id=self.id, name=key).first():
                raise ValueError(f"Array {key} already exists in dataset {self.id}")
            path = self.new_array_path()
            model = ArrayModel(dataset_id=self.id, name=key, file_path=str(path),
                               inner_shape=list(inner_shape), lu=[], rd=[], storage_type="indexed")
            session.add(model)
            session.flush()
            uid = model.id
            session.commit()
            arr = Array.load(self.storage, self.id, key, path, (), (), inner_shape,
                             storage_type="indexed")
            arr.bind(self, uid, 0)
            self._arrays[key] = arr
            return arr

    def set_array(self, key: str, data: np.ndarray):
        """Set an independent array with intelligent pattern detection.

        Automatically detects if the array can be represented by simple
        generation functions (linspace, logspace, etc.) and stores only
        the parameters to save space.

        This is for position-independent arrays like coordinate axes,
        bias points, etc. For position-dependent data, use append().

        Args:
            key: Array name
            data: NumPy array to store

        Raises:
            ValueError: If array with this key already exists
        """
        from .models import Array as ArrayModel

        data = np.asarray(data)

        # Validate a candidate outside the SQLite writer lock.
        pattern = lossless_pattern(data)
        with self.write_lock, self.storage._get_session() as session:
            _records.lock_dataset(session, self.id, self.ctime)
            if session.query(ArrayModel.id).filter_by(dataset_id=self.id, name=key).first():
                raise ValueError(f"Array {key} already exists in dataset {self.id}")
            if pattern is None and data.dtype.kind in "biufc" and not data.dtype.metadata:
                _records.store_fixed(session, self, key, data)
                session.commit()
                return
            arr = Array.create(self.storage, self.id, key, inner_shape=data.shape)
            arr.set_array(data, pattern=pattern)
            kind = "pattern" if pattern else ("data" if data.ndim else "fixed")
            model = ArrayModel(
                dataset_id=self.id, name=key,
                file_path=str(arr.file.relative_to(self.storage.datasets_path / str(self.id))),
                inner_shape=list(data.shape), lu=[], rd=[], pattern=pattern, storage_type=kind,
            )
            session.add(model)
            session.commit()
            arr.bind(self, None, None)
            self._arrays[key] = arr

    def new_array_path(self) -> Path:
        """Allocate an independent filename, unrelated to the user-provided key."""
        self.storage.require_write()
        key = uuid4().hex
        path = Path(key[:2]) / key[2:4] / key[4:6] / key[6:]
        (self.storage.datasets_path / str(self.id) / path.parent).mkdir(parents=True, exist_ok=True)
        return path

    def publish_arrays(self, updates, mtime):
        """Update cached handles in place after the writer has committed."""

        for name, (uid, path, bounds) in updates.items():
            if name not in self._arrays:
                self._arrays[name] = Array.load(self.storage, self.id, name, path, (), (), ())
                self._arrays[name].bind(self, uid, 0)
            self._arrays[name].publish(uid, bounds)
        self._mtime = mtime

    def append(self, position: tuple, data: dict[str, Any]):
        """Commit every field of one scan point together."""
        self.append_many(((position, data),))

    def append_many(self, rows, *, batch_size=512, max_bytes=16 * 1024 * 1024) -> int:
        """Commit bounded batches of (position, mapping) pairs, returning point count."""
        return _records.append_many(self, rows, batch_size, max_bytes)

    def flush(self):
        """Flush any standalone legacy buffers. Dataset appends are already committed."""
        with self.write_lock:
            for arr in self._arrays.values():
                arr.flush()

    def delete(self):
        """Retire metadata transactionally before cleaning up array files."""
        with self.write_lock:
            _records.delete_dataset(self.storage, self.id, self.ctime)
            self._arrays.clear()

    def get_documents(self) -> list["Document"]:
        """Get all documents derived from this dataset.

        Returns:
            List of Document objects
        """
        from .models import Dataset as DatasetModel

        with self.storage._get_session() as session:
            ds_model = session.get(DatasetModel, self.id)
            if ds_model is None:
                return []

            # Import here to avoid circular imports
            from .document import Document

            return [
                Document.load(self.storage, doc.id)
                for doc in ds_model.documents
            ]

    def _get_tags_from_db(self) -> list[str]:
        """Get tags from database (internal use)."""
        from .models import Dataset as DatasetModel

        with self.storage._get_session() as session:
            ds_model = session.get(DatasetModel, self.id)
            if ds_model is None:
                return []
            return [t.name for t in ds_model.tags]

    def add_tag(self, tag: str) -> None:
        """Add a tag to this dataset.

        Args:
            tag: Tag name to add
        """
        from .models import Dataset as DatasetModel
        from .models import get_or_create_tag

        with self.storage._get_session() as session:
            ds_model = session.get(DatasetModel, self.id)
            if ds_model is None:
                raise KeyError(f"Dataset {self.id} not found")

            tag_model = get_or_create_tag(session, tag)
            ds_model.add_tag(tag_model)
            session.commit()

    def remove_tag(self, tag: str) -> None:
        """Remove a tag from this dataset.

        Args:
            tag: Tag name to remove
        """
        from .models import Dataset as DatasetModel
        from .models import Tag

        with self.storage._get_session() as session:
            ds_model = session.get(DatasetModel, self.id)
            if ds_model is None:
                raise KeyError(f"Dataset {self.id} not found")

            # Find and remove the tag
            tag_model = session.query(Tag).filter_by(name=tag).first()
            if tag_model:
                ds_model.remove_tag(tag_model)
                session.commit()

    def set_tags(self, tags: list[str]) -> None:
        """Set tags for this dataset (replace all existing tags).

        Args:
            tags: List of tag names
        """
        from .models import Dataset as DatasetModel
        from .models import get_or_create_tag

        with self.storage._get_session() as session:
            ds_model = session.get(DatasetModel, self.id)
            if ds_model is None:
                raise KeyError(f"Dataset {self.id} not found")

            # Clear existing tags
            ds_model.tags.clear()

            # Add new tags
            for tag_name in tags:
                tag_model = get_or_create_tag(session, tag_name)
                ds_model.tags.append(tag_model)

            session.commit()

    def add_attachment(self, attachment_id: int) -> None:
        """Add an attachment to this dataset.

        Args:
            attachment_id: Attachment ID to add
        """
        from .models import Attachment as AttachmentModel
        with self.storage._get_session() as session:
            ds_model = _records.lock_dataset(session, self.id, self.ctime)

            att_model = session.get(AttachmentModel, attachment_id)
            if att_model is None:
                raise KeyError(f"Attachment {attachment_id} not found")

            if att_model not in ds_model.attachments:
                ds_model.attachments.append(att_model)
                session.commit()

    def remove_attachment(self, attachment_id: int) -> None:
        """Remove an attachment from this dataset.

        Args:
            attachment_id: Attachment ID to remove
        """
        from .models import Attachment as AttachmentModel
        with self.storage._get_session() as session:
            ds_model = _records.lock_dataset(session, self.id, self.ctime)

            att_model = session.get(AttachmentModel, attachment_id)
            if att_model is None:
                raise KeyError(f"Attachment {attachment_id} not found")

            if att_model in ds_model.attachments:
                ds_model.attachments.remove(att_model)
                session.commit()
                _assets.collect(self.storage)

    def get_attachments(self) -> list["AttachmentRef"]:
        """Get all attachments associated with this dataset.

        Returns:
            List of AttachmentRef objects
        """
        from .attachment import AttachmentRef
        from .models import Dataset as DatasetModel

        with self.storage._get_session() as session:
            ds_model = session.get(DatasetModel, self.id)
            if ds_model is None:
                return []

            return [
                AttachmentRef(att.id, self.storage, name=att.name)
                for att in ds_model.attachments
            ]

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary representation."""
        return {
            "id": self.id,
            "name": self.name,
            "machine": self.machine,
            "sample": self.sample,
            "owner_run": self.owner_run,
            "description": self.description,
            "keys": self.keys(),
            "tags": self.tags,
            "config_hash": self._config_hash,
            "script_hash": self._script_hash,
            "content": self.content,
            "content_hash": self._content_hash,
            "content_type": self._content_type,
            "ctime": self.ctime.isoformat() if self.ctime else None,
            "mtime": self.mtime.isoformat() if self.mtime else None,
            "atime": self.atime.isoformat() if self.atime else None,
        }
