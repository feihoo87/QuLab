"""Immutable calibration measurements. Times are normalized to UTC for indexing."""

from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from math import isfinite

from qulab.config.model import canonical, frozen, identity, plain


def digest(value):
    """Stable digest of JSON data, including frozen records."""
    return identity(plain(value))


def timestamp(value):
    """Reject ambiguous local times, including those used as query boundaries."""
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Timezone-aware datetime required")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def label(text):
    """Validate a required index key."""
    if not isinstance(text, str) or not text.strip() or "\x00" in text:
        raise ValueError("Expected a nonempty string")
    return text


def freeze(data):
    """Detach and validate finite JSON mappings."""
    if not isinstance(data, Mapping):
        raise ValueError("Expected a mapping")
    data = plain(data)
    canonical(data)
    return frozen(data)


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not isfinite(value):
        raise ValueError("Expected a finite number")
    return float(value)


def _attributes(obj):
    return {f.name: getattr(obj, f.name) for f in fields(obj)}


@dataclass(frozen=True, kw_only=True)
class Evidence:
    """A slice of a run, plus the analysis that produced this observation.

    Use a namespaced run ID for external archives. Selectors must identify the
    raw inputs independently of their fitted values (steps, axes, columns...).
    """

    run_id: str
    dataset_id: str
    selection: Mapping
    analysis: str
    version: str
    config_ref: Mapping = field(default_factory=dict)
    checksum: str | None = None

    def __post_init__(self):
        for key in (self.run_id, self.dataset_id, self.analysis, self.version):
            label(key)
        if self.checksum is not None:
            label(self.checksum)
        object.__setattr__(self, "selection", freeze(self.selection))
        object.__setattr__(self, "config_ref", freeze(self.config_ref))

    @classmethod
    def from_run(cls, run, *, selection, analysis, version):
        """Capture the experiment's persistent base, never the current config."""
        if run.execution_status != "completed" or run.archive_status != "sealed":
            raise ValueError("Expected a completed, sealed run")
        ref = run.plan.snapshot.source
        return cls(
            run_id=str(run.id),
            dataset_id=str(run.dataset_id),
            selection=selection,
            analysis=analysis,
            version=version,
            config_ref={} if ref is None else _attributes(ref),
        )


@dataclass(frozen=True, kw_only=True)
class Observation:
    """One scalar estimate and its one-sigma errors, in the declared unit."""

    machine: str
    sample: str
    subject: str
    quantity: str
    unit: str
    method: str
    observed_at: datetime
    coordinates: Mapping
    context: Mapping
    source: Evidence
    value: float
    statistical: float
    systematic: float = 0.0
    quality: Mapping = field(default_factory=dict)
    status: str = "candidate"

    def __post_init__(self):
        for key in (self.machine, self.sample, self.subject, self.quantity, self.unit, self.method):
            label(key)
        timestamp(self.observed_at)
        if not isinstance(self.source, Evidence):
            raise TypeError("Missing evidence")
        if self.status not in {"candidate", "accepted", "rejected"}:
            raise ValueError("Unknown evidence status")
        for key in ("coordinates", "context", "quality"):
            object.__setattr__(self, key, freeze(getattr(self, key)))
        for key in ("value", "statistical", "systematic"):
            object.__setattr__(self, key, _number(getattr(self, key)))
        if self.statistical < 0 or self.systematic < 0:
            raise ValueError("Negative uncertainty")

    @property
    def input_id(self):
        """Different reanalyses of the same raw slice share this identity."""
        src = self.source
        return digest(
            [
                self.machine,
                self.sample,
                self.subject,
                self.quantity,
                src.run_id,
                src.dataset_id,
                src.selection,
            ]
        )

    @property
    def id(self):
        """Retry key. Changed results require a new analysis version."""
        return digest([self.input_id, self.source.analysis, self.source.version])

    def as_dict(self):
        """Return detached JSON for archival or transport."""
        return plain(
            dict(
                _attributes(self),
                observed_at=timestamp(self.observed_at),
                source=_attributes(self.source),
            )
        )

    @classmethod
    def from_dict(cls, data):
        """Restore and validate an exported observation."""
        return cls(
            **dict(
                data,
                source=Evidence(**data["source"]),
                observed_at=datetime.fromisoformat(data["observed_at"]),
            )
        )


@dataclass(frozen=True)
class ModelVersion:
    """Snapshot referencing exact observation IDs, independent of later reviews."""

    name: str
    revision: int
    evidence: tuple[str, ...]
    payload: Mapping
    author: str
    created: str
    digest: str
