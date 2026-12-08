"""复检任务、当轮现场读数与独立签结。"""

from decimal import Decimal

from .contracts import (
    Interval, RuleError, conflict, decimal, decode, encode, exact_fields, integer, key,
    label, missing, number_text, required_choice, timestamp,
)
from .storage import anchor, get_row


MAX_CHECKS_PER_ROUND = 250
MAX_REVISIONS = 1_000_000
METHODS = {"dial-gauge", "optical-level", "strain-reference"}


def load_task(db, identifier):
    row = get_row(db, "work", identifier)
    if row is None:
        missing("复检任务", identifier)
    return row


def as_task(row):
    return dict(row) | {"closure": decode(row["closure"]) if row["closure"] else None}


def optimistic(row, expected, at):
    if row["revision"] != expected:
        conflict("stale-task", "复检任务已更新，请按最新版本办理")
    if at < row["updated"]:
        conflict("earlier-action", "操作时刻早于本任务的上一条操作")


def all_checks(db, task):
    return db.execute(
        "SELECT * FROM checks WHERE task=? ORDER BY round,at,id", (task,),
    ).fetchall()


def check_interval(record):
    return Interval(Decimal(record["lower"]), Decimal(record["upper"]))


def closure_evidence(checks, body, owner, reviewer):
    points = {point["point"]: point for point in body["points"]}
    selected = {}
    blocked = {}
    for target in body["targets"]:
        point = points[target]
        allowed = check_interval(point["bounds"])
        rows = [row for row in checks if row["point"] == target]
        owned = [row for row in rows if row["tech"] == owner]
        independent = [row for row in rows if row["tech"] == reviewer]
        if not owned or not independent:
            blocked[target] = "need-two-technicians"
            continue
        first, second = owned[-1], independent[-1]
        if first["at"] >= second["at"]:
            blocked[target] = "verification-order"
            continue
        if first["method"] == second["method"]:
            blocked[target] = "need-different-methods"
            continue
        left, right = check_interval(first), check_interval(second)
        if any(item.relative_to(allowed) != "within" for item in (left, right)):
            blocked[target] = "outside-normal-band"
            continue
        if max(left.low, right.low) > min(left.high, right.high):
            blocked[target] = "methods-disagree"
            continue
        selected[target] = [first["id"], second["id"]]
    return selected, blocked


