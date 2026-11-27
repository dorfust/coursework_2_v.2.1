"""Diagnostic GLR variants on the traces/checkpoints of an existing run (does not touch that run).

Usage (from the project folder, PYTHONPATH=src):
    python probes/glr_diagnostics/run_variants.py --run outputs/run_XXXX --out outputs/glr_diag \
        --n 132 --p 0.0 0.04 --workers 4 [--variants V0,V1,...] [--limit K]

Every task = (scenario folder of the GLR run, variant). The scenario config.json and traffic.json of the
existing run are reused, so a variant differs from the original run only in the router / queue rule.
"oracle" replaces the trained model by the exact BFS hop matrix (gateways are terminal nodes as in training).
"""
import argparse
from concurrent.futures import ProcessPoolExecutor
import json
from pathlib import Path
import statistics
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))

VARIANTS = {
    # name: (router, visited_mode, require_progress, hol_bypass)
    "V0_model_ban_fifo": ("model", "ban", False, False),
    "V1_oracle_ban_fifo": ("oracle", "ban", False, False),
    "V2_model_none_fifo": ("model", "none", False, False),
    "V3_model_none_progress_fifo": ("model", "none", True, False),
    "V4_model_ban_bypass": ("model", "ban", False, True),
    "V5_model_none_progress_bypass": ("model", "none", True, True),
    "V6_oracle_none_progress_fifo": ("oracle", "none", True, False),
    "V7_oracle_ban_bypass": ("oracle", "ban", False, True),
    "V8_oracle_none_progress_bypass": ("oracle", "none", True, True),
    "V9_model_soft_bypass": ("model", "soft", False, True),
    "V10_model_soft_fifo": ("model", "soft", False, False),
    "V11_oracle_soft_bypass": ("oracle", "soft", False, True),
    # hybrid: progress first, then the soft-penalty rule when no neighbour looks closer (5th field = fallback)
    "H1_model_soft_progress_fb_fifo": ("model", "soft", True, False, True),
    "H2_model_soft_progress_fb_bypass": ("model", "soft", True, True, True),
    "H3_model_none_progress_fb_fifo": ("model", "none", True, False, True),
    "H4_oracle_soft_progress_fb_fifo": ("oracle", "soft", True, False, True),
    # H5: progress, wait up to W ticks for a closer neighbour (6th field), then the soft-penalty fallback
    "H5a_model_wait10_fifo": ("model", "soft", True, False, True, 10),
    "H5b_model_wait30_fifo": ("model", "soft", True, False, True, 30),
    "H5c_model_wait60_fifo": ("model", "soft", True, False, True, 60),
    "H5d_model_wait30_bypass": ("model", "soft", True, True, True, 30),
    "H5e_oracle_wait30_fifo": ("oracle", "soft", True, False, True, 30),
    # time-aware oracle (probes/glr_diagnostics/time_oracle.py): score = earliest arrival tick via the neighbour
    "H5f_oracle_wait10_fifo": ("oracle", "soft", True, False, True, 10),
    "TO0_time_oracle_nowait": ("time", None, False, False, False, 0),
    "TO1_time_oracle_wait10": ("time", None, False, False, False, 10),
    "TO2_time_oracle_wait30": ("time", None, False, False, False, 30),
    # one universal GNN for all N (model_uni.py); checkpoint path from the environment variable UNI_CKPT
    "U0_uni_h5a": ("uni", "soft", True, False, True, 10),
    "U1_uni_legacy": ("uni", "ban", False, False),
    "T0_tbr_fifo": ("tbr", None, False, False),
    "T1_tbr_bypass": ("tbr", None, False, True),
}


def _oracle_predictor(cfg):
    import numpy as np
    from ssn_hops.graph import shortest_hops
    terminals = range(cfg.orbit.n, cfg.node_count)

    def predict(adjacency, ranges):
        target, _ = shortest_hops(adjacency, True, terminals)
        scores = target.astype(float)
        scores[target < 0] = 1000.0
        np.fill_diagonal(scores, 0.0)
        return scores
    return predict


