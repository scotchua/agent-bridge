"""Synthetic localhost tests for the optional Ollama MCP worker."""
import io
import json
import os
import queue
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.client import IncompleteRead
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from agent_bridge.local_worker import (MAX_MCP_LINE_BYTES, MAX_OUTPUT_CHARS,
                                       METADATA_TIMEOUT_SECONDS, LocalWorkerServer,
                                       validate_endpoint)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import verification_capabilities


class _Ollama(BaseHTTPRequestHandler):
    received = None
    show_response = {"details": {"format": "gguf", "family": "synthetic"}}
    generate_response = {"model": "actual-model", "response": "local draft", "done": True}
    redirect_show = False
    delay = 0.0
    release = threading.Event()
    refuse_think = False
    asked = []
    traffic = []
    status_answers = []
    status_delay = 0.0
    status_length = None

    def do_GET(self):
        fixture = type(self)
        size = int(self.headers.get("Content-Length", 0))
        fixture.traffic.append(("GET", self.path, self.rfile.read(size).decode()))
        if self.path != "/api/status":
            self.send_error(404)
            return
        code, body = fixture.status_answers.pop(0) if fixture.status_answers else (
            200, b'{"cloud":{"disabled":true}}')
        fixture.release.wait(fixture.status_delay)
        self.respond(code, body, fixture.status_length)

    def do_POST(self):
        size = int(self.headers["Content-Length"])
        request = json.loads(self.rfile.read(size))
        type(self).traffic.append(("POST", self.path, request))
        if self.path == "/api/show" and type(self).redirect_show:
            self.send_response(302)
            self.send_header("Location", "/redirected")
            self.end_headers()
            return
        if self.path == "/api/show":
            body = json.dumps(type(self).show_response).encode()
        else:
            type(self).received = (self.path, request)
            type(self).asked.append(request)
            if type(self).refuse_think and "think" in request:
                self.send_error(400)
                return
            body = json.dumps(type(self).generate_response).encode()
            type(self).release.wait(type(self).delay)
        self.respond(200, body)

    def respond(self, code, body, content_length=None):
        try:
            self.send_response(code)
            if code == 302:
                self.send_header("Location", "/redirected")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body) if content_length is None else content_length))
            self.end_headers()
            self.wfile.write(body)
        except ConnectionError:
            pass  # the worker gave up first

    def log_message(self, *args):
        pass


