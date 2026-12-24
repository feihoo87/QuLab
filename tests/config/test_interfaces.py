"""CLI, agent and loopback editor share one atomic write path."""

import json

from click.testing import CliRunner
from fastapi.testclient import TestClient

from qulab.cli.commands import cli
from qulab.config import ConfigStore
from qulab.config.gui import create_app

INFO = dict(author="calibrator", reason="offline fit")


def test_cli(tmp_path):
    runner = CliRunner()
    root = str(tmp_path)

    def invoke(args, code=0):
        result = runner.invoke(cli, args)
        assert result.exit_code == code, (result.output, result.exception)
        response = json.loads(result.output)
        return response["error" if code else "data"]

    def call(operation, code=0, **kw):
        return invoke(
            ["call", "config." + operation, "--input", json.dumps(dict(root=root, **kw))], code
        )

    v = call("init", data={"q": {"a": 0}, "n": None}, **INFO)
    assert call("list")["items"][0]["uid"] == v["uid"]
    assert (
        invoke(
            [
                "config",
                "commit",
                "--root",
                root,
                "--author",
                "A",
                "--reason",
                "lab",
                "--expected-revision",
                "0",
                "--patch",
                '{"q.a":1}',
                "--delete",
                '["n"]',
                "--json",
            ]
        )["revision"]
        == 1
    )
    failure = call("commit", 4, patch={"q": {}}, expected_revision=0, rebase=True, **INFO)
    assert failure["details"][0]["paths"] == ["q.a"]
    assert call("get", path="q.a")["value"] == 1
    assert call("history", path="q.a", limit=1)["next_before"] == 1
    assert call("diff", start=0)["changes"][0] == dict(path="n", before=None)
    assert call("fork", target="try", revision=1, **INFO)["revision"] == 0
    call("commit", name="try", expected_revision=0, patch={"q.a": 2}, **INFO)
    assert call("merge", branch="try", revision=1, expected_revision=1, **INFO)["revision"] == 2
    call("rollback", revision=0, expected_revision=2, **INFO)
    assert call("get")["value"] == {"q": {"a": 0}, "n": None}
    assert runner.invoke(cli, ["config", "gui", "--help"]).exit_code == 0
    assert invoke(["config", "gui", "--root", root, "--json"], 2)["code"] == "invalid_input"


def test_editor(tmp_path):
    s = ConfigStore.create(tmp_path, {"Q8": {"amp": 0.2}}, **INFO)

    def client(store):
        return TestClient(create_app(store, "secret"), base_url="http://127.0.0.1")

    headers = {"Authorization": "Bearer secret"}
    with client(s) as c:
        assert c.get("/").status_code == 200
        assert "frame-ancestors" in c.get("/").headers["content-security-policy"]
        assert c.get("/app.js").status_code == c.get("/style.css").status_code == 200
        assert c.get("/storage.db").status_code == 404
        assert c.get("/", headers={"host": "unknown.invalid"}).status_code == 400
        assert c.post("/api/get", json={}).status_code == 403
        c.headers.update(headers)
        assert c.post("/api/get", json={"root": "x"}).status_code == 422
        assert c.post("/api/get", content="@file").status_code == 422
        assert c.post("/api/get", json={}).json()["revision"] == 0
        assert c.post("/api/fork", json={}).status_code == 404
        body = dict(expected_revision=0, patch={"Q8.amp": 0.3}, **INFO)
        assert c.post("/api/commit", json=body).json()["revision"] == 1
        clash = c.post("/api/commit", json=body)
        assert clash.status_code == 409 and clash.json()["paths"] == ["Q8.amp"]
        assert (
            c.post("/api/history", json={"path": "Q8.amp"}).json()["items"][0]["author"]
            == "calibrator"
        )
        assert c.post("/api/diff", json={"start": 0}).json()["changes"][0]["after"] == 0.3
        assert (
            c.post("/api/rollback", json=dict(expected_revision=1, revision=0, **INFO)).status_code
            == 200
        )
    with client(ConfigStore.open(tmp_path, read_only=True)) as c:
        c.headers.update(headers)
        assert c.post("/api/get", json={}).json()["read_only"]
        assert c.post("/api/commit", json=body).status_code == 403
        assert c.post("/api/rollback", json={}).status_code == 403
