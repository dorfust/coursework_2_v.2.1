"""Predetermined traffic and stateless, edge/tick-keyed transfer-abort trials."""
from dataclasses import asdict, dataclass
from fractions import Fraction
import hashlib
import random
from .config import content_hash, integer
from .gateways import accessible_gateway_ids, make_gateways, serving_satellites
from .geometry import make_trajectory
from .sim_config import ticks


# created_tick counts ticks of cfg.tick_s seconds; size_bytes is in bytes. validate() requires
# non-negative integer ids and ticks, distinct endpoints below cfg.orbit.n, created_tick below
# ticks(cfg.traffic_end_s, cfg.tick_s) and size_bytes equal to cfg.packet_bytes. In gateway mode
# source_gateway/destination_gateway identify the ground endpoints; source/destination are the
# satellites that served those gateways at packet creation.
@dataclass(frozen=True)
class TrafficRecord:
    packet_id: int
    created_tick: int
    source: int
    destination: int
    size_bytes: int
    source_gateway: int | None = None
    destination_gateway: int | None = None

    def validate(self, cfg):
        for key in ("packet_id", "created_tick", "source", "destination"):
            integer(getattr(self, key), key, 0)
        integer(self.size_bytes, "size_bytes")
        if self.created_tick >= ticks(cfg.traffic_end_s, cfg.tick_s):
            raise ValueError("traffic time must lie in [0, traffic_end_s)")
        if self.size_bytes != cfg.packet_bytes:
            raise ValueError("trace packet size differs from configured size")
        if cfg.traffic_mode == "gateway":
            if self.source_gateway is None or self.destination_gateway is None:
                raise ValueError("gateway traffic requires source/destination gateway IDs")
            integer(self.source_gateway, "source_gateway", 0)
            integer(self.destination_gateway, "destination_gateway", 0)
            if max(self.source_gateway, self.destination_gateway) >= cfg.gateway_count:
                raise ValueError("gateway IDs must be in [0, gateway_count)")
            if self.source_gateway == self.destination_gateway:
                raise ValueError("source and destination gateways must differ")
            if self.source != cfg.orbit.n + self.source_gateway:
                raise ValueError("packet source is not the source gateway node")
            if self.destination != cfg.orbit.n + self.destination_gateway:
                raise ValueError("packet destination is not the destination gateway node")
        else:
            if self.source_gateway is not None or self.destination_gateway is not None:
                raise ValueError("satellite traffic must not carry gateway IDs")
            if max(self.source, self.destination) >= cfg.orbit.n:
                raise ValueError("traffic endpoints must be satellite IDs in [0,N)")
        if self.source == self.destination:
            raise ValueError("traffic endpoints must be distinct")


def make_trace(cfg):
    """Build the packet list: one packet per arrival tick 0, step, 2*step, ... below stop.

    In the legacy "satellite" mode the source is drawn first, then the destination
    from the other n-1 satellites (the old draw order is unchanged).

    In the default "gateway" mode, at every packet tick the serving satellite of
    each gateway is checked (highest elevation at or above
    gateway_min_elevation_deg). A source gateway is drawn from the gateways that
    currently have a serving satellite, then a destination gateway from the other
    usable gateways. `source`/`destination` are gateway graph nodes
    N+gateway_id; `source_gateway`/`destination_gateway` are 0..G-1. If fewer
    than two usable gateways exist, that arrival is skipped. packet_id is the
    index among generated records.
    """
    cfg.validate()
    rng = random.Random(cfg.traffic_seed)
    stop = ticks(cfg.traffic_end_s, cfg.tick_s)
    step = ticks(cfg.arrival_interval_s, cfg.tick_s)
    if cfg.traffic_mode == "satellite":
        records = []
        for packet_id, tick in enumerate(range(0, stop, step)):
            source = rng.randrange(cfg.orbit.n)
            destination = rng.randrange(cfg.orbit.n - 1)
            if destination >= source:
                destination += 1
            records.append(TrafficRecord(packet_id, tick, source, destination,
                                         cfg.packet_bytes))
        return records

    gateways = make_gateways(cfg.gateway_count, cfg.orbit.earth_radius_km,
                             cfg.gateway_seed)
    trajectory = make_trajectory(cfg.orbit, cfg.phase_seed)
    active_ids = accessible_gateway_ids(gateways, cfg.orbit, trajectory,
                                        cfg.gateway_min_elevation_deg)
    if len(active_ids) < 2:
        raise ValueError("fewer than two gateways are accessible to the constellation")
    serving_cache = {}
    records = []
    for tick in range(0, stop, step):
        if tick not in serving_cache:
            positions = trajectory.positions_km(tick * cfg.tick_s)
            serving_cache[tick] = serving_satellites(
                positions, cfg.orbit, gateways, cfg.gateway_min_elevation_deg)
        serving = serving_cache[tick]
        available = [index for index, gateway in enumerate(gateways)
                     if gateway.gateway_id in active_ids and serving[index] >= 0]
        if len(available) < 2:
            continue
        source_index = rng.choice(available)
        source_gateway = gateways[source_index].gateway_id
        candidates = [index for index in available if index != source_index]
        if not candidates:
            continue
        destination_index = rng.choice(candidates)
        records.append(TrafficRecord(
            packet_id=len(records), created_tick=tick,
            source=cfg.orbit.n + source_gateway,
            destination=cfg.orbit.n + gateways[destination_index].gateway_id,
            size_bytes=cfg.packet_bytes,
            source_gateway=source_gateway,
            destination_gateway=gateways[destination_index].gateway_id,
        ))
    return records


