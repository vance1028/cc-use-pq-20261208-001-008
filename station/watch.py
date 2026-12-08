"""交班前查看现场缺口、接装健康和待收件。"""

from collections import Counter

from .contracts import decode, key, missing, timestamp
from .storage import get_row


def point_readiness(db, zone, point, as_of):
    binding = db.execute(
        "SELECT * FROM bindings WHERE point=? AND start<=? AND (end IS NULL OR end>?) "
        "ORDER BY start DESC LIMIT 1", (point["id"], as_of, as_of),
    ).fetchone()
    item = {
        "point": point["id"], "unit": point["unit"], "binding": None, "device": None,
        "channel": None, "calibration": None, "latest": None, "last_usable": None,
    }
    if binding is None:
        return item | {"readiness": "uninstalled"}
    item.update(binding=binding["id"], device=binding["device"], channel=binding["channel"])
    calibration = db.execute(
        "SELECT id, valid_from FROM calibration WHERE binding=? AND valid_from<=? "
        "ORDER BY valid_from DESC LIMIT 1", (binding["id"], as_of),
    ).fetchone()
    if calibration is None:
        return item | {"readiness": "uncalibrated"}
    item["calibration"] = calibration["id"]
    latest = db.execute(
        "SELECT id, event_time, error_ms, status FROM samples WHERE binding=? AND calibration=? "
        "AND arrived<=? AND event_time+error_ms<=? ORDER BY event_time DESC,id DESC LIMIT 1",
        (binding["id"], calibration["id"], as_of, as_of),
    ).fetchone()
    if latest is None:
        return item | {"readiness": "awaiting-sample"}
    item["latest"] = dict(latest)
    usable = db.execute(
        "SELECT id,event_time,error_ms FROM samples WHERE binding=? AND calibration=? AND status='usable' "
        "AND arrived<=? AND event_time+error_ms<=? ORDER BY event_time DESC,id DESC LIMIT 1",
        (binding["id"], calibration["id"], as_of, as_of),
    ).fetchone()
    if usable is not None:
        item["last_usable"] = dict(usable)
    if latest["status"] != "usable":
        status = "instrument-evidence-gap"
    elif as_of - (latest["event_time"] - latest["error_ms"]) > zone["max_gap_ms"]:
        status = "stale"
    else:
        status = "observing"
    return item | {"readiness": status}


class Watch:
    def __init__(self, store):
        self.store = store

    def readiness(self, zone_id, as_of, after, limit):
        zone_id = key(zone_id, "楼区号")
        as_of = timestamp(as_of, "查看时刻")
        with self.store.transaction() as db:
            zone = get_row(db, "zones", zone_id)
            if zone is None or zone["created"] > as_of:
                missing("当时楼区", zone_id)
            rows = db.execute(
                "SELECT * FROM points WHERE zone=? AND created<=? AND id>? ORDER BY id LIMIT ?",
                (zone_id, as_of, after, limit + 1),
            ).fetchall()
            result = [point_readiness(db, zone, point, as_of) for point in rows[:limit]]
        return {
            "zone": zone_id, "building": zone["building"], "as_of": as_of, "points": result,
            "cursor": rows[limit - 1]["id"] if len(rows) > limit else None,
        }

    def handover(self, zone_id, now, after, limit):
        """实时交班看板。now 仅用于期限计算，办理状态取当前事务快照。"""
        zone_id = key(zone_id, "楼区号")
        now = timestamp(now, "交班时刻")
        with self.store.transaction() as db:
            zone = get_row(db, "zones", zone_id)
            if zone is None:
                missing("楼区", zone_id)
            statements = db.execute(
                "SELECT r.id, r.state, r.created, r.body, w.id task, w.state work_state, "
                "w.due, w.owner, w.revision, COUNT(p.id) reports, COUNT(p.received) received "
                "FROM reviews r LEFT JOIN work w ON w.review=r.id "
                "LEFT JOIN reports p ON p.review=r.id WHERE r.zone=? AND r.id>? "
                "GROUP BY r.id ORDER BY r.id LIMIT ?", (zone_id, after, limit + 1),
            ).fetchall()
        entries = []
        for row in statements[:limit]:
            pending = row["reports"] - row["received"]
            due = row["due"]
            if row["work_state"] in {"open", "claimed"}:
                stage = "overdue" if now >= due else row["work_state"]
            elif row["state"] != "routine" and row["task"] is None:
                stage = "unassigned" if decode(row["body"])["targets"] else "unmapped"
            elif not row["reports"]:
                stage = "ready-to-issue"
            else:
                stage = "awaiting-receipt" if pending else "handed-over"
            entries.append({
                "review": row["id"], "assessment": row["state"], "stage": stage,
                "task": row["task"], "owner": row["owner"], "due": due, "revision": row["revision"],
                "awaiting_receipt": pending,
            })
        return {
            "zone": zone_id, "building": zone["building"], "now": now, "entries": entries,
            "counts_on_page": dict(Counter(item["stage"] for item in entries)),
            "cursor": statements[limit - 1]["id"] if len(statements) > limit else None,
        }
