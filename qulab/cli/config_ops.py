"""Commands shared by the JSON protocol and the human-oriented config group."""

from dataclasses import asdict
from typing import Any
import click
from pydantic import Field

from ._schema import Operation, Root, Text, Run


class Tree(Root):
    name: Text = "default"


class Init(Tree):
    data: dict[str, Any]
    author: Text
    reason: Text
    rules: dict[str, dict[str, Any]] | None = None
    template: dict[str, Any] | None = Field(None, description="Serialized EntitySpec tree")


class Get(Tree):
    path: Text | None = None
    revision: int | None = Field(None, ge=0)


class Resolve(Tree):
    path: Text
    revision: int | None = Field(None, ge=0)


class RunConfig(Run):
    path: Text | None = None
    step: int | None = Field(
        None, ge=0, description="Read an effective step instead of the archived base."
    )


class History(Tree):
    path: Text | None = None
    source_run: Text | None = None
    author: Text | None = None
    before: int | None = Field(None, ge=0)
    limit: int = Field(50, ge=1, le=500)


class Diff(Tree):
    start: int = Field(ge=0)
    end: int | None = Field(None, ge=0)
    path: Text | None = None


class Authored(Tree):
    author: Text
    reason: Text


class Fork(Authored):
    target: Text
    revision: int = Field(ge=0)


class Write(Authored):
    expected_revision: int = Field(ge=0)
    request_key: Text | None = None


class Commit(Write):
    patch: dict[str, Any] | None = Field(
        None, description="Dot paths to JSON values. Null is a value."
    )
    delete: list[Text] | None = None
    source_run: Text | None = Field(
        None, description="Provenance label. Use config.publish to verify a sealed run."
    )
    rebase: bool = False
    watch: list[Text] | None = Field(
        None, description="Additional read dependencies when rebasing."
    )


class Publish(Authored):
    run_id: Text
    patch: dict[str, Any]
    request_key: Text | None = None


class Rollback(Write):
    revision: int = Field(ge=0)
    path: Text | None = None


class Merge(Write):
    branch: Text
    revision: int = Field(ge=0, description="Reviewed revision of the source fork.")


def _open(args, write=False):
    from qulab.config import ConfigStore

    return ConfigStore.open(args.root, name=args.name, read_only=not write)


def _result(snapshot):
    return asdict(snapshot.source)


def _list(args):
    """List named configurations and their current revisions."""
    from qulab.config import PersistentConfigStore

    return {"items": PersistentConfigStore.list(args.root)}


def _init(args):
    """Create a named config from a JSON tree and optional validation rules."""
    from qulab.config import ConfigStore

    store = ConfigStore.create(**args.model_dump(exclude={"template"}), schema=args.template)
    return _result(store.snapshot(0))


def _get(args, store=None):
    """Read a parameter, subtree or complete immutable revision."""
    from qulab.config.model import plain

    store = store or _open(args)
    snap = store.snapshot(args.revision)
    value = snap.require(args.path) if args.path is not None else snap.data
    return {
        **_result(snap),
        "value": plain(value),
        "rules": store.rules,
        "template": snap.schema.describe() if snap.schema else None,
        "references": snap.references(),
    }


def _resolve(args):
    """Follow one typed reference and list all other uses of its target."""
    from qulab.config.model import plain

    snap = _open(args).snapshot(args.revision)
    value = snap.resolve(args.path)
    target = snap.require(args.path)
    return {
        **_result(snap),
        "target": target,
        "value": plain(value),
        "referrers": list(snap.referrers(target)),
    }


def _run_config(args):
    """Inspect a run's archived base or exact per-step values, even after rollback."""
    from qulab.config.model import plain
    from qulab.experiment import Archive

    run = Archive(args.root, read_only=True).open(args.run_id, allow_partial=True)
    snap = run.plan.snapshot if args.step is None else run.config_at(args.step)
    value = snap.require(args.path) if args.path is not None else snap.data
    return {
        "run_id": run.id,
        "source": asdict(snap.source) if snap.source else None,
        "step": args.step,
        "value": plain(value),
    }


