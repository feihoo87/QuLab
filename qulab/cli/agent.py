"""Stable JSON boundary for a fixed, non-interactive set of operations."""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import redirect_stdout
from pathlib import Path

import click
from pydantic import ValidationError

from .operations import OPERATIONS, Conflict


VERSION = 1
EXIT_CODES = {
    "ok": 0,
    "invalid_input": 2,
    "not_found": 3,
    "conflict": 4,
    "io_error": 5,
    "internal_error": 1,
    "interrupted": 130,
}


def schema(name=None):
    """Describe one operation or list the complete machine-callable surface."""
    if name is None:
        return {
            "operations": [
                {"name": key, "summary": value.handler.__doc__, "effect": value.effect}
                for key, value in OPERATIONS.items()
            ],
            "describe": "qulab schema NAME",
            "usage": "qulab call NAME --input -",
            "exit_codes": EXIT_CODES,
        }
    if name not in OPERATIONS:
        raise click.UsageError(f"Unknown operation {name}. Use qulab schema.")
    return {"name": name, **OPERATIONS[name].describe()}


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _invalid_number(value):
    raise ValueError(f"Invalid JSON number: {value}")


def parse(raw):
    """Parse one explicit JSON argument or file. Only '-' reads a pipe."""
    if raw == "-":
        if sys.stdin.isatty():
            raise click.UsageError("Pipe one JSON object to stdin or use --input @file")
        raw = sys.stdin.read()
    elif raw.startswith("@"):
        raw = Path(raw[1:]).expanduser().read_text(encoding="utf-8")
    return json.loads(raw, object_pairs_hook=_unique, parse_constant=_invalid_number)


def invoke(name, params):
    """Accept only public names, never an import path or code from the caller."""
    if name not in OPERATIONS:
        raise click.UsageError(f"Unknown operation {name}. Use qulab schema.")
    op = OPERATIONS[name]
    return op.handler(op.params.model_validate(params))


def _failure(exc):  # pylint: disable=too-many-return-statements
    from qurpc.loader import PluginError  # pylint: disable=import-outside-toplevel

    if isinstance(exc, (click.Abort, KeyboardInterrupt)):
        return "interrupted", "Interrupted", []
    if isinstance(exc, ValidationError):
        details = exc.errors(include_input=False, include_url=False, include_context=False)
        return "invalid_input", "Request validation failed", details
    if isinstance(exc, (KeyError, FileNotFoundError, PluginError)):
        return "not_found", str(exc), []
    from qulab.config import ConfigConflict  # pylint: disable=import-outside-toplevel

    if isinstance(exc, ConfigConflict):
        details = [
            {
                "loc": ["expected_revision"],
                "msg": str(exc),
                "expected": exc.expected,
                "current": exc.actual,
                "paths": exc.paths,
            }
        ]
        return "conflict", str(exc), details
    if isinstance(exc, (Conflict, FileExistsError)) or str(exc).startswith(
        (
            "TASK_CONFLICT:",
            "PLAN_CONFLICT:",
            "DATASET_CONFLICT:",
            "INCOMPLETE:",
            "CONFIG_OR_TARGET_CONFLICT",
            "Run or workflow key conflict:",
            "Only sealed runs can be exported",
        )
    ):
        return "conflict", str(exc), []
    cause = getattr(exc, "orig", exc)
    if isinstance(cause, (OSError, sqlite3.Error)):
        return "io_error", str(cause), []
    if isinstance(
        exc, (ValueError, TypeError, OverflowError, IndexError, click.ClickException)
    ):
        message = exc.format_message() if isinstance(exc, click.ClickException) else str(exc)
        return "invalid_input", message, []
    return "internal_error", type(exc).__name__, []


def _emit(operation, data=None, error=None):
    envelope = {
        "version": VERSION,
        "operation": operation,
        "ok": error is None,
        "data": data,
        "error": error,
    }
    click.echo(
        json.dumps(envelope, ensure_ascii=False, allow_nan=False, separators=(",", ":")),
        color=False,
    )


def dispatch(operation, callback, machine):
    """Format results or errors at the process boundary, including Click usage failures."""
    try:
        if machine:
            # Library diagnostics must never become a second record on stdout.
            with redirect_stdout(sys.stderr):
                data = callback()
            _emit(operation, data=data)
        else:
            _display(operation, callback())
    except (Exception, KeyboardInterrupt) as exc:  # pylint: disable=broad-exception-caught
        code, message, details = _failure(exc)
        if machine:
            _emit(operation, error={"code": code, "message": message, "details": details})
        else:
            click.echo(f"Error: {message}", err=True)
            for item in details:
                key = ".".join(map(str, item["loc"]))
                click.echo(f"  {key}: {item['msg']}", err=True)
        return EXIT_CODES[code]
    return 0


def _display(operation, data):
    if operation in ("runs.list", "tasks.list"):
        columns = (
            ("id", "name", "machine", "sample", "execution", "started")
            if operation == "runs.list"
            else ("run_id", "resource", "state", "position", "done", "total", "name")
        )
        click.echo("\t".join(columns))
        for item in data["items"]:
            click.echo(
                "\t".join(
                    str(item[key]) if item.get(key) is not None else "-" for key in columns
                )
            )
        if data["next_offset"] is not None:
            click.echo(f"More results: --offset {data['next_offset']}", err=True)
    else:
        click.echo(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2))