class Fieldwork:
    def __init__(self, store):
        self.store = store

    def open(self, payload):
        exact_fields(payload, {"id", "review", "at", "due"})
        identifier = key(payload["id"], "任务号")
        review_id = key(payload["review"], "判读号")
        at = timestamp(payload["at"])
        due = timestamp(payload["due"], "期限")
        with self.store.transaction(write=True) as db:
            review = get_row(db, "reviews", review_id)
            if review is None:
                missing("判读", review_id)
            if review["state"] == "routine":
                conflict("routine-review", "常态观察不签发现场复检任务")
            if not decode(review["body"])["targets"]:
                conflict("no-targets", "尚无可供现场复检的已登记测点")
            if not review["created"] <= at < due:
                conflict("work-order", "复检签发时刻或期限与判读冲突")
            existing = get_row(db, "work", identifier)
            if existing is not None:
                if (existing["review"], existing["created"], existing["initial_due"]) == (review_id, at, due):
                    return as_task(existing)
                conflict("work-conflict", "任务号已用于另一次签发")
            if db.execute("SELECT 1 FROM work WHERE review=?", (review_id,)).fetchone():
                conflict("review-assigned", "判读已有现场任务")
            db.execute(
                "INSERT INTO work(id,review,state,due,initial_due,created,updated,revision,round) "
                "VALUES(?,?,'open',?,?,?,?,0,0)", (identifier, review_id, due, due, at, at),
            )
            anchor(db, at, "work", identifier, "opened", {"review": review_id, "due": due})
            return as_task(load_task(db, identifier))

    def change(self, identifier, payload):
        identifier = key(identifier, "任务号")
        exact_fields(payload, {"action", "actor", "revision", "at", "note"}, {"due"})
        action = required_choice(payload["action"], {"claim", "release", "renew", "close"}, "办理动作")
        actor = key(payload["actor"], "人员编号")
        expected = integer(payload["revision"], "任务版本", 0, MAX_REVISIONS - 1)
        at = timestamp(payload["at"])
        note = label(payload["note"], "办理说明")
        if ("due" in payload) != (action == "renew"):
            raise RuleError("invalid-due", "仅延期办理需要填写新期限")
        with self.store.transaction(write=True) as db:
            row = load_task(db, identifier)
            optimistic(row, expected, at)
            if row["state"] == "closed":
                conflict("task-closed", "任务已由独立复验人签结")
            fields = {}
            detail = {"actor": actor, "note": note, "revision": expected + 1}
            if action == "claim":
                if row["state"] != "open" or at >= row["due"]:
                    conflict("not-claimable", "仅在期限内领取待办任务")
                fields.update(state="claimed", owner=actor, round=row["round"] + 1)
            elif action == "release":
                if row["owner"] != actor:
                    conflict("not-owner", "仅领取人可以退回任务")
                fields.update(state="open", owner=None)
            elif action == "renew":
                due = timestamp(payload["due"], "新期限")
                if due <= max(at, row["due"]):
                    conflict("invalid-extension", "新期限须晚于旧期限和办理时刻")
                if row["state"] == "claimed" and row["owner"] != actor:
                    conflict("not-owner", "已领取任务仅由领取人办理延期")
                fields["due"] = due
                detail["due"] = due
            else:
                self._close(db, row, actor, at, fields, detail)
            fields.update(updated=at, revision=expected + 1)
            values = ",".join(f"{field}=?" for field in fields)
            db.execute(f"UPDATE work SET {values} WHERE id=?", (*fields.values(), identifier))
            anchor(db, at, "work", identifier, action, detail)
            return as_task(load_task(db, identifier))

    def _close(self, db, row, actor, at, fields, detail):
        if row["state"] != "claimed" or actor == row["owner"]:
            conflict("independent-verifier", "签结须由当前领取人以外的复验人办理")
        if at >= row["due"]:
            conflict("task-overdue", "已到期限，请延期后办理签结")
        review = get_row(db, "reviews", row["review"])
        body = decode(review["body"])
        checks = [item for item in all_checks(db, row["id"]) if item["round"] == row["round"]]
        selected, blocked = closure_evidence(checks, body, row["owner"], actor)
        if blocked:
            explanation = ", ".join(f"{point}={reason}" for point, reason in sorted(blocked.items()))
            conflict("insufficient-checks", f"尚不能签结。{explanation}")
        fields.update(state="closed", closed_by=actor, closure=encode(selected))
        detail["checks"] = selected

    def check(self, identifier, payload):
        identifier = key(identifier, "任务号")
        exact_fields(payload, {"id", "point", "at", "value", "error", "tech", "method", "note", "revision"})
        check_id = key(payload["id"], "复测编号")
        point_id = key(payload["point"], "测点号")
        tech = key(payload["tech"], "复测人员")
        at = timestamp(payload["at"], "量测时刻")
        midpoint = decimal(payload["value"], "复测读数")
        error = decimal(payload["error"], "复测不确定量")
        interval = Interval.center(midpoint, error)
        method = required_choice(payload["method"], METHODS, "复测方法")
        note = label(payload["note"], "读数来由")
        expected = integer(payload["revision"], "任务版本", 0, MAX_REVISIONS - 1)
        data = {"id": check_id, "task": identifier, "point": point_id, "at": at,
                "lower": number_text(interval.low), "upper": number_text(interval.high),
                "tech": tech, "method": method, "note": note}
        with self.store.transaction(write=True) as db:
            row = load_task(db, identifier)
            previous = get_row(db, "checks", check_id)
            if previous is not None:
                if all(previous[field] == value for field, value in data.items()):
                    return dict(previous)
                conflict("check-conflict", "复测编号已对应另一条现场读数")
            optimistic(row, expected, at)
            if row["state"] != "claimed" or at >= row["due"]:
                conflict("not-measurable", "仅在已领取任务的有效期内追加复测")
            review = get_row(db, "reviews", row["review"])
            body = decode(review["body"])
            if point_id not in body["targets"]:
                conflict("outside-task", "该测点未列入冻结的现场复检范围")
            point = next(item for item in body["points"] if item["point"] == point_id)
            if error > Decimal(point["bounds"]["max_error"]):
                raise RuleError("imprecise-check", "复测不确定量超出此测点要求")
            if db.execute(
                "SELECT 1 FROM checks WHERE task=? AND point=? AND at=?", (identifier, point_id, at),
            ).fetchone():
                conflict("check-slot-used", "该时刻在此测点已存另一条现场读数")
            total = db.execute(
                "SELECT COUNT(*) FROM checks WHERE task=? AND round=?", (identifier, row["round"]),
            ).fetchone()[0]
            if total >= MAX_CHECKS_PER_ROUND:
                conflict("too-many-checks", "本轮复测记录已满，请退回后开启新一轮")
            record = data | {"round": row["round"]}
            db.execute(
                "INSERT INTO checks(id,task,point,at,lower,upper,tech,method,note,round) VALUES(?,?,?,?,?,?,?,?,?,?)",
                tuple(record.values()),
            )
            db.execute("UPDATE work SET updated=?, revision=revision+1 WHERE id=?", (at, identifier))
            anchor(db, at, "work", identifier, "check-recorded", {
                "check": check_id, "point": point_id, "round": row["round"], "revision": expected + 1,
            })
            return record

    def detail(self, identifier):
        identifier = key(identifier, "任务号")
        with self.store.transaction() as db:
            row = load_task(db, identifier)
            return as_task(row) | {"checks": [dict(item) for item in all_checks(db, identifier)]}
