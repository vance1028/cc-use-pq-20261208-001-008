"""移交件只引用已冻结判读与实签复检，按目的地核验实收。"""

from hashlib import sha256
import hmac
import re

from .assessment import as_review
from .contracts import RuleError, conflict, decode, encode, exact_fields, key, missing, timestamp
from .fieldwork import all_checks
from .storage import anchor, get_row


DIGEST = re.compile(r"[a-f0-9]{64}")


def parse_digest(value):
    if not isinstance(value, str) or DIGEST.fullmatch(value) is None:
        raise RuleError("invalid-digest", "移交摘要须为小写十六进制 SHA-256")
    return value


def as_report(row):
    return dict(row) | {"body": decode(row["body"])}


def signed_fieldwork(db, review):
    task = db.execute("SELECT * FROM work WHERE review=?", (review["id"],)).fetchone()
    if task is None or task["state"] != "closed":
        conflict("fieldwork-pending", "需有已签结的现场复检才能发出此判读")
    closure = decode(task["closure"])
    referenced = {check for pair in closure.values() for check in pair}
    checks = [dict(item) for item in all_checks(db, task["id"]) if item["id"] in referenced]
    return {
        "task": task["id"], "round": task["round"], "owner": task["owner"],
        "verified_by": task["closed_by"], "closed_at": task["updated"], "closure": closure, "checks": checks,
    }


class Dispatch:
    def __init__(self, store):
        self.store = store

    def issue(self, payload):
        exact_fields(payload, {"id", "review", "destination", "at"})
        identifier = key(payload["id"], "移交件号")
        review_id = key(payload["review"], "判读号")
        destination = key(payload["destination"], "签收目的地")
        issued = timestamp(payload["at"], "发出时刻")
        with self.store.transaction(write=True) as db:
            existing = get_row(db, "reports", identifier)
            if existing is not None:
                if (existing["review"], existing["destination"], existing["issued"]) == (
                    review_id, destination, issued,
                ):
                    return as_report(existing)
                conflict("report-conflict", "移交件号已用于其他发出操作")
            review = get_row(db, "reviews", review_id)
            if review is None:
                missing("判读", review_id)
            if db.execute(
                "SELECT 1 FROM reports WHERE review=? AND destination=?", (review_id, destination),
            ).fetchone():
                conflict("already-issued", "本判读已向该目的地发出移交件")
            field = signed_fieldwork(db, review) if review["state"] != "routine" else None
            ready_at = field["closed_at"] if field else review["created"]
            if issued < ready_at:
                conflict("issue-before-ready", "发出时刻早于判读或现场复检签结")
            body = {
                "format": 1, "station_record": identifier, "destination": destination, "issued": issued,
                "review": as_review(review), "fieldwork": field,
            }
            packet = encode(body)
            digest = sha256(packet.encode("utf-8")).hexdigest()
            task_id = field["task"] if field else None
            db.execute(
                "INSERT INTO reports(id,review,task,destination,state,issued,digest,body) "
                "VALUES(?,?,?,?,'issued',?,?,?)",
                (identifier, review_id, task_id, destination, issued, digest, packet),
            )
            anchor(db, issued, "report", identifier, "issued", {"destination": destination, "digest": digest})
            return as_report(get_row(db, "reports", identifier))

    def acknowledge(self, identifier, payload):
        identifier = key(identifier, "移交件号")
        exact_fields(payload, {"destination", "digest", "receipt", "at"})
        destination = key(payload["destination"], "签收目的地")
        digest = parse_digest(payload["digest"])
        receipt = key(payload["receipt"], "实收凭据")
        at = timestamp(payload["at"], "实收时刻")
        with self.store.transaction(write=True) as db:
            row = get_row(db, "reports", identifier)
            if row is None:
                missing("移交件", identifier)
            if not (row["destination"] == destination and hmac.compare_digest(row["digest"], digest)):
                conflict("scope-mismatch", "实收目的地或移交件摘要与发出时的范围不同")
            if row["receipt"] is not None:
                if (row["receipt"], row["received"]) == (receipt, at):
                    return as_report(row)
                conflict("receipt-conflict", "该件已有不同的实收记录")
            if at < row["issued"]:
                conflict("receipt-before-issue", "实收时刻早于发出时刻")
            if db.execute("SELECT 1 FROM reports WHERE receipt=?", (receipt,)).fetchone():
                conflict("receipt-in-use", "实收编号已经对应另一件移交件")
            db.execute(
                "UPDATE reports SET state='received',received=?,receipt=? WHERE id=?", (at, receipt, identifier),
            )
            anchor(db, at, "report", identifier, "received", {"receipt": receipt, "destination": destination})
            return as_report(get_row(db, "reports", identifier))

    def detail(self, identifier):
        identifier = key(identifier, "移交件号")
        with self.store.transaction() as db:
            row = get_row(db, "reports", identifier)
            if row is None:
                missing("移交件", identifier)
            return as_report(row)

    def outbox(self, destination, after, limit, pending):
        destination = key(destination, "签收目的地")
        with self.store.transaction() as db:
            rows = db.execute(
                "SELECT id, review, state, issued, digest, received, receipt FROM reports "
                "WHERE destination=? AND id>? AND (?=0 OR received IS NULL) ORDER BY id LIMIT ?",
                (destination, after, int(pending), limit + 1),
            ).fetchall()
        return {
            "entries": [dict(row) for row in rows[:limit]],
            "cursor": rows[limit - 1]["id"] if len(rows) > limit else None,
        }
