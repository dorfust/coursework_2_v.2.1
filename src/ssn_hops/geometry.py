"""Circular ECI geometry in km/seconds, independently written from analytic formulas."""
from dataclasses import dataclass
import math
import numpy as np
from .config import (OrbitConfig, STARLINK_GRID_TOPOLOGY, STARLINK_PHYSICAL_TOPOLOGY,
                     content_hash, integer)
from .gateways import gateway_distances, gateway_edges


@dataclass(frozen=True)
class Trajectory:
    """One realised random phase configuration (see make_trajectory).

    raan_rad and plane_phase_rad hold NumPy arrays of angles in radians, one entry per plane.
    Because the fields hold arrays, compare trajectories by trajectory_id instead of comparing
    the objects.
    """
    config: OrbitConfig
    seed: int
    raan_rad: np.ndarray
    plane_phase_rad: np.ndarray

    # metadata() is what dataset manifests store and what trajectory_id hashes.
    # data.validate_manifest recomputes both from the seed and compares them with the stored
    # values, so a change to this dictionary makes manifests written earlier fail that comparison.
    def metadata(self):
        from dataclasses import asdict
        return {"orbit": asdict(self.config), "seed": self.seed,
                "raan_rad": self.raan_rad.tolist(), "plane_phase_rad": self.plane_phase_rad.tolist()}

    @property
    def trajectory_id(self):
        return content_hash(self.metadata())

    # Orbital period in seconds of the circular orbit (radius in km, mu in km^3/s^2).
    @property
    def period_s(self):
        radius = self.config.earth_radius_km + self.config.altitude_km
        return 2 * math.pi * math.sqrt(radius**3 / self.config.mu_km3_s2)

    def positions_km(self, time_s):
        """Node positions at time_s as an array of shape [N, 3] in km.

        time_s is in seconds; any finite value is accepted, also a negative one. The frame is the
        one named in the module docstring (ECI); no Earth rotation appears in this function.
        Node i lies in plane i // (n // planes) at slot i % (n // planes). The phase of a node is
        2*pi*slot/per_plane + plane_phase_rad[plane] + omega*(time_s - epoch_s), taken modulo 2*pi.
        """
        if not math.isfinite(time_s):
            raise ValueError("time_s must be finite")
        cfg = self.config
        per_plane = cfg.n // cfg.planes
        plane = np.repeat(np.arange(cfg.planes), per_plane)
        slot = np.tile(np.arange(per_plane), cfg.planes)
        radius = cfg.earth_radius_km + cfg.altitude_km
        omega = math.sqrt(cfg.mu_km3_s2 / radius**3)
        phase = (2 * np.pi * slot / per_plane + self.plane_phase_rad[plane]
                 + omega * (time_s - cfg.epoch_s)) % (2 * np.pi)
        raan = self.raan_rad[plane]
        ci = math.cos(math.radians(cfg.inclination_deg))
        si = math.sin(math.radians(cfg.inclination_deg))
        cu, su = np.cos(phase), np.sin(phase)
        co, so = np.cos(raan), np.sin(raan)
        return radius * np.column_stack((co * cu - so * su * ci,
                                        so * cu + co * su * ci, su * si))


def make_trajectory(config, seed):
    """Build the Trajectory for one phase seed (an int in [0, 2**32)); angles are in radians.

    All randomness comes from one np.random.default_rng(seed), drawn in this order:
    (1) a global RAAN rotation, (2) a common phase offset, (3) only if phase_mode is
    independent_plane_offsets, one more offset per plane. The draw order therefore determines
    the values. RAAN of plane p is 2*pi*p/planes plus the global rotation; the base phase of
    plane p is 2*pi*walker_f*p/n plus the common offset (plus the per-plane offset in the
    independent mode).
    """
    config.validate()
    integer(seed, "phase seed", 0)
    if seed >= 2**32:
        raise ValueError("phase seed must be smaller than 2**32")
    rng = np.random.default_rng(seed)
    plane = np.arange(config.planes)
    # Uniform RAAN spacing, one global random rotation, explicit floating-point F.
    raan = (2 * np.pi * plane / config.planes + rng.uniform(0, 2 * np.pi)) % (2 * np.pi)
    phase = 2 * np.pi * config.walker_f * plane / config.n + rng.uniform(0, 2 * np.pi)
    if config.phase_mode == "independent_plane_offsets":
        phase = phase + rng.uniform(0, 2 * np.pi, size=config.planes)
    return Trajectory(config, seed, raan, phase % (2 * np.pi))


