"""First-run regressions using synthetic receipt numbers."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import setup_tracker
from tracker import Tracker, cases_from, view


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
            case = {"receipt": "IOE0000000009", "form": "I-485", "submitted": "2025-01-01"}
            setup_tracker.prepare(data, new_case=case)
            self.assertEqual(cases_from(target)[case["receipt"]]["baseline"], {})
            self.assertEqual(len(view(Tracker(data, target), "overview")["cases"]), 1)
            with self.assertRaisesRegex(ValueError, "已添加"):
                setup_tracker.prepare(data, new_case=case)
            self.assertEqual(len(cases_from(target)), 1)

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
