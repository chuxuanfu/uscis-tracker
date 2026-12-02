"""All network responses, times and identifiers in this test suite are synthetic."""
import contextlib
from datetime import datetime, timedelta, timezone
import email.message
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

import intelligence
import local_model
from schemas import REPORT, validate
import setup_tracker
import tracker

SYNTHETIC = ("IOE0000000100", "IOE0000000200", "IOE0000000300")
FORMS = ("I-485", "I-765", "I-131")
OBSERVED = "2025-02-03T04:05:06.123Z"
START = datetime(2026, 12, 2, 3, 24, tzinfo=timezone.utc)
STATUS = "USCIS Is Currently Processing the Case"


def official(receipt, title=STATUS, extras=None):
    return tracker.dump({"case_status": dict(receiptNumber=receipt, formType=FORMS[SYNTHETIC.index(receipt)],
                                            modifiedDate="02-03-2025 04:05:06",
                                            current_case_status_text_en=title, **(extras or {}))}).encode()


def account(receipt=SYNTHETIC[0], timestamp=OBSERVED, events=None, **extras):
    return tracker.dump({"data": dict(receiptNumber=receipt, formType=FORMS[SYNTHETIC.index(receipt)],
                                      updatedAtTimestamp=timestamp, events=events or [], **extras)}).encode()


