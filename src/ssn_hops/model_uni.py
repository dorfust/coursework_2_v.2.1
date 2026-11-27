"""Size-independent GLR variant (UniGLR): ONE network for every constellation size N.

NOT the architecture of the paper and NOT used by the main pipeline; the per-N models of model.py stay as they
are. Why it can serve several N: the weights never see N.
  * node input = 8 numbers per node: [is_gateway, degree/8, sin/cos of the plane angle, sin/cos of the slot angle,
    has_position, gateways_seen/4]. A satellite takes plane/slot from its ID (plane = i // per_plane,
    slot = i % per_plane); a gateway takes the circular mean of the plane/slot angles of the satellites it sees.
  * two GCN branches as in the paper: low-order on A, high-order on A plus two-hop-only links weighted 0.5
    (the paper's 1 / 0.5 encoding, here as edge weights because there is no N-wide row to splice). Two-hop
    links go only through satellites, because gateways are not transit nodes.
  * score of a pair (destination gateway d, candidate satellite v) = MLP(W_d h_d + W_v h_v + W_r rel + W_g g):
    rel = [plane distance, slot distance, v is a neighbour of d, d has a position] in lattice units (planes /
    slots, divided by constants that do not depend on N), g = [planes/36, per_plane/11].
  * the head needs only the destination row, so inference per tick is one GCN pass (O(edges)) plus one row of N
    pair scores per destination that is actually asked for, instead of an N x N matrix.
Limits: destinations must be gateways (the training pairs are gateway rows x satellite columns); satellite
destinations of the legacy "satellite" traffic mode are refused.
"""
import math
import numpy as np
import torch
from torch import nn
from torch_geometric.nn import GCNConv
from .features import validate_adjacency

TWO_PI = 2.0 * math.pi
NODE_FEATURES = 8
MAX_PLANE_DISTANCE = 18.0   # planes/2 of the largest suite size (36 planes); a constant, not a function of N
MAX_SLOT_DISTANCE = 5.5     # per_plane/2 of the suite (11 satellites per plane)


class Snapshot:
    """Tensors of one graph; built by snapshot_inputs (training and inference use the same code)."""

    def __init__(self, **fields):
        self.__dict__.update(fields)