# Returns (adjacency, ranges): adjacency is a bool [N, N] array, symmetric with a False diagonal
# (the last lines apply adjacency &= adjacency.T and clear the diagonal). ranges is the full
# [N, N] distance matrix in km, not limited to linked pairs. Positions with a norm below
# earth_radius_km raise ValueError. This file does not define the 50.4 deg mentioned in the
# docstring.
def _isl_visible(origins, targets, earth_radius_km):
    """Boolean [m, m] Earth line-of-sight mask; True when the segment is not blocked.

    Row i uses origins[i], column j uses targets[j]. This is the same closest-point
    expression as graph_from_positions; it is evaluated for all pairs of the two
    sets (at most per_plane x per_plane in the Starlink builder).
    """
    delta = targets[None, :, :] - origins[:, None, :]
    squared = np.sum(delta * delta, axis=-1)
    dot = np.sum(origins[:, None, :] * delta, axis=-1)
    t = np.zeros_like(squared)
    np.divide(-dot, squared, out=t, where=squared > 0)
    np.clip(t, 0.0, 1.0, out=t)
    closest = origins[:, None, :] + t[..., None] * delta
    return np.sum(closest * closest, axis=-1) >= earth_radius_km**2


def _starlink_grid_adjacency(xyz, config, time_s):
    """Starlink-like four-link mesh, exactly four neighbours per satellite.

    Two links are the intra-plane ring neighbours (slot +/-1, wrapping). The other
    two connect the satellite to one partner in each adjacent plane. For every
    adjacent plane pair the partner is a cyclic slot shift k in [0, per_plane):
    plane p slot s is linked to plane p+1 slot (s + k) mod per_plane, so each
    satellite gets one link to the next plane and one to the previous plane.
    Candidate shifts whose links all satisfy the ISL range and the Earth horizon
    are ranked by total squared length; the best one is used at time_s = 0.

    The constellation itself is periodic, so a purely geometric nearest-neighbour
    rule can leave the logical graph unchanged for a whole orbit. To model the
    real Starlink laser-link handovers, the choice advances to the next feasible
    shift every isl_reconfig_s seconds. Handovers are staggered over the plane
    pairs: pair p advances at steps p, p+planes, p+2*planes, ... (step is
    floor(time_s / isl_reconfig_s)). time_s = None disables handovers and keeps
    the best feasible pairing.

    The ISL graph is authoritative in this model: range_km is not applied (the
    in-plane chord is about 4181 km at the default altitude, above the original
    3500 km limit), so the degree remains four even where the old range graph
    would drop an in-plane edge. isl_range_km bounds the inter-plane choices and
    is validated against the in-plane chord in OrbitConfig.validate.
    """
    n = config.n
    planes = config.planes
    per_plane = n // planes
    adjacency = np.zeros((n, n), dtype=bool)
    ring = np.arange(per_plane)

    # Two intra-plane neighbours: slots s-1 and s+1 on a ring.
    for plane in range(planes):
        start = plane * per_plane
        adjacency[start + ring, start + (ring + 1) % per_plane] = True

    # One inter-plane neighbour to each adjacent plane. Each unordered plane pair is
    # handled once, from plane p to p+1 (the ring wraps at the last plane).
    for plane in range(planes):
        other = (plane + 1) % planes
        origin = xyz[plane * per_plane:(plane + 1) * per_plane]
        target = xyz[other * per_plane:(other + 1) * per_plane]
        delta = target[None, :, :] - origin[:, None, :]
        squared = np.sum(delta * delta, axis=-1)
        visible = (_isl_visible(origin, target, config.earth_radius_km)
                   if config.earth_los else np.ones_like(squared, dtype=bool))
        feasible, fallback = [], []
        for shift in range(per_plane):
            columns = (ring + shift) % per_plane
            diagonal = squared[ring, columns]
            record = (float(diagonal.sum()), shift, float(np.sqrt(diagonal.max())))
            fallback.append(record)
            if (record[2] <= config.isl_range_km
                    and bool(visible[ring, columns].all())):
                feasible.append(record)
        if feasible:
            feasible.sort()
        else:
            # Pathological configuration: no pairing satisfies the physical limits.
            # Keep four links by taking the pairing with the shortest worst link.
            feasible = sorted(fallback, key=lambda item: (item[2], item[0], item[1]))
        shifts = [record[1] for record in feasible]
        if time_s is None:
            turns = 0
        else:
            step = int(math.floor(time_s / config.isl_reconfig_s))
            turns = step // planes + (1 if step % planes > plane else 0)
        shift = shifts[turns % len(shifts)]
        columns = (ring + shift) % per_plane
        adjacency[plane * per_plane + ring, other * per_plane + columns] = True

    adjacency |= adjacency.T
    np.fill_diagonal(adjacency, False)
    return adjacency