class Integration(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.path = self.root / "cases.json"
        self.path.write_text(json.dumps([
            dict(receipt=receipt, form=form, submitted="2025-01-01",
                 baseline={"statusTitle": STATUS, "jurisdiction": "NBC", "updatedAtTimestamp": OBSERVED})
            for receipt, form in zip(SYNTHETIC, FORMS)
        ]))
        self.now = START
        self.sent = []
        self.responses = {}
        self.api_hits = []
        self.app = tracker.Tracker(self.root / "data", self.path,
                                   notify_fn=lambda title, body: self.sent.append((title, body)) or True,
                                   clock=lambda: self.now, official_factory=lambda _: self)

    def get(self, receipt):
        self.api_hits.append(receipt)
        value = self.responses.get(receipt, official(receipt))
        if isinstance(value, Exception):
            raise value
        return value

    def ingest(self, *items):
        self.now += timedelta(seconds=5)
        return self.app.run("import", imports=items)

    @contextlib.contextmanager
    def con(self):
        with contextlib.closing(self.app.store.open()) as connection:
            yield connection

    def latest(self, source="account-detail", receipt=SYNTHETIC[0]):
        with self.con() as con:
            return con.execute("SELECT * FROM snapshots WHERE receipt=? AND source=? ORDER BY id DESC LIMIT 1",
                               (receipt, source)).fetchone()

    def test_success_raw_archive_exact_and_no_change(self):
        raw = account()
        self.ingest((raw, "account-detail", None, None))
        self.ingest((raw, "account-detail", None, None))
        self.assertEqual(self.latest()["raw"], raw)
        self.assertEqual(json.loads(self.latest()["diff"]), [])
        self.assertEqual(len(list(self.app.store.path.glob("archive/*/*/*.meta.json"))), 2)
        self.assertFalse(self.sent)

    def test_ordering_duplicates_and_event_removal(self):
        x = dict(eventId="a", eventCode="FTA0", eventTimestamp=OBSERVED)
        y = dict(eventId="b", eventCode="FTA0", eventTimestamp=OBSERVED)
        self.ingest((account(events=[x, y, x]), "account-detail", None, None))
        self.ingest((account(events=[x, x, y]), "account-detail", None, None))
        self.assertFalse(json.loads(self.latest()["diff"]))
        self.ingest((account(events=[y, x]), "account-detail", None, None))
        delta = json.loads(self.latest()["diff"])
        self.assertEqual(delta[0]["before"], [x])
        self.assertEqual(delta[0]["after"], [])
        self.ingest((account(events=[dict(x, eventCode="NEW7"), y]), "account-detail", None, None))
        delta = json.loads(self.latest()["diff"])
        self.assertEqual(delta[0]["path"], ["events", "a", "eventCode"])
        self.assertIn("NEW7", intelligence.knowledge(self.app.store.path))

    def test_silent_update_and_unavailable_status(self):
        self.ingest((account(), "account-detail", None, None))
        self.ingest((account(timestamp="2025-02-04T04:05:06.123Z"), "account-detail", None, None))
        report = json.loads(self.latest()["analysis"])
        self.assertIn("Silent Update 候选", report["flags"])
        self.assertIn("需要同期状态", " ".join(note["text"] for note in report["notes"]))
        self.assertTrue(any("Silent Update" in title for title, _ in self.sent))

    def test_multi_case_timestamps_and_local_full_report(self):
        self.ingest(*[(account(receipt), "account-detail", None, None) for receipt in SYNTHETIC])
        result = self.ingest(*[
            (account(receipt, f"2025-02-04T04:05:0{index}.000Z",
                     [dict(eventId="sim", eventCode="TEST9", eventTimestamp=f"2025-02-04T04:05:0{index}.000Z")]),
             "account-detail", None, None)
            for index, receipt in enumerate(SYNTHETIC)
        ])
        with self.con() as con:
            raw = con.execute("SELECT report FROM runs WHERE id=?", (result["run"],)).fetchone()[0]
        report = json.loads(raw)
        self.assertEqual(len(report["snapshots"]), 3)
        self.assertEqual(report["deep"], "pending")
        self.assertIn("3 个案件", report["local"])
        self.assertIn("间隔 1.000 秒", report["local"])
        self.assertIn("TEST9", report["local"])
        self.assertIn("I-131", report["local"])

    def test_approval_rfe_jurisdiction_action(self):
        self.ingest((tracker.dump({"receiptNumber": SYNTHETIC[0], "statusTitle": STATUS, "jurisdiction": "NBC"}).encode(),
                     "account-status", None, None))
        self.ingest((tracker.dump({"receiptNumber": SYNTHETIC[0], "statusTitle": "Request for Evidence Was Sent",
                                   "jurisdiction": "NSC", "actionRequired": True}).encode(), "account-status", None, None))
        flags = json.loads(self.latest("account-status")["analysis"])["flags"]
        for flag in ("补件", "管辖字段变化", "actionRequired = true"):
            self.assertIn(flag, flags)
        self.app.configure("official", {"fixture": True})
        self.responses[SYNTHETIC[1]] = official(SYNTHETIC[1], "Case Was Approved")
        self.app.run()
        self.assertTrue(any("I-765" in title and "批准" in title for title, _ in self.sent))

    def test_authentication_and_retry(self):
        self.app.configure("official", {"fixture": True})
        self.app.run()
        self.responses[SYNTHETIC[0]] = tracker.SourceError("authentication", "HTTP 401")
        self.app.run()
        self.assertTrue(any("权限" in title for title, _ in self.sent))
        self.assertEqual(self.latest("official")["raw"], official(SYNTHETIC[0]))
        self.assertTrue(tracker.view(self.app, "overview")["cases"][0]["stale"])
        self.api_hits.clear()
        self.app.run()
        self.assertFalse(self.api_hits)
        self.app.retry_auth("official")
        self.responses.clear()
        self.app.run()
        self.assertEqual(self.api_hits, list(SYNTHETIC))
        self.assertFalse(tracker.view(self.app, "overview")["cases"][0]["stale"])

    def test_rate_limit_network_and_forbidden(self):
        self.app.configure("official", {"fixture": True})
        self.app.run()
        self.responses[SYNTHETIC[0]] = tracker.SourceError("limited", "HTTP 429", self.now + timedelta(hours=3))
        self.api_hits.clear()
        self.app.run()
        self.assertEqual(self.api_hits, [SYNTHETIC[0]])
        self.now += timedelta(hours=2)
        self.app.run()
        self.assertEqual(self.api_hits, [SYNTHETIC[0]])
        self.now += timedelta(hours=2)
        self.responses[SYNTHETIC[0]] = tracker.SourceError("network", "offline")
        self.app.run()
        self.assertTrue(any("连续读取失败" in title for title, _ in self.sent))
        self.now += timedelta(hours=4)
        self.responses[SYNTHETIC[0]] = tracker.SourceError("forbidden", "HTTP 403")
        self.app.run()
        hits = list(self.api_hits)
        self.now += timedelta(days=1)
        self.app.run()
        self.assertEqual(hits, self.api_hits)
        self.assertIsNotNone(self.latest("official"))

    def test_crash_recovery_and_pause_resume(self):
        self.ingest((account(), "account-detail", None, None))
        self.app.configure("paused", True)
        self.assertEqual(self.app.run("scheduled")["outcome"], "paused-or-current")
        self.app.store.db.write_bytes(b"intentionally invalid SQLite")
        self.app.configure("paused", False)
        self.assertTrue(self.app.store.check(self.app.store.db))
        self.assertTrue(list(self.app.store.path.glob("tracker.sqlite3.corrupt-*")))
        self.assertEqual(self.latest()["raw"], account())
        self.assertEqual(self.app.run("scheduled")["outcome"], "ok")

    def test_restart_sleep_coalescing_timezone_dst_and_digest(self):
        self.app.store.initialize()
        with self.con() as con, con:
            self.app.store.set(con, "installed", tracker.stamp(self.now))
        self.app.run("scheduled")
        self.assertEqual(self.app.run("scheduled")["outcome"], "paused-or-current")
        self.now += timedelta(hours=13)
        self.assertEqual(self.app.run("scheduled")["outcome"], "ok")
        fresh = tracker.Tracker(self.app.store.path, self.path, clock=lambda: self.now)
        self.assertEqual(fresh.run("scheduled")["outcome"], "paused-or-current")
        with self.con() as con:
            self.assertEqual(con.execute("SELECT count(*) FROM runs").fetchone()[0], 2)
            self.assertEqual(con.execute("SELECT count(*) FROM notifications WHERE kind='daily'").fetchone()[0], 1)
        spring = datetime(2026, 3, 8, 9, 30, tzinfo=timezone.utc)
        self.assertEqual(tracker.next_or_latest_slot(spring, future=True).hour, 11)
        definition = setup_tracker.definitions(self.root / "App.app", self.root / "data")
        slots = definition[tracker.APP_ID + ".worker"]["StartCalendarInterval"]
        self.assertEqual([slot["Hour"] for slot in slots], list(range(0, 24, 2)))

    def test_lock_excludes_second_query(self):
        with self.app.store.lock():
            with self.assertRaises(BlockingIOError):
                self.app.run()

    def test_mail_generic_and_security_exclude(self):
        msg = email.message.EmailMessage()
        msg["From"] = "noreply@uscis.gov"
        msg["Subject"] = "We have taken an action on your case"
        msg["Date"] = "Mon, 3 Feb 2025 04:05:06 +0000"
        msg["Message-ID"] = "<synthetic@example.invalid>"
        msg["Authentication-Results"] = "mx.google.com; dmarc=pass header.from=uscis.gov"
        msg.set_content("Please visit USCIS.")
        item = tracker.read_notice(msg.as_bytes(), self.app.cases, gmail=True)
        self.assertEqual(item[1], [None])
        msg.set_content("Case " + SYNTHETIC[1])
        exact = tracker.read_notice(msg.as_bytes(), self.app.cases, gmail=True)
        self.assertEqual(exact[1], [SYNTHETIC[1]])
        self.app.run("mail-import", messages=[exact, exact])
        self.assertEqual(len(tracker.view(self.app, "timeline")["mail"]), 1)
        msg.replace_header("Subject", "USCIS verification code")
        self.assertIsNone(tracker.read_notice(msg.as_bytes(), self.app.cases))

    def test_structured_simulated_ai_rag_and_version_history(self):
        old = account(applicantName="Synthetic Person", closed=False)
        self.ingest((old, "account-detail", None, None))
        delta = account(timestamp="2025-02-04T04:05:06.123Z",
                        jurisdiction="NSC", actionRequired=True)
        result = self.ingest((delta, "account-detail", None, None))
        model_output = {key: [] for key in REPORT["required"]}
        model_output["summary"] = "模拟中文分析：管辖字段变化，原因未确认。"
        model_output["stages"] = [{"form": form, "text": "缺少官方文书", "confidence": "无法确认", "refs": ["K-status"]}
                                  for form in FORMS]
        with patch.object(intelligence, "Ollama") as fake, patch("local_model.low_power", return_value=False):
            instance = fake.return_value.__enter__.return_value
            instance.chat.return_value = (tracker.dump(model_output), {"input_tokens": 100, "output_tokens": 30})
            self.assertEqual(intelligence.process_deep(self.app, requested=result["run"])["status"], "complete")
            self.assertEqual(intelligence.process_deep(self.app, requested=result["run"])["status"], "complete")
            args = instance.chat.call_args.args
            self.assertIn("K-485", args[0])
            self.assertIn("NSC", args[0])
            self.assertEqual(args[1:], (16384, 2048))
        reports = tracker.view(self.app, "reports")["items"]
        self.assertEqual(len(reports[0]["ai"]), 2)
        self.assertIn("模拟中文分析", reports[0]["ai"][0]["body"])
        self.assertTrue(any("深度分析" in title for title, _ in self.sent))
        self.assertTrue((self.app.store.path / "knowledge.sqlite3").exists())

    def test_report_rejects_fabricated_source_and_incomplete_schema(self):
        report = {key: [] for key in REPORT["required"]}
        report["summary"] = "测试"
        report["confirmed_facts"] = [{"text": "模拟", "refs": ["S-99999"]}]
        packet = {"references": [{"id": "K-status"}], "observations": {}, "cases": []}
        with self.assertRaises(ValueError):
            intelligence.structured_result(tracker.dump(report), packet, set())
        report.pop("summary")
        with self.assertRaises(ValueError):
            validate(REPORT, report)

    def test_transient_model_errors_retry_three_times_and_keep_history(self):
        self.ingest((account(), "account-detail", None, None))
        deployment = self.ingest((account(timestamp="2025-02-04T04:05:06.123Z", jurisdiction="NSC"),
                                  "account-detail", None, None))
        with patch.object(intelligence, "Ollama") as service, patch("local_model.low_power", return_value=False):
            service.return_value.__enter__.side_effect = local_model.InferenceError("interrupted", "模拟模型退出")
            self.assertEqual(intelligence.process_deep(self.app, requested=deployment["run"])["status"], "error")
            self.assertEqual(intelligence.process_deep(self.app, requested=deployment["run"])["status"], "error")
            self.assertEqual(intelligence.process_deep(self.app, requested=deployment["run"])["status"], "stopped")
            self.assertEqual(intelligence.process_deep(self.app)["status"], "没有待分析的案件变更")
        self.assertIsNotNone(self.latest())
        self.assertEqual(tracker.view(self.app, "overview")["cases"][0]["center"], "NSC")

    def test_known_schema_rejects_wrong_types_but_retains_future_fields(self):
        with self.assertRaises(ValueError):
            self.ingest((account(actionRequired="false"), "account-detail", None, None))
        saved = self.ingest((account(unknownNewField={"nested": [1, 2]}), "account-detail", None, None))
        self.assertEqual(saved["snapshots"], 1)
        self.assertIn("unknownNewField", json.loads(self.latest()["normalized"]))

    def test_invalid_json_untracked_receipt_credentials(self):
        with self.assertRaises(ValueError):
            self.ingest((account(sessionToken="do not save"), "account-detail", None, None))
        with self.assertRaises(ValueError):
            self.ingest((b'{"data":{"receiptNumber":"IOE9999999999","events":[]}}', "account-detail", None, None))
        self.assertTrue(not self.app.store.db.exists())


class Transport(unittest.TestCase):
    def test_http_retry_after_and_redirects(self):
        def response(code, headers):
            return urllib.error.HTTPError("https://api.uscis.gov/test", code, "synthetic", headers, io.BytesIO())
        with patch("tracker.urllib.request.build_opener") as opener:
            opener.return_value.open.side_effect = response(429, {"Retry-After": "1800"})
            with self.assertRaises(tracker.SourceError) as ctx:
                tracker.request_json("https://api.uscis.gov/test")
            self.assertEqual(ctx.exception.state, "limited")
            self.assertGreater(ctx.exception.retry, tracker.utcnow() + timedelta(minutes=29))
            opener.return_value.open.side_effect = response(302, {"Location": "https://myaccount.uscis.gov/"})
            with self.assertRaises(tracker.SourceError) as ctx:
                tracker.request_json("https://api.uscis.gov/test")
            self.assertEqual(ctx.exception.state, "authentication")

    def test_token_refresh_once_in_memory(self):
        anonymous = tracker.Official({"client_id": "synthetic", "base_url": "https://api.uscis.gov/case-status",
                                      "token_url": "https://api.uscis.gov/accesstoken"}, secret="synthetic")
        calls = ({"access_token": "dummy"}, tracker.SourceError("authentication", "HTTP 401"),
                 {"access_token": "second"}, official(SYNTHETIC[0]))
        with patch("tracker.request_json", side_effect=calls) as transport:
            self.assertEqual(anonymous.get(SYNTHETIC[0]), official(SYNTHETIC[0]))
            self.assertEqual(transport.call_count, 4)


class LocalModelTests(unittest.TestCase):
    def test_fixed_endpoint_output_constraints_and_telemetry(self):
        import io
        records = [
            {"message": {"content": '{"summary":'}},
            {"message": {"content": '"模拟"}'}},
            {"done": True, "load_duration": 2 * 10**9, "done_reason": "stop",
             "prompt_eval_count": 345, "eval_count": 10, "eval_duration": 10**9},
        ]
        http = io.BytesIO()
        response = io.BytesIO(("\n".join(map(tracker.dump, records)) + "\n").encode())
        with tempfile.TemporaryDirectory() as root:
            service = local_model.Ollama(root, telemetry=False)
            service.info = {"bytes": 16 * local_model.GIB, "digest": "test"}
            service.version = "test"
            sample = {"pressure_level": 1, "pressure_free_percent": 80, "total_bytes": 64 * local_model.GIB,
                      "estimated_reclaimable_bytes": 50 * local_model.GIB, "system_used_proxy_bytes": 14 * local_model.GIB}
            with patch.object(local_model, "connection", return_value=(http, response)) as send, \
                 patch.object(local_model, "memory_sample", return_value=sample), \
                 patch.object(local_model, "local_json", return_value={"models": []}), \
                 patch.object(local_model, "footprint", return_value=12345):
                service.process = type("Process", (), {"pid": 0, "poll": lambda self: None})()
                body, usage = service.chat("fixture", 16384, 2048)
                self.assertEqual(body, '{"summary":"模拟"}')
                _, path, payload = send.call_args.args
                self.assertEqual(path, "/api/chat")
                self.assertEqual(payload["model"], local_model.MODEL)
                self.assertEqual(payload["keep_alive"], 0)
                self.assertTrue(payload["stream"])
                self.assertEqual(payload["format"], REPORT)
                self.assertTrue(usage["confirmed_unloaded"])
                self.assertEqual(usage["model_load_s"], 2.0)
                self.assertEqual(usage["output_tokens_s"], 10)

    def test_quiet_low_power_memory_and_legacy_config(self):
        former = local_model.settings({"backend": "other", "model": "other"})
        self.assertTrue(former["enabled"])
        self.assertNotIn("backend", former)
        daytime = datetime(2026, 12, 1, 20, tzinfo=timezone.utc)
        nighttime = datetime(2026, 12, 2, 7, tzinfo=timezone.utc)
        with patch("local_model.low_power", return_value=True):
            self.assertEqual(local_model.policy(former, automatic=False, when=daytime), (8192, 1200))
            with self.assertRaises(local_model.InferenceError) as ctx:
                local_model.policy(former, automatic=True, when=daytime)
            self.assertEqual(ctx.exception.code, "low_power")
            with self.assertRaises(local_model.InferenceError) as ctx:
                local_model.policy(former, automatic=True, when=nighttime)
            self.assertEqual(ctx.exception.code, "quiet")
        with self.assertRaises(local_model.InferenceError):
            local_model.memory_ok({"pressure_free_percent": 15, "pressure_level": 2})

    def test_knowledge_rag_can_pick_source_for_action_code(self):
        from knowledge_store import retrieve
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            docs = retrieve(path, intelligence.knowledge(path), {"currentActionCode", "actionRequired"},
                            {"FTA0"}, ["I-765"])
        self.assertIn("K-765", {item["id"] for item in docs})
        self.assertTrue(any(item["id"].startswith("E-FTA0") and item["confidence"] == "低" for item in docs))



if __name__ == "__main__":
    unittest.main()
