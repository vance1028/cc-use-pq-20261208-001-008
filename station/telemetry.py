"""设备上行、设备周期和测值证据。"""

from binascii import crc_hqx
from dataclasses import dataclass
from decimal import Decimal
import re
from struct import Struct

from .contracts import (
    MAX_TIMESTAMP, Interval, RuleError, conflict, exact_fields, integer, key,
    missing, nonempty_mapping, timestamp,
)
from .storage import anchor, get_row


MODULUS = 65536
LEGACY = Struct(">BBBHHhBH")
MODERN_FIELDS = {"channel", "counter", "tick", "wraps", "raw", "flags"}
MAX_PACKET = 64
FLAGS = {1: "sensor-fault", 2: "service-mode", 4: "saturated"}


@dataclass(frozen=True)
class Reading:
    channel: int
    counter: int
    tick: int
    raw: int
    flags: int
    wraps: int | None = None


@dataclass(frozen=True)
class Clock:
    absolute: int
    time: int
    error: int

    @property
    def earliest(self) -> int:
        return self.time - self.error

    @property
    def latest(self) -> int:
        return self.time + self.error


def pack_legacy(channel: int, counter: int, tick: int, raw: int, flags: int = 0) -> str:
    """维保工具生成单条已知字节序的来件。"""
    prefix = LEGACY.pack(0xA7, 1, channel, counter, tick, raw, flags, 0)[:-2]
    return (prefix + crc_hqx(prefix, 0xFFFF).to_bytes(2, "big")).hex()


def parse_binary(value) -> Reading:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{24}", value):
        raise RuleError("invalid-frame", "旧盒来件必须为完整定长十六进制帧")
    data = bytes.fromhex(value)
    magic, version, channel, counter, tick, raw, flags, crc = LEGACY.unpack(data)
    if magic != 0xA7 or version != 1:
        raise RuleError("unknown-frame", "旧盒同步头或协议版本错误")
    if crc_hqx(data[:-2], 0xFFFF) != crc:
        raise RuleError("bad-crc", "旧盒校验和错误")
    return Reading(integer(channel, "通道", 0, 63), counter, tick, raw,
                   integer(flags, "设备标记", 0, 7))


