import configparser
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import processor
import notifyer


class DigestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.source = root / "source.json"
        self.pending = root / "pending.json"
        self.sent = root / "sent.json"
        self.cfg = configparser.ConfigParser()
        self.cfg["pipeline"] = {"formatted_file": str(self.pending), "sent_hashes_file": str(self.sent)}
        self.cfg["telegram"] = {"chat_id": "test-chat"}
        for module in (processor, notifyer):
            p = patch.object(module, "config", self.cfg)
            p.start()
            self.addCleanup(p.stop)
        self.job = {"title": "ML Engineer", "employer": "Company", "description": "Build models",
                    "source": "Example", "location": "Remote", "url": "https://example.test/job/1"}
        self.other = dict(self.job, title="Data Engineer", url="https://example.test/job/2")

    def list_jobs(self, jobs):
        self.source.write_text(json.dumps(jobs))

    def test_luna_uses_no_reasoning_and_bounded_output(self):
        client = Mock()
        client.chat.completions.create.return_value = types.SimpleNamespace(
            choices=[types.SimpleNamespace(message=types.SimpleNamespace(content="Build ML systems."))])
        with patch.dict(os.environ, {}, clear=True):
            processor._summarize(client, self.job)
        kwargs = client.chat.completions.create.call_args.kwargs
        self.assertEqual(kwargs["model"], "gpt-6-luna")
        self.assertEqual(kwargs["reasoning_effort"], "none")
        self.assertEqual(kwargs["max_completion_tokens"], 220)

    def test_real_sdk_serializes_luna_request_without_network(self):
        import httpx2 as httpx
        from openai import OpenAI
        requests = []
        def transport(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json={
                "id": "test", "object": "chat.completion", "created": 1,
                "model": "gpt-6-luna", "choices": [{"index": 0, "finish_reason": "stop",
                "message": {"role": "assistant", "content": "Build models."}}]})
        with httpx.Client(transport=httpx.MockTransport(transport)) as http:
            client = OpenAI(api_key="test", http_client=http, max_retries=0)
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(processor._summarize(client, self.job), "Build models.")
        self.assertEqual(requests[0]["model"], "gpt-6-luna")
        self.assertEqual(requests[0]["reasoning_effort"], "none")
        self.assertEqual(requests[0]["max_completion_tokens"], 220)

    def test_model_failure_falls_back_and_stages_not_sent(self):
        self.list_jobs([self.job, self.other])
        client = Mock()
        client.chat.completions.create.side_effect = RuntimeError("model unavailable")
        with patch.object(processor, "_new_model_client", return_value=client):
            processor.processor(self.source)
        self.assertEqual(client.chat.completions.create.call_count, 1)
        rows = processor._load_pending()
        self.assertEqual(len(rows), 2)
        self.assertIn("Build models", rows[0]["text"])
        self.assertIn(self.job["url"], rows[0]["text"])
        self.assertFalse(self.sent.exists())

    def test_successful_summary_with_literal_metadata(self):
        self.list_jobs([self.job])
        client = Mock()
        with patch.object(processor, "_new_model_client", return_value=client),                 patch.object(processor, "_summarize", return_value="Develop models."):
            processor.processor(self.source)
        text = processor._load_pending()[0]["text"]
        self.assertIn("Develop models.", text)
        self.assertIn("Company", text)
        self.assertIn(self.job["url"], text)
        self.assertEqual(processor._load_sent_hashes(), set())

    def test_missing_fields_and_length(self):
        text = processor._format({"description": "x" * 10000, "url": "https://example.test/" + "x" * 700,
                                  "title": "t" * 300, "employer": None})
        self.assertLessEqual(len(text), 2000)
        self.assertIn("Company not provided", text)
        self.assertTrue(text.endswith("x" * 700))
        self.assertNotIn("javascript:", processor._format({"url": "javascript:alert(1)"}))

    def test_dedup_and_partial_delivery_retry_when_source_empty(self):
        self.list_jobs([self.job, self.job, self.other])
        with patch.object(processor, "_new_model_client", side_effect=RuntimeError):
            processor.processor(self.source)
        self.assertEqual(len(processor._load_pending()), 2)
        with patch.dict(os.environ, {"TELEGRAM_API_KEY": "fake"}),                 patch.object(notifyer, "_deliver", side_effect=[True, False]), patch.object(notifyer.time, "sleep"):
            with self.assertRaises(RuntimeError):
                notifyer.notifier()
        self.assertEqual(processor._load_sent_hashes(), {processor._job_hash(self.job)})
        self.list_jobs([])
        with patch.object(processor, "_new_model_client") as create:
            processor.processor(self.source)
            create.assert_not_called()
        self.assertEqual([x["hash"] for x in processor._load_pending()], [processor._job_hash(self.other)])
        with patch.dict(os.environ, {"TELEGRAM_API_KEY": "fake"}),                 patch.object(notifyer, "_deliver", return_value=True) as delivery:
            notifyer.notifier()
            self.assertEqual(delivery.call_count, 1)
        self.assertEqual(len(processor._load_sent_hashes()), 2)
        self.assertEqual(processor._load_pending(), [])

    def test_staged_acknowledged_record_does_not_resend(self):
        h = processor._job_hash(self.job)
        processor._save_pending([{"hash": h, "text": "previously delivered"}])
        processor._save_sent_hashes({h})
        with patch.object(notifyer, "_deliver") as delivery:
            notifyer.notifier()
            delivery.assert_not_called()
        self.assertEqual(processor._load_pending(), [])

    def test_legacy_sent_hashes_preserved_and_stale_message_ignored(self):
        h = processor._job_hash(self.job)
        processor._save_sent_hashes({h})
        self.pending.write_text(json.dumps(["legacy message"]))
        self.list_jobs([self.job])
        with patch.object(processor, "_new_model_client") as create:
            processor.processor(self.source)
            create.assert_not_called()
        self.assertEqual(processor._load_sent_hashes(), {h})
        self.assertEqual(processor._load_pending(), [])

    def test_empty_jobs_normal_success_without_credentials(self):
        self.list_jobs([])
        with patch.dict(os.environ, {}, clear=True), patch.object(processor, "_new_model_client") as create:
            processor.processor(self.source)
            notifyer.notifier()
            create.assert_not_called()
        self.assertEqual(processor._load_pending(), [])

    def test_http_200_without_telegram_ok_not_confirmed(self):
        response = Mock(status_code=200)
        response.json.return_value = {"ok": False}
        with patch.object(notifyer.requests, "post", return_value=response):
            self.assertFalse(notifyer._deliver("https://example.test", {}))
        response.json.return_value = {"ok": True}
        with patch.object(notifyer.requests, "post", return_value=response):
            self.assertTrue(notifyer._deliver("https://example.test", {}))

    def test_missing_credentials_keeps_pending(self):
        processor._save_pending([{"hash": "h", "text": "pending"}])
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                notifyer.notifier()
        self.assertEqual(processor._load_pending()[0]["hash"], "h")

    def test_corrupted_sent_file_fails_closed(self):
        self.sent.write_text("not-json")
        self.list_jobs([self.job])
        with self.assertRaises(json.JSONDecodeError):
            processor.processor(self.source)


class PipelineEntryPointTests(unittest.TestCase):
    def test_run_propagates_processor_and_notifier_failures(self):
        # The entry point uses stubs for browser scrapers; no scraping or network.
        modules = {}
        for name in ("indeed_scraper", "jobberman_scraper", "linkedin_scraper"):
            modules[name] = types.SimpleNamespace(**{name: Mock()})
        with patch.dict(sys.modules, modules):
            import main
            fake_scrape = {"test": ("test", Mock(), "test.json")}
            with patch.object(main, "SCRAPERS", fake_scrape), patch.object(main, "merge") as merge:
                with patch.object(main, "processor", side_effect=RuntimeError("failed")), patch.object(main, "notifier") as notify:
                    with self.assertRaises(RuntimeError):
                        main.run(["test"])
                    notify.assert_not_called()
                with patch.object(main, "processor"), patch.object(main, "notifier", side_effect=RuntimeError("failed")):
                    with self.assertRaises(RuntimeError):
                        main.run(["test"])
                with patch.object(main, "processor"), patch.object(main, "notifier"):
                    main.run(["test"])
                merge.assert_called()


if __name__ == "__main__":
    unittest.main()
