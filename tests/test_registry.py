from station.telemetry import pack_legacy

from support import StationCase


class Registry(StationCase):
    def test_registry_rejects_same_channel_and_frozen_as_built_boundary(self):
        first, _ = self.fixture(error=1)
        self.point("third")
        data = {"device": "device", "channel": 1, "start": 150, "reason": "新探头"}
        self.post("/points/third/bindings", data, 409, "channel-in-use")
        self.packet([pack_legacy(1, 1, 22, 11)])
        self.post("/points/p1/detach", {"binding": first["id"], "end": 143, "reason": "拆除"},
                  409, "detach-before-fact")
        self.post("/points/p1/detach", {"binding": first["id"], "end": 144, "reason": "拆除"}, 200)
        self.assertEqual(self.get("/points/p1")["bindings"][0]["end"], 144)
        new = self.post("/points/third/bindings", data)
        self.assertNotEqual(new["id"], first["id"])
        old_evidence = self.get("/devices/device/samples")["entries"][0]
        self.assertEqual(old_evidence["point"], "p1")
        self.assertEqual(old_evidence["binding"], first["id"])

    def test_readiness_changes_in_real_time_when_new_calibration_takes_effect(self):
        first, _ = self.fixture()
        self.packet([pack_legacy(1, 1, 22, 11)], arrived=145)
        next_cal = self.calibration(first["id"], when=155)
        as_of = self.get("/zones/zone/readiness?at=150")
        self.assertEqual([item["readiness"] for item in as_of["points"]], ["observing", "awaiting-sample"])
        later = self.get("/zones/zone/readiness?at=160")
        self.assertEqual(later["points"][0]["calibration"], next_cal["id"])
        self.assertEqual(later["points"][0]["readiness"], "awaiting-sample")
        self.packet([pack_legacy(1, 2, 45, 11), pack_legacy(1, 3, 49, 11, 1)], arrived=170)
        latest = self.get("/zones/zone/readiness?at=170")["points"][0]
        self.assertEqual(latest["readiness"], "instrument-evidence-gap")
        self.assertEqual(latest["latest"]["event_time"], 169)
        self.assertEqual(latest["last_usable"]["event_time"], 165)

    def test_readiness_no_sample_before_arrival_and_stale_later(self):
        self.fixture()
        self.packet([pack_legacy(1, 1, 20, 0)], arrived=150)
        before = self.get("/zones/zone/readiness?at=149&limit=1")
        self.assertEqual(before["points"][0]["readiness"], "awaiting-sample")
        current = self.get("/zones/zone/readiness?at=160&limit=1")
        self.assertEqual(current["points"][0]["readiness"], "observing")
        self.assertEqual(current["cursor"], "p1")
        stale = self.get("/zones/zone/readiness?at=181&limit=1")
        self.assertEqual(stale["points"][0]["readiness"], "stale")
        tail = self.get("/zones/zone/readiness?at=181&limit=1&after=p1")
        self.assertIsNone(tail["cursor"])

    def test_cannot_rewrite_imported_calibration_with_effective_timestamp(self):
        first, _ = self.fixture(error=1)
        packet = self.packet([pack_legacy(1, 1, 20, 11)])
        payload = {"valid_from": 141, "scale": "0.5", "offset": "0", "uncertainty": "0.2",
                   "raw_low": -100, "raw_high": 100, "reference": "调整后的参考块"}
        route = f"/bindings/{first['id']}/calibrations"
        self.post(route, payload, 409, "calibration-overlap")
        self.post(route, payload | {"valid_from": 142})
        self.assertEqual(self.packet([pack_legacy(1, 1, 20, 11)])["samples"][0]["calibration"],
                         packet["samples"][0]["calibration"])
        self.assertEqual(len(self.get("/points/p1")["bindings"][0]["calibrations"]), 2)

    def test_register_rejects_malformed_numbers_and_unknown_catalog(self):
        self.zone()
        data = {"id": "p1", "zone": "zone", "name": "测点一", "unit": "mm", "lower": "-2",
                "upper": "2", "max_error": "0.4", "at": 200}
        self.post("/points", data | {"id": "not / a key"}, 422, "invalid-key")
        self.post("/points", data | {"upper": "NaN"}, 422, "invalid-number")
        self.post("/points", data | {"upper": "-3"}, 422, "reversed-bounds")
        self.post("/points", data | {"max_error": False}, 422, "invalid-number")
        self.post("/points", data | {"unit": "cm"}, 422, "invalid-choice")
        self.post("/points", data | {"at": 99}, 422, "before-zone")
        self.post("/points", data | {"zone": "missing"}, 404, "not-found")
        self.assertEqual(self.get("/catalog/points")["entries"], [])
        self.assertEqual(self.client.get("/catalog/checks").json()["code"], "unknown-section")

    def test_attach_unknown_objects_and_inactive_gap(self):
        self.zone()
        self.point("p1")
        self.hardware()
        data = {"device": "missing", "channel": 1, "start": 110, "reason": "测试架"}
        self.post("/points/p1/bindings", data, 404, "not-found")
        self.post("/points/p1/bindings", data | {"start": 100, "device": "device"}, 422, "early-binding")
        first = self.attachment("p1")
        self.boot()
        item = self.packet([pack_legacy(1, 1, 1, 10)])["samples"][0]
        self.assertEqual(item["status"], "uncalibrated")
        result = self.post("/points/p1/detach", {"binding": first["id"], "end": 130, "reason": "拆除"}, 200)
        self.assertEqual(result["end"], 130)
        self.assertEqual(self.get("/zones/zone/readiness?at=130")["points"][0]["readiness"], "uninstalled")
        rejoined = self.attachment("p1", when=140)
        self.assertEqual(self.get("/zones/zone/readiness?at=140")["points"][0]["binding"], rejoined["id"])
