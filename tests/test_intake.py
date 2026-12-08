from binascii import crc_hqx
from concurrent.futures import ThreadPoolExecutor

from station.telemetry import pack_legacy, parse_binary

from support import StationCase


class Intake(StationCase):
    def test_signed_binary_vector(self):
        frame = pack_legacy(17, 65535, 5, -121, 2)
        self.assertEqual(frame[:20], "a70111ffff0005ff8702")
        self.assertEqual(int(frame[-4:], 16), crc_hqx(bytes.fromhex(frame[:-4]), 0xFFFF))
        record = parse_binary(frame.upper())
        self.assertEqual((record.channel, record.counter, record.raw, record.flags), (17, 65535, -121, 2))

    def test_invalid_frames_leave_no_partial_sample(self):
        self.fixture()
        valid = pack_legacy(1, 1, 20, 5)
        wrong_crc = valid[:-4] + ("0000" if not valid.endswith("0000") else "0001")
        self.packet([valid, wrong_crc], status=422, code="bad-crc")
        self.assertEqual(self.get("/devices/device/samples")["entries"], [])
        self.packet([valid[:-2]], status=422, code="invalid-frame")
        self.packet([valid[:4] + " " + valid[4:]], status=422, code="invalid-frame")
        wrong_version = "a702" + valid[4:]
        self.packet([wrong_version], status=422, code="unknown-frame")
        self.assertNotIn("received-packet", [a["action"] for a in self.get("/audit")["entries"]])

    def test_reverse_order_wrap_and_duplicate_restore_original(self):
        self.fixture(tick=65530)
        new = pack_legacy(1, 0, 3, 13)
        old = pack_legacy(1, 65535, 65535, 12)
        result = self.packet([new, old], arrived=140)
        first, second = result["samples"]
        self.assertLess(second["ordinal"], first["ordinal"])
        self.assertEqual((first["event_time"], second["event_time"]), (129, 125))
        self.assertGreater(first["id"], second["id"])
        replay = self.packet([new, old, new], arrived=141)
        self.assertEqual(replay["inserted"], 0)
        self.assertEqual(replay["samples"][0]["arrived"], 140)
        self.assertEqual(replay["samples"][2]["id"], first["id"])

    def test_late_before_first_persists_relative_counter(self):
        self.fixture()
        ahead = self.packet([pack_legacy(1, 0, 20, 6)])
        previous = self.packet([pack_legacy(1, 65535, 19, 5)])
        self.assertEqual(ahead["samples"][0]["ordinal"], 0)
        self.assertEqual(previous["samples"][0]["ordinal"], -1)
        self.packet([pack_legacy(1, 65534, 19, 5)], status=409, code="sample-conflict")
        self.packet([pack_legacy(1, 6, 21, 5)], status=409, code="counter-continuity")
        self.assertEqual(len(self.get("/devices/device/samples")["entries"]), 2)

    def test_packet_rolls_back_processed_prefix_on_business_conflict(self):
        self.fixture()
        self.packet([pack_legacy(1, 6, 30, 5)])
        self.packet([pack_legacy(1, 5, 29, 5), pack_legacy(1, 6, 30, 7)],
                    status=409, code="sample-conflict")
        samples = self.get("/devices/device/samples")["entries"]
        self.assertEqual([item["tick"] for item in samples], [30])
        patched = self.packet([pack_legacy(1, 5, 29, 5), pack_legacy(1, 6, 30, 5)])
        self.assertEqual(patched["inserted"], 1)
        self.assertEqual([item["duplicate"] for item in patched["samples"]], [False, True])

    def test_old_clock_ambiguity_is_explicit(self):
        self.fixture(age=100_000)
        self.packet([pack_legacy(1, 1, 6, 5)], arrived=70_000, status=409, code="ambiguous-clock")
        self.assertEqual(self.get("/devices/device/samples")["entries"], [])
        sample = self.packet([pack_legacy(1, 1, 6, 5)], arrived=130)["samples"][0]
        self.assertEqual(sample["event_time"], 126)
        self.packet([pack_legacy(1, 2, 7, 5)], arrived=125, status=409, code="clock-outside")

    def test_modern_wrap_explicit_and_strict_fields(self):
        self.fixture(protocol="object", age=100_000)
        record = {"channel": 1, "counter": 0, "tick": 6, "wraps": 1, "raw": 8, "flags": 0}
        sample = self.packet([record], arrived=70_000)["samples"][0]
        self.assertEqual(sample["event_time"], 65662)
        self.assertEqual((sample["low"], sample["high"]), ("0.600000", "1.000000"))
        self.packet([record | {"counter": True}], arrived=70_000, status=422, code="invalid-integer")
        self.packet([record | {"unexpected": 0}], arrived=70_000, status=422, code="invalid-fields")
        self.packet([record | {"wraps": 2}], arrived=70_000, status=409, code="clock-outside")
        self.assertEqual(len(self.get("/devices/device/samples")["entries"]), 1)

    def test_boot_change_resets_counter_and_bounds_retransmissions(self):
        self.fixture()
        original = self.packet([pack_legacy(1, 100, 10, 10)], arrived=150)["samples"][0]
        self.boot(when=160, token="restart")
        overdue = self.packet([pack_legacy(1, 101, 20, 10)], arrived=200)["samples"][0]
        self.assertEqual((original["boot"], overdue["boot"]), ("first", "first"))
        self.packet([pack_legacy(1, 102, 40, 10)], arrived=200, status=409, code="clock-outside")
        fresh = self.packet([pack_legacy(1, 100, 10, 13)], token="restart", arrived=200)["samples"][0]
        self.assertEqual(fresh["ordinal"], original["ordinal"])
        self.assertNotEqual(fresh["id"], original["id"])
        self.assertEqual(fresh["event_time"], 170)

    def test_distinguishes_flags_limit_and_calibration_errors(self):
        _, second = self.fixture()
        self.calibration(second["id"], when=125, uncertainty="0.6")
        result = self.packet([
            pack_legacy(1, 1, 20, 80, 1), pack_legacy(1, 2, 30, 80, 2),
            pack_legacy(1, 3, 40, 80, 4), pack_legacy(1, 4, 50, 103),
            pack_legacy(2, 1, 20, 0), pack_legacy(3, 1, 20, 15),
        ])
        states = [item["status"] for item in result["samples"]]
        self.assertEqual(states, ["sensor-fault", "service-mode", "saturated", "raw-outside", "imprecise", "unbound"])
        self.assertIsNone(result["samples"][1]["low"])
        self.assertEqual(result["samples"][4]["high"], "0.600000")
        self.assertIsNone(result["samples"][5]["point"])

    def test_calibration_boundary_and_drift_expand_clock_interval(self):
        first, _ = self.fixture(error=2, drift=1000)
        new = self.calibration(first["id"], when=145, scale="-0.1", offset="2")
        arrival = self.packet([pack_legacy(1, 1, 25, 10), pack_legacy(1, 2, 32, 10)])
        boundary, steady = arrival["samples"]
        self.assertEqual(boundary["error_ms"], 3)
        self.assertEqual(boundary["status"], "calibration-ambiguous")
        self.assertEqual(boundary["binding"], first["id"])
        self.assertIsNone(boundary["calibration"])
        self.assertEqual(steady["calibration"], new["id"])
        self.assertEqual((steady["low"], steady["high"]), ("0.800000", "1.200000"))

    def test_channel_reuse_keeps_late_old_piece_under_original_point(self):
        first, _ = self.fixture(error=1)
        self.point("p3")
        self.post("/points/p1/detach", {"binding": first["id"], "end": 150, "reason": "换探头"}, 200)
        new = self.attachment("p3", when=150)
        self.calibration(new["id"], when=150)
        result = self.packet(
            [pack_legacy(1, 1, 25, 10), pack_legacy(1, 2, 30, 10), pack_legacy(1, 3, 35, 10)]
        )
        old, uncertain, fresh = result["samples"]
        self.assertEqual((old["point"], fresh["point"]), ("p1", "p3"))
        self.assertEqual(uncertain["status"], "binding-ambiguous")
        self.assertIsNone(uncertain["binding"])
        self.assertEqual(self.get("/points/p1")["bindings"][0]["end"], 150)
        self.assertEqual(fresh["binding"], new["id"])

    def test_duplicate_writers_have_one_packet_audit(self):
        self.fixture()
        batch = [pack_legacy(1, 1, 30, 5), pack_legacy(2, 1, 30, 7)]
        with ThreadPoolExecutor(max_workers=4) as executor:
            answers = list(executor.map(lambda _: self.packet(batch), range(4)))
        self.assertEqual(sorted(item["inserted"] for item in answers), [0, 0, 0, 2])
        self.assertEqual({item["samples"][0]["id"] for item in answers}, {answers[0]["samples"][0]["id"]})
        live = self.get("/audit?kind=device&entity=device")
        self.assertEqual([item["action"] for item in live["entries"]].count("received-packet"), 1)

    def test_page_and_receipt_limits(self):
        self.fixture()
        self.packet([pack_legacy(1, 1, 10, 0), pack_legacy(1, 2, 20, 0)])
        first = self.get("/devices/device/samples?limit=1")
        last = self.get(f"/devices/device/samples?limit=1&after={first['cursor']}")
        self.assertEqual(first["cursor"], first["entries"][0]["id"])
        self.assertNotEqual(first["entries"][0]["id"], last["entries"][0]["id"])
        self.assertIsNone(last["cursor"])
        self.packet([], status=422, code="packet-size")
        self.packet([pack_legacy(1, 1, 10, 0)] * 65, status=422, code="packet-size")
        self.assertEqual(self.client.get("/devices/device/samples?limit=101").status_code, 422)
