"""Declarative metadata and validation for JSON trees. No user code is executed."""

from collections.abc import Mapping
from .model import canonical, plain, split_path, path_of, is_integer


_TYPES = {
    "number": lambda v: is_integer(v) or isinstance(v, float),
    "integer": is_integer,
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "object": lambda v: isinstance(v, Mapping),
    "array": lambda v: isinstance(v, (list, tuple)),
    "null": lambda v: v is None,
}


def check_rules(rules):
    if not isinstance(rules, dict):
        raise ValueError("Expected an object of path rules")
    canonical(rules)
    for path, rule in rules.items():
        split_path(path)
        if not isinstance(rule, dict) or set(rule) - {
            "type",
            "min",
            "max",
            "choices",
            "required",
            "unit",
            "description",
            "readonly",
            "fixed_paths",
        }:
            raise ValueError(f"Invalid rule for {path}")
        if "type" in rule and rule["type"] not in _TYPES:
            raise ValueError(f"Invalid type for {path}")
        for key in ("min", "max"):
            if key in rule and not _TYPES["number"](rule[key]):
                raise ValueError(f"Invalid {key} for {path}")
        for key in ("unit", "description"):
            if key in rule and not isinstance(rule[key], str):
                raise ValueError(f"Invalid {key} for {path}")
        for key in ("readonly", "required", "fixed_paths"):
            if key in rule and not isinstance(rule[key], bool):
                raise ValueError(f"Invalid {key} for {path}")
        if "choices" in rule and not isinstance(rule["choices"], list):
            raise ValueError(f"Invalid choices for {path}")
        if "min" in rule and "max" in rule and rule["min"] > rule["max"]:
            raise ValueError(f"Invalid range for {path}")


def _values(node, parts, keys, required):
    if not parts:
        yield path_of(*keys), node
        return
    key, *tail = parts
    if isinstance(node, Mapping):
        if key == "*":
            for k, v in node.items():
                yield from _values(v, tail, (*keys, k), required)
            return
        if key in node:
            yield from _values(node[key], tail, (*keys, key), required)
            return
    if required:
        raise ValueError(f"Missing required parameter {path_of(*keys, *parts)}")


def validate(data, rules, previous=None):
    """Validate the final candidate, including children of replaced subtrees."""
    for pattern, rule in rules.items():
        parts = split_path(pattern)
        values = dict(_values(data, parts, (), rule.get("required", False)))
        if previous is not None and (rule.get("readonly") or rule.get("fixed_paths")):
            old = dict(_values(previous, parts, (), False))
            if rule.get("fixed_paths") and old.keys() != values.keys():
                raise ValueError(f"Fixed parameter paths {pattern}")
            if rule.get("readonly") and canonical(plain(old)) != canonical(plain(values)):
                raise ValueError(f"Read-only parameter {pattern}")
        for path, value in values.items():
            kind = rule.get("type")
            if kind and not _TYPES[kind](value):
                raise ValueError(f"{path} requires {kind}")
            if "min" in rule or "max" in rule:
                if not _TYPES["number"](value) or not (
                    rule.get("min", value) <= value <= rule.get("max", value)
                ):
                    raise ValueError(f"{path} outside allowed range")
            if "choices" in rule and canonical(plain(value)) not in map(canonical, rule["choices"]):
                raise ValueError(f"{path} outside allowed choices")