class LocalWorkerTests(unittest.TestCase):
    def setUp(self):
        verification_capabilities.requires_loopback(self)
        _Ollama.received = None
        _Ollama.show_response = {"details": {"format": "gguf", "family": "synthetic"}}
        _Ollama.generate_response = {"model": "actual-model", "response": "local draft", "done": True}
        _Ollama.redirect_show = False
        _Ollama.delay = 0.0
        _Ollama.release = threading.Event()
        _Ollama.refuse_think = False
        _Ollama.asked = []
        _Ollama.traffic = []
        _Ollama.status_answers = []
        _Ollama.status_delay = 0.0
        _Ollama.status_length = None
        try:
            self.http = ThreadingHTTPServer(("127.0.0.1", 0), _Ollama)
        except PermissionError:
            self.skipTest("loopback bind is not permitted")
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()
        self.endpoint = "http://127.0.0.1:%s" % self.http.server_port

    def tearDown(self):
        _Ollama.release.set()
        self.http.shutdown()
        self.http.server_close()
        self.thread.join()

    def call(self, server, name, arguments):
        return server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": name, "arguments": arguments}})["result"]

    def test_endpoint_refuses_remote_and_decorated_urls(self):
        for value in ("https://127.0.0.1:11434", "http://example.com:11434",
                      "http://127.0.0.1:11434/path", "http://a@127.0.0.1:11434",
                      "http://127.0.0.1:11434?x=1"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    validate_endpoint(value)
        self.assertEqual(validate_endpoint("http://localhost:11434"), "http://127.0.0.1:11434")

    def test_info_checks_local_metadata_without_sending_source_text(self):
        result = self.call(LocalWorkerServer(self.endpoint, "chosen"), "local_worker_info", {})
        self.assertTrue(result["structuredContent"]["ok"])
        self.assertEqual(result["structuredContent"]["model_admission"], "metadata_checked")
        self.assertIsNone(_Ollama.received)

    def draft(self, server, **extra):
        return self.call(server, "local_worker_process", {
            "task": "summary", "text": "synthetic", "instructions": "One line.",
            "source_classification": "synthetic", "purpose": "test",
            "caller": "claude", **extra})["structuredContent"]

    def guarded_draft(self, server, **extra):
        result = self.call(server, "local_worker_process", {
            "task": "summary", "text": "example client source", "instructions": "example private instructions",
            "source_classification": "client_derived", "purpose": "work", "caller": "gemini", **extra})
        if result["isError"]:
            self.assert_no_private_text(result)
        return result["structuredContent"]

    def assert_no_private_text(self, payload):
        wire = json.dumps(payload)
        for private in ("example client source", "example private instructions", "example private answer"):
            self.assertNotIn(private, wire)

    def assert_metadata_only(self, status_checked):
        expected = [("POST", "/api/show", {"model": "chosen"})]
        if status_checked:
            expected.append(("GET", "/api/status", ""))
        self.assertEqual(_Ollama.traffic, expected)
        self.assert_no_private_text(_Ollama.traffic)

    def test_only_enabled_labels_and_callers_are_advertised(self):
        public = ["synthetic", "public"]
        for internal, client, labels in (
                (False, False, public), (False, True, public + ["client_derived"]),
                (True, False, public + ["internal", "internal_nonclient"]),
                (True, True, public + ["internal", "internal_nonclient", "client_derived"])):
            with self.subTest(internal=internal, client=client):
                server = LocalWorkerServer(self.endpoint, "chosen", allow_internal=internal,
                                           allow_client_data=client)
                tool = server.tools["local_worker_process"]
                fields = tool["inputSchema"]["properties"]
                self.assertEqual(fields["source_classification"]["enum"], labels)
                self.assertIn(", ".join(labels), fields["source_classification"]["description"])
                self.assertIn("gemini", fields["caller"]["enum"])
                self.assertIn("does not hide the text", tool["description"])
                self.assertEqual("Label anything with client information client_derived" in tool["description"], client)
                self.assertEqual("refuses client work" in tool["description"], not client)

    def test_client_opt_in_and_internal_alias_are_independent(self):
        server = LocalWorkerServer(self.endpoint, "chosen", allow_internal=True)
        self.assertEqual(self.guarded_draft(server)["error"], "classification_refused")
        client_server = LocalWorkerServer(self.endpoint, "chosen", allow_client_data=True)
        for label in ("internal", "internal_nonclient"):
            self.assertEqual(self.guarded_draft(client_server, source_classification=label)["error"],
                             "classification_refused")
        self.assertEqual(_Ollama.traffic, [])
        alias = self.guarded_draft(server, source_classification="internal_nonclient")
        self.assertEqual(alias["metadata"]["source_classification"], "internal")
        self.assertEqual([path for _, path, _ in _Ollama.traffic], ["/api/show", "/api/generate"])

    def test_client_uses_loopback_and_checks_model_then_cloud_then_sends_text(self):
        _Ollama.generate_response["model"] = "chosen:latest"
        with patch.dict(os.environ, {"HTTP_PROXY": "http://example.invalid:9",
                                     "http_proxy": "http://example.invalid:9", "NO_PROXY": "", "no_proxy": ""}):
            answer = self.guarded_draft(LocalWorkerServer(self.endpoint, "chosen", allow_client_data=True),
                                        risk_flags=["client_derived"])
        self.assertEqual(answer["output"], "local draft")
        self.assertEqual(answer["metadata"]["caller"], "gemini")
        self.assertEqual(answer["metadata"]["source_classification"], "client_derived")
        self.assertEqual(answer["metadata"]["actual_model"], "chosen:latest")
        method, path, payload = _Ollama.traffic.pop()
        self.assertEqual((method, path), ("POST", "/api/generate"))
        self.assertIn("example client source", payload["prompt"])
        self.assertIn("example private instructions", payload["prompt"])
        self.assert_metadata_only(status_checked=True)

    def test_client_model_refusals_never_reach_status_or_generation(self):
        client_server = LocalWorkerServer(self.endpoint, "chosen", allow_client_data=True)
        for model, metadata, redirect in (
                ("chosen-cloud", {}, False), ("chosen", {"details": {"format": "unknown"}}, False),
                ("chosen", {"details": {"format": "gguf"}, "remote_model": "elsewhere"}, False),
                ("chosen", {"details": {"format": "gguf"}}, True)):
            with self.subTest(model=model, metadata=metadata, redirect=redirect):
                _Ollama.traffic.clear()
                _Ollama.show_response, _Ollama.redirect_show = metadata, redirect
                server = (client_server if model == "chosen" else
                          LocalWorkerServer(self.endpoint, model, allow_client_data=True))
                self.assertEqual(self.guarded_draft(server)["error"], "local_model_refused")
                if model == "chosen":
                    self.assert_metadata_only(status_checked=False)
                else:
                    self.assertEqual(_Ollama.traffic, [])

    def test_once_client_work_is_on_every_label_needs_cloud_off(self):
        server = LocalWorkerServer(self.endpoint, "chosen", allow_internal=True, allow_client_data=True)
        _Ollama.generate_response["model"] = "chosen"
        for label in ("synthetic", "public", "internal", "client_derived"):
            with self.subTest(label=label):
                _Ollama.traffic.clear()
                _Ollama.status_answers = [(200, b'{"cloud":{"disabled":false}}')]
                self.assertEqual(self.guarded_draft(server, source_classification=label)["error"], "cloud_not_off")
                self.assert_metadata_only(status_checked=True)
                self.assertTrue(self.guarded_draft(server, source_classification=label)["ok"])

    def test_client_draft_is_withheld_when_the_answer_shows_a_cloud_model(self):
        server = LocalWorkerServer(self.endpoint, "chosen", allow_client_data=True)
        for sign in ({"remote_model": "elsewhere"}, {"remote_host": "https://example.invalid"}):
            with self.subTest(sign=sign):
                _Ollama.generate_response = {"model": "chosen", "response": "example private answer", "done": True, **sign}
                answer = self.guarded_draft(server)
                self.assertEqual(answer["error"], "local_model_error")
                self.assertNotIn("output", answer)

    def test_client_requires_http_200_and_an_exact_true_cloud_disabled_field(self):
        server = LocalWorkerServer(self.endpoint, "chosen", allow_client_data=True)
        for code, body, update in (
                (404, b"not found", True), (302, b'{"cloud":{"disabled":true}}', False),
                (201, b'{"cloud":{"disabled":true}}', False), (200, b"{}", True),
                (200, b'{"cloud":{}}', True), (200, b'{"cloud":[]}', True),
                (200, b'{"cloud":{"disabled":false}}', False),
                (200, b'{"cloud":{"disabled":1}}', False),
                (200, b'{"cloud":{"disabled":"true"}}', False),
                (200, b'{"cloud":{"disabled":null}}', False),
                (200, b'[{"cloud":{"disabled":true}}]', False),
                (200, b"example client source", False), (200, b"\xff", False),
                (200, b'{"cloud":{"disabled":true}}' + b" " * 1_048_576, False)):
            with self.subTest(code=code, body=body[:50]):
                _Ollama.traffic.clear()
                _Ollama.status_answers = [(code, body)]
                answer = self.guarded_draft(server)
                self.assertEqual(answer["error"], "cloud_not_off")
                self.assertIn("turn Cloud off, restart Ollama and try again", answer["detail"])
                self.assertEqual("Update Ollama first" in answer["detail"], update)
                self.assert_metadata_only(status_checked=True)

    def test_client_status_timeout_refuses_before_sending_text(self):
        _Ollama.status_delay = 30
        server = LocalWorkerServer(self.endpoint, "chosen", allow_client_data=True, timeout_seconds=1)
        self.assertEqual(self.guarded_draft(server)["error"], "cloud_not_off")
        self.assert_metadata_only(status_checked=True)

    def test_client_refuses_a_truncated_status_even_if_it_contains_valid_json(self):
        _Ollama.status_length = 100
        server = LocalWorkerServer(self.endpoint, "chosen", allow_client_data=True)
        self.assertEqual(self.guarded_draft(server)["error"], "cloud_not_off")
        self.assert_metadata_only(status_checked=True)

    def test_client_checks_cloud_again_before_a_retry(self):
        _Ollama.show_response["capabilities"] = ["thinking"]
        _Ollama.generate_response["model"] = "chosen"
        _Ollama.refuse_think = True
        server = LocalWorkerServer(self.endpoint, "chosen", allow_client_data=True)
        for still_off in (False, True):
            with self.subTest(still_off=still_off):
                _Ollama.traffic.clear()
                _Ollama.asked.clear()
                _Ollama.status_answers = [(200, json.dumps({"cloud": {"disabled": setting}}).encode())
                                          for setting in (True, still_off)]
                answer = self.guarded_draft(server)
                self.assertEqual(answer["ok"], still_off)
                expected = [("POST", "/api/show"), ("GET", "/api/status"),
                            ("POST", "/api/generate"), ("GET", "/api/status")]
                if still_off:
                    expected.append(("POST", "/api/generate"))
                    self.assertNotIn("think", _Ollama.asked[1])
                else:
                    self.assertEqual(answer["error"], "cloud_not_off")
                    self.assertEqual(len(_Ollama.asked), 1)
                self.assertIs(_Ollama.asked[0]["think"], False)
                self.assertEqual([(method, path) for method, path, _ in _Ollama.traffic], expected)
                self.assert_no_private_text([body for _, path, body in _Ollama.traffic if path != "/api/generate"])

    def test_client_draft_is_withheld_for_a_missing_wrong_or_mistagged_model(self):
        server = LocalWorkerServer(self.endpoint, "chosen:v2", allow_client_data=True)
        for name in (None, False, [], "chosen", "chosen:v2:latest", "example private answer"):
            with self.subTest(name=name):
                _Ollama.generate_response = {"response": "example private answer", "done": True}
                if name is not None:
                    _Ollama.generate_response["model"] = name
                answer = self.guarded_draft(server)
                self.assertEqual(answer["error"], "local_model_error")
                self.assertNotIn("output", answer)
        _Ollama.generate_response["model"] = "chosen:v2"
        self.assertTrue(self.guarded_draft(server)["ok"])

    def test_risk_flags_are_checked_for_all_labels_before_any_http(self):
        server = LocalWorkerServer(self.endpoint, "chosen", allow_client_data=True, allow_internal=True)
        for label in ("synthetic", "public", "internal", "internal_nonclient", "client_derived"):
            for flag in ("confidential", "exact_sensitive_identifiers", "external_side_effects",
                         "licensed_review", "professional_judgment"):
                with self.subTest(label=label, flag=flag):
                    answer = self.guarded_draft(server, source_classification=label, risk_flags=[flag])
                    self.assertEqual(answer["error"], "prohibited_risk_flags")
            invalid = [None, True, {}, "client_derived", [False], [[]], ["example client source"]]
            if label != "client_derived":
                invalid.append(["client_derived"])
            for flags in invalid:
                with self.subTest(label=label, flags=flags):
                    answer = self.guarded_draft(server, source_classification=label, risk_flags=flags)
                    self.assertEqual(answer["error"], "risk_flags_invalid")
        self.assertEqual(_Ollama.traffic, [])

    def test_errors_for_all_labels_hide_untrusted_model_data(self):
        server = LocalWorkerServer(self.endpoint, "chosen", allow_client_data=True, allow_internal=True)
        for label in ("synthetic", "public", "internal", "client_derived"):
            with self.subTest(label=label):
                _Ollama.traffic.clear()
                _Ollama.show_response["thinking"] = {"values": ["high", "example client source",
                                                               "example private instructions", "example private answer"]}
                refused = self.guarded_draft(server, source_classification=label, thinking="low")
                self.assertEqual(refused["error"], "thinking_refused")
                self.assert_metadata_only(status_checked=False)
                _Ollama.generate_response = {"model": "chosen", "response": "example private answer", "done": False}
                self.assertEqual(self.guarded_draft(server, source_classification=label)["error"], "local_model_error")

    def test_a_slow_first_answer_is_allowed_while_metadata_stays_quick(self):
        server, waits = LocalWorkerServer(self.endpoint, "chosen"), []
        real = server._post_json

        def post(path, payload, timeout=METADATA_TIMEOUT_SECONDS):
            waits.append((path, timeout))
            return real(path, payload, timeout)
        with patch.object(server, "_post_json", post):
            self.assertTrue(self.draft(server)["ok"])
        self.assertEqual(waits, [("/api/show", 30.0), ("/api/generate", 600.0)])

    def test_reasoning_is_never_returned(self):
        _Ollama.generate_response = {**_Ollama.generate_response, "thinking": "private steps"}
        self.assertNotIn("private steps", json.dumps(self.draft(LocalWorkerServer(self.endpoint, "chosen"))))

    def test_failures_say_what_to_do_next(self):
        _Ollama.delay = 30
        slow = self.draft(LocalWorkerServer(self.endpoint, "chosen", timeout_seconds=1))
        self.assertEqual((slow["error"], slow["detail"]),
                         ("local_model_unavailable",
                          "no answer within 1 seconds; try again, or send less text"))
        server = LocalWorkerServer(self.endpoint, "chosen", timeout_seconds=5)
        for error, detail in ((ConnectionRefusedError(), "Ollama is not running"),
                              (OSError("other"), "OSError"),
                              (IncompleteRead(b""), "IncompleteRead"),
                              (TimeoutError(), "no answer within 5 seconds; try again")):
            with self.subTest(detail=detail), patch.object(server, "_post_json", side_effect=error):
                answer = self.draft(server)["detail"]
                self.assertIn(detail, answer)
                self.assertNotIn("less text", answer)  # nothing had been sent yet

    def test_reasoning_is_turned_off_only_where_the_model_has_it(self):
        self.assertTrue(self.draft(LocalWorkerServer(self.endpoint, "chosen"))["ok"])
        self.assertNotIn("think", _Ollama.asked[-1])
        _Ollama.show_response = {**_Ollama.show_response, "capabilities": ["completion", "thinking"]}
        self.assertTrue(self.draft(LocalWorkerServer(self.endpoint, "chosen"))["ok"])
        self.assertIs(_Ollama.asked[-1]["think"], False)
        _Ollama.refuse_think = True
        self.assertTrue(self.draft(LocalWorkerServer(self.endpoint, "chosen"))["ok"])
        self.assertNotIn("think", _Ollama.asked[-1])

    def test_both_local_model_formats_are_admitted_and_no_other(self):
        server = LocalWorkerServer(self.endpoint, "chosen")
        for stored, admitted in (("gguf", True), ("safetensors", True), ("", False), ("other", False),
                                 (None, False), (["gguf"], False)):
            with self.subTest(format=stored):
                _Ollama.received = None
                _Ollama.show_response = {"details": {"format": stored}}
                self.assertEqual(self.draft(server)["ok"], admitted)
                self.assertEqual(_Ollama.received is not None, admitted)
        _Ollama.received = None
        _Ollama.show_response = {"details": {"format": "safetensors"}, "remote_host": "example.invalid"}
        self.assertEqual(self.draft(server)["error"], "local_model_refused")
        self.assertIsNone(_Ollama.received)

    def thinking_model(self, *values):
        _Ollama.show_response = {"details": {"format": "safetensors"}, "capabilities": ["completion", "thinking"],
                                 "thinking": {"values": list(values), "default": values[-1]}}
        _Ollama.generate_response = {**_Ollama.generate_response, "thinking": "private steps"}
        return LocalWorkerServer(self.endpoint, "chosen")

    def test_a_thinking_level_is_sent_and_reported(self):
        server = self.thinking_model("low", "medium", "high", "xhigh")
        for level in ("low", "medium", "high"):
            with self.subTest(level=level):
                answer = self.draft(server, thinking=level)
                self.assertEqual(_Ollama.asked[-1]["think"], level)
                self.assertEqual(answer["metadata"]["thinking"], level)
                self.assertNotIn("private steps", json.dumps(answer))
        answer = self.draft(server)  # with no level, nothing changes
        self.assertIs(_Ollama.asked[-1]["think"], False)
        self.assertNotIn("thinking", answer["metadata"])

    def test_a_thinking_level_the_model_lacks_is_refused_before_any_text_is_sent(self):
        for shown, said in (({"values": [False, True]}, "lists no thinking levels"), (None, "lists no thinking levels"),
                            ({"values": "low"}, "lists no thinking levels"), ({"values": ["high"]}, "levels are high")):
            with self.subTest(shown=shown):
                server = self.thinking_model("low")
                _Ollama.show_response["thinking"] = shown
                answer = self.draft(server, thinking="low")
                self.assertEqual(answer["error"], "thinking_refused")
                self.assertIn(said, answer["detail"])
                self.assertIsNone(_Ollama.received)
        for level in ("xhigh", "off", "", None, True, ["low"]):
            with self.subTest(level=level):
                self.assertEqual(self.draft(self.thinking_model("low", "xhigh"), thinking=level)["error"], "input_invalid")
                self.assertIsNone(_Ollama.received)

    def test_a_thinking_level_with_no_effect_fails(self):
        server = self.thinking_model("low")
        for thought in ("", None, "  \n", True):
            _Ollama.generate_response = {**_Ollama.generate_response, "thinking": thought}
            self.assertEqual(self.draft(server, thinking="low")["error"], "thinking_ignored")
        _Ollama.generate_response = {**_Ollama.generate_response, "thinking": "steps", "done_reason": "length"}
        self.assertIn("ran out of room", self.draft(server, thinking="low")["detail"])
        self.assertTrue(self.draft(server)["ok"])
        _Ollama.refuse_think, _Ollama.asked = True, []
        self.assertIn("HTTP 400", self.draft(server, thinking="low")["detail"])
        self.assertEqual(len(_Ollama.asked), 1)  # not asked again without the level

    def request(self, number):
        return json.dumps({"jsonrpc": "2.0", "id": number, "method": "tools/call", "params": {
            "name": "local_worker_process", "arguments": {
                "task": "summary", "text": "synthetic", "instructions": "One line.",
                "source_classification": "synthetic", "purpose": "test", "caller": "claude"}}}) + "\n"

    def serving(self, server):
        """Run ``serve`` on a thread. Returns its input lines, its answers and the thread."""
        lines, answers = queue.Queue(), queue.Queue()

        class Input:
            def readline(self, limit):
                return lines.get(timeout=30)

        class Output:
            def write(self, text):
                answers.put(json.loads(text))

            def flush(self):
                pass
        thread = threading.Thread(target=server.serve, args=(Input(), Output()), daemon=True)
        thread.start()
        return lines, answers, thread

    def wait_until_asked(self, times):
        until = time.monotonic() + 10
        while len(_Ollama.asked) < times and time.monotonic() < until:
            time.sleep(0.01)
        self.assertEqual(len(_Ollama.asked), times)

    def cancelled(self, number):
        return json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled",
                           "params": {"requestId": number}}) + "\n"

    def test_a_cancelled_request_stops_and_the_next_one_works(self):
        lines, answers, serving = self.serving(LocalWorkerServer(self.endpoint, "chosen"))
        _Ollama.delay = 60
        lines.put(self.request(1))
        lines.put(self.request(2))
        self.wait_until_asked(1)
        lines.put('{"jsonrpc":"2.0","id":3,"method":"ping"}\n')
        self.assertEqual(answers.get(timeout=10)["id"], 3)  # answered while the model works
        for number in (2, 1):  # one still waiting, then the one in progress
            lines.put(self.cancelled(number))
        _Ollama.delay = 0.0
        lines.put(self.request(4))
        answer = answers.get(timeout=10)
        self.assertEqual((answer["id"], answer["result"]["isError"]), (4, False))
        self.assertEqual(len(_Ollama.asked), 2)
        lines.put("")
        serving.join(10)
        self.assertFalse(serving.is_alive())
        self.assertTrue(answers.empty())

    def test_a_cancel_covers_every_unanswered_call_with_its_id(self):
        lines, answers, serving = self.serving(LocalWorkerServer(self.endpoint, "chosen"))
        _Ollama.delay = 60
        for number in (1, 2, 2):
            lines.put(self.request(number))
        self.wait_until_asked(1)
        lines.put(self.cancelled(2))
        lines.put(self.request(2))  # the id used again, after the cancel
        lines.put('{"jsonrpc":"2.0","id":3,"method":"ping"}\n')
        self.assertEqual(answers.get(timeout=10)["id"], 3)
        _Ollama.release.set()
        self.assertEqual([answers.get(timeout=10)["id"] for _ in range(2)], [1, 2])
        lines.put("")
        serving.join(10)
        self.assertEqual((len(_Ollama.asked), answers.empty()), (2, True))

    def test_a_late_cancel_does_not_stop_the_next_call(self):
        server = LocalWorkerServer(self.endpoint, "chosen")
        case = self

        class Lock:
            """Lets the next call start as soon as the cancel lets go of the lock."""
            inner, watched = threading.Lock(), None

            def __enter__(self):
                self.inner.acquire()

            def __exit__(self, *_):
                self.inner.release()
                if threading.current_thread() is self.watched:
                    self.watched = None
                    first, _Ollama.release = _Ollama.release, threading.Event()
                    first.set()
                    case.wait_until_asked(2)
        server._lock = lock = Lock()
        lines, answers, serving = self.serving(server)
        _Ollama.delay = 60
        lines.put(self.request(1))
        lines.put(self.request(2))
        lines.put('{"jsonrpc":"2.0","id":3,"method":"ping"}\n')
        self.assertEqual(answers.get(timeout=10)["id"], 3)  # both calls are in
        self.wait_until_asked(1)
        lock.watched = serving
        lines.put(self.cancelled(1))
        lines.put('{"jsonrpc":"2.0","id":4,"method":"ping"}\n')
        self.assertEqual(answers.get(timeout=15)["id"], 4)
        _Ollama.release.set()
        answer = answers.get(timeout=10)
        self.assertEqual((answer["id"], answer["result"]["isError"]), (2, False))
        lines.put("")
        serving.join(10)

    def test_a_caller_that_leaves_during_a_call_ends_it(self):
        lines = queue.Queue()

        class Input:
            def readline(self, limit):
                return lines.get(timeout=30)

        class Closed(io.StringIO):
            def write(self, text):
                raise BrokenPipeError
        serving = threading.Thread(target=LocalWorkerServer(self.endpoint, "chosen").serve,
                                   args=(Input(), Closed()), daemon=True)
        serving.start()
        _Ollama.delay = 60
        lines.put(self.request(1))
        self.wait_until_asked(1)
        lines.put('{"jsonrpc":"2.0","id":2,"method":"ping"}\n')
        serving.join(10)
        self.assertFalse(serving.is_alive())

    def test_a_caller_that_left_ends_the_worker_quietly(self):
        class Closed(io.StringIO):
            def write(self, text):
                raise BrokenPipeError
        server = LocalWorkerServer(self.endpoint, "chosen")
        self.assertEqual(server.serve(io.StringIO(self.request(1) + self.request(2)), Closed()), 0)

    def test_redirect_and_unknown_model_metadata_are_refused(self):
        _Ollama.redirect_show = True
        result = self.call(LocalWorkerServer(self.endpoint, "chosen"), "local_worker_info", {})
        self.assertEqual(result["structuredContent"]["model_admission"], "refused")
        _Ollama.redirect_show = False
        args = {"task": "summary", "text": "public text", "instructions": "brief",
                "source_classification": "public", "purpose": "test", "caller": "codex"}
        for metadata in ({}, {"details": {"format": "unknown"}}):
            _Ollama.show_response = metadata
            result = self.call(LocalWorkerServer(self.endpoint, "chosen"), "local_worker_process", args)
            self.assertEqual(result["structuredContent"]["error"], "local_model_refused")
            self.assertIsNone(_Ollama.received)

    def test_process_posts_only_bounded_ollama_request(self):
        server = LocalWorkerServer(self.endpoint, "chosen")
        args = {"task": "summary", "text": "synthetic source", "instructions": "One sentence.",
                "source_classification": "synthetic", "purpose": "test", "caller": "codex"}
        result = self.call(server, "local_worker_process", args)["structuredContent"]
        self.assertTrue(result["ok"])
        self.assertEqual(result["output"], "local draft")
        self.assertEqual(result["metadata"]["actual_model"], "actual-model")
        self.assertEqual(_Ollama.received[0], "/api/generate")
        self.assertEqual(_Ollama.received[1]["model"], "chosen")
        self.assertFalse(_Ollama.received[1]["stream"])
        _Ollama.generate_response = {"response": "local draft", "done": True}
        result = self.call(server, "local_worker_process", args)["structuredContent"]
        self.assertEqual(result["metadata"]["actual_model"], "unknown")

    def test_proxy_environment_cannot_reroute_loopback_request(self):
        args = {"task": "summary", "text": "public text", "instructions": "brief",
                "source_classification": "public", "purpose": "test", "caller": "codex"}
        with patch.dict(os.environ, {"HTTP_PROXY": "http://example.invalid:9",
                                     "http_proxy": "http://example.invalid:9"}):
            result = self.call(LocalWorkerServer(self.endpoint, "chosen"), "local_worker_process", args)
        self.assertTrue(result["structuredContent"]["ok"])
        self.assertEqual(_Ollama.received[0], "/api/generate")

    def test_output_is_capped_and_surrogates_are_json_safe(self):
        args = {"task": "summary", "text": "public text", "instructions": "brief",
                "source_classification": "public", "purpose": "test", "caller": "codex"}
        _Ollama.generate_response = {"model": "actual-model", "response": "x" * (MAX_OUTPUT_CHARS + 1), "done": True}
        result = self.call(LocalWorkerServer(self.endpoint, "chosen"), "local_worker_process", args)
        payload = result["structuredContent"]
        self.assertEqual(len(payload["output"]), MAX_OUTPUT_CHARS)
        self.assertTrue(payload["metadata"]["output_truncated"])
        self.assertEqual(payload["metadata"]["output_char_count"], MAX_OUTPUT_CHARS + 1)
        _Ollama.generate_response = {"model": "actual-model", "response": "draft\ud800", "done": True}
        result = self.call(LocalWorkerServer(self.endpoint, "chosen"), "local_worker_process", args)
        self.assertIn("\\ud800", result["content"][0]["text"])
        self.assertEqual(json.loads(result["content"][0]["text"])["output"], "draft\ud800")

    def test_surrogate_and_astral_output_cross_real_utf8_stdio(self):
        args = {"task": "summary", "text": "public text", "instructions": "brief",
                "source_classification": "public", "purpose": "test", "caller": "codex"}
        request = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                              "params": {"name": "local_worker_process", "arguments": args}}) + "\n"
        for output in ("draft\ud800", "\U0001f680" * (MAX_OUTPUT_CHARS + 1)):
            _Ollama.generate_response = {"model": "actual-model", "response": output, "done": True}
            buffer = io.BytesIO()
            with io.TextIOWrapper(buffer, encoding="utf-8", errors="strict", newline="\n") as stdout:
                server = LocalWorkerServer(self.endpoint, "chosen")
                self.assertEqual(server.serve(io.StringIO(request), stdout), 0)
                stdout.flush()
                wire = buffer.getvalue()
            self.assertLess(len(wire), MAX_MCP_LINE_BYTES)
            decoded = json.loads(wire.decode("utf-8"))
            self.assertEqual(decoded["result"]["structuredContent"]["output"], output[:MAX_OUTPUT_CHARS])

    def test_deep_metadata_is_refused_before_source_dispatch(self):
        nested = "leaf"
        for _ in range(100):
            nested = [nested]
        _Ollama.show_response = {"details": {"format": "gguf"}, "nested": nested}
        args = {"task": "summary", "text": "public text", "instructions": "brief",
                "source_classification": "public", "purpose": "test", "caller": "codex"}
        result = self.call(LocalWorkerServer(self.endpoint, "chosen"), "local_worker_process", args)
        self.assertEqual(result["structuredContent"]["error"], "local_model_refused")
        self.assertIsNone(_Ollama.received)

    def test_classification_and_size_are_refused_before_http(self):
        base = {"task": "extract", "text": "x", "instructions": "fields",
                "source_classification": "internal", "purpose": "work", "caller": "claude"}
        result = self.call(LocalWorkerServer(self.endpoint, "chosen"), "local_worker_process", base)
        self.assertEqual(result["structuredContent"]["error"], "classification_refused")
        base["source_classification"] = "public"; base["text"] = "x" * 24001
        result = self.call(LocalWorkerServer(self.endpoint, "chosen"), "local_worker_process", base)
        self.assertEqual(result["structuredContent"]["error"], "input_too_large")
        self.assertIsNone(_Ollama.received)

    def test_cloud_model_is_refused_before_prompt_generation(self):
        args = {"task": "summary", "text": "must not leave this process", "instructions": "brief",
                "source_classification": "public", "purpose": "test", "caller": "codex"}
        result = self.call(LocalWorkerServer(self.endpoint, "gpt-oss:120b-cloud"),
                           "local_worker_process", args)["structuredContent"]
        self.assertEqual(result["error"], "local_model_refused")
        self.assertIsNone(_Ollama.received)

    def test_cloud_words_in_template_are_allowed_but_remote_metadata_refuses(self):
        _Ollama.show_response = {"details": {"format": "gguf"}, "template": "cloudy day"}
        args = {"task": "summary", "text": "public text", "instructions": "brief",
                "source_classification": "public", "purpose": "test", "caller": "codex"}
        result = self.call(LocalWorkerServer(self.endpoint, "chosen"), "local_worker_process", args)
        self.assertTrue(result["structuredContent"]["ok"])
        _Ollama.received = None
        _Ollama.show_response = {"details": {"format": "gguf"}, "remote_host": "example.invalid"}
        result = self.call(LocalWorkerServer(self.endpoint, "chosen"), "local_worker_process", args)
        self.assertEqual(result["structuredContent"]["error"], "local_model_refused")
        self.assertIsNone(_Ollama.received)

    def test_incomplete_response_and_invalid_utf8_are_refused(self):
        args = {"task": "summary", "text": "bad\ud800", "instructions": "brief",
                "source_classification": "public", "purpose": "test", "caller": "codex"}
        result = self.call(LocalWorkerServer(self.endpoint, "chosen"), "local_worker_process", args)
        self.assertEqual(result["structuredContent"]["error"], "input_invalid")
        self.assertIsNone(_Ollama.received)
        args["text"] = "public text"
        _Ollama.generate_response = {"model": "actual-model", "response": "partial", "done": False}
        result = self.call(LocalWorkerServer(self.endpoint, "chosen"), "local_worker_process", args)
        self.assertEqual(result["structuredContent"]["error"], "local_model_error")

    def test_mcp_notifications_are_silent_and_stdio_is_json_only(self):
        server = LocalWorkerServer(self.endpoint, "chosen")
        self.assertIsNone(server.handle({"jsonrpc": "2.0", "method": "ping"}))
        stdin = io.StringIO('{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
        stdout = io.StringIO()
        self.assertEqual(server.serve(stdin, stdout), 0)
        self.assertEqual(json.loads(stdout.getvalue())["id"], 1)
        invalid = server.handle({"jsonrpc": "2.0", "id": 2})
        self.assertEqual(invalid["error"]["code"], -32600)

    def test_oversized_nonnewline_request_is_drained_once(self):
        server = LocalWorkerServer(self.endpoint, "chosen")
        stdin = io.StringIO("x" * (MAX_MCP_LINE_BYTES + 1) + "\n" +
                            '{"jsonrpc":"2.0","id":3,"method":"ping"}\n')
        stdout = io.StringIO()
        server.serve(stdin, stdout)
        lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["error"]["code"], -32600)
        self.assertEqual(lines[1]["id"], 3)


if __name__ == "__main__":
    unittest.main()
