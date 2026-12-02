"""First-run regressions using synthetic receipt numbers."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import setup_tracker
from tracker import SourceError, Tracker, cases_from, dump, view


class FirstRun(unittest.TestCase):
    def test_blank_install_and_first_local_case(self):
        with TemporaryDirectory() as folder:
            data = Path(folder)
            setup_tracker.prepare(data)
            target = data / "cases.json"
            self.assertEqual(cases_from(target), {})
            backend = Tracker(data, target, notify_fn=lambda *_: True)
            self.assertEqual(view(backend, "overview")["cases"], [])
            self.assertEqual(backend.run("scheduled")["outcome"], "no-cases")
            case = {"receipt": "IOE0000000009"}
            setup_tracker.prepare(data, new_case=case)
            self.assertEqual(cases_from(target)[case["receipt"]]["baseline"], {})
            overview, = view(Tracker(data, target), "overview")["cases"]
            self.assertIsNone(overview["form"])
            self.assertIsNone(overview["filed_days"])
            app = Tracker(data, target, official_factory=lambda _: self.fail("Unexpected API call"))
            self.assertEqual(app.run(only_receipt=case["receipt"])["outcome"], "no-source")
            with self.assertRaisesRegex(ValueError, "已添加"):
                setup_tracker.prepare(data, new_case=case)
            self.assertEqual(len(cases_from(target)), 1)

    def test_import_auto_populates_metadata_for_matching_receipt_and_keeps_it_after_restart(self):
        with TemporaryDirectory() as folder:
            data = Path(folder)
            receipt = "IOE0000000009"
            setup_tracker.prepare(data, new_case={"receipt": receipt})
            path = data / "cases.json"
            app = Tracker(data, path, notify_fn=lambda *_: True)
            detail = {"formType": "I-131", "events": [], "submissionDate": "2025-07-12"}

            def ingest(body, *, explicit=None):
                return app.run("import", imports=[(dump({"data": body}).encode(), "account-detail", explicit, None)])

            ingest(detail, explicit=receipt)
            self.assertIsNone(view(Tracker(data, path), "overview")["cases"][0]["submitted"])
            with self.assertRaises(ValueError):
                ingest(dict(detail, receiptNumber="IOE0000000008"), explicit=receipt)
            ingest(dict(detail, receiptNumber=receipt))
            saved, = view(Tracker(data, path), "overview")["cases"]
            self.assertEqual((saved["form"], saved["submitted"]), ("I-131", "2025-07-12"))
            self.assertIsInstance(saved["filed_days"], int)
            with self.assertRaisesRegex(ValueError, "类型"):
                ingest(dict(detail, receiptNumber=receipt, formType="I-485"))
            ingest({"receiptNumber": receipt, "formType": "I-131", "events": []})
            self.assertEqual(view(Tracker(data, path), "overview")["cases"][0]["submitted"], "2025-07-12")

    def test_authorized_api_checks_only_new_receipt_and_uses_only_submitted_date(self):
        with TemporaryDirectory() as folder:
            data = Path(folder)
            first, second = "IOE0000000008", "IOE0000000009"
            for receipt in (first, second):
                setup_tracker.prepare(data, new_case={"receipt": receipt})
            path = data / "cases.json"
            fetched = []
            responses = {}

            class FakeAPI:
                def get(self, receipt):
                    fetched.append(receipt)
                    value = responses[receipt]
                    if isinstance(value, SourceError):
                        raise value
                    return dump({"case_status": dict(value, receiptNumber=receipt, formType="I-765",
                        current_case_status_text_en="Case Was Received", modifiedDate="08-06-2025 17:19:20")}).encode()

            app = Tracker(data, path, notify_fn=lambda *_: True, official_factory=lambda _: FakeAPI())
            def second_case():
                return next(row for row in view(Tracker(data, path), "overview")["cases"] if row["receipt"] == second)

            app.configure("official", {"simulated": True})
            responses[second] = SourceError("limited", "simulated rate limit")
            self.assertEqual(app.run(only_receipt=second)["snapshots"], 0)
            self.assertEqual(app.run(only_receipt=first)["snapshots"], 0)
            self.assertEqual(fetched, [second])
            app.configure("official", {"simulated": True})
            responses[second] = {}
            self.assertEqual(app.run(only_receipt=second)["snapshots"], 1)
            self.assertEqual(second_case()["form"], "I-765")
            self.assertIsNone(second_case()["submitted"])
            self.assertEqual(fetched, [second, second])
            app.configure("official", {"simulated": True})
            responses[second] = {"submittedDate": "05-07-2025 04:28:46"}
            self.assertEqual(app.run(only_receipt=second)["snapshots"], 1)
            result = second_case()
            self.assertEqual((result["form"], result["submitted"]), ("I-765", "2025-05-07"))
            self.assertEqual(fetched, [second, second, second])

    def test_import_merges_without_overwriting_existing_case(self):
        with TemporaryDirectory() as folder:
            data = Path(folder)
            case = {"receipt": "IOE0000000009", "form": "I-485", "submitted": "2025-01-01"}
            setup_tracker.prepare(data, new_case=case)
            config = data / "input.json"
            config.write_text(json.dumps([dict(case, submitted="2025-02-01"),
                                          dict(case, receipt="IOE0000000010", form="I-765")]))
            setup_tracker.prepare(data, incoming=config)
            stored = cases_from(data / "cases.json")
            self.assertEqual(list(stored), ["IOE0000000009", "IOE0000000010"])
            self.assertEqual(stored[case["receipt"]]["submitted"], case["submitted"])


if __name__ == "__main__":
    unittest.main()
