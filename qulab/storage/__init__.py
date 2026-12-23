"""QuLab unified storage system.

This module provides unified storage for:
- Documents: Workflow reports and general document storage (replaces executor.storage)
- Datasets: Scan/experiment data storage (replaces scan.record)
- Arrays: Multidimensional array storage (replaces BufferList)

Example:
    >>> from qulab.storage import LocalStorage
    >>> storage = LocalStorage("/path/to/storage")
    >>>
    >>> # Create a document
    >>> doc_ref = storage.create_document(
    ...     name="calibration",
    ...     data={"f01": 5.2e9},
    ...     state="ok",
    ...     tags=["calibration", "qubit"]
    ... )
    >>>
    >>> # Create a dataset
    >>> ds_ref = storage.create_dataset("scan1", {"app": "test"})
    >>> ds = ds_ref.get()
    >>> ds.append((0, 0), {"x": 1.0, "y": 2.0})
    >>> ds.flush()
"""

from ._blocks import numeric as encode_sample, unpack as decode_sample
from .array import Array
from .audit import verify_storage
from .backup import backup_storage, list_backups, restore_storage
from .attachment import Attachment, AttachmentRef
from .base import Storage
from .chunk import StorageIntegrityError
from .dataset import Dataset
from .document import Document
from .local import DatasetRef, DocumentRef, LocalStorage
from .migrate import migrate_storage
from .render import ContentRenderer

# Optional: remote storage (requires zmq)
try:
    from .remote import (
        RemoteArray,
        RemoteDataset,
        RemoteDatasetRef,
        RemoteDocument,
        RemoteDocumentRef,
        RemoteStorage,
    )
except ImportError:
    pass

# Optional: server (requires zmq, asyncio)
try:
    from .server import StorageServer
except ImportError:
    pass

__all__ = [
    # Base classes
    "Storage",
    "StorageIntegrityError",
    "verify_storage",
    "backup_storage",
    "list_backups",
    "restore_storage",
    "migrate_storage",
    "encode_sample",
    "decode_sample",
    # Local storage
    "LocalStorage",
    "DocumentRef",
    "DatasetRef",
    "AttachmentRef",
    # Data classes
    "Document",
    "Dataset",
    "Array",
    "Attachment",
    # Rendering
    "ContentRenderer",
    # Remote storage (optional)
    "RemoteStorage",
    "RemoteDocumentRef",
    "RemoteDocument",
    "RemoteDatasetRef",
    "RemoteDataset",
    "RemoteArray",
    # Server (optional)
    "StorageServer",
]
