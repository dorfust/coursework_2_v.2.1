"""Deterministic ground gateways and their currently serving satellites.

The constellation model has no Earth rotation (see geometry.py), so gateways are
fixed points on the Earth sphere in the same ECI frame. A gateway is served by
the satellite with the highest elevation above `min_elevation_deg`; if no
satellite is visible, its serving ID is -1.

This module is used by traffic.make_trace (gateway-to-gateway packets) and by
the standalone 3D visualisation. It does not change the satellite graph.
"""
from dataclasses import dataclass
import math
import numpy as np
from .config import finite_number, integer, positive


@dataclass(frozen=True)
class Gateway:
    gateway_id: int
    latitude_deg: float
    longitude_deg: float
    unit: np.ndarray       # unit vector from Earth centre, shape (3,)
    position_km: np.ndarray  # Earth-surface position, shape (3,)


def make_gateways(count, earth_radius_km, seed=701, max_abs_latitude_deg=65.0):
    """Return `count` evenly spread gateways on the Earth sphere.

    Placement uses a Fibonacci-like latitude band |latitude| <=
    max_abs_latitude_deg with a seed-dependent rotation about the z axis. The
    band keeps the gateways in the latitude range covered by the 53-degree
    shell at the default minimum elevation. There is no land mask: gateways may
    fall in an ocean. The draw order is fixed so the same arguments always give
    the same positions.
    """
    integer(count, "gateway_count", 2)
    positive(earth_radius_km, "earth_radius_km")
    integer(seed, "gateway_seed", 0)
    if seed >= 2**32:
        raise ValueError("gateway_seed must be smaller than 2**32")
    finite_number(max_abs_latitude_deg, "gateway_max_abs_latitude_deg")
    if not 0.0 <= max_abs_latitude_deg <= 90.0:
        raise ValueError("gateway_max_abs_latitude_deg must be in [0,90]")
    rng = np.random.default_rng(seed)
    rotation = rng.uniform(0.0, 2.0 * math.pi)
    z_limit = math.sin(math.radians(max_abs_latitude_deg))
    index = np.arange(count, dtype=np.float64) + 0.5
    z = -z_limit + 2.0 * z_limit * index / count
    radius = np.sqrt(np.maximum(1.0 - z * z, 0.0))
    theta = math.pi * (1.0 + math.sqrt(5.0)) * index + rotation
    unit = np.column_stack((radius * np.cos(theta), radius * np.sin(theta), z))
    gateways = []
    for gateway_id in range(count):
        vector = unit[gateway_id]
        gateways.append(Gateway(
            gateway_id=gateway_id,
            latitude_deg=math.degrees(math.asin(float(vector[2]))),
            longitude_deg=math.degrees(math.atan2(float(vector[1]), float(vector[0]))),
            unit=vector,
            position_km=vector * earth_radius_km,
        ))
    return gateways


def accessible_gateway_ids(gateways, orbit, trajectory, min_elevation_deg, step_s=10.0):
    """IDs of gateways that see at least one satellite during one orbital period.

    The constellation is periodic, so one period is enough to remove gateways
    that are never reachable (for example, near the poles with a high minimum
    elevation). A gateway that is only temporarily unavailable is kept: packets
    at those ticks simply skip it. Sampling every `step_s` seconds is a coarse
    but deterministic test; visibility windows are much longer than 10 s.
    """
    positive(step_s, "gateway_access_step_s")
    accessible = set()
    if not gateways:
        return accessible
    step = float(step_s)
    time_s = 0.0
    while time_s < trajectory.period_s and len(accessible) < len(gateways):
        serving = serving_satellites(trajectory.positions_km(time_s), orbit,
                                     gateways, min_elevation_deg)
        for index, gateway in enumerate(gateways):
            if serving[index] >= 0:
                accessible.add(gateway.gateway_id)
        time_s += step
    return accessible


def serving_satellites(positions_km, orbit, gateways, min_elevation_deg):
    """Return int array [G] with the best visible satellite per gateway, or -1.

    Elevation is the angle between the local zenith (the gateway's unit vector)
    and the direction to the satellite. The best satellite maximizes elevation
    among those at or above `min_elevation_deg`.
    """
    if not gateways:
        return np.empty(0, dtype=np.int64)
    if not 0.0 <= min_elevation_deg <= 90.0:
        raise ValueError("gateway_min_elevation_deg must be in [0,90]")
    xyz = np.asarray(positions_km, dtype=np.float64)
    if xyz.shape != (orbit.n, 3):
        raise ValueError("positions must have shape [N,3]")
    up = np.stack([gateway.unit for gateway in gateways])  # [G,3]
    surface = up * orbit.earth_radius_km                   # [G,3]
    relative = xyz[None, :, :] - surface[:, None, :]       # [G,N,3]
    distance = np.linalg.norm(relative, axis=2)
    if np.any(distance == 0.0):
        raise ValueError("satellite exactly at a gateway position")
    sine = np.sum(relative * up[:, None, :], axis=2) / distance
    elevation = np.arcsin(np.clip(sine, -1.0, 1.0))
    visible = elevation >= math.radians(min_elevation_deg)
    score = np.where(visible, elevation, -np.inf)
    best = np.argmax(score, axis=1).astype(np.int64)
    best[~visible.any(axis=1)] = -1
    return best


def gateway_edges(positions_km, orbit, gateways, min_elevation_deg):
    """Return (visible [G,N] bool, distance_km [G,N]) for every gateway-satellite pair.

    A pair is visible when its elevation is at or above min_elevation_deg. The
    graph builder turns these pairs into undirected gateway-satellite edges.
    """
    if not gateways:
        return np.empty((0, orbit.n), dtype=bool), np.empty((0, orbit.n))
    if not 0.0 <= min_elevation_deg <= 90.0:
        raise ValueError("gateway_min_elevation_deg must be in [0,90]")
    xyz = np.asarray(positions_km, dtype=np.float64)
    if xyz.shape != (orbit.n, 3):
        raise ValueError("positions must have shape [N,3]")
    up = np.stack([gateway.unit for gateway in gateways])
    surface = up * orbit.earth_radius_km
    relative = xyz[None, :, :] - surface[:, None, :]
    distance = np.linalg.norm(relative, axis=2)
    if np.any(distance == 0.0):
        raise ValueError("satellite exactly at a gateway position")
    sine = np.sum(relative * up[:, None, :], axis=2) / distance
    elevation = np.arcsin(np.clip(sine, -1.0, 1.0))
    return elevation >= math.radians(min_elevation_deg), distance


def gateway_distances(gateways):
    """Symmetric [G,G] Euclidean distances between ground gateways (km)."""
    if not gateways:
        return np.empty((0, 0))
    points = np.stack([gateway.position_km for gateway in gateways])
    delta = points[:, None, :] - points[None, :, :]
    return np.linalg.norm(delta, axis=2)

