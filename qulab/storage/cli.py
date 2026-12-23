"""CLI commands for storage management."""

import asyncio
import json
import sqlite3
from pathlib import Path

import click
from sqlalchemy.exc import SQLAlchemyError

from qulab.cli.config import get_config_value

from ._compression import CODECS
from .audit import verify_storage
from .backup import backup_storage, list_backups, restore_storage
from .local import DatasetRef, DocumentRef, LocalStorage
from .migrate import migrate_storage


def _default_path():
    return str(get_config_value("data", Path, default=Path.home() / ".qulab" / "storage"))


def _reader(data_path):
    try:
        return LocalStorage(data_path, read_only=True)
    except OSError as exc:
        raise click.ClickException(f"Cannot open storage: {exc}") from exc


@click.group()
def storage():
    """Storage management commands."""


@storage.command("check")
@click.option("--data-path", "-d", required=True, type=click.Path(exists=True, file_okay=False))
@click.option("--full", is_flag=True, help="Verify chunk hashes and record checksums.")
def check_store(data_path, full):
    """Inspect a local storage.db without modifying or deserializing its data."""
    try:
        report = verify_storage(data_path, full=full)
    except OSError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(report, ensure_ascii=False, indent=2))
    if report["errors"]:
        raise click.exceptions.Exit(1)


def _report(action, *args, **kwargs):
    try:
        report = action(*args, **kwargs)
    except (OSError, ValueError, KeyError, sqlite3.Error, SQLAlchemyError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(report, ensure_ascii=False, indent=2))


_SOURCE = click.Path(exists=True, file_okay=False)
_TARGET = click.Path(file_okay=False)


@storage.command("backup")
@click.argument("source", type=_SOURCE)
@click.argument("repository", type=_TARGET)
@click.option("--compression", type=click.Choice(CODECS), default="zstd", show_default=True)
def backup(source, repository, compression):
    """Add a verified incremental snapshot of SOURCE to REPOSITORY."""
    _report(backup_storage, source, repository, compression=compression)


@storage.command("backups")
@click.argument("repository", type=_SOURCE)
def backups(repository):
    """List snapshots in REPOSITORY, newest first."""
    _report(list_backups, repository)


@storage.command("restore")
@click.argument("repository", type=_SOURCE)
@click.argument("destination", type=_TARGET)
@click.option("--snapshot", help="Snapshot ID. Defaults to the most recent snapshot.")
def restore(repository, destination, snapshot):
    """Restore a snapshot to a new, separate directory."""
    _report(restore_storage, repository, destination, snapshot=snapshot)


@storage.command("migrate")
@click.argument("source", type=_SOURCE)
@click.argument("destination", type=_TARGET)
@click.option("--compression", type=click.Choice(CODECS), help="Repack numeric arrays.")
@click.option("--dry-run", is_flag=True, help="Detect source schemas without copying data.")
def migrate(source, destination, compression, dry_run):
    """Upgrade a trusted local store or journal into a new directory."""
    _report(migrate_storage, source, destination, compression=compression, dry_run=dry_run)


# Document commands
@storage.group()
def doc():
    """Document operations."""


@doc.command("create")
@click.argument("name")
@click.argument("data_file", type=click.File("r"), required=False)
@click.option("--tag", "-t", multiple=True, help="Tags to add")
@click.option("--state", "-s", default="unknown", help="Document state")
@click.option("--script", help="Script code or @file path")
@click.option(
    "--data-path",
    "-d",
    default=_default_path,
    help="Storage path",
)
def doc_create(  # pylint: disable=too-many-arguments
    *, name, data_file, tag, state, script, data_path
):
    """Create a new document."""

    store = LocalStorage(data_path)

    data = {}
    if data_file:
        data = json.load(data_file)

    # Handle script: if starts with @, read from file
    script_code = None
    if script:
        if script.startswith("@"):
            script_path = Path(script[1:])
            script_code = script_path.read_text(encoding="utf-8")
        else:
            script_code = script

    ref = store.create_document(name, data, state=state, tags=list(tag), script=script_code)
    click.echo(f"Created document {ref.id}: {ref.name}")


