#!/usr/bin/env python3
"""check_starlink_topology.py - verify the Starlink connectivity invariants.

Usage (from the project folder, nothing is written):
    python probes/starlink_topology/check_starlink_topology.py [SIM_CONFIG]

The default SIM_CONFIG is configs/simulation_n132.json. The script imports the
package from src/ and checks, for a few snapshot times:

  * both Starlink models return a symmetric bool [N, N] adjacency with an empty
    diagonal, exactly four neighbours per satellite, N intra-plane edges and N
    inter-plane edges (2N in total), and inter-plane edges no longer than
    isl_range_km;
  * "starlink_grid" changes its undirected adjacency between snapshots (planned
    handovers);
  * "starlink_physical" keeps the undirected graph from the actual nearest
    neighbours and exposes int8 left/right port sides; the sides change between
    snapshots when satellites cross the intersection of two orbital planes.

Exit code 0 means PASS, 1 means a failed check, 2 means a usage/load error.
The check reads the current code; it is not a stored expected result.
"""
import dataclasses
import sys
from pathlib import Path
import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from ssn_hops.sim_config import load_sim_config  # noqa: E402
from ssn_hops.geometry import graph_from_positions, make_trajectory  # noqa: E402


def check_model(orbit, label):
    """Return (errors, facts) for one Starlink topology model."""
    n, planes = orbit.n, orbit.planes
    per_plane = n // planes
    trajectory = make_trajectory(orbit, 401)
    times = [0.0, 400.0, 800.0, 1200.0, 1600.0, 2000.0,
             2400.0, 2800.0, 3200.0, 3600.0, 4400.0, 5200.0]
    errors = []
    previous_adjacency, previous_sides = None, None
    adjacency_changed, sides_changed = False, False
    for time_s in times:
        adjacency, ranges, sides = graph_from_positions(
            trajectory.positions_km(time_s), orbit, time_s=time_s, return_sides=True)
        if adjacency.shape != (n, n) or adjacency.dtype != np.bool_:
            errors.append(f"{label} t={time_s}: bad adjacency shape/dtype")
            continue
        if not np.array_equal(adjacency, adjacency.T) or np.diag(adjacency).any():
            errors.append(f"{label} t={time_s}: not symmetric or diagonal not empty")
        degree = adjacency.sum(axis=1)
        if not np.all(degree == 4):
            errors.append(f"{label} t={time_s}: degrees {sorted(set(degree.tolist()))}")
        edges = np.argwhere(np.triu(adjacency, 1))
        intra = sum(1 for u, v in edges if u // per_plane == v // per_plane)
        cross = [(int(u), int(v)) for u, v in edges if u // per_plane != v // per_plane]
        if intra != n or len(cross) != n:
            errors.append(f"{label} t={time_s}: intra={intra}, cross={len(cross)}")
        if cross:
            longest = max(float(ranges[u, v]) for u, v in cross)
            if longest > orbit.isl_range_km:
                errors.append(f"{label} t={time_s}: cross edge {longest:.0f} km")
        if label == "starlink_physical":
            if sides.shape != (n, n) or sides.dtype != np.int8:
                errors.append(f"{label} t={time_s}: bad sides shape/dtype")
            elif not np.isin(sides, [-1, 0, 1]).all():
                errors.append(f"{label} t={time_s}: sides outside -1/0/1")
            elif any(sides[u, v] not in (-1, 1) for u, v in cross):
                errors.append(f"{label} t={time_s}: cross edge without a port side")
        current = {(int(u), int(v)) for u, v in edges}
        if previous_adjacency is not None:
            adjacency_changed |= current != previous_adjacency
            sides_changed |= not np.array_equal(sides, previous_sides)
        previous_adjacency, previous_sides = current, sides
    if label == "starlink_grid" and not adjacency_changed:
        errors.append(f"{label}: undirected adjacency did not change")
    if label == "starlink_physical" and not sides_changed:
        errors.append(f"{label}: port sides did not change")
    facts = {"adjacency_changed": adjacency_changed, "sides_changed": sides_changed}
    return errors, facts


def main(argv):
    if len(argv) > 2:
        print(__doc__)
        return 2
    path = Path(argv[1]) if len(argv) == 2 else ROOT / "configs" / "simulation_n132.json"
    try:
        cfg = load_sim_config(path)
    except (OSError, ValueError) as exc:
        print("FAIL: cannot load", path, "-", exc)
        return 2
    errors = []
    for model in ("starlink_grid", "starlink_physical"):
        orbit = dataclasses.replace(cfg.orbit, topology_model=model)
        orbit.validate()
        model_errors, facts = check_model(orbit, model)
        errors.extend(model_errors)
        print(f"{model}: adjacency_changed={facts['adjacency_changed']} "
              f"sides_changed={facts['sides_changed']} degree=4 edges=2N")
    if errors:
        for error in errors:
            print("FAIL:", error)
        return 1
    print("PASS: four neighbours per satellite; grid adjacency changes; "
          "physical port sides swap at plane crossings")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
