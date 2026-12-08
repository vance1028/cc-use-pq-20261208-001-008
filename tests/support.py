from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fastapi.testclient import TestClient

from station.api import create_app
from station.telemetry import pack_legacy


class StationCase(unittest.TestCase):
    def setUp(self):
        self.location = TemporaryDirectory()
        self.addCleanup(self.location.cleanup)
        self.path = Path(self.location.name) / "case.sqlite3"
        self.client = TestClient(create_app(self.path))
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def post(self, route, data, status=201, code=None):
        response = self.client.post(route, json=data)
        self.assertEqual(response.status_code, status, response.text)
        result = response.json()
        if code is not None:
            self.assertEqual(result["code"], code)
        return result

    def get(self, route):
        response = self.client.get(route)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def zone(self, name="zone", minimum=2, gap=40):
        return self.post("/zones", {
            "id": name, "building": "building", "name": "北侧", "min_points": minimum,
            "max_gap_ms": gap, "at": 100,
        })

    def point(self, name, zone="zone", when=101):
        return self.post("/points", {
            "id": name, "zone": zone, "name": name, "unit": "mm", "lower": "-2",
            "upper": "2", "max_error": "0.5", "at": when,
        })

    def hardware(self, name="device", protocol="binary", age=500, drift=0, step=1):
        return self.post("/devices", {"id": name, "protocol": protocol, "tick_ms": step,
                                     "max_drift_ppm": drift, "max_age_ms": age, "at": 100})

    def attachment(self, point, device="device", channel=1, when=110):
        return self.post(f"/points/{point}/bindings", {
            "device": device, "channel": channel, "start": when, "reason": "测试架",
        })

    def calibration(self, binding, when=110, **adjust):
        data = {"valid_from": when, "scale": "0.1", "offset": "0", "uncertainty": "0.2",
                "raw_low": -100, "raw_high": 100, "reference": "参考块"} | adjust
        return self.post(f"/bindings/{binding}/calibrations", data)

    def boot(self, name="device", when=120, tick=0, error=0, token="first"):
        return self.post(f"/devices/{name}/boots", {
            "token": token, "tick": tick, "at": when, "anchor_error": error,
        })

    def fixture(self, protocol="binary", error=0, tick=0, age=500, drift=0):
        self.zone()
        self.point("p1")
        self.point("p2")
        self.hardware(protocol=protocol, age=age, drift=drift)
        first = self.attachment("p1")
        second = self.attachment("p2", channel=2)
        self.calibration(first["id"])
        self.calibration(second["id"])
        self.boot(error=error, tick=tick)
        return first, second

    def packet(self, records, arrived=250, name="device", token="first", status=200, code=None):
        return self.post(f"/devices/{name}/packets", {
            "boot": token, "arrived": arrived, "records": records,
        }, status, code)

    def wave(self, first=0, second=0, times=(10, 30, 50, 70), arrived=230, initial_counter=1):
        frames = []
        for offset, tick in enumerate(times):
            for channel, raw in ((1, first), (2, second)):
                frames.append(pack_legacy(channel, initial_counter + offset, tick, raw))
        return self.packet(frames, arrived)

    def review(self, name="r1", begin=125, end=200, cutoff=240, created=250):
        return self.post("/reviews", {
            "id": name, "zone": "zone", "start": begin, "end": end, "cutoff": cutoff, "at": created,
        })

    def actionable(self):
        self.fixture()
        self.wave(32, 36)
        item = self.review()
        self.assertEqual(item["state"], "corroborated")
        return item

    def open(self, due=400, name="work", review="r1"):
        return self.post("/work", {"id": name, "review": review, "at": 260, "due": due})

    def action(self, action, actor, revision, when, **options):
        status = options.pop("status", 200)
        code = options.pop("code", None)
        return self.post("/work/work/actions", {
            "action": action, "actor": actor, "revision": revision, "at": when, "note": "值班记录",
        } | options, status, code)

    def check(self, identifier, point, tech, revision, when, **options):
        status = options.pop("status", 201)
        code = options.pop("code", None)
        method = "dial-gauge" if tech == "owner" else "optical-level"
        return self.post("/work/work/checks", {
            "id": identifier, "point": point, "tech": tech, "revision": revision, "at": when,
            "value": "0.7", "error": "0.2", "note": "校正后复测", "method": method,
        } | options, status, code)

    def pairs(self):
        for n, point in enumerate(("p1", "p2")):
            self.check(f"{point}-owner", point, "owner", 1 + 2*n, 280 + 2*n)
            self.check(f"{point}-verifier", point, "verifier", 2 + 2*n, 281 + 2*n)

    def issue(self, name="report", dest="desk", when=320, status=201, code=None):
        return self.post("/reports", {"id": name, "review": "r1", "destination": dest, "at": when},
                         status, code)

    def receive(self, report, receipt="rec", when=340, **options):
        status = options.pop("status", 200)
        code = options.pop("code", None)
        return self.post(f"/reports/{report['id']}/receipt", {
            "destination": report["destination"], "digest": report["digest"], "at": when, "receipt": receipt,
        } | options, status, code)
