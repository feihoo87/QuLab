"""Local CLI for experiment discovery, slicing and transfer."""

import argparse
import json
import sqlite3
from pathlib import Path

from .archive import Archive


def _filters(parser):
    parser.add_argument(
        "--filters", type=json.loads, default={}, help="Search predicates as JSON"
    )


def _selection(value):
    obj = json.loads(value)
    return {
        key: (slice(v.get("start"), v.get("stop"), v.get("step")) if isinstance(v, dict) else v)
        for key, v in obj.items()
    }


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Local journal directory")
    commands = parser.add_subparsers(required=True, dest="command")
    search = commands.add_parser("search", help="List metadata without loading measurements")
    _filters(search)
    search.add_argument("--limit", type=int, default=20)
    search.add_argument("--offset", type=int, default=0)
    commands.add_parser("inspect", help="Inspect a run by ID").add_argument("id")
    read = commands.add_parser(
        "read", help="Write an analysis slice to a new .csv or .npz file"
    )
    read.add_argument("id")
    read.add_argument("field")
    read.add_argument("path", type=Path)
    read.add_argument("--isel", type=_selection, default={})
    read.add_argument("--sel", type=_selection, default={})
    read.add_argument("--partial", action="store_true")
    export = commands.add_parser(
        "export", help="Publish one run by ID or a filtered collection"
    )
    export.add_argument("path", type=Path)
    export.add_argument("--id")
    _filters(export)
    commands.add_parser("import", help="Import a native run or collection").add_argument(
        "path", type=Path
    )
    return parser


def _execute(archive, args):
    if args.command == "search":
        return archive.search(**args.filters, limit=args.limit, offset=args.offset)
    if args.command == "inspect":
        return archive.inspect(args.id)
    if args.command == "read":
        run = archive.open(args.id, allow_partial=args.partial)
        view = run.data.read(args.field, isel=args.isel, sel=args.sel)
        write = {".csv": view.to_csv, ".npz": view.to_npz}
        if args.path.suffix not in write:
            raise ValueError("Use .csv or .npz for an analysis slice")
        return str(write[args.path.suffix](args.path))
    if args.command == "export":
        if args.id and args.filters:
            raise ValueError("Choose --id or --filters")
        path = (
            archive.open(args.id, allow_partial=True).export(args.path)
            if args.id
            else archive.export_runs(args.path, **args.filters)
        )
        return str(path)
    if (args.path / "index.json").is_file():
        return archive.import_runs(args.path)
    return archive.import_run(args.path).id


def main():
    """Keep browsing and export operations on read-only connections."""
    parser = _parser()
    args = parser.parse_args()
    try:
        archive = Archive(args.directory, read_only=args.command != "import")
        result = _execute(archive, args)
    except (KeyError, ValueError, OSError, RuntimeError, TypeError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