@doc.command("get")
@click.argument("item_id", metavar="ID", type=int)
@click.option(
    "--data-path",
    "-d",
    default=_default_path,
    help="Storage path",
)
@click.option("--json-output", "-j", is_flag=True, help="Output as JSON")
@click.option("--show-script", is_flag=True, help="Show script content")
def doc_get(item_id, data_path, json_output, show_script):
    """Get a document by ID."""

    store = _reader(data_path)
    document = store.get_document(item_id)

    if json_output:
        click.echo(json.dumps(document.to_dict(), indent=2, default=str))
    else:
        click.echo(f"Document {document.id}: {document.name}")
        click.echo(f"  State: {document.state}")
        click.echo(f"  Tags: {', '.join(document.tags) if document.tags else 'None'}")
        click.echo(f"  Created: {document.ctime}")
        if document.script_hash:
            click.echo(f"  Script Hash: {document.script_hash}")
            if show_script and document.script:
                click.echo(f"  Script:\n{document.script}")
        click.echo(f"  Data: {json.dumps(document.data, indent=2)}")


@doc.command("query")
@click.option("--name", "-n", help="Name pattern")
@click.option("--tag", "-t", multiple=True, help="Filter by tags")
@click.option("--state", "-s", help="Filter by state")
@click.option("--limit", "-l", default=10, help="Limit results")
@click.option(
    "--data-path",
    "-d",
    default=_default_path,
    help="Storage path",
)
def doc_query(name, tag, state, limit, data_path):
    """Query documents."""

    store = _reader(data_path)

    results = list(
        store.query_documents(
            name=name, tags=list(tag) if tag else None, state=state, limit=limit
        )
    )

    if not results:
        click.echo("No documents found.")
        return

    click.echo(f"{'ID':<8} {'Name':<30} {'State':<10} {'Tags'}")
    click.echo("-" * 70)
    for ref in results:
        document = ref.get()
        tags_str = ", ".join(document.tags) if document.tags else "None"
        click.echo(f"{document.id:<8} {document.name:<30} {document.state:<10} {tags_str}")


@doc.command("delete")
@click.argument("item_id", metavar="ID", type=int)
@click.option(
    "--data-path",
    "-d",
    default=_default_path,
    help="Storage path",
)
@click.confirmation_option(prompt="Are you sure you want to delete this document?")
def doc_delete(item_id, data_path):
    """Delete a document."""

    store = LocalStorage(data_path)
    ref = DocumentRef(item_id, store)
    if ref.delete():
        click.echo(f"Deleted document {item_id}")
    else:
        click.echo(f"Document {item_id} not found")


# Dataset commands
@storage.group()
def dataset():
    """Dataset operations."""


@dataset.command("create")
@click.option("--machine", help="Acquisition machine ID")
@click.option("--sample", help="Physical sample ID")
@click.argument("name")
@click.option("--desc", "-d", help="Description JSON string")
@click.option("--config", "-c", help="Config JSON string")
@click.option("--script", "-s", help="Script code or @file path")
@click.option(
    "--data-path",
    default=_default_path,
    help="Storage path",
)
def dataset_create(name, desc, config, script, data_path, **origin):
    """Create a new dataset."""

    store = LocalStorage(data_path)
    description = json.loads(desc) if desc else {}
    config_dict = json.loads(config) if config else None

    # Handle script: if starts with @, read from file
    script_code = None
    if script:
        if script.startswith("@"):
            script_path = Path(script[1:])
            script_code = script_path.read_text(encoding="utf-8")
        else:
            script_code = script

    ref = store.create_dataset(
        name, description, config=config_dict, script=script_code, **origin
    )
    click.echo(f"Created dataset {ref.id}: {ref.name}")


