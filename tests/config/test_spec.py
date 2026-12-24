import json
import pytest
from qulab.config import ConfigStore, ConfigSnapshot, DELETE, EntitySpec as E, FieldSpec as F
from qulab.experiment import Archive, Lab, Experiment, Simulator, Axis, mean
from qulab.cli.agent import invoke

INFO = dict(author="test", reason="fixture")
LINK = "sensors.T1.input"
TARGET = r"units.A\.B"
schema = E(
    "Lab",
    {
        "units": E.map(
            E(
                "Port",
                {
                    "mode": F(str, choices=["in", "out"]),
                    "scale": F(float, default=1, gt=0),
                    "properties": E.select(
                        by="mode",
                        cases={
                            "in": E("Input", {"status": F(bool, default=True)}),
                            "out": E("Output", {"offset": F(float, default=0.0)}),
                        },
                    ),
                },
            ),
            min_items=1,
        ),
        "sensors": E.map(
            E(
                "Sensor",
                {
                    "input": F.ref("Port", match={"mode": "in"}),
                    "gain": F(float, min=0, max=10, unit="ratio", default=1),
                    "matrix": F(list, items=float, shape=[2, 2], required=False),
                    "id": F(int, readonly=True),
                },
            ),
            pattern=r"T\d+",
        ),
    },
)
data = {
    "units": {"A.B": {"mode": "in", "properties": {}}, "C": {"mode": "out", "properties": {}}},
    "sensors": {"T1": {"input": TARGET, "id": 1}},
}


def test_references(tmp_path):
    tree = ConfigStore.create(tmp_path, data, schema=schema, **INFO)
    base = tree.snapshot()
    assert base.resolve(LINK).properties.status and base.references() == {LINK: TARGET}
    assert base.require("sensors.T1.gain") == 1
    assert tree.fork("child", **INFO).snapshot().schema == schema
    for patch in (
        {LINK: "units.C"},
        {LINK: "units.none"},
        {LINK: "sensors.T1"},
        {TARGET: DELETE},
        {"sensors.T1.gain": True},
        {"sensors.T1.gain": 11},
        {"sensors.T1.id": 4},
        {"sensors.T1": DELETE},
        {"sensors": {}},
        {"sensors.T1.unknown": 25},
        {"sensors.T1.matrix": [[2], [0]]},
        {"units.C.properties.status": True},
        {"sensors.bad": {"id": 3, "gain": 1, "input": TARGET}},
    ):
        with pytest.raises(ValueError):
            tree.commit(patch, expected_revision=0, **INFO)
    result = tree.commit(
        {LINK: "units.D", "units.D": base.require(TARGET), TARGET: DELETE},
        expected_revision=0,
        **INFO,
    )
    assert result.resolve(LINK).scale == 1 and base.resolve(LINK).scale == 1
    assert tree.rollback(0, expected_revision=1, **INFO).data == base.data
    assert ConfigStore.open(tmp_path, read_only=True).snapshot(1) == result
    resolved = invoke("config.resolve", dict(root=str(tmp_path), path=LINK, revision=1))
    assert resolved["target"] == "units.D" and resolved["referrers"] == [LINK]
    assert resolved["value"]["properties"]["status"] is True
    assert invoke("config.get", dict(root=str(tmp_path)))["template"] == schema.describe()
    with pytest.raises(ValueError):
        base.overlay({"sensors.T1.gain": -1})


def test_roundtrip(tmp_path):
    store = ConfigStore(data, schema=json.loads(json.dumps(schema.describe())))
    archive = Archive(tmp_path)
    lab = Lab(
        store,
        Simulator({"test": lambda step: {"x": [step.config.resolve(LINK).scale]}}, version="1"),
        archive,
    )
    exp = Experiment(
        name="test", program="test", shots=1, axes=(Axis("i", [0]),), outputs={"x": mean("x")}
    )
    run = lab.run(lab.prepare(exp))
    saved = archive.open(run.id)
    assert saved.config_at(0).resolve(LINK).properties.status
    assert saved.plan.snapshot.schema.digest == schema.digest
    with pytest.raises(ValueError):
        ConfigSnapshot(data, schema=schema)


def test_array_choices_and_strict_reference_matches():
    spec = E(
        "Root",
        {
            "data": F(list, items=int, shape=[2], choices=[[0, 1], [1, 0]]),
            "thing": E("Item", {"flag": F(bool)}),
            "pointer": F.ref("Item", match={"flag": True}),
        },
    )
    snap = ConfigSnapshot(dict(data=[0, 1], thing={"flag": True}, pointer="thing"), schema=spec)
    assert snap.overlay({"data": [1, 0]}).referrers("thing") == ("pointer",)
    with pytest.raises(ValueError):
        snap.overlay({"data": [1, 1]})
    with pytest.raises(ValueError):
        E.map(F(int), pattern="[")
    with pytest.raises(ValueError, match="Invalid reference"):
        E(
            "Root",
            {"thing": E("Item", {"flag": F(int)}), "pointer": F.ref("Item", match={"flag": True})},
        ).validate({"thing": {"flag": 1}, "pointer": "thing"})
