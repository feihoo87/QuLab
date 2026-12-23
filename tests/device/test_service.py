"""Control plane contracts independent of external drivers and hardware."""

import json
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from qulab.cli.commands import cli
from qulab.device import Access, DeviceManager, RemoteDevices, service
from qulab.device.cli import main


def _config(tmp_path, host="127.0.0.1"):
    path = tmp_path / "device.toml"
    path.write_text(
        f'name = "bench"\n[server]\nhost = "{host}"\nport = 0\n[chassis]\nprovider = "test"\n',
        encoding="utf-8",
    )
    return path


def _factory(monkeypatch):
    driver = Mock()

    def build(name, options, root):
        assert not options and root.is_dir()
        manager = DeviceManager(name)
        manager.register("scope", driver, access=Access(reads=("status",)))
        return manager

    monkeypatch.setattr(service, "plugin", lambda group, name: build)
    return driver


def test_control_plane(tmp_path, monkeypatch):
    """Check never opens. Status and inspect can observe a reserved chassis."""
    server = _config(tmp_path)
    driver = _factory(monkeypatch)
    runner = CliRunner()
    for root, args in [(main, []), (cli, ["device"])]:
        result = runner.invoke(root, [*args, "check", "--config", str(server)])
        assert result.exit_code == 0, result.output
    driver.open.assert_not_called()
    with service.running(server) as ready:
        assert ready["state"] == "ready"
        client = tmp_path / "client.toml"
        client.write_text(f'name="bench"\n[client]\nport={ready["port"]}\n', encoding="utf-8")
        with RemoteDevices(ready["host"], ready["port"]) as peer, peer.reserve("run-test"):
            for op in ("status", "inspect"):
                result = runner.invoke(main, [op, "--config", str(client)])
                assert result.exit_code == 0, result.output
                view = json.loads(result.output)["data"]
                assert view["run_id"] == "run-test"
                args = ["call", "device." + op, "--input", json.dumps({"config": str(client)})]
                result = runner.invoke(cli, args)
                assert result.exit_code == 0, result.output
                data = json.loads(result.output)["data"]
                if op == "inspect":
                    assert data["manager"]["actions"] == [["read", "scope.status"]]
                else:
                    assert data == view
        assert service.query(client)["run_id"] is None
    driver.close.assert_called_once_with()
    driver.read.assert_not_called()


def test_refuse_unsecured_nonlocal_endpoint(tmp_path, monkeypatch):
    """Reject unsafe configuration before constructing the service."""
    driver = _factory(monkeypatch)
    with pytest.raises(ValueError, match="TLS"):
        service.check(_config(tmp_path, "0.0.0.0"))
    driver.open.assert_not_called()


def test_agent_cannot_serve(tmp_path):
    """Starting hardware must remain an operator operation."""
    runner = CliRunner()
    assert runner.invoke(cli, ["call", "device.serve"]).exit_code == 2
    assert runner.invoke(cli, ["device", "serve", "--help"]).exit_code == 0
    path = _config(tmp_path)
    path.write_text('name="x"\n[server]\nunknown=1\n', encoding="utf-8")
    result = runner.invoke(cli, ["device", "check", "--config", str(path), "--json"])
    assert result.exit_code == 2 and not json.loads(result.output)["ok"]


def test_missing_provider_reports_package(tmp_path):
    """An absent plugin is actionable for operators and agents."""
    config = _config(tmp_path)
    config.write_text(
        config.read_text(encoding="utf-8").replace('"test"', '"missing-provider"'),
        encoding="utf-8",
    )
    result = CliRunner().invoke(
        cli, ["call", "device.check", "--input", json.dumps({"config": str(config)})]
    )
    assert result.exit_code == 3
    error = json.loads(result.output)["error"]
    assert error["code"] == "not_found" and "missing-provider" in error["message"]
