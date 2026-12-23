"""Single transaction over local metadata, typed blocks and application journal tables."""

import sqlite3
from contextlib import ExitStack
from types import SimpleNamespace

from sqlalchemy import select, update

from . import _blocks, _records
from .chunk import StorageIntegrityError
from .dataset import Dataset
from .models.base import utcnow
from .models.dataset import Dataset as DatasetModel


class Transaction(ExitStack):
    """Use the same SQLite connection for the SQL journal and SQLAlchemy range index."""

    def __init__(self, storage, session):
        super().__init__()
        self.storage = storage
        self.session = session
        self.connection = session.connection().connection.driver_connection
        self.streams = {}

    def execute(self, sql, args=()):
        """Return named SQLite rows without changing the pool's row factory."""
        cursor = self.connection.cursor()
        cursor.row_factory = sqlite3.Row
        return cursor.execute(sql, args)

    def executemany(self, sql, args):
        """Insert a group of metadata rows."""
        return self.connection.executemany(sql, args)

    def executescript(self, sql):
        """Install schema outside write transactions. Never commit an open transaction."""
        if self.connection.in_transaction:
            raise RuntimeError("Cannot run a script inside a transaction")
        return self.connection.executescript(sql)

    def create_series(self, owner, name, *, machine=None, sample=None):
        """Allocate a dataset whose samples can only be published by its journal."""
        model = DatasetModel(name=name, description={"run_id": owner}, owner_run=owner,
                             machine=machine, sample=sample)
        self.session.add(model)
        self.session.flush()
        return model.id

    def write_series(self, owner, rows):
        """Append (step, samples) in bounded batches and yield compact references."""
        self.storage.require_write()
        uid = self.session.scalar(
            select(DatasetModel.id).where(DatasetModel.owner_run == owner)
        )
        if uid is None:
            raise KeyError(owner)
        dataset = Dataset(uid, self.storage)
        points = (((step,), samples) for step, samples in rows)
        for columns, _ in _records.batches(points, 512, 16 << 20):
            if not columns:
                continue
            updates, entries = _records.stage(self.session, dataset, columns)
            names = {data[0]: key for key, data in updates.items()}
            for entry in entries:
                idx = entry["first_idx"]
                array_id = entry["array_id"]
                dtype = _blocks.describe(entry["layout"])[0].str
                for step in range(idx, idx + entry["span"]):
                    yield names[array_id], step, dtype, array_id, entry["stop"]
        self.session.execute(
            update(DatasetModel).where(DatasetModel.id == uid).values(mtime=utcnow())
        )

    def compact_series(self, owner):
        """Yield replacements for the journal to relink before deleting old range rows."""
        fields = self.execute(
            "SELECT a.id,a.name FROM arrays a JOIN datasets d ON a.dataset_id=d.id"
            " WHERE d.owner_run=?",
            (owner,),
        ).fetchall()
        for uid, name in fields:
            end = 0
            while True:
                page = self.execute(
                    "SELECT * FROM array_records WHERE array_id=? AND stop>? ORDER BY stop LIMIT ?",
                    (uid, end, _blocks.MAX_ROWS),
                ).fetchall()
                if not page:
                    break
                end = page[-1]["stop"]
                for block in _blocks.merges([SimpleNamespace(**dict(row)) for row in page]):
                    self.execute(
                        "UPDATE array_records SET first_idx=:first_idx,span=:span,length=:length,"
                        "checks=:checks,checksum=:checksum WHERE array_id=:array_id AND stop=:stop",
                        vars(block),
                    )
                    yield name, block
                    self.execute(
                        "DELETE FROM array_records WHERE array_id=? AND stop>? AND stop<?",
                        (uid, block.stop - block.length, block.stop),
                    )

    def _stream(self, block):
        if block.array_id not in self.streams:
            path = _records.file_path(self.storage, block)
            self.streams[block.array_id] = self.enter_context(path.open("rb"))
        return self.streams[block.array_id]

    def samples(self, owner, name):
        """Bulk scan an owned column, reading and checking each physical block once."""
        rows = self.execute(
            "SELECT r.*,a.dataset_id,a.file_path FROM datasets d "
            "JOIN arrays a ON a.dataset_id=d.id JOIN array_records r ON r.array_id=a.id "
            "WHERE d.owner_run=? AND a.name=? ORDER BY r.stop",
            (owner, name),
        )
        for row in rows:
            block = SimpleNamespace(**dict(row))
            if block.position != "" or block.layout == "dill":
                raise StorageIntegrityError("Expected numeric step stream")
            raw = _blocks.read(self._stream(block), block)
            stride = len(raw.data) // block.span
            view = memoryview(raw.data)
            for i in range(block.span):
                yield (
                    block.first_idx + i,
                    _blocks.Sample(raw.layout, view[i * stride : (i + 1) * stride]),
                )

    def sample(self, row):
        """Read one referenced numeric sample without executing object loaders."""
        block = SimpleNamespace(**dict(row))
        if (
            block.position != ""
            or block.name != block.array_name
            or block.owner_run != block.run_id
            or _blocks.describe(block.layout)[0].str != block.dtype
        ):
            raise StorageIntegrityError("Invalid numeric field reference")
        return _blocks.read(self._stream(block), block, block.step - block.first_idx)
