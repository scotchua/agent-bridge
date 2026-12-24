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

    def do_POST(self):
        size = int(self.headers["Content-Length"])
        request = json.loads(self.rfile.read(size))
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
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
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
