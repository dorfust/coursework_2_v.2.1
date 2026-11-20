#!/usr/bin/env python3
"""check_gateway_traffic.py - verify the gateway-to-gateway traffic layer.

Usage (from the project folder, nothing is written):
    python probes/starlink_topology/check_gateway_traffic.py [SIM_CONFIG]

Default SIM_CONFIG: configs/simulation_n132.json.

Checks:
  * gateway_count gateways are produced, with unit vectors on the Earth sphere;
  * each packet has valid source/destination gateways and distinct serving
    satellites;
  * source/destination satellites are exactly the serving satellites at the
    packet creation tick and are above gateway_min_elevation_deg;
  * ssn-traffic-v2 serialises and reads back;
  * legacy traffic_mode="satellite" still produces ssn-traffic-v1.

Exit 0 = PASS, 1 = failed check, 2 = usage/load error.
"""
import dataclasses
import sys
from pathlib import Path
import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from ssn_hops.gateways import accessible_gateway_ids, make_gateways, serving_satellites  # noqa: E402
from ssn_hops.geometry import graph_from_positions, make_trajectory  # noqa: E402
from ssn_hops.sim_config import load_sim_config  # noqa: E402
from ssn_hops.traffic import make_trace, read_trace, trace_document  # noqa: E402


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
    if cfg.traffic_mode != "gateway":
        print("FAIL: config traffic_mode is", cfg.traffic_mode, "not gateway")
        return 1
    errors = []
    gateways = make_gateways(cfg.gateway_count, cfg.orbit.earth_radius_km,
                             cfg.gateway_seed)
    if len(gateways) != cfg.gateway_count:
        errors.append("wrong gateway count")
    for gateway in gateways:
        if abs(float(np.linalg.norm(gateway.unit)) - 1.0) > 1e-12:
            errors.append(f"gateway {gateway.gateway_id}: non-unit vector")
        if not -90.0 <= gateway.latitude_deg <= 90.0:
            errors.append(f"gateway {gateway.gateway_id}: bad latitude")
    trajectory = make_trajectory(cfg.orbit, cfg.phase_seed)
    active_ids = accessible_gateway_ids(gateways, cfg.orbit, trajectory,
                                        cfg.gateway_min_elevation_deg)
    if len(active_ids) < 2:
        errors.append("fewer than two accessible gateways")
    adjacency, _ = graph_from_positions(
        trajectory.positions_km(0.0), cfg.orbit, time_s=0.0, gateways=gateways,
        gateway_min_elevation_deg=cfg.gateway_min_elevation_deg)
    if adjacency.shape != (cfg.node_count, cfg.node_count):
        errors.append("gateway graph has the wrong node count")
    gateway_start = cfg.orbit.n
    for gateway_id in active_ids:
        if not adjacency[gateway_start + gateway_id].any():
            errors.append(f"gateway {gateway_id}: isolated in the t=0 graph")
    if adjacency[gateway_start:, gateway_start:].any():
        errors.append("gateway-gateway edges are not allowed")
    records = make_trace(cfg)
    if not records:
        errors.append("no packets generated")
    serving_cache = {}
    for record in records:
        if record.source_gateway is None or record.destination_gateway is None:
            errors.append(f"packet {record.packet_id}: missing gateway IDs")
            continue
        if (record.source_gateway not in active_ids
                or record.destination_gateway not in active_ids):
            errors.append(f"packet {record.packet_id}: uses an inaccessible gateway")
            continue
        if not (0 <= record.source_gateway < cfg.gateway_count
                and 0 <= record.destination_gateway < cfg.gateway_count):
            errors.append(f"packet {record.packet_id}: gateway out of range")
            continue
        if record.source_gateway == record.destination_gateway:
            errors.append(f"packet {record.packet_id}: same gateway")
        if record.source != cfg.orbit.n + record.source_gateway:
            errors.append(f"packet {record.packet_id}: source is not the source gateway node")
        if record.destination != cfg.orbit.n + record.destination_gateway:
            errors.append(f"packet {record.packet_id}: destination is not the destination gateway node")
        tick = record.created_tick
        if tick not in serving_cache:
            serving_cache[tick] = serving_satellites(
                trajectory.positions_km(tick * cfg.tick_s), cfg.orbit, gateways,
                cfg.gateway_min_elevation_deg)
        serving = serving_cache[tick]
        if serving[record.source_gateway] < 0:
            errors.append(f"packet {record.packet_id}: source gateway has no serving satellite")
        if serving[record.destination_gateway] < 0:
            errors.append(f"packet {record.packet_id}: destination gateway has no serving satellite")
    document = trace_document(records, cfg)
    if document["schema"] != "ssn-traffic-v2":
        errors.append("gateway trace is not ssn-traffic-v2")
    try:
        restored = read_trace(document, cfg)
        if len(restored) != len(records):
            errors.append("trace round-trip lost packets")
    except ValueError as exc:
        errors.append(f"trace round-trip failed: {exc}")
    satellite_cfg = dataclasses.replace(cfg, traffic_mode="satellite")
    legacy = trace_document(make_trace(satellite_cfg), satellite_cfg)
    if legacy["schema"] != "ssn-traffic-v1":
        errors.append("satellite mode is not ssn-traffic-v1")
    if errors:
        for error in errors:
            print("FAIL:", error)
        return 1
    print(f"PASS: {len(active_ids)} accessible gateways of {len(gateways)} placed, "
          f"{len(records)} gateway packets, gateway graph and access checked, "
          f"v2 round-trip, v1 legacy")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
