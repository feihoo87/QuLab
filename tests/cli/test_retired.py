"""Regression checks for the public surface after removal of the legacy stack."""

from importlib.util import find_spec
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

import qulab
from qulab.cli.commands import cli
from qulab.cli.config import get_config_value


def test_removed_packages_are_not_discoverable():
    """No legacy package, even as an empty namespace left by a stale directory."""
    for path in (
        "auto",
        "executor",
        "scan",
        "sched",
        "sweepx",
        "server",
        "sys",
        "cli.decorators",
        "typing",
        "utils",
    ):
        assert find_spec(f"qulab.{path}") is None, path


def test_exports_have_no_dangling_aliases():
    """Neither import-star nor attribute lookup should promise removed APIs."""
    retired = {
        "auto",
        "executor",
        "scan",
        "sys",
        "Scan",
        "Registry",
        "VAR",
        "get_record",
        "load_record",
        "lookup",
        "lookup_list",
        "manual_analysis",
        "find_report",
        "get_report",
        "debug_analyze",
    }
    assert retired.isdisjoint(qulab.__all__)
    assert retired.isdisjoint(dir(qulab))
    for name in retired:
        assert not hasattr(qulab, name)
    import qurpc  # pylint: disable=import-outside-toplevel

    for name in qulab.device.__all__:
        assert getattr(qulab.device, name) is getattr(qurpc, name)
    assert qulab.experiment.TaskQueue and qulab.storage.LocalStorage


@pytest.mark.parametrize(
    "command",
    [
        "auto",
        "server",
        "dht",
        "boot",
        "reboot",
        "create",
        "reg",
        "maintain",
        "reproduce",
        "run",
    ],
)
def test_removed_commands_are_not_hidden_aliases(command):
    """Check direct dispatch as well as command discovery."""
    ctx = click.Context(cli)
    assert command not in cli.list_commands(ctx)
    assert cli.get_command(ctx, command) is None
    result = CliRunner().invoke(cli, [command, "--help"])
    assert result.exit_code == 2 and "No such command" in result.output


def test_storage_uses_its_own_transport():
    """The surviving storage service works independently of the old RPC package."""
    result = CliRunner().invoke(cli, ["storage", "server", "--help"])
    assert result.exit_code == 0 and "start" in result.output
    from qulab.storage import remote, server  # pylint: disable=import-outside-toplevel

    assert server.ZMQContextManager is remote.ZMQContextManager
    assert server.ZMQContextManager.__module__ == "qulab.storage._zmq"


def test_storage_path_survives_removal_of_executor_config(tmp_path, monkeypatch):
    """Storage must still honor environment, file and fallback in that order."""
    config = tmp_path / "qulab.ini"
    monkeypatch.setenv("QULAB_CONFIG_PATH", str(config))
    monkeypatch.delenv("QULAB_DATA", raising=False)
    assert get_config_value("data", Path, default=tmp_path) == tmp_path
    config.write_text("[common]\ndata = archive\n", encoding="utf-8")
    assert get_config_value("data", Path) == Path("archive")
    monkeypatch.setenv("QULAB_DATA", "override")
    assert get_config_value("data", Path) == Path("override")
