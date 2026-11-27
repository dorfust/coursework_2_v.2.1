"""Does the failure model explain the mismatch with Fig. 3 of arXiv 2108.08523?

The simulator aborts an active transfer with probability p at EVERY tick between start and finish (14 ticks for the
default 15-tick hop), so the probability that one attempt fails is 1-(1-p)^14 (p=0.04 -> 0.43). The paper only says
"interruption probability". Here q is read as the probability that ONE transmission attempt is interrupted, and the
simulator runs with the equivalent per-tick probability 1-(1-q)^(1/14). Nothing in the pipeline is changed.

    python probes/paper_compare/per_attempt_failure.py --run outputs/final_h5a --models <training folder> --out <folder>
"""
import argparse
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
import statistics
import sys

POLICIES = ("GLR", "TBR_style_hop_oracle", "TSR_source_dijkstra", "CGR_contact_plan")
HOP_TICKS = 14


def run_task(task):
    scenario, policy, q, root, models = task
    from ssn_hops.config import from_dict
    from ssn_hops.contacts import build_geometric_plan
    from ssn_hops.policies import GLR_MODES, ContactRouting, GLR, HopOracle, SourceDijkstra
    from ssn_hops.sim_config import from_sim_dict
    from ssn_hops.simulator import simulate
    from ssn_hops.traffic import read_trace
    import torch
    torch.set_num_threads(1)
    run = Path(root) / "plan" / "runs" / scenario
    cfg = from_sim_dict(json.loads((run / "config.json").read_text(encoding="utf-8")))
    records = read_trace(json.loads((run / "traffic.json").read_text(encoding="utf-8")), cfg)
    per_tick = 0.0 if q == 0 else 1.0 - (1.0 - q) ** (1.0 / HOP_TICKS)
    cfg = replace(cfg, failure_probability=per_tick).validate()
    if policy == "GLR":
        from ssn_hops.model import predict_hops
        from ssn_hops.training import load_trained_model
        model, metadata = load_trained_model(Path(models) / f"n{cfg.orbit.n}" / "run", "cpu")
        policy_obj = GLR(lambda a, r: predict_hops(model, a, r), cfg.node_count,
                         from_dict(metadata["config"]).model, mode_name="h5a", **GLR_MODES["h5a"])
    elif policy == "TBR_style_hop_oracle":
        policy_obj = HopOracle()
    elif policy == "TSR_source_dijkstra":
        policy_obj = SourceDijkstra()
    else:
        policy_obj = ContactRouting(build_geometric_plan(cfg))
    result = simulate(cfg, records, policy_obj)
    rows = result["packets"]
    delivered = [p for p in rows if p["status"] == "delivered"]
    reasons = {}
    for p in rows:
        if p["status"] != "delivered":
            key = p["terminal_reason"] or p["status"]
            reasons[key] = reasons.get(key, 0) + 1
    return {"scenario": scenario, "policy": policy, "q": q, "generated": len(rows), "delivered": len(delivered),
            "mean_delay_s": statistics.mean(p["delay_s"] for p in delivered) if delivered else None,
            "mean_hops": statistics.mean(p["hops"] for p in delivered) if delivered else None,
            "not_delivered": reasons}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", required=True)
    ap.add_argument("--models", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--n", type=int, default=132)
    ap.add_argument("--q", type=float, nargs="+", default=[0.0, 0.02, 0.04, 0.06])
    ap.add_argument("--workers", type=int, default=8)
    args = ap.parse_args()
    root = Path(args.run)
    scenarios = []
    for folder in sorted((root / "plan" / "runs").glob("*--GLR")):
        c = json.loads((folder / "config.json").read_text(encoding="utf-8"))
        if c["orbit"]["n"] == args.n and c["failure_probability"] == 0.0:
            scenarios.append(folder.name)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    tasks = [(s, pol, q, str(root), args.models) for q in args.q for s in scenarios for pol in POLICIES]
    print(f"{len(tasks)} tasks", flush=True)
    results = []
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        for r in pool.map(run_task, tasks):
            results.append(r)
    (out / "results.json").write_text(json.dumps(results, indent=1), encoding="utf-8")
    print("q     " + "".join(f"{p[:3]:>17s}" for p in POLICIES) + "     (not-delivered %, mean delay s)")
    for q in args.q:
        line = f"{q:4.2f}  "
        for pol in POLICIES:
            L = [r for r in results if r["q"] == q and r["policy"] == pol]
            drop = 100.0 * (1 - sum(r["delivered"] for r in L) / sum(r["generated"] for r in L))
            delay = statistics.mean(r["mean_delay_s"] for r in L)
            line += f"{drop:9.2f}% {delay:6.1f}s"
        print(line, flush=True)
    for pol in POLICIES:
        reasons = {}
        for r in results:
            if r["policy"] == pol and r["q"] == args.q[-1]:
                for k, v in r["not_delivered"].items():
                    reasons[k] = reasons.get(k, 0) + v
        print(pol, "not delivered at q=%.2f:" % args.q[-1], reasons)


if __name__ == "__main__":
    sys.exit(main())
