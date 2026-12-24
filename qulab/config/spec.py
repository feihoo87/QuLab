"""Data-only subtree templates. A reference is a path, never an object copy."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass

from .model import canonical, frozen, identity, is_integer, path_of, plain, split_path

_KINDS = {int: "integer", float: "number", bool: "boolean", str: "string", list: "array"}
_MISSING = object()


def _check_keys(options, allowed):
    extra = set(options) - set(allowed.split())
    if extra:
        raise ValueError(f"Unknown schema options: {sorted(extra)}")
    for k in ("title", "description", "unit", "display_unit", "name", "pattern", "target", "by"):
        if k in options and (not isinstance(options[k], str) or not options[k].strip()):
            raise ValueError(f"Expected nonempty {k}")
    for k in ("required", "nullable", "readonly"):
        if k in options and not isinstance(options[k], bool):
            raise ValueError(f"Expected boolean {k}")


def _kind(dtype):
    kind = _KINDS.get(dtype, dtype)
    if kind not in (*_KINDS.values(), "ref"):
        raise ValueError(f"Invalid field type {dtype!r}")
    return kind


def _number(v):
    return is_integer(v) or isinstance(v, float) and math.isfinite(v)


def _value(rule, val, path):
    if val is None and rule.get("nullable"):
        return
    kind = rule["type"]
    if kind == "array":
        if not isinstance(val, (tuple, list)):
            raise ValueError(f"{path} requires array")
        shape = rule.get("shape")
        if shape and len(val) != shape[0]:
            raise ValueError(f"{path} has invalid array length")
        inner = (
            {"type": "array", "items": rule["items"], "shape": shape[1:]}
            if shape and len(shape) > 1
            else {"type": rule["items"]}
        )
        for i, v in enumerate(val):
            _value(inner, v, f"{path}[{i}]")
    elif not {
        "integer": is_integer,
        "number": _number,
        "string": lambda x: isinstance(x, str),
        "boolean": lambda x: isinstance(x, bool),
        "ref": lambda x: isinstance(x, str),
    }[kind](val):
        raise ValueError(f"{path} requires {kind}")
    for key, ok in (
        ("min", lambda a, b: a >= b),
        ("gt", lambda a, b: a > b),
        ("max", lambda a, b: a <= b),
        ("lt", lambda a, b: a < b),
    ):
        if key in rule and not ok(val, rule[key]):
            raise ValueError(f"{path} outside allowed range ({key} {rule[key]})")
    if "choices" in rule and (
        plain(val) not in plain(rule["choices"]) if kind == "array" else val not in rule["choices"]
    ):
        raise ValueError(f"{path} outside allowed choices")
    if kind == "ref":
        split_path(val)


@dataclass(frozen=True, init=False)
class FieldSpec:
    spec: Mapping

    """A scalar, typed array or same-snapshot reference, with JSON presentation metadata."""

    def __init__(self, dtype, **options):
        _check_keys(
            options,
            "title description unit display_unit display_scale required nullable default readonly choices min max gt lt shape items target match",
        )
        kind = _kind(dtype)
        bounds = {"min", "max", "lt", "gt"} & options.keys()
        if bounds and (
            kind not in ("number", "integer") or any(not _number(options[k]) for k in bounds)
        ):
            raise ValueError("Invalid numeric range")
        for lower in ("min", "gt"):
            for upper in ("max", "lt"):
                if (
                    lower in options
                    and upper in options
                    and (
                        options[lower] > options[upper]
                        or options[lower] == options[upper]
                        and (lower == "gt" or upper == "lt")
                    )
                ):
                    raise ValueError("Empty numeric range")
        if "display_scale" in options and (
            kind not in ("number", "integer")
            or not _number(options["display_scale"])
            or options["display_scale"] <= 0
        ):
            raise ValueError("Expected positive display_scale")
        if kind == "array":
            options["items"] = _kind(options.get("items", float))
            if options["items"] in ("array", "ref"):
                raise ValueError("Expected scalar array elements")
            shape = options.get("shape", [])
            if not isinstance(shape, (tuple, list)) or any(
                not is_integer(x) or x < 0 for x in shape
            ):
                raise ValueError("Invalid array shape")
        elif "items" in options or "shape" in options:
            raise ValueError("Expected array")
        if kind == "ref":
            if "target" not in options or not isinstance(options.get("match", {}), Mapping):
                raise ValueError("Invalid reference")
        elif "target" in options or "match" in options:
            raise ValueError("Expected reference")
        rule = dict(kind="field", type=kind, **options)
        if "choices" in options:
            if not isinstance(options["choices"], (list, tuple)) or not options["choices"]:
                raise ValueError("Expected nonempty choices")
            for v in options["choices"]:
                _value(rule, v, "choice")
        if "default" in options:
            _value(rule, options["default"], "default")
        canonical(plain(rule))
        object.__setattr__(self, "spec", frozen(plain(rule)))

    @classmethod
    def ref(cls, target, **options):
        return cls("ref", target=target, **options)

    def describe(self):
        return plain(self.spec)


@dataclass(frozen=True, init=False)
class EntitySpec:
    spec: Mapping

    """A closed set of named children, a keyed collection or a sibling-selected branch."""

    def __init__(self, name, children, **options):
        _check_keys(dict(name=name, **options), "name title description required readonly")
        if not isinstance(children, Mapping):
            raise ValueError("Expected named children")
        fields = {key: _spec(v) for key, v in children.items()}
        for field in fields.values():
            if field["kind"] == "select":
                selector = fields.get(field["by"], {})
                if selector.get("type") != "string" or not selector.get("required", True):
                    raise ValueError("Selector requires a string sibling")
        object.__setattr__(
            self, "spec", frozen(plain(dict(kind="entity", name=name, children=fields, **options)))
        )

    @classmethod
    def map(cls, item, **options):
        _check_keys(options, "title description required readonly pattern min_items max_items")
        if "pattern" in options:
            try:
                re.compile(options["pattern"])
            except re.error as exc:
                raise ValueError("Invalid map key pattern") from exc
        for k in ("min_items", "max_items"):
            if k in options and (not is_integer(options[k]) or options[k] < 0):
                raise ValueError(f"Invalid {k}")
        if options.get("min_items", 0) > options.get("max_items", math.inf):
            raise ValueError("Invalid map size")
        result = object.__new__(cls)
        object.__setattr__(result, "spec", frozen(dict(kind="map", item=_spec(item), **options)))
        return result

    @classmethod
    def select(cls, *, by, cases, **options):
        _check_keys(dict(by=by, **options), "by title description required readonly")
        if not isinstance(cases, Mapping) or not cases:
            raise ValueError("Expected selector cases")
        result = object.__new__(cls)
        object.__setattr__(
            result,
            "spec",
            frozen(
                plain(
                    dict(
                        kind="select",
                        by=by,
                        cases={k: _spec(v) for k, v in cases.items()},
                        **options,
                    )
                )
            ),
        )
        return result

    def describe(self):
        return plain(self.spec)

    @property
    def digest(self):
        return identity(self.describe())

    def instantiate(self, data):
        """Materialize defaults only while explicitly creating a new instance."""

        def build(rule, v):
            if rule["kind"] == "entity" and isinstance(v, Mapping):
                result = plain(v)
                for key, f in rule["children"].items():
                    if key not in result and "default" in f:
                        result[key] = plain(f["default"])
                for key, f in rule["children"].items():
                    if key in result:
                        result[key] = build(_select(f, result, key), result[key])
                return result
            if rule["kind"] == "map" and isinstance(v, Mapping):
                return {k: build(rule["item"], x) for k, x in v.items()}
            return v

        result = build(self.spec, plain(data))
        self.validate(result)
        return result

    def validate(self, data, previous=None):
        _walk(self.spec, data, previous)

    def references(self, data):
        return _walk(self.spec, data, None)


def _spec(obj):
    if not isinstance(obj, (FieldSpec, EntitySpec)):
        raise TypeError("Expected EntitySpec or FieldSpec")
    return obj.spec


def _select(rule, parent, path):
    if rule["kind"] != "select":
        return rule
    value = parent.get(rule["by"])
    if not isinstance(value, str) or value not in rule["cases"]:
        raise ValueError(f"Unknown selection at {path} for {rule['by']}={value!r}")
    selected = rule["cases"][value]
    return {**selected, **{k: rule[k] for k in ("required", "readonly") if k in rule}}


def _walk(spec, data, previous):
    entities = {}
    references = {}
    locked = previous is not None

    def protect(rule, old, new, parts):
        """Follow the original branch even when a selector or parent disappears."""
        if old is new or old is _MISSING:
            return
        if rule.get("readonly"):
            if new is _MISSING or canonical(plain(old)) != canonical(plain(new)):
                raise ValueError(f"Read-only parameter {path_of(*parts)}")
            return
        if not isinstance(old, Mapping):
            return
        for key, value in old.items():
            child = rule["item"] if rule["kind"] == "map" else rule["children"][key]
            if child["kind"] == "select" and not child.get("readonly"):
                child = _select(child, old, key)
            protect(
                child,
                value,
                new.get(key, _MISSING) if isinstance(new, Mapping) else _MISSING,
                (*parts, key),
            )

    if locked:
        protect(spec, previous, data, ())

    def visit(rule, v, parts, old):
        path = path_of(*parts)
        if locked and rule.get("readonly") and old is _MISSING and v is not _MISSING:
            raise ValueError(f"Read-only parameter {path}")
        if v is _MISSING:
            if rule.get("required", True):
                raise ValueError(f"Missing required parameter {path}")
            return
        kind = rule["kind"]
        if kind == "field":
            _value(rule, v, path)
            if rule["type"] == "ref" and v is not None:
                references[path] = (v, rule)
            return
        if not isinstance(v, Mapping):
            raise ValueError(f"{path} requires an object")
        old = old if isinstance(old, Mapping) else {}
        if kind == "map":
            if not rule.get("min_items", 0) <= len(v) <= rule.get("max_items", math.inf):
                raise ValueError(f"Invalid collection size at {path}")
            for k, x in v.items():
                if "pattern" in rule and not re.fullmatch(rule["pattern"], k):
                    raise ValueError(f"Invalid key at {path}: {k}")
                visit(rule["item"], x, (*parts, k), old.get(k, _MISSING))
        elif kind == "entity":
            entities[path] = (rule["name"], v)
            unknown = v.keys() - rule["children"].keys()
            if unknown:
                raise ValueError(f"Unknown field {path_of(*parts, sorted(unknown)[0])}")
            for k, child in rule["children"].items():
                sub = _select(child, v, path_of(*parts, k))
                visit(sub, v.get(k, _MISSING), (*parts, k), old.get(k, _MISSING))
        else:
            raise ValueError(f"Selection requires a parent entity at {path}")

    visit(spec, data, (), previous)
    for path, (target, rule) in references.items():
        entry = entities.get(target)
        if (
            not entry
            or entry[0] != rule["target"]
            or any(
                k not in entry[1] or canonical(plain(entry[1][k])) != canonical(plain(val))
                for k, val in rule.get("match", {}).items()
            )
        ):
            raise ValueError(
                f"Invalid reference {path} -> {target}, expected {rule['target']} {dict(rule.get('match', {}))}"
            )
    return {k: v for k, (v, _) in references.items()}


def _decode(raw):
    options = dict(raw)
    kind = options.pop("kind", None)
    if kind == "field":
        return FieldSpec(options.pop("type"), **options)
    if kind == "entity":
        return EntitySpec(
            options.pop("name"),
            {k: _decode(v) for k, v in options.pop("children").items()},
            **options,
        )
    if kind == "map":
        return EntitySpec.map(_decode(options.pop("item")), **options)
    if kind == "select":
        return EntitySpec.select(
            cases={k: _decode(v) for k, v in options.pop("cases").items()}, **options
        )
    raise ValueError("Unknown schema node")


def schema_of(schema):
    if schema is None or isinstance(schema, EntitySpec):
        return schema
    if not isinstance(schema, Mapping):
        raise TypeError("Expected a subtree template")
    try:
        result = _decode(plain(schema))
    except (KeyError, TypeError, AttributeError, re.error) as exc:
        raise ValueError("Invalid schema descriptor") from exc
    if not isinstance(result, EntitySpec):
        raise ValueError("Root must be an entity or collection")
    return result