def _history(args, store=None):
    """List changes newest first, optionally scoped to a parameter or source run."""
    rows = (store or _open(args)).history(**args.model_dump(exclude={"root", "name"}))
    return {"items": rows, "next_before": rows[-1]["revision"] if len(rows) == args.limit else None}


def _diff(args, store=None):
    """Compare two stored revisions, distinguishing null from deletion."""
    return {"changes": (store or _open(args)).diff(args.start, args.end, path=args.path)}


def _commit(args, store=None):
    """Atomically edit a tree. Stale writes fail unless disjoint rebase was requested."""
    from qulab.config import DELETE

    patch = dict(args.patch or {})
    for path in args.delete or ():
        if path in patch:
            raise ValueError(f"Duplicate operation for {path}")
        patch[path] = DELETE
    return _result(
        (store or _open(args, True)).commit(
            patch,
            watch=args.watch or (),
            **args.model_dump(exclude={"root", "name", "patch", "delete", "watch"}),
        )
    )


def _publish(args):
    """Apply a fitted patch against the verified source run's original base."""
    from qulab.experiment import Archive

    run = Archive(args.root, read_only=True).open(args.run_id)
    return _result(
        _open(args, True).commit_from_run(
            run, **args.model_dump(exclude={"root", "name", "run_id"})
        )
    )


def _rollback(args, store=None):
    """Restore a historical parameter or full snapshot in a new revision."""
    return _result(
        (store or _open(args, True)).rollback(**args.model_dump(exclude={"root", "name"}))
    )


def _fork(args):
    """Create an independent working tree at a selected revision."""
    fork = _open(args, True).fork(
        args.target, author=args.author, reason=args.reason, revision=args.revision
    )
    return _result(fork.snapshot(0))


def _merge(args):
    """Apply a reviewed fork, refusing overlapping changes on the parent."""
    return _result(
        _open(args, True).merge(args.branch, **args.model_dump(exclude={"root", "name", "branch"}))
    )


def apply_to_store(store, operation, args):
    """Run one validated editor request on its pre-bound storage object."""
    return {
        "get": _get,
        "diff": _diff,
        "history": _history,
        "commit": _commit,
        "rollback": _rollback,
    }[operation](args, store=store)


_REF = ("name", "uid", "revision", "digest")
CONFIG = {
    "config.list": Operation(Root, _list, "read", ("items",)),
    "config.init": Operation(Init, _init, "write_config", _REF),
    "config.run": Operation(RunConfig, _run_config, "read", ("run_id", "source", "step", "value")),
    "config.get": Operation(Get, _get, "read", (*_REF, "value", "rules", "template", "references")),
    "config.resolve": Operation(Resolve, _resolve, "read", (*_REF, "target", "value", "referrers")),
    "config.history": Operation(History, _history, "read", ("items", "next_before")),
    "config.diff": Operation(Diff, _diff, "read", ("changes",)),
    "config.commit": Operation(Commit, _commit, "write_config", _REF),
    "config.publish": Operation(Publish, _publish, "write_config", _REF),
    "config.rollback": Operation(Rollback, _rollback, "write_config", _REF),
    "config.fork": Operation(Fork, _fork, "write_config", _REF),
    "config.merge": Operation(Merge, _merge, "write_config", _REF),
}


@click.command("gui")
@click.option("--root", required=True, type=click.Path(exists=True, file_okay=False))
@click.option("--name", default="default", show_default=True)
@click.option("--port", default=0, type=click.IntRange(0, 65535), show_default=True)
@click.option("--read-only", is_flag=True)
@click.option("--no-browser", is_flag=True)
def gui_command(root, name, port, read_only, no_browser):
    """Launch the local configuration editor for one named tree."""
    from qulab.config.gui import serve

    serve(root, name, port=port, read_only=read_only, open_browser=not no_browser)
