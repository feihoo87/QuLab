"""Evidence integrity, correlation, journal recovery and concurrent calibration."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from qulab.calibration import CalibrationStore, Conflict, Evidence, Observation
from qulab.config import ConfigRef
from qulab.storage import LocalStorage, StorageIntegrityError


def record(**kw):
    """One immutable scalar fixture."""
    src = Evidence(
        run_id="r",
        dataset_id="d",
        selection={"steps": [2, 5]},
        analysis="peak",
        version="1",
        config_ref={"revision": 1},
    )
    obs = Observation(
        machine="m",
        sample="s",
        subject="a",
        quantity="p",
        unit="U",
        observed_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        coordinates={"x": 1},
        context={"env": "base"},
        source=src,
        method="scan",
        value=2,
        statistical=0.1,
        status="accepted",
    )
    return replace(obs, **kw)


def test_roundtrip_and_dedup(tmp_path):
    """Queries honor time boundaries, UTC and immutable nested data."""
    point = {"z": [1]}
    obs = record(coordinates=point)
    point["z"][0] = 100
    assert obs.coordinates["z"] == (1,)
    with pytest.raises(TypeError):
        obs.context["env"] = 1
    assert Observation.from_dict(obs.as_dict()) == obs
    other = record(subject="b", observed_at=obs.observed_at + timedelta(seconds=1))
    store = CalibrationStore(LocalStorage(tmp_path))
    assert store.append([other, obs, obs]) == [other.id, obs.id, obs.id]
    zone = timezone(timedelta(hours=8))
    assert store.append([replace(obs, observed_at=obs.observed_at.astimezone(zone))]) == [obs.id]
    assert store.query(
        machine="m",
        sample="s",
        run_id="r",
        method="scan",
        before=other.observed_at,
        context=obs.context,
    ) == [obs]
    assert store.query(since=other.observed_at) == [other]
    assert store.query(subject="a", quantity="p", limit=1) == [obs]
    assert not store.query(machine="other")
    with pytest.raises(Conflict):
        store.append([record(subject="new"), replace(obs, value=10)])
    assert store.query() == [obs, other]
    readonly = CalibrationStore(tmp_path, read_only=True)
    assert readonly.get(obs.id) == obs
    with pytest.raises(PermissionError):
        readonly.append([obs])


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(statistical=-1),
        dict(systematic=float("nan")),
        dict(value=float("inf")),
        dict(observed_at=datetime(2026, 1, 1)),
        dict(quality={1: 0}),
        dict(status="ok"),
    ],
)
def test_invalid(kwargs):
    """No lossy or nonfinite serialization."""
    with pytest.raises(ValueError):
        record(**kwargs)


def test_from_run():
    """Do not use a mutable current configuration."""
    ref = ConfigRef("cfg", "uid", 3, "abcd")
    run = SimpleNamespace(
        id="run",
        dataset_id=9,
        execution_status="completed",
        archive_status="sealed",
        plan=SimpleNamespace(snapshot=SimpleNamespace(source=ref)),
    )
    args = dict(selection={"steps": [0]}, analysis="a", version="1")
    assert Evidence.from_run(run, **args).config_ref["revision"] == 3
    run.archive_status = "partial"
    with pytest.raises(ValueError):
        Evidence.from_run(run, **args)


def test_review_and_snapshot(tmp_path):
    """Acceptance is reversible, old model evidence remains available."""
    store = CalibrationStore(tmp_path)
    obs = record()
    obs2 = replace(obs, source=replace(obs.source, version="2"), value=3, status="candidate")
    a, b = store.append([obs, obs2])
    opts = dict(expected_revision=0, author="agent")
    with pytest.raises(Conflict):
        store.save_model("test", {}, [b], **opts)
    snap = store.save_model("test", {"coeff": [1, 2]}, [a], **opts)
    store.review(b, "accepted", reason="fixed", **opts)
    with pytest.raises(Conflict):
        store.save_model("other", {}, [a, b], **opts)
    store.review(a, "rejected", reason="withdrawn", **opts)
    assert store.query() == [obs2]
    assert len(store.query(status=None)) == 2
    assert store.reviews(a)[-1]["reason"] == "withdrawn"
    with pytest.raises(Conflict):
        store.review(a, "accepted", reason="stale", **opts)
    with pytest.raises(Conflict):
        store.save_model("test", {}, [b], **opts)
    newer = store.save_model("test", {"coeff": [3]}, [b], expected_revision=1, author="other")
    assert store.affected(a) == [("test", 1)]
    assert store.model("test", 1) == snap
    assert store.model("test") == newer
    assert [r["revision"] for r in store.versions("test")] == [1, 2]
    assert store.versions()[0]["checksum"] == snap.digest
    assert store.model("test", 1).payload["coeff"] == (1, 2)
    with store.storage.transaction() as db:
        db.execute("UPDATE cal_observations SET body='{}' WHERE id=?", (a,))
    with pytest.raises(StorageIntegrityError):
        store.get(a)


def test_parallel(tmp_path):
    """Independent writers share retries and only one can advance a model head."""

    def worker(i):
        store = CalibrationStore(tmp_path)
        (key,) = store.append([record()])
        try:
            store.save_model("same", {"fit": i}, [key], expected_revision=0, author=str(i))
            return 1
        except Conflict:
            return 0

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(worker, range(8))) == 1
    assert CalibrationStore(tmp_path).query() == [record()]
