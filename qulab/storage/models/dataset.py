"""Dataset and Array models - unified storage for scan data."""

from datetime import datetime
from typing import List, Optional

from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, JSON, String
from sqlalchemy import BigInteger, LargeBinary, Table, func, select
from sqlalchemy.orm import Session, column_property, relationship, validates

from .base import Base, utcnow
from .tag import has_tags


@has_tags
class Dataset(Base):
    """Dataset model - stores scan/experiment data.

    This unifies the previous Record concept from scan.record with a more
    general dataset storage concept.
    """

    __tablename__ = "datasets"

    # Composite index for efficient "find latest by name" queries
    __table_args__ = (
        Index('ix_datasets_name_ctime', 'name', 'ctime'),
    )

    id = Column(Integer, primary_key=True)
    name = Column(String, index=True)
    owner_run = Column(String, unique=True, nullable=True)
    machine = Column(String, index=True, nullable=True)
    sample = Column(String, index=True, nullable=True)

    @validates("machine", "sample")
    def validate_origin(self, key, value):
        """Keep unknown identifiers null and reject ambiguous blanks."""
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{key} must be a nonempty string or None")
        return value

    description = Column(JSON, default=dict)
    attrs = Column(JSON, default=dict)  # Scalar attributes for the dataset

    # Config and Script references (content-addressed)
    config_id = Column(Integer, ForeignKey("configs.id"), nullable=True)
    script_id = Column(Integer, ForeignKey("scripts.id"), nullable=True)

    # Timestamps
    ctime = Column(DateTime, default=utcnow)
    mtime = Column(DateTime, default=utcnow)
    atime = Column(DateTime, default=utcnow)

    # Relationships
    config = relationship("Config", foreign_keys=[config_id])
    script = relationship("Script", foreign_keys=[script_id])

    # Associated arrays
    arrays = relationship(
        "Array", back_populates="dataset", cascade="all, delete-orphan"
    )

    # Many-to-many relationship with Document
    # A Dataset can be analyzed to produce multiple Documents
    # A Document can be derived from multiple Datasets
    documents = relationship(
        "Document",
        secondary="document_datasets",
        back_populates="datasets",
        doc="Documents derived from this dataset",
    )

    # Content fields for long text storage (e.g., markdown with figures)
    content_hash = Column(String(40), index=True, nullable=True)  # SHA1 hash to chunk
    content_type = Column(String, default="text/markdown")  # MIME type

    # Many-to-many relationship with Attachment
    attachments = relationship(
        "Attachment",
        secondary="dataset_attachments",
        back_populates="datasets",
        doc="Attachments associated with this dataset",
    )

    def __repr__(self) -> str:
        return f"Dataset(id={self.id}, name={self.name!r}, arrays={len(self.arrays)})"

    def touch(self):
        """Update access time."""
        self.atime = utcnow()


# Append-only payloads remain in their original files. Only committed ranges are visible.
records = Table(
    "array_records", Base.metadata,
    Column("array_id", Integer, ForeignKey("arrays.id"), primary_key=True),
    Column("stop", BigInteger, primary_key=True),
    Column("length", BigInteger, nullable=False),
    Column("checksum", BigInteger, nullable=False),
    Column("position", String),
    Column("first_idx", BigInteger, nullable=False),
    Column("span", Integer, nullable=False),
    Column("layout", String, nullable=False),
    Column("checks", LargeBinary, nullable=False),
    Column("codec", String, nullable=False, server_default="none"),
    Column("raw_length", BigInteger),
    Index("ix_array_position", "array_id", "position", "first_idx", "stop"),
)


