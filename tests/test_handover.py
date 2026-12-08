from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

from fastapi.testclient import TestClient

from station.api import create_app
from station.contracts import RuleError, encode
from station.receiver import build_receipt, inspect, load_envelope

from support import StationCase


class Handover(StationCase):
    def test_full_observation_fieldwork_and_restart_receipt(self):
        frozen = self.actionable()
        self.open()
        self.action("claim", "owner", 0, 270)
        self.issue(when=275, status=409, code="fieldwork-pending")
        self.pairs()
        outcome = self.action("close", "verifier", 5, 300)
        self.assertEqual(outcome["closed_by"], "verifier")
        report = self.issue()
        self.assertEqual(report["body"]["review"], frozen)
        field = report["body"]["fieldwork"]
        self.assertEqual(field["closure"], {"p1": ["p1-owner", "p1-verifier"], "p2": ["p2-owner", "p2-verifier"]})
        self.assertEqual([check["id"] for check in field["checks"]], ["p1-owner", "p1-verifier", "p2-owner", "p2-verifier"])
        self.assertEqual(self.get("/zones/zone/handover?now=330")["counts_on_page"], {"awaiting-receipt": 1})
        path = self.path.parent / "transfer.json"
        path.write_text(encode(report), encoding="utf-8")
        acknowledgment = build_receipt(load_envelope(path), "desk", "manual1", 340)
        with TestClient(create_app(self.path)) as reopened:
            response = reopened.post(f"/reports/{acknowledgment['report']}/receipt", json=acknowledgment["receipt"])
            self.assertEqual(response.status_code, 200, response.text)
        received = self.get("/reports/report")
        self.assertEqual(received["receipt"], "manual1")
        self.assertEqual(received["body"], report["body"])
        self.assertEqual(self.get("/destinations/desk/outbox?pending=true")["entries"], [])
        self.assertEqual(self.get("/zones/zone/handover?now=350")["counts_on_page"], {"handed-over": 1})

    def test_optimistic_check_replay_does_not_increment_revision(self):
        self.actionable()
        self.open()
        self.action("claim", "owner", 0, 270)
        first = self.check("onsite", "p1", "owner", 1, 280)
        self.assertEqual(self.check("onsite", "p1", "owner", 1, 280), first)
        self.assertEqual(self.get("/work/work")["revision"], 2)
        self.check("onsite", "p1", "owner", 2, 281, status=409, code="check-conflict")
        self.check("stale", "p1", "owner", 1, 281, status=409, code="stale-task")
        self.check("collision", "p1", "verifier", 2, 280, status=409, code="check-slot-used")
        self.assertEqual([item["id"] for item in self.get("/work/work")["checks"]], ["onsite"])

    def test_claim_race_keeps_only_successful_owner_and_audit(self):
        self.actionable()
        self.open()
        route = "/work/work/actions"
        actors = ("tech-a", "tech-b")
        def claim(actor):
            return self.client.post(route, json={"action": "claim", "actor": actor, "at": 270,
                                                 "revision": 0, "note": "轮值"})
        with ThreadPoolExecutor(max_workers=2) as executor:
            replies = list(executor.map(claim, actors))
        self.assertEqual(sorted(reply.status_code for reply in replies), [200, 409])
        chosen = next(reply.json()["owner"] for reply in replies if reply.status_code == 200)
        self.assertEqual(self.get("/work/work")["owner"], chosen)
        events = self.get("/audit?kind=work&entity=work")["entries"]
        self.assertEqual([event["action"] for event in events], ["opened", "claim"])
        self.assertEqual(events[-1]["detail"]["actor"], chosen)

    def test_new_claim_round_does_not_reuse_previous_observations(self):
        self.actionable()
        self.open()
        self.action("claim", "owner", 0, 270)
        self.pairs()
        self.action("release", "owner", 5, 290)
        second = self.action("claim", "owner", 6, 295)
        self.assertEqual(second["round"], 2)
        rejected = self.action("close", "verifier", 7, 300, status=409, code="insufficient-checks")
        self.assertIn("p1=need-two-technicians", rejected["message"])
        self.assertEqual(len(self.get("/work/work")["checks"]), 4)

    def test_deadline_extension_changes_queue_without_reassigning(self):
        self.actionable()
        self.open(due=300)
        self.action("claim", "owner", 0, 270)
        self.pairs()
        self.action("close", "verifier", 5, 300, status=409, code="task-overdue")
        self.assertEqual(self.get("/zones/zone/handover?now=300")["counts_on_page"], {"overdue": 1})
        self.action("renew", "other", 5, 310, due=350, status=409, code="not-owner")
        self.action("renew", "owner", 5, 310, due=350)
        work = self.get("/work/work")
        self.assertEqual((work["round"], work["due"], work["owner"]), (1, 350, "owner"))
        self.assertEqual(self.open(due=300)["due"], 350)
        self.action("close", "verifier", 6, 320)
        self.assertEqual(self.get("/zones/zone/handover?now=350")["counts_on_page"], {"ready-to-issue": 1})

    def test_latest_outside_or_disagreeing_checks_block_then_recover(self):
        self.actionable()
        self.open()
        self.action("claim", "owner", 0, 270)
        self.pairs()
        self.check("p1-recheck", "p1", "verifier", 5, 290, value="1.6")
        reject = self.action("close", "verifier", 6, 295, status=409, code="insufficient-checks")
        self.assertIn("p1=methods-disagree", reject["message"])
        self.check("p1-outside", "p1", "verifier", 6, 296, value="4")
        reject = self.action("close", "verifier", 7, 297, status=409, code="insufficient-checks")
        self.assertIn("p1=outside-normal-band", reject["message"])
        self.check("p1-final", "p1", "verifier", 7, 298)
        self.action("close", "owner", 8, 299, status=409, code="independent-verifier")
        self.action("close", "verifier", 8, 300)
        report = self.issue()
        self.assertEqual(report["body"]["fieldwork"]["closure"]["p1"], ["p1-owner", "p1-final"])
        self.assertNotIn("p1-outside", [check["id"] for check in report["body"]["fieldwork"]["checks"]])

    def test_same_method_or_reverse_operator_order_blocks_signoff(self):
        self.actionable()
        self.open()
        self.action("claim", "owner", 0, 270)
        self.check("s1", "p1", "verifier", 1, 280)
        self.check("s2", "p1", "owner", 2, 281)
        self.check("s3", "p2", "owner", 3, 282)
        self.check("s4", "p2", "verifier", 4, 283, method="dial-gauge")
        reject = self.action("close", "verifier", 5, 290, status=409, code="insufficient-checks")
        self.assertIn("p1=verification-order", reject["message"])
        self.assertIn("p2=need-different-methods", reject["message"])
        self.check("s5", "p2", "verifier", 5, 291, error="0.6", status=422, code="imprecise-check")
        self.check("s6", "p3", "owner", 5, 291, status=409, code="outside-task")

    def test_report_body_and_actual_receipt_are_destination_bound(self):
        self.fixture()
        self.wave()
        self.review()
        first = self.issue()
        second = self.issue("for-city", "city")
        self.assertNotEqual(first["digest"], second["digest"])
        self.issue("duplicate-for-desk", status=409, code="already-issued")
        self.receive(first, destination="city", status=409, code="scope-mismatch")
        self.receive(first, digest=second["digest"], status=409, code="scope-mismatch")
        self.receive(first, when=319, status=409, code="receipt-before-issue")
        accepted = self.receive(first)
        self.assertEqual(self.receive(first), accepted)
        self.receive(first, when=341, status=409, code="receipt-conflict")
        self.receive(second, status=409, code="receipt-in-use")
        self.assertEqual(self.get("/reports/for-city")["state"], "issued")
        self.assertEqual(self.get("/destinations/city/outbox?pending=true")["entries"][0]["id"], "for-city")
        self.assertEqual(len(self.get("/audit?kind=report&entity=report")["entries"]), 2)

    def test_receiver_rejects_tampered_files_and_wrong_scope(self):
        self.fixture()
        self.wave()
        self.review()
        report = self.issue()
        altered = deepcopy(report)
        altered["body"]["review"]["body"]["minimum_points"] = 1
        with self.assertRaises(RuleError) as error:
            inspect(altered, "desk")
        self.assertEqual(error.exception.code, "body-changed")
        with self.assertRaises(RuleError) as error:
            inspect(report, "city")
        self.assertEqual(error.exception.code, "wrong-destination")
        path = self.path.parent / "broken.json"
        path.write_bytes(b"\xff")
        with self.assertRaises(RuleError) as error:
            load_envelope(path)
        self.assertEqual(error.exception.code, "invalid-file")
        self.assertEqual(inspect(report, "desk")["id"], "report")

    def test_handover_pages_and_first_audit_cursor(self):
        self.fixture()
        self.wave()
        first = self.review()
        second = self.review(name="r2")
        page = self.get("/zones/zone/handover?now=300&limit=1")
        tail = self.get(f"/zones/zone/handover?now=300&limit=1&after={page['cursor']}")
        self.assertEqual(page["entries"][0]["review"], first["id"])
        self.assertEqual(tail["entries"][0]["review"], second["id"])
        self.assertIsNone(tail["cursor"])
        audit = self.get("/audit?limit=1")
        later = self.get(f"/audit?limit=1&after={audit['cursor']}")
        self.assertGreater(later["entries"][0]["ordinal"], audit["entries"][0]["ordinal"])
