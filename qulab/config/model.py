"""Immutable configuration trees and JSON paths, shared with experiment planning."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from functools import cached_property, lru_cache
from threading import RLock
from types import MappingProxyType

import numpy as np


def canonical(data):
    """Canonical JSON for finite configuration values and versioned descriptions."""
    return json.dumps(data, allow_nan=False, sort_keys=True, separators=(",", ":"))


def identity(data):
    """Stable identity independent of dictionary insertion order."""
    return hashlib.sha256(canonical(data).encode()).hexdigest()


def plain(value):
    """Detach JSON-like data, rejecting lossy key conversion."""
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) or not key or "\x00" in key for key in value):
            raise ValueError("Expected nonempty string keys")
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, np.generic):
        return value.item()
    return value


def frozen(value):
    """Recursively freeze validated JSON data."""
    if isinstance(value, Mapping):
        return MappingProxyType({k: frozen(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(frozen(v) for v in value)
    return value


def is_integer(value):
    """JSON integer, excluding booleans."""
    return isinstance(value, int) and not isinstance(value, bool)


DELETE = object()


@lru_cache(maxsize=8192)
def split_path(path: str) -> tuple[str, ...]:
    """Split a dot path. Backslash escapes literal dots and backslashes."""
    if not isinstance(path, str) or not path or "\x00" in path:
        raise ValueError("Expected nonempty configuration path")
    parts, token = [], []
    escaped = False
    for c in path:
        if escaped:
            if c not in (".", "\\"):
                raise ValueError(f"Invalid path escape: {path}")
            token.append(c)
            escaped = False
        elif c == "\\":
            escaped = True
        elif c == ".":
            if not token:
                raise ValueError(f"Empty path component: {path}")
            parts.append("".join(token))
            token = []
        else:
            token.append(c)
    if escaped or not token:
        raise ValueError(f"Invalid path: {path}")
    return (*parts, "".join(token))


def path_of(*parts):
    """Encode literal keys, including instrument names that contain dots."""
    return ".".join(part.replace("\\", "\\\\").replace(".", "\\.") for part in parts)


def overlaps(a, b):
    """An assignment affects both ancestors and descendants of its path."""
    x, y = split_path(a), split_path(b)
    n = min(len(x), len(y))
    return x[:n] == y[:n]


@dataclass(frozen=True)
class ConfigRef:
    """Persistent base identity, retained when experiment overlays are applied."""

    name: str
    uid: str
    revision: int
    digest: str


@dataclass(frozen=True)
class EntityView(Mapping):
    """Read-only view into a resolved object in one frozen revision."""

    _data: Mapping

    def __getitem__(self, key):
        val = self._data[key]
        return EntityView(val) if isinstance(val, Mapping) else val

    def __getattr__(self, key):
        if key not in self._data:
            raise AttributeError(key)
        return self[key]

    def __len__(self):
        return len(self._data)

    def __iter__(self):
        return iter(self._data)


@dataclass(frozen=True)
class ConfigSnapshot:
    """Immutable nested JSON tree with explicit dot-path overrides."""

    data: Mapping
    revision: int = 0
    source: ConfigRef | None = None
    schema: object | None = None

    @classmethod
    def _from_frozen(cls, data, revision, source, schema=None):
        """Share validated immutable subtrees across overlays and journal reads."""
        result = object.__new__(cls)
        object.__setattr__(result, "data", data)
        object.__setattr__(result, "revision", revision)
        object.__setattr__(result, "source", source)
        object.__setattr__(result, "schema", schema)
        return result

    def as_dict(self):
        return plain(self.data)

    def __post_init__(self):
        if not is_integer(self.revision) or self.revision < 0:
            raise ValueError("Invalid config revision")
        if self.source is not None and (
            not isinstance(self.source, ConfigRef)
            or not is_integer(self.source.revision)
            or self.source.revision != self.revision
        ):
            raise ValueError("Invalid snapshot source")
        tree = plain(self.data)
        if not isinstance(tree, dict):
            raise TypeError("Configuration must be a mapping")
        canonical(tree)
        if self.schema is not None:
            from .spec import schema_of

            schema = schema_of(self.schema)
            schema.validate(tree)
            object.__setattr__(self, "schema", schema)
        object.__setattr__(self, "data", frozen(tree))

    @cached_property
    def _ref_index(self):
        return frozen({} if self.schema is None else self.schema.references(self.data))

    def references(self):
        """Return reference paths and targets for this exact snapshot."""
        return dict(self._ref_index)

    def referrers(self, path):
        """Return the reference fields targeting this object in this revision."""
        self.require(path)
        return tuple(sorted(k for k, v in self._ref_index.items() if v == path))

    def resolve(self, path):
        target = self._ref_index.get(path)
        if target is None:
            raise KeyError(f"Not a bound reference: {path}")
        return EntityView(self.require(target))

    def require(self, path):
        """Read an existing path, including a legitimate null value."""
        node = self.data
        for part in split_path(path):
            if not isinstance(node, Mapping) or part not in node:
                raise KeyError(path)
            node = node[part]
        return node

    def query(self, path, default=None):
        """Read a path or return a caller-provided default."""
        try:
            return self.require(path)
        except KeyError:
            return default

    def overlay(self, patch):
        """Replace whole leaves, copying only changed paths for each point."""
        if not patch:
            return self

        def apply(node, keys, value):
            if not isinstance(node, Mapping):
                raise ValueError(f"Cannot descend into a scalar at {path}")
            branch = dict(node)
            head, *tail = keys
            if tail:
                branch[head] = apply(branch.get(head, {}), tail, value)
            elif value is DELETE:
                del branch[head]
            else:
                value = plain(value)
                canonical(value)
                branch[head] = frozen(value)
            return MappingProxyType(branch)

        data = self.data
        for path, value in patch.items():
            keys = split_path(path)
            if any(path_of(*keys[:i]) in patch for i in range(1, len(keys))):
                raise ValueError(f"Ambiguous patch path {path}")
            data = apply(data, keys, value)
        if self.schema is not None:
            self.schema.validate(data, self.data)
        return self._from_frozen(data, self.revision, self.source, self.schema)


class ConfigStore:
    """In-memory head with optimistic concurrency control."""

    def __init__(self, data, *, schema=None):
        from .spec import schema_of

        schema = schema_of(schema)
        self._head = ConfigSnapshot(schema.instantiate(data) if schema else data, schema=schema)
        self._lock = RLock()

    @staticmethod
    def create(root, data, *, name="default", author, reason, rules=None, schema=None):
        """Create a named version history in a LocalStorage or directory."""
        from .store import PersistentConfigStore

        return PersistentConfigStore.initialize(root, data, name, author, reason, rules, schema)

    @staticmethod
    def open(root, *, name="default", read_only=False):
        """Open an existing persistent configuration. Never seed missing values."""
        from .store import PersistentConfigStore

        return PersistentConfigStore(root, name, read_only)

    def snapshot(self):
        """Return the current immutable head."""
        with self._lock:
            return self._head

    def commit(self, patch, *, expected_revision):
        """Publish the complete patch or reject a stale writer."""
        with self._lock:
            if self._head.revision != expected_revision:
                raise ValueError("CONFIG_CONFLICT")
            self._head = replace(self._head.overlay(patch), revision=expected_revision + 1)
            return self._head
