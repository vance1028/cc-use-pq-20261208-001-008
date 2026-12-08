"""按观察窗口和收件截止点冻结楼区判读。"""

from collections import Counter, defaultdict
from decimal import Decimal

from .contracts import Interval, conflict, decode, encode, exact_fields, key, missing, ordered, timestamp
from .storage import anchor, get_row


MAX_WINDOW_SAMPLES = 12000


def join_segments(segments):
    """合并同一测点同一判读的重合证据，避免扫线时重复认领。"""
    combined = []
    for start, end in sorted(segments):
        if start >= end:
            continue
        if combined and start <= combined[-1][1]:
            combined[-1][1] = max(end, combined[-1][1])
        else:
            combined.append([start, end])
    return combined


def evidence_runs(samples, point, zone, start, end):
    bounds = Interval(Decimal(point["lower"]), Decimal(point["upper"]))
    segments = defaultdict(list)
    facts = []
    previous = None
    for item in samples:
        earliest = item["event_time"] - item["error_ms"]
        latest = item["event_time"] + item["error_ms"]
        state = item["status"]
        if earliest < start or latest >= end:
            relation = "window-edge"
        elif state != "usable":
            relation = state
        else:
            relation = Interval(Decimal(item["low"]), Decimal(item["high"])).relative_to(bounds)
        facts.append({
            "id": item["id"], "earliest": earliest, "latest": latest, "arrived": item["arrived"],
            "binding": item["binding"], "calibration": item["calibration"],
            "device": item["device"], "boot": item["boot"], "lower": item["low"], "upper": item["high"],
            "relation": relation,
        })
        if relation not in {"within", "below", "above"}:
            previous = None
            continue
        identity = (item["device"], item["boot"], item["binding"], item["calibration"], relation)
        if previous is not None:
            first_earliest, first_latest, last_identity = previous
            if identity == last_identity and latest - first_earliest <= zone["max_gap_ms"]:
                segments[relation].append((first_latest, earliest))
        previous = (earliest, latest, identity)
    return facts, {state: join_segments(parts) for state, parts in sorted(segments.items())}


def coverage(points, start, end):
    """同一时刻按不同物理测点计证；覆盖端点用半开时间区间。"""
    changes = defaultdict(list)
    changes[start]
    changes[end]
    for point in points:
        for state, runs in point["runs"].items():
            for first, stop in runs:
                changes[first].append((state, point["point"], True))
                changes[stop].append((state, point["point"], False))
    active = defaultdict(set)
    slices = []
    instants = sorted(changes)
    for left, right in zip(instants, instants[1:]):
        for state, point, present in changes[left]:
            if present:
                active[state].add(point)
            else:
                active[state].discard(point)
        trace = {mode: sorted(active[mode]) for mode in ("within", "below", "above")}
        if slices and slices[-1]["points"] == trace:
            slices[-1]["end"] = right
        else:
            slices.append({"start": left, "end": right, "points": trace})
    return slices


def evaluate(points, slices, minimum, gap_tolerance):
    corroborated = set()
    unverified = set()
    deficient = []
    for window in slices:
        states = window["points"]
        for sign in ("below", "above"):
            if len(states[sign]) >= minimum:
                corroborated.update(states[sign])
        if len(states["within"]) < minimum:
            deficient.append((window["start"], window["end"]))
    deficient = join_segments(deficient)
    requires_coverage = any(stop - first > gap_tolerance for first, stop in deficient)
    unknown = set()
    for point in points:
        if not point["facts"]:
            unknown.add(point["point"])
        for fact in point["facts"]:
            if fact["relation"] in {"below", "above", "overlap"}:
                unverified.add(point["point"])
            elif fact["relation"] != "within":
                unknown.add(point["point"])
    if corroborated:
        state = "corroborated"
        targets = sorted(corroborated | unverified)
    elif unverified or requires_coverage or not points:
        state = "verify"
        sparse = {p["point"] for p in points if not p["runs"].get("within")}
        targets = sorted(unverified | unknown | sparse) if requires_coverage else sorted(unverified)
        if not targets:
            targets = sorted(p["point"] for p in points)
    else:
        state = "routine"
        targets = []
    return state, targets, deficient


