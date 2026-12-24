"""Lazy CLI assembly. Machine clients use schema and call with explicit JSON."""

# pylint: disable=import-outside-toplevel
import sys
from importlib import import_module

import click

from ..version import __version__


_GROUPS = {
    "config": "Inspect, edit, compare and restore versioned calibration parameters.",
    "tasks": "Submit, inspect, wait for or cancel scheduled runs and inspect resources.",
    "runs": "Browse recorded runs, inspect attempts and export fields.",
    "sim": "Preview and run offline simulation requests.",
    "device": "Check, serve and inspect device managers.",
}
_LAZY = {
    "storage": (
        "qulab.storage.cli",
        "storage",
        "Manage datasets, documents, backups and storage servers.",
    ),
    "trace": ("qulab.trace.cli", "trace_cli", "Manage notebook tracing."),
    "monitor": ("qulab.monitor.__main__", "main", "Launch the graphical monitor."),
    "plot": ("qulab.visualization.__main__", "plot", "Plot a trusted local file."),
}


def _option(key, spec, required):
    typ = spec.get("anyOf", [spec])[0].get("type")
    label = "--" + key.replace("_", "-")
    value_type = {"integer": int, "boolean": bool, "string": str}.get(typ, str)
    if "enum" in spec:
        value_type = click.Choice(spec["enum"])
    return click.Option(
        [label],
        type=value_type,
        default=spec.get("default"),
        is_flag=typ == "boolean",
        required=required,
        show_default=True,
        metavar="JSON" if typ in ("object", "array") else None,
        help=spec.get("description"),
    )


def _human(name):
    from . import agent

    group = click.Group(name, help=_GROUPS[name])
    for operation, op in agent.OPERATIONS.items():
        prefix, action = operation.split(".")
        if prefix != name:
            continue
        spec = op.params.model_json_schema()
        required = spec.get("required", ())
        options = [_option(k, v, k in required) for k, v in spec["properties"].items()]
        options.append(
            click.Option(
                ["--json"],
                is_flag=True,
                expose_value=False,
                help="Return one versioned JSON response.",
            )
        )
        group.add_command(
            click.Command(
                action,
                params=options,
                help=op.handler.__doc__,
                callback=_callback(operation, spec["properties"]),
            )
        )
    if name == "config":
        from .config_ops import gui_command

        group.add_command(gui_command)
    if name == "device":
        from qurpc.cli import serve_command

        group.add_command(serve_command)
    return group


def _callback(operation, properties):
    from . import agent

    def perform(**kwargs):
        params = {}
        for key, value in kwargs.items():
            if value is None:
                continue
            spec = properties[key]
            if spec.get("anyOf", [spec])[0].get("type") in ("object", "array"):
                value = agent.parse(value)
            params[key] = value
        return agent.invoke(operation, params)

    return perform


_PUBLIC = {"call", "schema", *_GROUPS}


def _operation_name(argv):
    """Label even usage failures, without including a request body in the response."""
    command = argv[0]
    if command in _GROUPS and len(argv) > 1 and not argv[1].startswith("-"):
        return ".".join(argv[:2])
    if command == "call":
        tokens = iter(argv[1:])
        for token in tokens:
            if token == "--input":
                next(tokens, None)
            elif not token.startswith("-"):
                return token
    return command


class _Root(click.Group):
    """Keep help, version and shell completion independent of all optional backends."""

    def list_commands(self, ctx):
        return sorted([*self.commands, *_GROUPS, *_LAZY])

    def _descriptions(self):
        descriptions = {k: v.get_short_help_str(limit=100) for k, v in self.commands.items()}
        descriptions.update(_GROUPS)
        descriptions.update({name: row[2] for name, row in _LAZY.items()})
        return sorted(descriptions.items())

    def format_commands(self, ctx, formatter):
        with formatter.section("Commands"):
            formatter.write_dl(self._descriptions())

    def shell_complete(self, ctx, incomplete):
        from click.shell_completion import CompletionItem

        # Group.shell_complete loads every matching subcommand, including plots and servers.
        matches = [
            CompletionItem(name, help=summary)
            for name, summary in self._descriptions()
            if name.startswith(incomplete)
        ]
        return matches + click.Command.shell_complete(self, ctx, incomplete)

    def get_command(self, ctx, cmd_name):
        if cmd_name in _GROUPS:
            return _human(cmd_name)
        if cmd_name in _LAZY:
            module, attr, _ = _LAZY[cmd_name]
            return getattr(import_module(module), attr)
        return super().get_command(ctx, cmd_name)

    # Match Click's public main signature, including windows_expand_args.
    def main(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        args=None,
        prog_name=None,
        complete_var=None,
        standalone_mode=True,
        windows_expand_args=True,
        **extra,
    ):
        kwargs = dict(extra, complete_var=complete_var)
        if not windows_expand_args:
            kwargs["windows_expand_args"] = False
        argv = list(sys.argv[1:] if args is None else args)
        original = super().main
        command = argv[0] if argv else ""
        if argv[:2] == ["config", "gui"] and "--json" not in argv:
            return original(
                args=argv, prog_name=prog_name, standalone_mode=standalone_mode, **kwargs
            )
        if argv[:3] == ["--json", "device", "serve"]:
            argv.pop(0)
        if argv[:2] == ["device", "serve"]:
            if "--json" in argv:
                argv.remove("--json")
            return original(
                args=argv, prog_name=prog_name, standalone_mode=standalone_mode, **kwargs
            )
        if "--json" not in argv and (
            command not in _PUBLIC
            or "--help" in argv
            or (command in _GROUPS and len(argv) == 1)
        ):
            return original(
                args=argv, prog_name=prog_name, standalone_mode=standalone_mode, **kwargs
            )
        from . import agent

        machine = command in ("call", "schema") or "--json" in argv
        if "--json" in argv:
            argv.remove("--json")
        if not argv:
            argv = ["schema"]

        def invoke():
            if argv[:2] == ["config", "gui"]:
                raise click.UsageError("config gui is interactive. Omit --json.")
            # Resolve only commands that implement the structured response protocol.
            if argv[0] not in _PUBLIC or {"--help", "--version", "--json"}.intersection(argv):
                raise click.UsageError("Use qulab schema to discover structured commands.")
            if argv[0] in _GROUPS and len(argv) == 1:
                raise click.UsageError(f"Missing {argv[0]} subcommand. Use qulab schema.")
            return original(args=argv, prog_name=prog_name, standalone_mode=False, **kwargs)

        status = agent.dispatch(_operation_name(argv), invoke, machine)
        if standalone_mode:
            raise SystemExit(status)
        return status


@click.group(cls=_Root)
@click.version_option(__version__, prog_name="qulab")
@click.option(
    "--json", is_flag=True, help="Use structured output for config, tasks, runs, sim and device."
)
def cli(**_kwargs):
    """Inspect experiments and operate QuLab. Start with qulab schema for automation."""


@cli.command()
@click.argument("operation", required=False)
def schema(operation):
    """Return the JSON catalog or one operation's input schema and effects."""
    from . import agent

    return agent.schema(operation)


@cli.command()
@click.argument("operation")
@click.option(
    "--input",
    "payload",
    default="{}",
    metavar="JSON|@FILE|-",
    help="One JSON object, @file, or '-' for piped stdin.",
)
def call(operation, payload):
    """Invoke an operation and return one versioned JSON response."""
    from . import agent

    return agent.invoke(operation, agent.parse(payload))