def _starlink_physical_adjacency(xyz, config):
    """Four-link mesh from the current geometry: nearest partner in each adjacent plane.

    Two links are the intra-plane ring neighbours. For every adjacent plane pair
    (p, p+1) a one-to-one matching is built greedily in increasing distance, so
    every satellite gets exactly one partner in the next plane and one in the
    previous plane. The matching follows the actual positions, not a fixed slot
    shift; no timer is used. In an ideal periodic constellation the matching can
    stay unchanged for a whole orbit, while the left/right side of each link still
    swaps when the satellite crosses the intersection of the two orbital planes.
    Use starlink_port_sides to read those side labels.
    """
    n = config.n
    planes = config.planes
    per_plane = n // planes
    adjacency = np.zeros((n, n), dtype=bool)
    ring = np.arange(per_plane)

    for plane in range(planes):
        start = plane * per_plane
        adjacency[start + ring, start + (ring + 1) % per_plane] = True

    for plane in range(planes):
        other = (plane + 1) % planes
        origin = xyz[plane * per_plane:(plane + 1) * per_plane]
        target = xyz[other * per_plane:(other + 1) * per_plane]
        delta = target[None, :, :] - origin[:, None, :]
        squared = np.sum(delta * delta, axis=-1)
        visible = (_isl_visible(origin, target, config.earth_radius_km)
                   if config.earth_los else np.ones_like(squared, dtype=bool))
        # Prefer physically valid pairs; the penalty is only a large squared-km
        # constant, so an invalid pair is still usable as a last resort. This keeps
        # the matching complete (and the degree four) for any configuration.
        penalty = 1e18
        cost = np.where((squared <= config.isl_range_km**2) & visible, squared, squared + penalty)
        used_origin, used_target = set(), set()
        # Complete bipartite graph: greedy matching always completes for equal sides.
        for flat in np.argsort(cost, axis=None, kind="stable"):
            slot, partner = divmod(int(flat), per_plane)
            if slot in used_origin or partner in used_target:
                continue
            adjacency[plane * per_plane + slot, other * per_plane + partner] = True
            used_origin.add(slot)
            used_target.add(partner)
            if len(used_origin) == per_plane:
                break

    adjacency |= adjacency.T
    np.fill_diagonal(adjacency, False)
    return adjacency


def _orbital_plane_normals(xyz, config):
    """Unit normal of every orbital plane, from two adjacent slots of that plane.

    The sign convention is the same for all planes (slot order s, s+1). For
    circular orbits the normal is constant along a plane; it is recomputed from
    the current positions so no extra orbital state is needed.
    """
    per_plane = config.n // config.planes
    normals = np.empty((config.planes, 3), dtype=np.float64)
    for plane in range(config.planes):
        first = xyz[plane * per_plane]
        second = xyz[plane * per_plane + 1]
        normal = np.cross(first, second)
        normals[plane] = normal / np.linalg.norm(normal)
    return normals


