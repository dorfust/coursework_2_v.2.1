"""Diagnostic router: neighbour score = earliest ARRIVAL TICK at the destination through that neighbour.

It answers one question: how much would knowledge of the future topology add to a router that already
knows exact hop distances? The score of a neighbour v of the packet's node u is
    t + service_ticks(u, v)  (the hop u -> v must start now, so the edge has to exist now)
    followed by ContactPlan.earliest_hop(v, destination, that tick)  (time-dependent Dijkstra, as CGR).
Busy nodes and queues are not part of the score, as in CGR. Waiting rule (same idea as GLR h5a): the best
neighbour among ALL adjacent ones is awaited for up to `wait_ticks`; after that the best PERMITTED one is used.
wait_ticks = 0 means: always use the best permitted neighbour immediately.
"""
import math
import numpy as np
from ssn_hops.policies import Decision
from ssn_hops.sim_config import service_ticks


class TimeOracle:
    name = "GLR"  # reported under the GLR name only inside this diagnostic

    def __init__(self, plan, wait_ticks=0):
        self.plan = plan
        self.wait_ticks = wait_ticks
        self._tick = None
        self._memo = {}
        self.plan_queries = 0

    def _score(self, packet, context, v):
        cfg = context.cfg
        u, dst = packet.location, packet.destination
        arrival = context.tick + service_ticks(packet.size_bytes, cfg.rate_bytes_s,
                                               float(context.ranges_km[u, v]), cfg.light_speed_km_s, cfg.tick_s)
        if v == dst:
            return arrival
        key = (v, dst, arrival, packet.expiry_tick)
        if key not in self._memo:
            self.plan_queries += 1
            route = self.plan.earliest_hop(v, dst, arrival, packet.expiry_tick, packet.size_bytes, cfg)
            self._memo[key] = route.arrival_tick if route is not None else math.inf
        return self._memo[key]

    def choose(self, packet, context):
        if context.tick != self._tick:
            self._tick, self._memo = context.tick, {}
        n = context.cfg.orbit.n
        adjacent = [int(v) for v in np.flatnonzero(context.adjacency[packet.location])
                    if v < n or v == packet.destination]
        if not adjacent:
            return None
        scores = {v: self._score(packet, context, v) for v in adjacent}
        best = min(adjacent, key=lambda v: (scores[v], v))
        if scores[best] == math.inf:
            return None
        permitted = [v for v in context.permitted_neighbors if v in scores and scores[v] < math.inf]
        if best in permitted:
            return Decision(best, context.tick)
        if context.tick - packet.queued_tick < self.wait_ticks or not permitted:
            return None
        return Decision(min(permitted, key=lambda v: (scores[v], v)), context.tick)

    def stats(self):
        return {"plan_queries": self.plan_queries}