@dataset.command("info")
@click.argument("item_id", metavar="ID", type=int)
@click.option(
    "--data-path",
    default=_default_path,
    help="Storage path",
)
@click.option("--show-config", is_flag=True, help="Show config content")
@click.option("--show-script", is_flag=True, help="Show script content")
def dataset_info(item_id, data_path, show_config, show_script):
    """Show dataset info."""

    store = _reader(data_path)
    ds = store.get_dataset(item_id)
    click.echo(f"Dataset {ds.id}: {ds.name}")
    click.echo(f"  Machine: {ds.machine}  Sample: {ds.sample}  Run: {ds.owner_run}")
    click.echo(f"  Keys: {', '.join(ds.keys()) if ds.keys() else 'None'}")
    click.echo(f"  Description: {json.dumps(ds.description, indent=2)}")

    if ds.config_hash:
        click.echo(f"  Config Hash: {ds.config_hash}")
        if show_config and ds.config:
            click.echo(f"  Config: {json.dumps(ds.config, indent=2)}")
    if ds.script_hash:
        click.echo(f"  Script Hash: {ds.script_hash}")
        if show_script and ds.script:
            click.echo(f"  Script:\n{ds.script}")


@dataset.command("query")
@click.option("--machine", help="Acquisition machine ID")
@click.option("--sample", help="Physical sample ID")
@click.option("--name", "-n", help="Name pattern")
@click.option("--tag", "-t", multiple=True, help="Filter by tags")
@click.option("--limit", "-l", default=10, help="Limit results")
@click.option(
    "--data-path",
    default=_default_path,
    help="Storage path",
)
def dataset_query(name, tag, limit, data_path, **origin):
    """Query datasets."""

    store = _reader(data_path)

    results = list(
        store.query_datasets(name=name, tags=list(tag) if tag else None, limit=limit, **origin)
    )

    if not results:
        click.echo("No datasets found.")
        return

    click.echo(f"{'ID':<8} {'Name':<30} {'Machine':<14} {'Sample':<16} Keys")
    click.echo("-" * 80)
    for ref in results:
        ds = ref.get()
        keys_str = ", ".join(ds.keys()) if ds.keys() else "None"
        click.echo(
            f"{ds.id:<8} {ds.name:<30} {ds.machine or '-':<14} "
            f"{ds.sample or '-':<16} {keys_str}"
        )


@dataset.command("delete")
@click.argument("item_id", metavar="ID", type=int)
@click.option(
    "--data-path",
    default=_default_path,
    help="Storage path",
)
@click.confirmation_option(prompt="Are you sure you want to delete this dataset?")
def dataset_delete(item_id, data_path):
    """Delete a dataset."""

    store = LocalStorage(data_path)
    ref = DatasetRef(item_id, store)
    if ref.delete():
        click.echo(f"Deleted dataset {item_id}")
    else:
        click.echo(f"Dataset {item_id} not found")


# Server commands
@storage.group()
def server():
    """Storage server operations."""


@server.command("start")
@click.option("--host", "-h", default="127.0.0.1", help="Server host")
@click.option("--port", "-p", default=6789, help="Server port")
@click.option(
    "--data-path",
    "-d",
    default=_default_path,
    help="Storage path",
)
def server_start(host, port, data_path):
    """Start storage server."""

    from .server import StorageServer  # pylint: disable=import-outside-toplevel

    store = LocalStorage(data_path)
    srv = StorageServer(store, host=host, port=port)
    click.echo(f"Starting storage server on {host}:{port}")
    click.echo(f"Data path: {data_path}")
    click.echo("Press Ctrl+C to stop")

    try:
        asyncio.run(srv.run())
    except KeyboardInterrupt:
        click.echo("\nShutting down...")


@server.command("status")
@click.option("--host", "-h", default="127.0.0.1", help="Server host")
@click.option("--port", "-p", default=6789, help="Server port")
def server_status(host, port):
    """Check server status."""
    from .remote import RemoteStorage  # pylint: disable=import-outside-toplevel

    try:
        remote = RemoteStorage(f"tcp://{host}:{port}", timeout=5.0)
        # Try a simple count operation
        count = remote.count_documents()
        click.echo(f"Server is running at {host}:{port}")
        click.echo(f"Documents: {count}")
    except Exception as exc:
        raise click.ClickException(f"Server is not responding: {exc}") from exc


# Main entry point
@click.group()
def main():
    """Storage CLI."""


main.add_command(storage)
for command in (check_store, backup, backups, restore, migrate):
    main.add_command(command)

if __name__ == "__main__":
    main()