# Returns a NEW list sorted by (created_tick, packet_id); the input list is not sorted in place.
# Checks that every item is a TrafficRecord, validates it and rejects a repeated packet_id.
def validate_records(records, cfg):
    ids = set()
    for record in records:
        if not isinstance(record, TrafficRecord):
            raise ValueError("trace must contain TrafficRecord values")
        record.validate(cfg)
        if record.packet_id in ids:
            raise ValueError("duplicate traffic ID")
        ids.add(record.packet_id)
    return sorted(records, key=lambda r: (r.created_tick, r.packet_id))


# Returns a dict with schema ("ssn-traffic-v1" for satellite mode, "ssn-traffic-v2" for
# gateway mode), trace_key, records (dicts, in the order given by validate_records) and sha256,
# the content_hash of the first three keys. Gateway fields are omitted in v1, so old satellite
# traces keep their canonical layout.
def trace_document(records, cfg):
    rows = []
    for record in validate_records(records, cfg):
        row = asdict(record)
        if cfg.traffic_mode == "satellite":
            row.pop("source_gateway")
            row.pop("destination_gateway")
        rows.append(row)
    schema = "ssn-traffic-v1" if cfg.traffic_mode == "satellite" else "ssn-traffic-v2"
    body = {"schema": schema, "trace_key": cfg.trace_key, "records": rows}
    return {**body, "sha256": content_hash(body)}


# Checks a loaded trace document without any file access; every failure is reported as
# ValueError (the TypeError from TrafficRecord(**row) is converted). The schema must match
# cfg.traffic_mode; a v1 document is accepted only in satellite mode. The last check compares
# trace_document(records, cfg) with the input, so the stored records must already be in
# canonical order and equal to their re-serialised form.
def read_trace(document, cfg):
    if not isinstance(document, dict) or set(document) != {"schema", "trace_key", "records", "sha256"}:
        raise ValueError("invalid traffic document fields")
    body = {key: document[key] for key in ("schema", "trace_key", "records")}
    expected_schema = ("ssn-traffic-v1" if cfg.traffic_mode == "satellite"
                       else "ssn-traffic-v2")
    if body["schema"] != expected_schema or body["trace_key"] != cfg.trace_key:
        raise ValueError("traffic schema/config key mismatch")
    if content_hash(body) != document["sha256"]:
        raise ValueError("traffic hash mismatch")
    if not isinstance(body["records"], list):
        raise ValueError("records must be a list")
    try:
        records = [TrafficRecord(**row) for row in body["records"]]
    except TypeError as exc:
        raise ValueError("invalid traffic record fields") from exc
    records = validate_records(records, cfg)
    if trace_document(records, cfg) != document:
        raise ValueError("traffic records must have canonical time/ID order")
    return records


def edge_tick_failure(seed, u, v, tick, probability):
    """Exact-p Bernoulli construction using rejection, not reciprocal quantization.

    SHA256 domain-separated blocks provide deterministic pseudo-random bits. p is
    interpreted as the exact rational represented by the supplied Python number.
    There is no mutable RNG consumption and no persistent edge outage state.
    """
    integer(seed, "failure seed", 0)
    integer(u, "u", 0)
    integer(v, "v", 0)
    integer(tick, "tick", 0)
    if u == v:
        raise ValueError("self-edge failure key")
    if isinstance(probability, bool) or not isinstance(probability, (int, float)) or not 0 <= probability <= 1:
        raise ValueError("probability must be in [0,1]")
    if probability == 0:
        return False
    if probability == 1:
        return True
    numerator, denominator = Fraction(probability).as_integer_ratio()
    width = (denominator - 1).bit_length()
    # The outcome depends only on seed, the unordered pair {u, v}, tick and probability. The
    # prefix text below is part of the key, so changing it changes every outcome. No state is
    # kept between calls.
    prefix = f"ssn-edge-tick-v1:{seed}:{min(u,v)}:{max(u,v)}:{tick}:".encode("ascii")
    # Wide denominators (e.g. subnormal floats) use more than one hash block.
    blocks = (width + 255) // 256
    # Rejection loop: a draw of width bits is accepted only if it is below denominator. When the
    # denominator is a power of two, width bits cover exactly denominator values, so every draw
    # is accepted.
    attempt = 0
    while True:
        raw = b"".join(hashlib.sha256(prefix + f"{attempt}:{block}".encode("ascii")).digest()
                       for block in range(blocks))
        value = int.from_bytes(raw, "big") & ((1 << width) - 1)
        if value < denominator:
            return value < numerator
        attempt += 1
