"""楼区、测点、探头实装与校准履历。"""

from .contracts import (Interval, RuleError, conflict, decimal, exact_fields, integer,
                        key, label, missing, number_text, required_choice, timestamp)
from .storage import anchor, get_row


class Registry:
    def __init__(self, store):
        self.store = store

    def add_zone(self, payload):
        exact_fields(payload, {"id", "building", "name", "min_points", "max_gap_ms", "at"})
        identifier = key(payload["id"], "楼区号")
        at = timestamp(payload["at"])
        record = {
            "id": identifier,
            "building": key(payload["building"], "建筑编码"),
            "name": label(payload["name"], "楼区名"),
            "min_points": integer(payload["min_points"], "最少独立证据数", 1, 20),
            "max_gap_ms": integer(payload["max_gap_ms"], "最大证据间隔", 1, 3_600_000),
            "created": at,
        }
        with self.store.transaction(write=True) as db:
            if get_row(db, "zones", identifier):
                conflict("zone-exists", "该楼区已登记")
            db.execute(
                "INSERT INTO zones(id,building,name,min_points,max_gap_ms,created) VALUES(?,?,?,?,?,?)",
                tuple(record.values()),
            )
            anchor(db, at, "zone", identifier, "registered", record)
        return record

    def add_point(self, payload):
        exact_fields(payload, {"id", "zone", "name", "unit", "lower", "upper", "max_error", "at"})
        identifier = key(payload["id"], "测点号")
        zone = key(payload["zone"], "楼区号")
        at = timestamp(payload["at"])
        bounds = Interval(decimal(payload["lower"], "正常下界"), decimal(payload["upper"], "正常上界"))
        max_error = decimal(payload["max_error"], "允许不确定量")
        if max_error <= 0 or bounds.low == bounds.high:
            raise RuleError("invalid-band", "允许不确定量和正常带宽须为正")
        record = {
            "id": identifier,
            "zone": zone,
            "name": label(payload["name"], "测点名"),
            "unit": required_choice(payload["unit"], {"mm", "urad", "ue"}, "测量单位"),
            "lower": number_text(bounds.low),
            "upper": number_text(bounds.high),
            "max_error": number_text(max_error),
            "created": at,
        }
        with self.store.transaction(write=True) as db:
            parent = get_row(db, "zones", zone)
            if parent is None:
                missing("楼区", zone)
            if at < parent["created"]:
                raise RuleError("before-zone", "测点登记早于楼区")
            frozen = db.execute("SELECT MAX(end) FROM reviews WHERE zone=?", (zone,)).fetchone()[0]
            if frozen is not None and at < frozen:
                conflict("point-before-review", "新增测点不得插入已完成的巡视窗口")
            if get_row(db, "points", identifier):
                conflict("point-exists", "该测点已登记")
            db.execute(
                "INSERT INTO points(id,zone,name,unit,lower,upper,max_error,created) VALUES(?,?,?,?,?,?,?,?)",
                tuple(record.values()),
            )
            anchor(db, at, "point", identifier, "registered", record)
        return record

    def add_device(self, payload):
        exact_fields(payload, {"id", "protocol", "tick_ms", "max_drift_ppm", "max_age_ms", "at"})
        identifier = key(payload["id"], "设备号")
        at = timestamp(payload["at"])
        record = {
            "id": identifier,
            "protocol": required_choice(payload["protocol"], {"binary", "object"}, "接入协议"),
            "tick_ms": integer(payload["tick_ms"], "设备时钟步长", 1, 1000),
            "max_drift_ppm": integer(payload["max_drift_ppm"], "最大时钟漂移", 0, 20_000),
            "max_age_ms": integer(payload["max_age_ms"], "最大补传时延", 1, 604_800_000),
            "created": at,
        }
        with self.store.transaction(write=True) as db:
            if get_row(db, "devices", identifier):
                conflict("device-exists", "该设备已登记")
            db.execute(
                "INSERT INTO devices(id,protocol,tick_ms,max_drift_ppm,max_age_ms,created) VALUES(?,?,?,?,?,?)",
                tuple(record.values()),
            )
            anchor(db, at, "device", identifier, "registered", record)
        return record

    def install(self, point, payload):
        point = key(point, "测点号")
        exact_fields(payload, {"device", "channel", "start", "reason"})
        device = key(payload["device"], "设备号")
        channel = integer(payload["channel"], "通道", 0, 63)
        start = timestamp(payload["start"])
        reason = label(payload["reason"], "接装缘由")
        with self.store.transaction(write=True) as db:
            target = get_row(db, "points", point)
            hardware = get_row(db, "devices", device)
            if target is None:
                missing("测点", point)
            if hardware is None:
                missing("设备", device)
            if start < max(target["created"], hardware["created"]):
                raise RuleError("early-binding", "接装早于测点或设备登记")
            previous = db.execute(
                "SELECT * FROM bindings WHERE point=? ORDER BY start DESC LIMIT 1", (point,)
            ).fetchone()
            if previous is not None and start <= previous["start"]:
                conflict("binding-order", "接装记录需按实际开始时间追加")
            occupied = db.execute(
                "SELECT * FROM bindings WHERE device=? AND channel=? AND point<>? "
                "AND (end IS NULL OR end>?) ORDER BY start LIMIT 1",
                (device, channel, point, start),
            ).fetchone()
            if occupied is not None:
                conflict("channel-in-use", f"通道已经交给测点 {occupied['point']}")
            latest = db.execute(
                "SELECT MAX(event_time+error_ms) FROM samples WHERE point=? OR (device=? AND channel=?)",
                (point, device, channel),
            ).fetchone()[0]
            if latest is not None and start <= latest:
                conflict("binding-before-fact", "接装时间不得覆盖已经收存的观测")
            if previous is not None and previous["end"] is None:
                db.execute("UPDATE bindings SET end=? WHERE id=?", (start, previous["id"]))
                anchor(db, start, "point", point, "binding-ended", {"binding": previous["id"]})
            elif previous is not None and start < previous["end"]:
                conflict("binding-overlap", "新接装与已结束接装的区间重合")
            row = db.execute(
                "INSERT INTO bindings(point,device,channel,start,reason) VALUES(?,?,?,?,?)",
                (point, device, channel, start, reason),
            )
            result = {"id": row.lastrowid, "point": point, "device": device, "channel": channel,
                      "start": start, "end": None, "reason": reason}
            anchor(db, start, "point", point, "binding-started", result)
            return result

    def detach(self, point, payload):
        point = key(point, "测点号")
        exact_fields(payload, {"binding", "end", "reason"})
        binding = integer(payload["binding"], "接装编号", 1, 2**63 - 1)
        end = timestamp(payload["end"])
        reason = label(payload["reason"], "拆离缘由")
        with self.store.transaction(write=True) as db:
            row = db.execute("SELECT * FROM bindings WHERE id=? AND point=?", (binding, point)).fetchone()
            if not row:
                missing("接装", str(binding))
            if row["end"] is not None and row["end"] == end:
                return dict(row)
            if row["end"] is not None or end <= row["start"]:
                conflict("detach-order", "拆离与接装历程冲突")
            last = db.execute(
                "SELECT MAX(event_time+error_ms) FROM samples WHERE binding=?", (binding,)
            ).fetchone()[0]
            if last is not None and end <= last:
                conflict("detach-before-fact", "拆离时间覆盖已经收存的观测")
            db.execute("UPDATE bindings SET end=? WHERE id=?", (end, binding))
            anchor(db, end, "point", point, "detached", {"binding": binding, "reason": reason})
            return dict(row) | {"end": end}

    def calibrate(self, binding, payload):
        binding = integer(binding, "接装编号", 1, 2**63 - 1)
        exact_fields(payload, {"valid_from", "scale", "offset", "uncertainty", "raw_low", "raw_high", "reference"})
        at = timestamp(payload["valid_from"])
        scale = decimal(payload["scale"], "倍率")
        offset = decimal(payload["offset"], "零偏")
        uncertainty = decimal(payload["uncertainty"], "不确定量")
        if scale == 0 or abs(scale) > 100_000 or uncertainty < 0:
            raise RuleError("invalid-calibration", "倍率或不确定量无效")
        raw_low = integer(payload["raw_low"], "读码下界", -2**31, 2**31 - 1)
        raw_high = integer(payload["raw_high"], "读码上界", raw_low + 1, 2**31 - 1)
        reference = label(payload["reference"], "校准来源")
        with self.store.transaction(write=True) as db:
            attached = db.execute("SELECT * FROM bindings WHERE id=?", (binding,)).fetchone()
            if not attached:
                missing("接装", str(binding))
            if at < attached["start"] or (attached["end"] is not None and at >= attached["end"]):
                raise RuleError("calibration-outside", "校准开始时间不属于此接装")
            previous = db.execute(
                "SELECT MAX(valid_from) FROM calibration WHERE binding=?", (binding,)
            ).fetchone()[0]
            last = db.execute(
                "SELECT MAX(event_time+error_ms) FROM samples WHERE binding=?", (binding,)
            ).fetchone()[0]
            if any(mark is not None and at <= mark for mark in (previous, last)):
                conflict("calibration-overlap", "新校准不得改写已有校准或已经入帐的读数")
            values = (binding, at, number_text(scale), number_text(offset), number_text(uncertainty),
                      raw_low, raw_high, reference)
            cursor = db.execute(
                "INSERT INTO calibration(binding,valid_from,scale,offset,uncertainty,raw_low,raw_high,reference) "
                "VALUES(?,?,?,?,?,?,?,?)", values,
            )
            row = db.execute("SELECT * FROM calibration WHERE id=?", (cursor.lastrowid,)).fetchone()
            result = dict(row)
            anchor(db, at, "point", attached["point"], "calibrated", result)
            return result

    def point_history(self, point):
        point = key(point, "测点号")
        with self.store.transaction() as db:
            row = get_row(db, "points", point)
            if row is None:
                missing("测点", point)
            history = []
            for binding in db.execute("SELECT * FROM bindings WHERE point=? ORDER BY start", (point,)):
                calibrations = db.execute(
                    "SELECT * FROM calibration WHERE binding=? ORDER BY valid_from", (binding["id"],)
                ).fetchall()
                history.append(dict(binding) | {"calibrations": [dict(item) for item in calibrations]})
            return dict(row) | {"bindings": history}
