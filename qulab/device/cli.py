"""Standalone device service CLI, independent of the experiment stack."""

import json
from contextlib import redirect_stdout
import sys

import click

from .service import check, query, serve


def _emit(action, data=None, error=None, *, stream):
    click.echo(
        json.dumps(
            {
                "version": 1,
                "operation": "device." + action,
                "ok": error is None,
                "data": data,
                "error": error,
            },
            ensure_ascii=False,
            allow_nan=False,
        ),
        file=stream,
    )


def _run(action, config):
    output = sys.stdout
    try:
        with redirect_stdout(sys.stderr):
            if action == "serve":
                serve(config, lambda data: _emit(action, data, stream=output))
                return
            data = (
                check(config)
                if action == "check"
                else query(config, detail=action == "inspect")
            )
        _emit(action, data, stream=output)
    except (ValueError, OSError, RuntimeError, TypeError, ImportError, OverflowError) as exc:
        _emit(action, error={"code": type(exc).__name__, "message": str(exc)}, stream=output)
        raise click.exceptions.Exit(2 if isinstance(exc, ValueError) else 1) from exc


@click.group()
def main():
    """Run the device server or inspect it. Results are JSON on stdout."""


def _command(name, help_text):
    @click.command(name, help=help_text)
    @click.option("--config", required=True, type=click.Path(dir_okay=False))
    def command(config):
        _run(name, config)

    return command


serve_command = _command("serve", "Open configured devices and serve until SIGINT or SIGTERM.")
main.add_command(serve_command)
main.add_command(
    _command("check", "Check server configuration offline without opening drivers.")
)
main.add_command(_command("status", "Read the active reservation and recovery state."))
main.add_command(_command("inspect", "Read device topology, operations and incremental keys."))