def run_task(task):
    scenario, variant, root, plan = task
    from ssn_hops.config import from_dict
    from ssn_hops.policies import GLR, HopOracle
    from ssn_hops.sim_config import from_sim_dict
    from ssn_hops.simulator import simulate
    from ssn_hops.traffic import read_trace
    import torch
    torch.set_num_threads(1)
    spec = VARIANTS[variant]
    router, visited_mode, progress, bypass = spec[:4]
    fallback = spec[4] if len(spec) > 4 else False
    wait_ticks = spec[5] if len(spec) > 5 else 0
    run = Path(root) / "plan" / "runs" / scenario
    cfg = from_sim_dict(json.loads((run / "config.json").read_text(encoding="utf-8")))
    records = read_trace(json.loads((run / "traffic.json").read_text(encoding="utf-8")), cfg)
    started = time.perf_counter()
    if router == "tbr":
        policy = HopOracle()
    elif router == "uni":
        import os
        from ssn_hops.model_uni import UniRowPredictor, load_uni_checkpoint
        uni_model, _ = load_uni_checkpoint(os.environ["UNI_CKPT"])
        policy = GLR(None, cfg.node_count, None, visited_mode=visited_mode, require_progress=progress,
                     progress_fallback=fallback, progress_wait_ticks=wait_ticks,
                     row_predictor=UniRowPredictor(uni_model, cfg.orbit.n, cfg.orbit.planes))
    elif router == "time":
        from time_oracle import TimeOracle
        from ssn_hops.contacts import build_geometric_plan
        policy = TimeOracle(build_geometric_plan(cfg), wait_ticks=wait_ticks)
    else:
        ckpt = Path(plan or Path(root) / "plan" / "training") / f"n{cfg.orbit.n}" / "run"
        from ssn_hops.training import load_trained_model
        model, metadata = load_trained_model(ckpt, "cpu")
        tcfg = from_dict(metadata["config"])
        if router == "oracle":
            predictor = _oracle_predictor(cfg)
        else:
            from ssn_hops.model import predict_hops
            predictor = lambda a, r: predict_hops(model, a, r)
        policy = GLR(predictor, cfg.node_count, tcfg.model, visited_mode=visited_mode,
                     require_progress=progress, progress_fallback=fallback,
                     progress_wait_ticks=wait_ticks)
    result = simulate(cfg, records, policy, hol_bypass=bypass)
    rows = result["packets"]
    delivered = [p for p in rows if p["status"] == "delivered"]
    delays = sorted(p["delay_s"] for p in delivered)
    pct = lambda q: delays[min(len(delays) - 1, int(q * len(delays)))] if delays else None
    reasons = {}
    for p in rows:
        if p["status"] == "failed":
            reasons[p["terminal_reason"]] = reasons.get(p["terminal_reason"], 0) + 1
    out = {"scenario": scenario, "variant": variant, "p": cfg.failure_probability, "n": cfg.orbit.n,
           "generated": len(rows), "delivered": len(delivered), "failed": reasons,
           "mean_delay_s": statistics.mean(delays) if delays else None,
           "median_delay_s": statistics.median(delays) if delays else None,
           "p90_delay_s": pct(0.9), "p99_delay_s": pct(0.99),
           "mean_hops": statistics.mean(p["hops"] for p in delivered) if delivered else None,
           "route_calls": result["summary"]["metrics"]["transfer_and_route_counts"]["route_calls"],
           "route_seconds_per_call": result["summary"]["timing"]["route_seconds_per_call"],
           "simulation_seconds": result["summary"]["timing"]["simulation_seconds"],
           "wall_s": time.perf_counter() - started}
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--n", type=int, default=132)
    ap.add_argument("--p", type=float, nargs="+", default=[0.0, 0.04])
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--variants", default=",".join(VARIANTS))
    ap.add_argument("--limit", type=int, default=None, help="max scenarios per p (quick check)")
    ap.add_argument("--models", default=None,
                    help="folder with n<N>/run checkpoints (default: <run>/plan/training)")
    args = ap.parse_args()
    root = Path(args.run)
    names = args.variants.split(",")
    for name in names:
        if name not in VARIANTS:
            raise SystemExit(f"unknown variant {name}")
    scenarios = {}
    for folder in sorted((root / "plan" / "runs").glob("*--GLR")):
        c = json.loads((folder / "config.json").read_text(encoding="utf-8"))
        if c["orbit"]["n"] == args.n and any(abs(c["failure_probability"] - p) < 1e-12 for p in args.p):
            scenarios.setdefault(c["failure_probability"], []).append(folder.name)
    chosen = []
    for p, items in sorted(scenarios.items()):
        chosen += items[:args.limit] if args.limit else items
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    tasks = []
    for s in chosen:
        for v in names:
            if not (out / f"{s}__{v}.json").exists():
                tasks.append((s, v, str(root), args.models))
    print(f"{len(tasks)} tasks, {args.workers} workers", flush=True)
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        for result in pool.map(run_task, tasks):
            (out / f"{result['scenario']}__{result['variant']}.json").write_text(
                json.dumps(result, indent=1), encoding="utf-8")
            print(f"done {result['variant']:34s} p={result['p']:.2f} delivered={result['delivered']} "
                  f"mean={result['mean_delay_s']:.1f} wall={result['wall_s']:.0f}s", flush=True)


if __name__ == "__main__":
    sys.exit(main())

