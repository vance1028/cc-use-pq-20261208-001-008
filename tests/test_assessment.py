from station.telemetry import pack_legacy

from support import StationCase


class Assessment(StationCase):
    def test_whole_window_ordinary_with_quorum_and_bounded_edges(self):
        self.fixture()
        received = self.wave()
        review = self.review()
        self.assertEqual(review["state"], "routine")
        details = review["body"]
        self.assertEqual(details["coverage_gaps"], [[125, 130], [190, 200]])
        self.assertEqual(details["coverage"][1]["points"]["within"], ["p1", "p2"])
        self.assertEqual(details["evidence_counts"], {"within": 8})
        self.assertEqual(details["points"][0]["facts"][0]["id"], received["samples"][0]["id"])
        self.post("/work", {"id": "no-work", "review": "r1", "at": 260, "due": 400}, 409, "routine-review")

    def test_opposite_directions_are_not_combined_for_quorum(self):
        self.fixture()
        self.wave(45, -45)
        review = self.review()
        self.assertEqual(review["state"], "verify")
        self.assertEqual(review["body"]["targets"], ["p1", "p2"])
        states = review["body"]["coverage"][1]["points"]
        self.assertEqual(states["above"], ["p1"])
        self.assertEqual(states["below"], ["p2"])

    def test_threshold_crossing_interval_breaks_runs(self):
        self.fixture()
        self.wave(19, 0)
        review = self.review()
        self.assertEqual(review["state"], "verify")
        self.assertEqual(review["body"]["evidence_counts"], {"overlap": 4, "within": 4})
        point = review["body"]["points"][0]
        self.assertEqual(point["runs"], {})
        self.assertEqual(point["facts"][0]["lower"], "1.700000")
        self.assertEqual(point["facts"][0]["upper"], "2.100000")

    def test_gap_is_not_filled_from_inconsistent_interior_reading(self):
        self.fixture()
        self.packet([
            pack_legacy(1, 1, 10, 30), pack_legacy(1, 2, 20, 30),
            pack_legacy(1, 3, 30, 30, 2), pack_legacy(1, 4, 40, 30),
            pack_legacy(2, 1, 25, 30), pack_legacy(2, 2, 45, 30),
        ], arrived=230)
        review = self.review()
        self.assertEqual(review["state"], "verify")
        self.assertEqual(review["body"]["points"][0]["runs"], {"above": [[130, 140]]})
        self.assertEqual(review["body"]["points"][1]["runs"], {"above": [[145, 165]]})
        self.assertEqual(review["body"]["evidence_counts"]["service-mode"], 1)

    def test_different_installation_never_bridges_measurements(self):
        old, _ = self.fixture()
        self.hardware("replacement")
        latest = self.attachment("p1", device="replacement", when=150)
        self.calibration(latest["id"], when=150)
        self.boot("replacement", when=150)
        self.packet([pack_legacy(1, 1, 10, 32)], arrived=225)
        self.packet([pack_legacy(1, 1, 20, 32)], name="replacement", arrived=230)
        review = self.review()
        point = review["body"]["points"][0]
        self.assertEqual([fact["binding"] for fact in point["facts"]], [old["id"], latest["id"]])
        self.assertEqual(point["runs"], {})
        self.assertNotEqual(review["state"], "corroborated")

    def test_counters_multiple_samples_cannot_replace_second_point(self):
        self.fixture()
        self.packet([pack_legacy(1, index, 10 + index * 5, 32) for index in range(4)], arrived=230)
        review = self.review()
        self.assertEqual(review["state"], "verify")
        self.assertEqual(review["body"]["targets"], ["p1", "p2"])
        self.assertEqual(review["body"]["coverage"][1]["points"]["above"], ["p1"])
        self.assertEqual(review["body"]["points"][1]["facts"], [])

    def test_late_sample_updates_new_review_without_mutating_previous(self):
        self.fixture()
        self.wave(arrived=241)
        without = self.review()
        self.assertEqual(without["state"], "verify")
        self.assertEqual(without["body"]["evidence_counts"], {})
        self.assertEqual(self.review(), without)
        with_data = self.review(name="r2", cutoff=241)
        self.assertEqual(with_data["state"], "routine")
        self.assertEqual(with_data["body"]["evidence_counts"]["within"], 8)
        self.assertEqual(self.get("/reviews/r1"), without)
        self.post("/reviews", {"id": "r1", "zone": "zone", "start": 125, "end": 200,
                               "cutoff": 241, "at": 250}, 409, "review-conflict")

    def test_timestamp_uncertainty_is_visible_at_window_edges(self):
        self.fixture(error=2)
        self.wave(times=(6, 26, 46, 79))
        details = self.review()["body"]
        first, _, _, last = details["points"][0]["facts"]
        self.assertEqual((first["earliest"], first["latest"]), (124, 128))
        self.assertEqual((last["earliest"], last["latest"]), (197, 201))
        self.assertEqual(first["relation"], "window-edge")
        self.assertEqual(last["relation"], "window-edge")
        self.assertEqual(details["points"][0]["runs"], {"within": [[148, 164]]})

    def test_zone_with_no_points_records_unmapped_queue_entry(self):
        self.zone()
        review = self.review()
        self.assertEqual(review["state"], "verify")
        self.assertEqual(review["body"]["targets"], [])
        work = {"id": "work", "review": "r1", "at": 255, "due": 400}
        self.post("/work", work, 409, "no-targets")
        handover = self.get("/zones/zone/handover?now=260")
        self.assertEqual(handover["counts_on_page"], {"unmapped": 1})
        self.assertIsNone(handover["entries"][0]["task"])

    def test_point_cannot_enter_frozen_range_retroactively(self):
        self.zone()
        self.review()
        payload = {"id": "p1", "zone": "zone", "name": "新测点", "unit": "ue",
                   "lower": "-20", "upper": "20", "max_error": "0.3", "at": 180}
        self.post("/points", payload, 409, "point-before-review")
        point = self.post("/points", payload | {"at": 200})
        self.assertEqual(point["created"], 200)
        self.assertEqual(self.get("/reviews/r1")["body"]["points"], [])
        self.assertEqual(self.review(name="r2")["body"]["points"], [])

    def test_invalid_review_chronology_and_length(self):
        self.zone()
        payload = {"id": "r", "zone": "zone", "start": 125, "end": 200, "cutoff": 240, "at": 250}
        self.post("/reviews", payload | {"cutoff": 199}, 409, "observation-order")
        self.post("/reviews", payload | {"start": 200}, 422, "invalid-window")
        self.post("/reviews", payload | {"start": 99}, 409, "observation-before-zone")
        self.post("/reviews", payload | {"zone": "other"}, 404, "not-found")
        self.assertEqual(self.get("/catalog/reviews")["entries"], [])