class Array(Base):
    """Array model - stores multidimensional array data.

    Represents a single array within a dataset, corresponding to
    the previous BufferList concept from scan.record.
    """

    __tablename__ = "arrays"
    __table_args__ = (Index("ix_array_dataset_name", "dataset_id", "name"),)

    id = Column(Integer, primary_key=True)
    dataset_id = Column(Integer, ForeignKey("datasets.id"), nullable=False)
    name = Column(String, nullable=False)
    file_path = Column(String, nullable=False)  # Relative path within storage
    inner_shape = Column(JSON, default=list)  # Inner shape as list
    lu = Column(JSON, default=list)  # Lower bounds (left-bottom)
    rd = Column(JSON, default=list)  # Upper bounds (right-top)

    # Pattern-based storage for independent arrays
    pattern = Column(JSON, nullable=True)  # Generation pattern (linspace, etc.)
    storage_type = Column(String, default="data")  # 'pattern' or 'data'

    committed_end = column_property(
        select(func.max(records.c.stop)).where(records.c.array_id == id)
        .correlate_except(records).scalar_subquery()
    )

    # Relationship
    dataset = relationship("Dataset", back_populates="arrays")

    def __repr__(self) -> str:
        return f"Array(name={self.name!r}, dataset_id={self.dataset_id})"

    @property
    def shape(self) -> tuple:
        """Compute logical shape from bounds."""
        if not self.lu or not self.rd:
            # For pattern-based arrays, get shape from pattern or inner_shape
            if self.storage_type == "pattern" and self.pattern:
                from ..array_utils import compute_shape
                return compute_shape(self.pattern)
            inner = tuple(self.inner_shape) if self.inner_shape else ()
            return inner
        outer = tuple(r - l for l, r in zip(self.lu, self.rd))
        inner = tuple(self.inner_shape) if self.inner_shape else ()
        return outer + inner


def query_datasets(
    session: Session,
    name: Optional[str] = None,
    tags: Optional[List[str]] = None,
    before: datetime | None = None,
    after: datetime | None = None,
    offset: int = 0,
    limit: int = 100,
    *, references_only: bool = False, machine: str | None = None, sample: str | None = None,
) -> list[Dataset]:
    """Query datasets with filters.

    Args:
        session: Database session
        name: Name pattern (supports * wildcard)
        tags: List of required tags
        before: Created before this time
        after: Created after this time
        offset: Query offset
        limit: Maximum results

    Returns:
        List of Dataset instances matching the filters
    """
    query = session.query(Dataset)
    if references_only:
        query = query.with_entities(Dataset.id, Dataset.name, Dataset.machine, Dataset.sample)

    query = _filter_datasets(query, name, tags, before, after, machine, sample)
    query = query.order_by(Dataset.ctime.desc(), Dataset.id.desc())
    query = query.offset(offset).limit(limit)

    return query.all()


def count_datasets(  # pylint: disable=too-many-arguments
    session: Session,
    name: Optional[str] = None,
    tags: Optional[List[str]] = None,
    before: datetime | None = None,
    after: datetime | None = None,
    *, machine: str | None = None, sample: str | None = None,
) -> int:
    """Count datasets matching filters.

    Args:
        session: Database session
        name: Name pattern
        tags: List of required tags
        before: Created before this time
        after: Created after this time

    Returns:
        Number of matching datasets
    """
    query = session.query(Dataset)

    return _filter_datasets(query, name, tags, before, after, machine, sample).count()


def _filter_datasets(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    query, name, tags, before, after, machine, sample
):
    if machine is not None:
        query = query.filter(Dataset.machine == machine)
    if sample is not None:
        query = query.filter(Dataset.sample == sample)
    if name is not None:
        if name.endswith("*"):
            query = query.filter(Dataset.name.startswith(name[:-1], autoescape=True))
        else:
            query = query.filter(Dataset.name == name)

    if before is not None:
        query = query.filter(Dataset.ctime <= before)

    if after is not None:
        query = query.filter(Dataset.ctime >= after)

    if tags:
        from .tag import Tag

        for tag_name in tags:
            query = query.filter(Dataset.tags.any(Tag.name == tag_name))

    return query


def get_array(session: Session, dataset_id: int, name: str) -> Array | None:
    """Get an array by dataset_id and name.

    Args:
        session: Database session
        dataset_id: Dataset ID
        name: Array name

    Returns:
        Array instance or None
    """
    return (
        session.query(Array)
        .filter_by(dataset_id=dataset_id, name=name)
        .first()
    )


def get_or_create_array(
    session: Session, dataset_id: int, name: str, file_path: str
) -> Array:
    """Get existing array or create new one.

    Args:
        session: Database session
        dataset_id: Dataset ID
        name: Array name
        file_path: Storage file path

    Returns:
        Array instance
    """
    arr = get_array(session, dataset_id, name)
    if arr is None:
        arr = Array(dataset_id=dataset_id, name=name, file_path=file_path)
        session.add(arr)
    return arr