def snapshot_inputs(adjacency, n_sat, planes):
    """Model inputs of one adjacency matrix of n_sat satellites (IDs 0..n_sat-1) followed by gateways."""
    a = validate_adjacency(adjacency)
    total = a.shape[0]
    if n_sat % planes or total <= n_sat:
        raise ValueError("adjacency must hold n_sat satellites (divisible by planes) followed by gateways")
    per_plane = n_sat // planes
    index = np.arange(n_sat)
    phi_p = TWO_PI * (index // per_plane) / planes
    phi_s = TWO_PI * (index % per_plane) / per_plane
    encoding = np.stack([np.sin(phi_p), np.cos(phi_p), np.sin(phi_s), np.cos(phi_s)], axis=1).astype(np.float32)
    gw_adj = a[n_sat:, :n_sat]
    count = gw_adj.sum(axis=1)
    sums = gw_adj.astype(np.float32) @ encoding
    anchor_p = np.arctan2(sums[:, 0], sums[:, 1])
    anchor_s = np.arctan2(sums[:, 2], sums[:, 3])
    valid = count > 0
    x = np.zeros((total, NODE_FEATURES), dtype=np.float32)
    x[:, 1] = a.sum(axis=1) / 8.0
    x[:n_sat, 2:6] = encoding
    x[:n_sat, 6] = 1.0
    x[:n_sat, 7] = a[:n_sat, n_sat:].sum(axis=1) / 4.0
    x[n_sat:, 0] = 1.0
    x[n_sat:, 2] = np.where(valid, np.sin(anchor_p), 0.0)
    x[n_sat:, 3] = np.where(valid, np.cos(anchor_p), 0.0)
    x[n_sat:, 4] = np.where(valid, np.sin(anchor_s), 0.0)
    x[n_sat:, 5] = np.where(valid, np.cos(anchor_s), 0.0)
    x[n_sat:, 6] = valid
    rows, cols = np.nonzero(a)
    low_edges = np.stack([rows, cols])
    # two-hop-only pairs reached through a SATELLITE in the middle (gateways are not transit nodes)
    f = a.astype(np.float32)
    two = (f[:, :n_sat] @ f[:n_sat, :]) > 0.5
    two &= ~a
    np.fill_diagonal(two, False)
    t_rows, t_cols = np.nonzero(two)
    high_edges = np.concatenate([low_edges, np.stack([t_rows, t_cols])], axis=1)
    high_weight = np.concatenate([np.ones(low_edges.shape[1], dtype=np.float32),
                                  np.full(t_rows.size, 0.5, dtype=np.float32)])
    return Snapshot(
        n_sat=n_sat, planes=planes, per_plane=per_plane, total=total,
        x=torch.from_numpy(x), low_edges=torch.from_numpy(low_edges).long(),
        high_edges=torch.from_numpy(high_edges).long(), high_weight=torch.from_numpy(high_weight),
        phi_p=torch.from_numpy(phi_p.astype(np.float32)), phi_s=torch.from_numpy(phi_s.astype(np.float32)),
        anchor_p=torch.from_numpy(anchor_p.astype(np.float32)), anchor_s=torch.from_numpy(anchor_s.astype(np.float32)),
        valid=torch.from_numpy(valid.astype(np.float32)), gw_adj=torch.from_numpy(gw_adj.astype(np.float32)),
        glob=torch.tensor([planes / 36.0, per_plane / 11.0], dtype=torch.float32))


def _angle_distance(a, b):
    return torch.atan2(torch.sin(a - b), torch.cos(a - b)).abs()


class UniHopRegressor(nn.Module):
    def __init__(self, width=32, hidden=64):
        super().__init__()
        self.width, self.hidden = width, hidden
        self.low1, self.low2 = GCNConv(NODE_FEATURES, width), GCNConv(width, width)
        self.high1, self.high2 = GCNConv(NODE_FEATURES, width), GCNConv(width, width)
        self.proj_d = nn.Linear(2 * width, hidden)
        self.proj_v = nn.Linear(2 * width, hidden, bias=False)
        self.proj_rel = nn.Linear(4, hidden, bias=False)
        self.proj_glob = nn.Linear(2, hidden, bias=False)
        self.mid = nn.Linear(hidden, hidden)
        self.out = nn.Linear(hidden, 1)

    def embed(self, snap):
        low = torch.relu(self.low2(torch.relu(self.low1(snap.x, snap.low_edges)), snap.low_edges))
        high = torch.relu(self.high2(torch.relu(self.high1(snap.x, snap.high_edges, snap.high_weight)),
                                     snap.high_edges, snap.high_weight))
        return torch.cat((low, high), dim=1)

    def score_rows(self, embedding, snap, gateway_rows):
        """Scores [len(gateway_rows), n_sat]: hops from each satellite to the given gateway destination."""
        n = snap.n_sat
        dp = _angle_distance(snap.anchor_p[gateway_rows][:, None], snap.phi_p[None, :]) * (snap.planes / TWO_PI)
        ds = _angle_distance(snap.anchor_s[gateway_rows][:, None], snap.phi_s[None, :]) * (snap.per_plane / TWO_PI)
        rel = torch.stack([dp / MAX_PLANE_DISTANCE, ds / MAX_SLOT_DISTANCE, snap.gw_adj[gateway_rows],
                           snap.valid[gateway_rows][:, None].expand(-1, n)], dim=-1)
        pre = (self.proj_d(embedding[n + gateway_rows])[:, None, :] + self.proj_v(embedding[:n])[None, :, :]
               + self.proj_rel(rel) + self.proj_glob(snap.glob))
        return self.out(torch.relu(self.mid(torch.relu(pre)))).squeeze(-1)

    def config(self):
        return {"width": self.width, "hidden": self.hidden}


class UniRowPredictor:
    """Row predictor for policies.GLR: prepare(adjacency) once per topology, row(state, destination) on demand."""

    def __init__(self, model, n_sat, planes):
        self.model, self.n_sat, self.planes = model.eval(), n_sat, planes
        self.feature_spec = UNI_FEATURE_SPEC

    @torch.no_grad()
    def prepare(self, adjacency):
        snap = snapshot_inputs(adjacency, self.n_sat, self.planes)
        return snap, self.model.embed(snap)

    @torch.no_grad()
    def row(self, state, destination):
        snap, embedding = state
        if not self.n_sat <= destination < snap.total:
            raise ValueError("the universal model scores gateway destinations only")
        gateway = destination - self.n_sat
        sat = self.model.score_rows(embedding, snap, torch.tensor([gateway]))[0].numpy().astype(np.float64)
        row = np.empty(snap.total, dtype=np.float64)
        row[:self.n_sat] = sat
        # a gateway column (only needed when the packet sits at its source gateway) is one hop beyond its best
        # visible satellite, which is the exact BFS relation for non-transit gateways
        seen = snap.gw_adj.numpy() > 0.5
        best = np.where(seen, sat[None, :], np.inf).min(axis=1)
        row[self.n_sat:] = np.where(np.isfinite(best), 1.0 + best, 1000.0)
        row[destination] = 0.0
        return row


UNI_CHECKPOINT_FORMAT = "ssn-uni-gnn-v1"
UNI_CHECKPOINT_FILE = "best.pt"
# Persisted in plans, results and summaries and compared for equality (like feature_spec of the per-N models).
UNI_FEATURE_SPEC = {"schema": "ssn-uni-gnn-features-v1", "kind": "size_independent_gnn",
                    "node_features": "[is_gateway, degree/8, sin/cos plane angle, sin/cos slot angle, has_position, "
                                     "gateways_seen/4]",
                    "branches": "low [A], high [A + 0.5 two-hop-only edge weights], two GCN layers each",
                    "head": "MLP(proj(h_d) + proj(h_v) + proj(relative lattice offset) + proj(planes, per_plane))",
                    "authority": "NOT the architecture of the paper; reconstruction extension"}


def load_uni_checkpoint(path):
    payload = torch.load(path, map_location="cpu", weights_only=True)
    if payload.get("format") != UNI_CHECKPOINT_FORMAT:
        raise ValueError("not a universal GNN checkpoint")
    model = UniHopRegressor(**payload["model_config"])
    model.load_state_dict(payload["model_state"], strict=True)
    return model.eval(), {k: v for k, v in payload.items() if k != "model_state"}


def uni_identity(folder):
    """Record of a universal checkpoint folder (best.pt): hash of the file and of its training recipe.

    Same keys as the per-N model records of the experiment pipeline, so the cell checks can compare them.
    """
    from pathlib import Path
    from .config import content_hash
    from .provenance import file_sha256
    path = Path(folder) / UNI_CHECKPOINT_FILE
    _, meta = load_uni_checkpoint(path)
    recipe = {key: meta.get(key) for key in ("model_config", "train_sizes", "sizes", "gateway", "orbits", "recipe",
                                              "data_seeds")}
    return {"run": str(Path(folder).resolve()), "checkpoint_sha256": file_sha256(path),
            "training_config_sha256": content_hash(recipe), "training_revision": None, "epoch": meta["epoch"],
            "feature_spec": UNI_FEATURE_SPEC, "train_sizes": meta.get("train_sizes")}


def check_uni_compatibility(meta, sim_cfg):
    """Refuse a simulation the universal model was not made for (ValueError); returns nothing."""
    if sim_cfg.traffic_mode != "gateway":
        raise ValueError("the universal model scores gateway destinations only (traffic_mode must be 'gateway')")
    gateway = meta.get("gateway")
    if not gateway:
        raise ValueError("universal checkpoint lacks its gateway description (retrain with the current train_uni)")
    if (gateway["count"] != sim_cfg.gateway_count or gateway["min_elevation_deg"] != sim_cfg.gateway_min_elevation_deg
            or gateway["seed"] != sim_cfg.gateway_seed):
        raise ValueError("checkpoint gateway placement differs from simulation")
    orbit = sim_cfg.orbit
    if orbit.topology_model != "starlink_physical" or orbit.n % orbit.planes:
        raise ValueError("universal model was trained on the starlink_physical topology")
    seeds = set(meta.get("data_seeds", []))
    if sim_cfg.phase_seed in seeds:
        raise ValueError("packet phase seed must not overlap training/validation/test phase seeds")
    per_plane = {v["n"] // v["planes"] for v in meta.get("orbits", {}).values()}
    if per_plane and orbit.n // orbit.planes not in per_plane:
        raise ValueError("satellites per plane differ from every size the universal model was trained for")