def parse_object(value) -> Reading:
    payload = nonempty_mapping(value, "采样记录")
    exact_fields(payload, MODERN_FIELDS)
    return Reading(
        integer(payload["channel"], "通道", 0, 63),
        integer(payload["counter"], "样号", 0, MODULUS - 1),
        integer(payload["tick"], "设备刻度", 0, MODULUS - 1),
        integer(payload["raw"], "读码", -(2**31), 2**31 - 1),
        integer(payload["flags"], "设备标记", 0, 7),
        integer(payload["wraps"], "时标回卷次数", 0, MAX_TIMESTAMP // MODULUS),
    )


def clock_for(reading, boot, device, arrived, next_boot) -> Clock:
    step = device["tick_ms"]
    initial = boot["tick"]
    max_time = arrived if next_boot is None else min(arrived, next_boot - 1)
    min_delta = max(0, -((boot["at"] + device["max_age_ms"] - arrived) // step))
    max_delta = (max_time - boot["at"]) // step
    earliest = initial + min_delta
    latest = initial + max_delta
    if reading.wraps is None:
        absolute = earliest + ((reading.tick - earliest) % MODULUS)
        if absolute + MODULUS <= latest:
            conflict("ambiguous-clock", "可接收时间内存在多个旧盒回卷圈次")
    else:
        absolute = reading.wraps * MODULUS + reading.tick
    if not earliest <= absolute <= latest:
        conflict("clock-outside", "采样时刻超出本启动周期或允许补传时间")
    elapsed = (absolute - initial) * step
    drift = (elapsed * device["max_drift_ppm"] + 999_999) // 1_000_000
    return Clock(absolute, boot["at"] + elapsed, boot["anchor_error"] + drift)


def source_interval(db, device: str, reading: Reading, clock: Clock) -> dict:
    trace = {"binding": None, "point": None, "calibration": None, "low": None, "high": None}
    bindings = db.execute(
        "SELECT * FROM bindings WHERE device=? AND channel=? AND start<=? "
        "AND (end IS NULL OR end>?) ORDER BY start",
        (device, reading.channel, clock.latest, clock.earliest),
    ).fetchall()
    if not bindings:
        return trace | {"status": "unbound"}
    binding = bindings[0]
    if len(bindings) != 1 or binding["start"] > clock.earliest or (
        binding["end"] is not None and binding["end"] <= clock.latest
    ):
        return trace | {"status": "binding-ambiguous"}
    trace.update(binding=binding["id"], point=binding["point"])
    point = get_row(db, "points", binding["point"])
    calibration = db.execute(
        "SELECT * FROM calibration WHERE binding=? AND valid_from<=? ORDER BY valid_from DESC LIMIT 1",
        (binding["id"], clock.latest),
    ).fetchone()
    if calibration is None:
        return trace | {"status": "uncalibrated"}
    if calibration["valid_from"] > clock.earliest:
        return trace | {"status": "calibration-ambiguous"}
    trace["calibration"] = calibration["id"]
    for mask, status in FLAGS.items():
        if reading.flags & mask:
            return trace | {"status": status}
    if not calibration["raw_low"] <= reading.raw <= calibration["raw_high"]:
        return trace | {"status": "raw-outside"}
    error = Decimal(calibration["uncertainty"])
    interval = Interval.center(reading.raw * Decimal(calibration["scale"]) + Decimal(calibration["offset"]), error)
    bounds = interval.display()
    return trace | {
        "low": bounds["lower"], "high": bounds["upper"],
        "status": "usable" if error <= Decimal(point["max_error"]) else "imprecise",
    }


def reconstruct_ordinal(db, device, token, reading, clock, step):
    """样号逐样递增，通道每刻最多采一次。前后已知点给出唯一可能的序号。"""
    neighbors = (device, token, reading.channel, clock.time)
    before = db.execute(
        "SELECT * FROM samples WHERE device=? AND boot=? AND channel=? AND event_time<? "
        "ORDER BY event_time DESC LIMIT 1", neighbors,
    ).fetchone()
    after = db.execute(
        "SELECT * FROM samples WHERE device=? AND boot=? AND channel=? AND event_time>? "
        "ORDER BY event_time LIMIT 1", neighbors,
    ).fetchone()
    if before is None and after is None:
        return reading.counter
    lower, upper = -(2**62), 2**62
    if before is not None:
        lower = before["ordinal"] + 1
        upper = before["ordinal"] + (clock.time - before["event_time"]) // step
    if after is not None:
        lower = max(lower, after["ordinal"] - (after["event_time"] - clock.time) // step)
        upper = min(upper, after["ordinal"] - 1)
    ordinal = lower + ((reading.counter - lower) % MODULUS)
    if ordinal > upper or ordinal + MODULUS <= upper:
        conflict("counter-continuity", "样号和同通道相邻设备刻度不能建立唯一顺序")
    return ordinal


class Telemetry:
    def __init__(self, store):
        self.store = store

    def boot(self, device, payload):
        device = key(device, "设备号")
        exact_fields(payload, {"token", "tick", "at", "anchor_error"})
        token = key(payload["token"], "启动标识")
        tick = integer(payload["tick"], "起始刻度", 0, MODULUS - 1)
        at = timestamp(payload["at"], "同步时刻")
        error = integer(payload["anchor_error"], "同步误差", 0, 30_000)
        boot = {"device": device, "token": token, "tick": tick, "at": at, "anchor_error": error}
        with self.store.transaction(write=True) as db:
            hardware = get_row(db, "devices", device)
            if hardware is None:
                missing("设备", device)
            existing = db.execute("SELECT * FROM boots WHERE device=? AND token=?", (device, token)).fetchone()
            if existing is not None:
                if all(existing[field] == value for field, value in boot.items()):
                    return boot
                conflict("boot-conflict", "已登记启动标识的同步数据不同")
            previous = db.execute("SELECT MAX(at) FROM boots WHERE device=?", (device,)).fetchone()[0]
            latest_sample = db.execute(
                "SELECT MAX(event_time+error_ms) FROM samples WHERE device=?", (device,),
            ).fetchone()[0]
            if at - error < hardware["created"] or (
                previous is not None and at - error <= previous
            ) or (latest_sample is not None and at - error <= latest_sample):
                conflict("boot-order", "启动锚点必须在设备登记后且不得覆盖已有记录")
            db.execute(
                "INSERT INTO boots(device,token,tick,at,anchor_error) VALUES(?,?,?,?,?)", tuple(boot.values()),
            )
            anchor(db, at, "device", device, "boot-synchronized", boot)
        return boot

    def ingest(self, device, payload):
        device = key(device, "设备号")
        exact_fields(payload, {"boot", "arrived", "records"})
        token = key(payload["boot"], "启动标识")
        arrived = timestamp(payload["arrived"], "到站时刻")
        records = payload["records"]
        if not isinstance(records, list) or not 1 <= len(records) <= MAX_PACKET:
            raise RuleError("packet-size", f"每次上行应含 1 至 {MAX_PACKET} 条记录")
        with self.store.transaction(write=True) as db:
            hardware = get_row(db, "devices", device)
            if hardware is None:
                missing("设备", device)
            boot = db.execute("SELECT * FROM boots WHERE device=? AND token=?", (device, token)).fetchone()
            if boot is None:
                missing("启动周期", token)
            next_boot = db.execute(
                "SELECT MIN(at) FROM boots WHERE device=? AND at>?", (device, boot["at"]),
            ).fetchone()[0]
            parser = parse_binary if hardware["protocol"] == "binary" else parse_object
            incoming = []
            for position, value in enumerate(records):
                reading = parser(value)
                clock = clock_for(reading, boot, hardware, arrived, next_boot)
                incoming.append((position, reading, clock))
            result = {}
            inserted = 0
            for position, reading, clock in sorted(incoming, key=lambda item: item[2].absolute):
                record, created = self._record(db, device, boot, hardware, reading, clock, arrived)
                result[position] = record | {"duplicate": not created}
                inserted += created
            if inserted:
                high_water = max(clock.absolute for _, _, clock in incoming)
                db.execute(
                    "UPDATE boots SET max_absolute=MAX(COALESCE(max_absolute,0),?) WHERE device=? AND token=?",
                    (high_water, device, token),
                )
                anchor(db, arrived, "device", device, "received-packet", {
                    "boot": token, "inserted": inserted, "ids": [result[i]["id"] for i in range(len(incoming))],
                })
        return {"inserted": inserted, "samples": [result[i] for i in range(len(result))]}

    def _record(self, db, device, boot, hardware, reading, clock, arrived):
        existing = db.execute(
            "SELECT * FROM samples WHERE device=? AND boot=? AND channel=? AND event_time=?",
            (device, boot["token"], reading.channel, clock.time),
        ).fetchone()
        if existing is not None:
            if (existing["counter"], existing["raw"], existing["flags"]) == (
                reading.counter, reading.raw, reading.flags,
            ):
                return dict(existing), False
            conflict("sample-conflict", "同一通道同一设备刻度已有不同来件")
        ordinal = reconstruct_ordinal(db, device, boot["token"], reading, clock, hardware["tick_ms"])
        trace = source_interval(db, device, reading, clock)
        record = {
            "device": device, "boot": boot["token"], "channel": reading.channel,
            "ordinal": ordinal, "counter": reading.counter, "tick": reading.tick,
            "event_time": clock.time, "error_ms": clock.error, "arrived": arrived,
            "raw": reading.raw, "flags": reading.flags,
        } | trace
        cursor = db.execute(
            "INSERT INTO samples(device,boot,channel,ordinal,counter,tick,event_time,error_ms,arrived,raw,flags,"
            "binding,point,calibration,low,high,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            tuple(record.values()),
        )
        return record | {"id": cursor.lastrowid}, True

    def trace(self, device, after, limit):
        device = key(device, "设备号")
        with self.store.transaction() as db:
            if get_row(db, "devices", device) is None:
                missing("设备", device)
            rows = db.execute(
                "SELECT * FROM samples WHERE device=? AND id>? ORDER BY id LIMIT ?",
                (device, after, limit + 1),
            ).fetchall()
        return {
            "entries": [dict(row) for row in rows[:limit]],
            "cursor": rows[limit - 1]["id"] if len(rows) > limit else None,
        }
