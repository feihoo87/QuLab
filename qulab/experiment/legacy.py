"""Read the original plan-only S21 and T1Probe exports without inventing timestamps."""

from .model import canonical


def legacy_journal(doc, plan):
    """Translate the one explicit successful span of a legacy demonstration."""
    exp = plan.experiment
    run = doc["run"]
    if (
        plan.target != "simulation/fixture-v1"
        or exp.program not in ("s21.v1", "t1_probe.v1")
        or exp.size > 1_000_000
        or not exp.coords
    ):
        raise ValueError("Expected a native journal attachment")
    info = {
        "id": run["id"],
        "plan_id": plan.plan_id,
        "workflow": run.get("workflow"),
        "request_key": run.get("key"),
        "execution": "completed",
        "storage": "sealed",
        "started": run["started_utc"].replace("Z", "+00:00"),
        "ended": None,
        "error": None,
        "tags": [],
        "attempts": {"ok": exp.size},
    }
    log = [
        {
            "run_id": info["id"],
            "step": step,
            "attempt": 0,
            "status": "ok",
            "started": None,
            "ended": None,
            "error": None,
            "evidence": canonical({"simulation": True}),
        }
        for step in range(exp.size)
    ]
    types = {
        name: {
            "value": "<c16" if exp.program == "s21.v1" else "<f8",
            "n_valid": "<u8",
            "valid": "|b1",
        }
        for name in exp.outputs
    }
    return {"info": info, "log": log, "types": types}


def legacy_layout(expected, plan):
    """Use the original object names and measured-channel-only snapshot for verification."""
    del expected["artifacts"]["journal"]
    nodes = expected["nodes"]

    def rename(ref, key, new):
        nodes[new] = nodes.pop(ref[key])
        ref[key] = new

    base = expected["snapshot"]["base"]
    all_base = {path: nodes.pop(ref["node"]) for path, ref in base.items()}
    base.clear()
    for i, q in enumerate(plan.experiment.coords[0].values):
        path = f"{q}.Measure.frequency"
        nodes[f"base_{i}"] = all_base[path]
        base[path] = {"node": f"base_{i}"}
    for i, ref in enumerate(expected["bindings"].values()):
        rename(ref, "node", f"binding_{i}")
    if "delay_s" in expected["inputs"]:
        rename(expected["inputs"]["delay_s"], "node", "delay")
    for name, ref in expected["fields"].items():
        rename(ref, "value", name)
        rename(ref, "valid", name + "_valid")
        rename(ref, "n_valid", name + "_count")