def review_body(db, zone, start, end, cutoff):
    records = db.execute(
        "SELECT * FROM points WHERE zone=? AND created<? ORDER BY id", (zone["id"], end),
    ).fetchall()
    samples = db.execute(
        "SELECT s.* FROM samples s JOIN points p ON p.id=s.point "
        "WHERE p.zone=? AND s.event_time>=? AND s.event_time<? AND s.arrived<=? "
        "ORDER BY s.point,s.event_time,s.id LIMIT ?",
        (zone["id"], start, end, cutoff, MAX_WINDOW_SAMPLES + 1),
    ).fetchall()
    if len(samples) > MAX_WINDOW_SAMPLES:
        conflict("window-dense", "当前窗口来件太密，请用更短的观察窗口")
    by_point = defaultdict(list)
    for sample in samples:
        by_point[sample["point"]].append(sample)
    points = []
    reasons = Counter()
    for point in records:
        facts, runs = evidence_runs(by_point[point["id"]], point, zone, start, end)
        points.append({
            "point": point["id"], "name": point["name"], "unit": point["unit"],
            "bounds": {"lower": point["lower"], "upper": point["upper"], "max_error": point["max_error"]},
            "facts": facts, "runs": runs,
        })
        reasons.update(item["relation"] for item in facts)
    slices = coverage(points, start, end)
    # 整窗没有共同证据时始终需人工核验，哪怕窗口很短。
    quorum_seen = any(len(item["points"]["within"]) >= zone["min_points"] for item in slices)
    grace = zone["max_gap_ms"] if quorum_seen else 0
    state, targets, gaps = evaluate(points, slices, zone["min_points"], grace)
    return state, {
        "building": zone["building"], "zone_name": zone["name"], "minimum_points": zone["min_points"],
        "gap_tolerance_ms": zone["max_gap_ms"], "points": points, "coverage": slices,
        "coverage_gaps": gaps, "targets": targets, "evidence_counts": dict(reasons),
    }


def as_review(row):
    return dict(row) | {"body": decode(row["body"])}


class Assessment:
    def __init__(self, store):
        self.store = store

    def freeze(self, payload):
        exact_fields(payload, {"id", "zone", "start", "end", "cutoff", "at"})
        identifier = key(payload["id"], "判读号")
        zone_id = key(payload["zone"], "楼区号")
        start = timestamp(payload["start"], "窗口起点")
        end = timestamp(payload["end"], "窗口终点")
        cutoff = timestamp(payload["cutoff"], "收件截止")
        created = timestamp(payload["at"], "判读时刻")
        ordered(start, end)
        if not end <= cutoff <= created:
            conflict("observation-order", "判读时刻、收件截止和窗口终点的顺序冲突")
        coordinates = {"id": identifier, "zone": zone_id, "start": start, "end": end,
                       "cutoff": cutoff, "created": created}
        with self.store.transaction(write=True) as db:
            previous = get_row(db, "reviews", identifier)
            if previous is not None:
                if all(previous[field] == value for field, value in coordinates.items()):
                    return as_review(previous)
                conflict("review-conflict", "该判读号已冻结在不同窗口或截止点")
            zone = get_row(db, "zones", zone_id)
            if zone is None:
                missing("楼区", zone_id)
            if start < zone["created"]:
                conflict("observation-before-zone", "窗口早于楼区登记")
            state, body = review_body(db, zone, start, end, cutoff)
            record = coordinates | {"state": state, "body": body}
            db.execute(
                "INSERT INTO reviews(id,zone,start,end,cutoff,created,state,body) VALUES(?,?,?,?,?,?,?,?)",
                (*coordinates.values(), state, encode(body)),
            )
            anchor(db, created, "review", identifier, "frozen", {
                "zone": zone_id, "state": state, "cutoff": cutoff, "targets": body["targets"],
            })
        return record

    def detail(self, identifier):
        identifier = key(identifier, "判读号")
        with self.store.transaction() as db:
            row = get_row(db, "reviews", identifier)
            if row is None:
                missing("判读", identifier)
            return as_review(row)
