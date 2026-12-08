"""通过离线物业交接演示验证业务链。"""

from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient

from .api import create_app
from .contracts import encode
from .receiver import build_receipt, load_envelope
from .telemetry import pack_legacy


ORIGIN = 1_800_000_000_000


def at(delta):
    return ORIGIN + delta


def send(client, path, payload, status=201):
    response = client.post(path, json=payload)
    if response.status_code != status:
        raise RuntimeError(f"{path} 应返回 {status}，实际为 {response.status_code} {response.text}")
    return response.json()


def register(client):
    send(client, "/zones", {"id": "south", "building": "HX-012", "name": "南侧步梯",
                           "min_points": 2, "max_gap_ms": 250, "at": at(0)})
    for point, protocol in (("wall", "binary"), ("joint", "object")):
        send(client, "/points", {
            "id": point, "zone": "south", "name": point, "unit": "mm", "lower": "-2",
            "upper": "2", "max_error": "0.2", "at": at(1),
        })
        send(client, "/devices", {"id": point, "protocol": protocol, "tick_ms": 10,
                                 "max_drift_ppm": 0, "max_age_ms": 5000, "at": at(1)})
        binding = send(client, f"/points/{point}/bindings", {"device": point, "channel": 1,
                                                           "start": at(10), "reason": "巡检期接装"})
        send(client, f"/bindings/{binding['id']}/calibrations", {
            "valid_from": at(10), "scale": "0.1", "offset": "0", "uncertainty": "0.1",
            "raw_low": -250, "raw_high": 250, "reference": "巡检前参考块",
        })
        send(client, f"/devices/{point}/boots", {"token": "am", "tick": 65530,
                                               "at": at(20), "anchor_error": 0})


def observe(client):
    for point, value in (("wall", 32), ("joint", 29)):
        records = []
        for order, delta in enumerate((10, 25, 45)):
            wraps, tick = divmod(65530 + delta, 65536)
            if point == "wall":
                records.append(pack_legacy(1, order, tick, value))
            else:
                records.append({"channel": 1, "counter": order, "tick": tick, "wraps": wraps,
                                "raw": value, "flags": 0})
        result = send(client, f"/devices/{point}/packets",
                      {"boot": "am", "arrived": at(500), "records": records}, 200)
        if result["inserted"] != 3 or any(item["status"] != "usable" for item in result["samples"]):
            raise RuntimeError("样本未按当时安装与校准归档")
    review = send(client, "/reviews", {"id": "am-south", "zone": "south", "start": at(100),
                                      "end": at(480), "cutoff": at(500), "at": at(520)})
    if review["state"] != "corroborated" or review["body"]["targets"] != ["joint", "wall"]:
        raise RuntimeError("未形成两处并行形变测值的复检判读")
    return review


def verify(client, review):
    task = send(client, "/work", {"id": "visit-south", "review": review["id"], "at": at(530), "due": at(900)})
    endpoint = f"/work/{task['id']}"
    send(client, f"{endpoint}/actions", {"action": "claim", "actor": "team-a", "revision": 0,
                                        "at": at(540), "note": "现场测量"}, 200)
    for index, point in enumerate(review["body"]["targets"]):
        for step, tech, method in ((1, "team-a", "dial-gauge"), (2, "team-b", "optical-level")):
            offset = index * 2 + step
            send(client, f"{endpoint}/checks", {
                "id": f"{point}-{step}", "point": point, "at": at(550 + offset), "value": "0.5",
                "error": "0.1", "tech": tech, "method": method, "note": "复位后实测", "revision": offset,
            })
    closed = send(client, f"{endpoint}/actions", {"action": "close", "actor": "team-b", "revision": 5,
                                                 "at": at(560), "note": "独立复验"}, 200)
    if closed["state"] != "closed" or closed["closed_by"] != "team-b":
        raise RuntimeError("任务未完成独立签结")


def main():
    with TemporaryDirectory(prefix="station-demo-") as scratch:
        location = Path(scratch)
        path = location / "site.sqlite3"
        with TestClient(create_app(path)) as client:
            register(client)
            review = observe(client)
            verify(client, review)
            report = send(client, "/reports", {"id": "handover-am", "review": review["id"],
                                               "destination": "morning-desk", "at": at(600)})
        exported = location / "report.json"
        exported.write_text(encode(report), encoding="utf-8")
        receipt = build_receipt(load_envelope(exported), "morning-desk", "desk-001", at(610))
        with TestClient(create_app(path)) as reopened:
            received = send(reopened, f"/reports/{receipt['report']}/receipt", receipt["receipt"], 200)
            handover = reopened.get(f"/zones/south/handover?now={at(620)}").json()
            pending = reopened.get("/destinations/morning-desk/outbox?pending=true").json()
        if received["digest"] != report["digest"] or received["state"] != "received" or pending["entries"]:
            raise RuntimeError("未在重启后确认同一移交正文和待收件队列")
        if handover["counts_on_page"] != {"handed-over": 1}:
            raise RuntimeError("交班状态未随实收状态更新")
        print(encode({"zone": "south", "review": review["id"], "review_state": review["state"],
                      "targets": review["body"]["targets"], "receipt": received["receipt"],
                      "handover": handover["counts_on_page"]}))


if __name__ == "__main__":
    main()
