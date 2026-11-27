"""Wait for the universal-GNN trainings, then run the universal GLR (rule h5a) on every GLR scenario of a finished run.

    python probes/glr_diagnostics/uni_full_after_training.py <project root>

Scenarios, traces and failure seeds are those of outputs/final_h5a (the main run), so the results are paired
with its TBR / TSR / CGR / per-N GLR cells. Grids: N=132 at p = 0 .. 0.06 and N = 198 .. 396 at p = 0.04
(55 scenarios, as in suite_paper_scope.json).
"""
import os
import subprocess
import sys
import time
from pathlib import Path

root = Path(sys.argv[1])
run = root / "outputs" / "final_h5a"
models = root / "outputs" / "run_20261120_223935" / "plan" / "training"
grids = [(132, ["0.0", "0.01", "0.02", "0.03", "0.04", "0.05", "0.06"]), (198, ["0.04"]), (264, ["0.04"]),
         (330, ["0.04"]), (396, ["0.04"])]
# the hold-out model is trained on N = 132 and 396 only; the others are sizes it has never seen
jobs = [("uni_gnn_holdout", "uni_full_holdout"), ("uni_gnn_300", "uni_full_300")]
env = dict(os.environ, PYTHONPATH=str(root / "src"), PYTHONWARNINGS="ignore", PYTHONUTF8="1")
for checkpoint, out in jobs:
    done = root / "outputs" / checkpoint / "test.json"
    waited = 0
    while not done.exists():
        time.sleep(30)
        waited += 30
        if waited > 8 * 3600:
            raise SystemExit(f"timeout waiting for {done}")
    env["UNI_CKPT"] = str(root / "outputs" / checkpoint / "best.pt")
    print(f"=== {checkpoint}: training finished, simulating", flush=True)
    for n, probabilities in grids:
        cmd = [sys.executable, str(root / "probes" / "glr_diagnostics" / "run_variants.py"), "--run", str(run),
               "--models", str(models), "--out", str(root / "outputs" / out), "--n", str(n), "--p", *probabilities,
               "--workers", "6", "--variants", "U0_uni_h5a"]
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, encoding="utf-8", cwd=str(root))
        print(f"N={n}: exit {proc.returncode}; " + (proc.stdout.strip().splitlines() or [""])[-1], flush=True)
        if proc.returncode:
            print(proc.stderr[-800:], flush=True)
print("ALL DONE", flush=True)
