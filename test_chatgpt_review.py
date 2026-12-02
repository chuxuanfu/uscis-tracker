"""Synthetic local-routing and ChatGPT OAuth tests. No live account or case data is used."""
import contextlib
from datetime import timedelta
import hashlib
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import chatgpt_oauth as oauth
import chatgpt_review as review
import intelligence
from local_model import MODEL
from schemas import REPORT
import test_tracker as fixtures
import tracker


class Routing(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.folder = Path(root.name)
        path = self.folder / "cases.json"
        path.write_text(json.dumps([
            {"form": form, "receipt": receipt, "submitted": "2025-01-01", "baseline": {
                "jurisdiction": "NBC", "statusTitle": fixtures.STATUS, "updatedAtTimestamp": fixtures.OBSERVED}}
            for form, receipt in zip(fixtures.FORMS, fixtures.SYNTHETIC)
        ]))
        self.now = fixtures.START
        self.tracker = tracker.Tracker(self.folder / "store", path, clock=lambda: self.now, notify_fn=lambda *_: True)

    def ingest(self, **fields):
        raw = fixtures.account(**fields)
        self.now += timedelta(seconds=1)
        return self.tracker.run("import", imports=[(raw, "account-detail", None, None)])

    def seed_report(self, run, text="本地 Qwen 测试结论"):
        with contextlib.closing(self.tracker.store.open()) as con, con:
            intelligence.init_ai(con)
            con.execute("""INSERT INTO deep_reports(run_id,created,backend,status,body,sources,usage)
                           VALUES(?,?,?,?,?,?,?)""",
                        (run, tracker.stamp(), MODEL, "complete", tracker.dump({"assessment": {"summary": text}}), "[]", "{}"))

    def test_low_priority_change_gets_qwen_while_identical_input_never_does(self):
        first = self.ingest(formName="Original")
        unchanged = self.ingest(formName="Original")
        changed = self.ingest(formName="Updated")
        self.assertEqual(first["analysis_route"], "python")
        self.assertEqual(unchanged["analysis_route"], "python")
        self.assertEqual(changed["analysis_route"], "local")
        with patch.object(intelligence, "Ollama") as local:
            self.assertEqual(intelligence.process_deep(self.tracker, unchanged["run"])["status"], "没有待分析的案件变更")
            local.assert_not_called()
        items = tracker.view(self.tracker, "reports")["items"]
        self.assertTrue(items[0]["local_needed"])
        self.assertFalse(items[1]["local_needed"])

    def test_review_requires_completed_qwen_and_specific_preview(self):
        self.ingest(formName="Original")
        changed = self.ingest(formName="Updated")["run"]
        with patch.object(review, "access_token") as token:
            with self.assertRaises(oauth.ReviewError):
                review.perform(self.tracker, changed, "a" * 64)
            token.assert_not_called()
            self.seed_report(changed)
            with self.assertRaisesRegex(oauth.ReviewError, "预览已改变"):
                review.perform(self.tracker, changed, "a" * 64)
            token.assert_not_called()

    def test_projection_never_exports_identifiers_free_text_custom_sources_or_exact_times(self):
        self.ingest(jurisdiction="NBC", applicantName="Private Citizen", notices=[])
        changed = self.ingest(jurisdiction="NSC", applicantName="Private Name",
            timestamp="2025-02-05T01:02:09.000Z", statusText="Private USCIS message 999 Main St",
            events=[{"eventId": "PRIVATE-000", "eventCode": "SECRET77", "eventTimestamp": "2025-02-05T01:02:10Z"}],
            notices=[{"name": "Private Recipient", "url": "https://example.invalid/private?x=foo"}],
            privateAttribute={"test": "Internal content"})["run"]
        self.seed_report(changed, "Private Citizen / local model prose")
        (self.tracker.store.path / "knowledge-notes.json").write_text('[{"title":"Private custom citation"}]')
        with patch.object(review, "info", return_value={"connected": True}):
            sent = review.preview(self.tracker, changed)["payload"]
        text = tracker.dump(sent)
        for secret in (*fixtures.SYNTHETIC, "2025-02-05", "Private", "999 Main St", "SECRET77",
                       "https://example.invalid", "privateAttribute", "Internal content"):
            self.assertNotIn(secret, text)
        for fact in ("NBC", "NSC", "未知代码-1", "K-api", "相对事件秒"):
            self.assertIn(fact, text)

    def test_cloud_review_is_explicit_and_saved_beside_the_local_report(self):
        self.ingest(jurisdiction="NBC")
        changed = self.ingest(jurisdiction="NSC")["run"]
        self.seed_report(changed)
        payload, packet = review.projected_packet(self.tracker, changed)
        doc = {key: [] for key in REPORT["required"]}
        doc["summary"] = "独立的模拟 ChatGPT 复核"
        doc["confirmed_facts"] = [{"text": "观察到管辖字段变化", "refs": [next(iter(packet["observations"]))]}]
        doc["stages"] = [{"form": form, "text": "缺少正式依据", "confidence": "无法确认", "refs": ["K-status"]}
                         for form in fixtures.FORMS]
        with patch.object(review, "access_token", return_value="mock-token"),              patch.object(review, "model_for", return_value="gpt-6.1-sol"),              patch.object(review, "response_text", return_value=(tracker.dump(doc), {"model": "gpt-6.1-sol"})) as send:
            result = review.perform(self.tracker, changed, review.fingerprint(payload))
        self.assertEqual(send.call_args.args[3], payload)
        self.assertEqual(result["run"], changed)
        item = tracker.view(self.tracker, "reports")["items"][0]
        self.assertTrue(item["can_review"])
        self.assertEqual([row["backend"] for row in item["ai"]], [review.BACKEND, MODEL])
        self.assertIn("独立的模拟 ChatGPT 复核", item["ai"][0]["body"])
        self.assertIn("本地 Qwen 测试结论", item["ai"][1]["body"])


class OAuthTests(unittest.TestCase):
    def test_callback_validates_url_state_issued_client_and_code(self):
        for query in ("?code=x&state=wrong&client_id=oaiapp_mock",
                      "?code=x&state=right&state=dup&client_id=oaiapp_mock",
                      "?code=x&state=right&client_id=dynamic_agent_client",
                      "?code=x&state=right"):
            self.assertFalse((oauth.callback_result("/auth/callback" + query, "right", None) or {}).get("code"))
        valid = "/auth/callback?code=x&state=right&client_id=oaiapp_mock"
        self.assertEqual(oauth.callback_result(valid, "right", None)["client_id"], "oaiapp_mock")
        self.assertFalse(oauth.callback_result(valid, "right", "oaiapp_other").get("code"))
        self.assertIsNone(oauth.callback_result("/wrong?code=x&state=right&client_id=oaiapp_mock", "right", None))
        self.assertTrue(oauth.callback_result("/auth/callback?state=right&error=access_denied", "right", None)["error"])

    def test_identity_checks_signer_audience_hash_and_nonce(self):
        jwt = lambda values: ".".join((oauth.encoded(b'{"alg":"RS256","kid":"fixture"}'),
            oauth.encoded(tracker.dump(values).encode()), "YQ"))
        claims = {"iss": oauth.ISSUER, "aud": "oaiapp_mock", "sub": "fake-account", "iat": int(time.time()),
                  "exp": int(time.time()) + 60, "nonce": "once",
                  "at_hash": oauth.encoded(hashlib.sha256(b"mock-token").digest()[:16])}
        fake = {"keys": [{"kid": "fixture", "kty": "RSA", "n": "mock", "e": "mock"}]}
        with patch.object(oauth, "discovery", return_value={"jwks_uri": oauth.ISSUER + "/keys"}),              patch.object(oauth, "json_response", return_value=fake):
            verify = lambda _, __: {"valid": True}
            self.assertEqual(oauth.verify_identity(jwt(claims), "oaiapp_mock", "once", "mock-token", verify)["subject"], "fake-account")
            for wrong in (dict(claims, exp=1), dict(claims, nonce="another"), dict(claims, aud="oaiapp_other"),
                          dict(claims, at_hash="mismatch")):
                with self.assertRaises(oauth.ReviewError):
                    oauth.verify_identity(jwt(wrong), "oaiapp_mock", "once", "mock-token", verify)
            with self.assertRaises(oauth.ReviewError):
                oauth.verify_identity(jwt(claims), "oaiapp_mock", "once", "mock-token", lambda *_: {"valid": False})

    def test_refresh_rotates_token_and_requires_plan_scopes(self):
        prior = {"access_token": "old", "refresh_token": "rotate", "client_id": "oaiapp_mock",
                 "expires_at": 1, "scopes": sorted(oauth.PLAN_SCOPES)}
        current = {"access_token": "next", "refresh_token": "replacement", "expires_in": 3600, "token_type": "Bearer"}
        with patch.object(oauth, "credentials", return_value=prior),              patch.object(oauth, "json_response", return_value=current) as exchange,              patch.object(oauth, "native") as native:
            self.assertEqual(oauth.access_token(), "next")
            self.assertEqual(exchange.call_args.kwargs["payload"]["refresh_token"], "rotate")
            self.assertEqual(native.call_args.args[1]["credentials"]["refresh_token"], "replacement")
            self.assertNotIn("scope", exchange.call_args.kwargs["payload"])
        with self.assertRaises(oauth.ReviewError):
            oauth.token_record(dict(current, scope="openid email"), "oaiapp_mock", prior)

    def test_stream_uses_chatgpt_endpoints_with_schema_and_no_api_key_options(self):
        fixtures = [{"type": "response.output_text.delta", "delta": "{\"summary\":\"模拟\"}"},
                    {"type": "response.completed", "response": {"usage": {"input_tokens": 10, "output_tokens": 4}}}]
        encode = lambda events: "".join("data: " + tracker.dump(event) + "\n\n" for event in events).encode()
        with patch.object(oauth, "open_response", return_value=io.BytesIO(encode(fixtures))) as send:
            _, usage = oauth.response_text("gpt-6.1-sol", "oauth-credential", "review", {"safe": True}, REPORT)
        self.assertEqual(usage["input_tokens"], 10)
        self.assertEqual(send.call_args.args[0], "https://api.openai.com/v1/responses")
        request = send.call_args.kwargs["payload"]
        self.assertFalse(request["store"])
        self.assertTrue(request["stream"])
        self.assertEqual(send.call_args.kwargs["token"], "oauth-credential")
        self.assertNotIn("tools", request)
        with patch.object(oauth, "open_response", return_value=io.BytesIO(encode(fixtures[:1]))):
            with self.assertRaises(oauth.ReviewError):
                oauth.response_text("gpt-6.1-sol", "oauth-credential", "review", {"safe": True}, REPORT)
        failure = [{"type": "response.failed", "response": {"error": {"code": "subscription_sharing_usage_limit_exceeded"}}}]
        with patch.object(oauth, "open_response", return_value=io.BytesIO(encode(failure))):
            with self.assertRaises(oauth.ReviewError) as ended:
                oauth.response_text("gpt-6.1-sol", "oauth-credential", "review", {}, REPORT)
            self.assertEqual(ended.exception.kind, "usage")


if __name__ == "__main__":
    unittest.main()