def _port_sides(xyz, adjacency, config):
    """Directed left/right port side for every inter-plane edge.

    sides[i, j] is +1 or -1 for an inter-plane edge i -> j: the sign of the
    displacement projected on the normal of i's orbital plane. It is 0 for
    intra-plane pairs and non-edges. When a satellite crosses the intersection of
    its plane with the adjacent plane, this sign flips: the same physical
    neighbour moves from the right port to the left port (and the other neighbour
    moves the opposite way). The undirected adjacency may not change, because the
    same two satellites remain connected; the ordered port topology does change.
    """
    n = config.n
    per_plane = n // config.planes
    sides = np.zeros((n, n), dtype=np.int8)
    normals = _orbital_plane_normals(xyz, config)
    rows, columns = np.nonzero(adjacency)
    cross = (rows // per_plane) != (columns // per_plane)
    rows, columns = rows[cross], columns[cross]
    if rows.size:
        projection = np.sum((xyz[columns] - xyz[rows]) * normals[rows // per_plane], axis=1)
        sides[rows, columns] = np.where(projection >= 0.0, 1, -1).astype(np.int8)
    return sides


def starlink_port_sides(positions_km, config, time_s=None):
    """Return (adjacency, sides) for the Starlink models; see _port_sides.

    sides is int8 [N, N]: +1/-1 on directed inter-plane edges, 0 elsewhere.
    """
    if config.topology_model not in (STARLINK_GRID_TOPOLOGY, STARLINK_PHYSICAL_TOPOLOGY):
        raise ValueError("starlink_port_sides requires a Starlink topology model")
    adjacency, _, sides = graph_from_positions(positions_km, config, time_s=time_s,
                                               return_sides=True)
    return adjacency, sides


def _with_gateways(adjacency, ranges, xyz, config, gateways,
                   gateway_min_elevation_deg, sides=None):
    """Append ground gateways as nodes with edges to visible satellites."""
    if not gateways:
        return adjacency, ranges, sides
    n = config.n
    count = len(gateways)
    total = n + count
    visible, distance = gateway_edges(xyz, config, gateways, gateway_min_elevation_deg)
    adjacency = np.asarray(adjacency, dtype=bool)
    ranges = np.asarray(ranges, dtype=np.float64)
    full_adjacency = np.zeros((total, total), dtype=bool)
    full_adjacency[:n, :n] = adjacency
    full_adjacency[n:, :n] = visible
    full_adjacency[:n, n:] = visible.T
    full_ranges = np.zeros((total, total), dtype=np.float64)
    full_ranges[:n, :n] = ranges
    full_ranges[n:, :n] = distance
    full_ranges[:n, n:] = distance.T
    full_ranges[n:, n:] = gateway_distances(gateways)
    full_sides = None
    if sides is not None:
        full_sides = np.zeros((total, total), dtype=np.int8)
        full_sides[:n, :n] = sides
    return full_adjacency, full_ranges, full_sides


def graph_from_positions(positions_km, config, time_s=None, return_sides=False,
                         gateways=None, gateway_min_elevation_deg=25.0):
    """One shared physical/advertised graph. Returns (binary adjacency, ranges_km).

    In the default "range_los" model every pair within range_km that clears the
    Earth is linked (inclusive comparison; a tangent to the spherical Earth is
    visible). The "starlink_grid" model builds the fixed-degree four-link mesh
    described in _starlink_grid_adjacency; time_s selects the inter-plane handover
    phase for that model (None disables handovers). The "starlink_physical" model
    selects the nearest partner in each adjacent plane from the current geometry.
    With return_sides=True a third array (int8 port sides, see _port_sides) is
    returned for the Starlink models; the range_los model returns all-zero sides.
    gateways, when given, appends G ground gateway nodes N..N+G-1 with edges to
    satellites at or above gateway_min_elevation_deg; gateway-gateway pairs have
    ranges but no edges. The returned matrices then have shape [N+G, N+G].
    No atmosphere, antenna constraints or interpretation of the unresolved
    50.4 deg are modelled.
    """
    config.validate()
    xyz = np.asarray(positions_km, dtype=np.float64)
    if xyz.shape != (config.n, 3) or not np.isfinite(xyz).all():
        raise ValueError("positions must be a finite [N,3] array in km")
    if np.any(np.linalg.norm(xyz, axis=1) < config.earth_radius_km):
        raise ValueError("positions inside Earth are invalid")
    if time_s is not None and not math.isfinite(time_s):
        raise ValueError("time_s must be finite")
    delta = xyz[None, :, :] - xyz[:, None, :]
    squared = np.sum(delta * delta, axis=-1)
    ranges = np.sqrt(squared)
    if config.topology_model == STARLINK_PHYSICAL_TOPOLOGY:
        adjacency = _starlink_physical_adjacency(xyz, config)
    elif config.topology_model == STARLINK_GRID_TOPOLOGY:
        adjacency = _starlink_grid_adjacency(xyz, config, time_s)
    else:
        adjacency = ranges <= config.range_km
    if config.topology_model in (STARLINK_PHYSICAL_TOPOLOGY, STARLINK_GRID_TOPOLOGY):
        sides = _port_sides(xyz, adjacency, config) if return_sides else None
        adjacency, ranges, sides = _with_gateways(
            adjacency, ranges, xyz, config, gateways,
            gateway_min_elevation_deg, sides)
        if return_sides:
            return adjacency, ranges, sides
        return adjacency, ranges
    if config.earth_los and xyz.flags.c_contiguous:
        # T056 OPT-7. The BASELINE b6f5f516 evaluates the line-of-sight expression for all N*N
        # pairs and then ANDs it into `adjacency`, so every entry whose range test failed is
        # False in the result whatever the expression gives there. Here the SAME expression is
        # evaluated only for the pairs that passed the range test (the diagonal included, as in
        # the BASELINE; ranges[i, i] == 0). `delta`, `squared` and `ranges` stay the full
        # BASELINE arrays. Every step below is the BASELINE step on gathered, C-contiguous
        # (m, 3) arrays: element-wise float64 operations plus np.sum over the last (contiguous)
        # axis of length 3, exactly the reduction the BASELINE applies to its (N, N, 3) arrays.
        # Bitwise-equality argument: Repo_Code_2/artifacts/T056/S02_CHANGED_PATHS.md section 3.
        # The baseline and the argument file cited above are not part of this source folder.
        rows, cols = np.nonzero(adjacency)
        if rows.size:
            origin = np.ascontiguousarray(xyz[rows])
            step = np.ascontiguousarray(delta[rows, cols])
            length2 = squared[rows, cols]
            # Closest point on the closed segment p_i -> p_j; safe for zero length.
            dot = np.sum(origin * step, axis=-1)
            t = np.zeros_like(length2)
            np.divide(-dot, length2, out=t, where=length2 > 0)
            t = np.clip(t, 0.0, 1.0)
            closest = origin + t[:, None] * step
            adjacency[rows, cols] = np.sum(closest * closest, axis=-1) >= config.earth_radius_km**2
    elif config.earth_los:
        # BASELINE code, verbatim, for position arrays that are not C-contiguous (the memory
        # layout of such inputs could change the layout of the temporaries below, which the
        # equality argument does not cover); the project itself always passes C-contiguous arrays.
        # Closest point on the closed segment p_i -> p_j; safe for zero length.
        dot = np.sum(xyz[:, None, :] * delta, axis=-1)
        t = np.zeros_like(squared)
        np.divide(-dot, squared, out=t, where=squared > 0)
        t = np.clip(t, 0.0, 1.0)
        closest = xyz[:, None, :] + t[..., None] * delta
        visible = np.sum(closest * closest, axis=-1) >= config.earth_radius_km**2
        adjacency &= visible
    adjacency &= adjacency.T  # Conservative treatment of a floating-point tangent.
    np.fill_diagonal(adjacency, False)
    sides = np.zeros((config.n, config.n), dtype=np.int8) if return_sides else None
    adjacency, ranges, sides = _with_gateways(
        adjacency, ranges, xyz, config, gateways,
        gateway_min_elevation_deg, sides)
    if return_sides:
        return adjacency, ranges, sides
    return adjacency, ranges
