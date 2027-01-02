"""Offline round trips through the normal consultation and Room entry points."""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from harness import FAKES, Sandbox

from agent_bridge import answer_peer_check, broker, config, mcp_server, operator_settings, store
from agent_bridge.backends.answer_only import NO_TOOLS_NOTE
from agent_bridge.chat.__main__ import build_app
from agent_bridge.chat.storage import RoomStore
from agent_bridge.orchestration.execution_queue import ExecutionAdmissionError, ExecutionQueue
from agent_bridge.peer_mcp import PeerServer


class AnswerPeerTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = Sandbox()
        self.addCleanup(self.sandbox.cleanup)
        self.root = Path(self.sandbox.root)
        self.settings = self.root / "operator"
        self.config_path = self.sandbox.config_path
        self.profiles = {}
        for peer in config.ANSWER_ONLY_PEERS:
            profile = self.root / peer
            profile.mkdir()
            if peer == "grok":
                (profile / "auth.json").write_text('{"fixture": true}', encoding="utf-8")
            self.profiles[peer] = profile
            self.sandbox.cfg.raw["peers"][peer] = {
                "enabled": True, "executable": self.sandbox._executable_for(
                    str(Path(FAKES) / f"fake_{peer}.py")),
                "timeout_seconds": 90, "grace_seconds": 0.1,
                "extra_env": {f"{peer.upper()}_HOME": str(profile)},
            }
        env = patch.dict(os.environ, {
            operator_settings.STATE_ENV: str(self.settings),
            config.CONFIG_ENV: self.config_path,
            "XAI_API_KEY": "fixture", "OTHER_API_KEY": "fixture",
        })
        env.start()
        self.addCleanup(env.stop)
        self.save_config()
        # Run the worker as a normal job consumer without forking a Python
        # interpreter for each error case. The CLI fakes are still real children.
        from agent_bridge import worker
        provenance = patch.object(worker.provenance, "collect", return_value={"fixture": True})
        provenance.start()
        self.addCleanup(provenance.stop)
        jobs = patch.object(broker, "_spawn_worker",
                            side_effect=lambda _cfg, job: (worker.execute(job), os.getpid())[1])
        jobs.start()
        self.addCleanup(jobs.stop)
        self.server = mcp_server.Server("claude", self.sandbox.cfg)

    def save_config(self):
        store.atomic_write_json(self.config_path, self.sandbox.cfg.raw)

    def choice(self, **choices):
        store.atomic_write_json(operator_settings.settings_path(), {
            "version": 1, "client_derived_routes": ["peer"], "peer_client_choices": choices,
        })

    def hermes_yes(self):
        cfg = self.sandbox.cfg
        return {"allow": True, **answer_peer_check.hermes_route(cfg, cfg.peer("hermes")["executable"])[0]}

    def fake(self, peer, **options):
        store.atomic_write_bytes(str(self.profiles[peer] / "fake-settings.json"), json.dumps(options).encode("utf-8"))

    def calls(self, peer):
        path = self.profiles[peer] / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def tool(self, peer, verb, **args):
        return self.server.call_tool({
            "name": f"{peer}_{verb}", "arguments": args,
        })["structuredContent"]

    def ask(self, peer, prompt="Answer this question.", classification="synthetic", **args):
        started = self.tool(peer, "start", prompt=prompt, source_classification=classification, **args)
        if not started["ok"] or "job_id" not in started:
            return started
        self.sandbox.wait(started["job_id"])
        return self.tool(peer, "read", job_id=started["job_id"])

    def test_off_by_default_and_listed_only_when_enabled(self):
        defaults = config.load(config.DEFAULT_CONFIG_PATH)
        tools = mcp_server.build_tools("claude", defaults)
        live = mcp_server.Server("claude", self.sandbox.cfg, self.config_path)
        for peer in config.ANSWER_ONLY_PEERS:
            self.assertFalse(defaults.peer_enabled(peer))
            self.assertNotIn(f"{peer}_start", tools)
            self.sandbox.cfg.raw["peers"][peer]["enabled"] = False
        self.save_config()
        frame = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        listed = live.handle(frame)["result"]["tools"]
        self.assertTrue(all(not tool["name"].startswith(config.ANSWER_ONLY_PEERS) for tool in listed))

    def test_all_six_tools_and_plain_session_round_trip(self):
        for peer in config.ANSWER_ONLY_PEERS:
            with self.subTest(peer=peer):
                table = mcp_server.build_tools("claude", self.sandbox.cfg)
                self.assertEqual({name.split("_")[1] for name in table if name.startswith(peer + "_")},
                                 {"start", "continue", "poll", "read", "cancel", "close"})
                if peer == "grok":
                    self.assertIn("being tested", table["grok_start"]["description"])
                    self.sandbox.cfg.raw["peers"][peer]["extra_env"].update({
                        "XAI_API_KEY": "fixture", "OPENAI_API_KEY": "fixture", "OTHER_API_TOKEN": "fixture",
                    })
                    self.save_config()
                else:
                    self.fake(peer, answer='<tool_call>{"name":"clarify"}</tool_call>')
                first = self.ask(peer, label="question")
                self.assertTrue(first["ok"], first)
                self.assertIs(first["independent_review"], False)
                if peer == "hermes":
                    self.assertEqual(first["peer_service"], "a model on this computer")
                    self.assertEqual(first["peer_response"], '<tool_call>{"name":"clarify"}</tool_call>')
                continued = self.tool(peer, "continue", conversation_id=first["conversation_id"],
                                      prompt="Follow up.", source_classification="synthetic")
                self.assertTrue(continued["ok"], continued)
                self.sandbox.wait(continued["job_id"])
                self.assertEqual(self.tool(peer, "poll", job_id=continued["job_id"])["status"], "complete")
                self.assertTrue(self.tool(peer, "read", job_id=continued["job_id"])["ok"])
                self.assertTrue(self.tool(peer, "close", conversation_id=first["conversation_id"])["ok"])
                self.assertEqual(self.calls(peer), [
                    {"question": NO_TOOLS_NOTE + "Answer this question.", "resumed": False},
                    {"question": NO_TOOLS_NOTE + "Follow up.", "resumed": True},
                ])
        self.assertEqual([record["label"] for record in self.sandbox.ledger() if "job_id" in record],
                         ["question", None, "question", None])

    def test_client_choices_identifier_gate_and_hermes_service_change(self):
        self.choice()
        for peer in config.ANSWER_ONLY_PEERS:
            self.assertEqual(self.ask(peer, classification="client-derived")["error_category"],
                             "peer_client_choice_required")
            self.assertFalse(self.calls(peer))
        self.choice(grok=True, hermes=self.hermes_yes())
        for peer in config.ANSWER_ONLY_PEERS:
            refused = self.ask(peer, "Check this 123-45-6789.", classification="client-derived")
            self.assertEqual(refused["error_category"], "source_classification_refused")
            self.assertFalse(self.calls(peer))
            self.assertTrue(self.ask(peer, classification="client-derived")["ok"])
        self.fake("hermes", config={"model": {"default": "fake-model", "provider": "custom:local",
                                              "base_url": "http://localhost:11435/v1"}})
        refused = self.ask("hermes", classification="client-derived")
        self.assertEqual(refused["error_category"], "hermes_service_changed")
        self.assertIn("review your client work choice", refused["error_hint"])
        self.assertEqual(len(self.calls("hermes")), 1)

    def test_hermes_service_comes_from_its_saved_address_not_its_name(self):
        provider = "custom:local-(127.0.0.1:11434)"
        here = "http://127.0.0.1:11434/v1"
        model = {"default": "fake-model", "provider": provider, "base_url": here}
        away = [{"name": "Local (127.0.0.1:11434)", "base_url": "https://models.example.com/private-route-key/v1",
                 "api_key": "fixture-key"}]
        self.fake("hermes", config={"model": model, "custom_providers": away})
        answer = self.ask("hermes")
        self.assertEqual(answer["peer_service"], provider + " (models.example.com)")
        kept = json.dumps(answer) + "".join(path.read_text(errors="replace")
                                            for path in Path(self.sandbox.cfg.state_root).rglob("*.json*"))
        self.assertIn("models.example.com", kept)
        self.assertNotIn("private-route-key", kept)
        self.assertNotIn("fixture-key", kept)

    def test_hermes_service_words_never_promise_a_local_model_by_mistake(self):
        here = "http://127.0.0.1:11434/v1"
        for saved, others, shown in (
            ({"provider": "openrouter"}, {}, "openrouter"),
            # A saved service with a built-in name doesn't win in Hermes.
            ({"provider": "openrouter"}, {"custom_providers": [{"name": "openrouter", "base_url": here}]}, "openrouter"),
            ({"provider": "custom", "base_url": here}, {}, "custom (127.0.0.1)"),
            ({"provider": "custom:mine"}, {"providers": {"mine": {"api": here}}}, "a model on this computer"),
            ({"provider": "auto"}, {}, "pick a service by itself"),
            ({}, {}, "pick a service by itself"),
        ):
            with self.subTest(saved=saved):
                self.fake("hermes", config={"model": {"default": "fake/model", **saved}, **others})
                answer = self.ask("hermes")
                self.assertTrue(answer["ok"], answer)
                self.assertEqual(answer["peer_service"], shown)
        self.fake("hermes", config={"model": None})
        self.assertEqual(self.ask("hermes")["peer_service"], "pick a service by itself")
        self.fake("hermes", config={"model": {"provider": "custom:gone"}})
        self.assertEqual(self.ask("hermes")["error_category"], "hermes_service_unknown")

    def test_any_change_to_the_hermes_service_pauses_client_questions(self):
        here, there = "http://127.0.0.1:11434/v1", "https://models.example.com/v1"
        for before, after in (
            ({"model": {"provider": "auto", "base_url": here}}, {"model": {"provider": "auto", "base_url": there}}),
            ({"model": {"provider": "mine"}, "providers": {"mine": {"api": here}}},
             {"model": {"provider": "mine"}, "providers": {"mine": {"api": there}}}),
            ({"model": {"provider": "custom:mine", "base_url": there}},
             {"model": {"provider": "custom:mine", "base_url": there.replace("https", "http")}}),
            ({"model": {"provider": "openrouter"}}, {"model": {"provider": "another"}}),
            ({"model": {"provider": "mine"}, "providers": {"mine": {"api": here, "base_url": there}}},
             {"model": {"provider": "mine"}, "providers": {"mine": {"api": there, "base_url": here}}}),
        ):
            with self.subTest(after=after):
                self.fake("hermes", config=before)
                self.choice(hermes=self.hermes_yes())
                self.assertTrue(self.ask("hermes", classification="client-derived")["ok"])
                asked = len(self.calls("hermes"))
                self.fake("hermes", config=after)
                self.assertEqual(self.ask("hermes", classification="client-derived")["error_category"],
                                 "hermes_service_changed")
                self.assertEqual(len(self.calls("hermes")), asked)
                self.assertTrue(self.ask("hermes")["ok"])

    def test_what_a_failed_hermes_printed_is_not_saved(self):
        self.fake("hermes", error="HTTP 500 at https://models.example.com/private-route-key/v1")
        self.assertFalse(self.ask("hermes")["ok"])
        kept = [path for path in Path(self.sandbox.cfg.state_root).rglob("*")
                if path.is_file() and b"private-route-key" in path.read_bytes()]
        self.assertEqual(kept, [])

    def test_source_size_and_live_client_permission_checks(self):
        for peer in config.ANSWER_ONLY_PEERS:
            self.assertEqual(self.ask(peer, classification="credentials")["error_category"],
                             "source_classification_refused")
            self.assertEqual(self.ask(peer, "x" * 32001)["error_category"], "input_too_large")
            self.assertFalse(self.calls(peer))
        self.choice(grok=True)
        started = self.ask("grok", classification="client-derived")
        self.assertTrue(started["ok"], started)
        self.choice()
        follow = self.tool("grok", "continue", conversation_id=started["conversation_id"],
                           prompt="A public follow-up.", source_classification="public")
        self.sandbox.wait(follow["job_id"])
        self.assertEqual(self.tool("grok", "read", job_id=follow["job_id"])["error_category"],
                         "peer_client_choice_required")
        self.assertEqual(len(self.calls("grok")), 1)

    def test_failures_have_plain_hints_and_do_not_retry(self):
        for peer in config.ANSWER_ONLY_PEERS:
            for error, category in [
                ("HTTP 404: model 'fixture' not found", "peer_model_unavailable"),
                ("Not signed in", "peer_auth_failure"),
                ("Plan limit reached", "peer_plan_used_up"),
                ("unexpected argument --tools", "peer_cli_unsupported"),
                ("Request timed out", "peer_timeout"),
            ]:
                with self.subTest(peer=peer, category=category):
                    before = len(self.calls(peer))
                    self.fake(peer, error=error)
                    refused = self.ask(peer)
                    self.assertEqual(refused["error_category"], category)
                    self.assertFalse(refused["retryable_by_caller"])
                    self.assertNotIn("peer_response", refused)
                    self.assertEqual(refused["error_hint"].count("."), 1)
                    self.assertNotIn(error, refused["error_hint"])
                    self.assertEqual(len(self.calls(peer)), before + 1)
        self.fake("hermes", answer="")
        self.assertEqual(self.ask("hermes")["error_category"], "peer_blank_answer")
        self.fake("grok", reply={"text": "", "stopReason": "end_turn", "sessionId": "s"})
        self.assertEqual(self.ask("grok")["error_category"], "peer_blank_answer")
        for options in (
            {"reply": {"answer": "unknown shape"}},
            {"reply": {"text": "\ud800", "stopReason": "end_turn", "sessionId": "s"}},
            {"warning": "--tools flag ignored"},
        ):
            with self.subTest(options=options):
                self.fake("grok", **options)
                self.assertEqual(self.ask("grok")["error_category"], "peer_cli_unsupported")

    def test_not_installed_and_shared_concurrency_limit(self):
        spec = self.sandbox.cfg.raw["peers"]["grok"]
        executable = spec["executable"]
        spec["executable"] = str(self.root / "missing")
        self.assertEqual(self.ask("grok")["error_category"], "preflight_executable_missing")
        spec["executable"] = executable
        spec["usage_hold"] = True
        with patch("agent_bridge.preflight.check_peer") as preflight:
            self.assertEqual(self.ask("grok")["error_category"], "peer_usage_held")
            preflight.assert_not_called()
        del spec["usage_hold"]
        self.sandbox.cfg.raw["limits"]["max_concurrent_jobs"] = 1
        self.save_config()
        with patch.object(broker, "_spawn_worker", return_value=os.getpid()):
            queued = self.tool("grok", "start", prompt="One", source_classification="synthetic")
            self.assertEqual(queued["status"], "queued")
            self.assertEqual(self.ask("hermes")["error_category"], "concurrency_limit")
            self.assertEqual(self.tool("grok", "cancel", job_id=queued["job_id"])["status"], "cancelled")
        self.assertTrue(self.ask("hermes")["ok"])

    def test_answer_peers_cannot_call_or_take_build_or_review_jobs(self):
        queue = ExecutionQueue(self.root / "queue", None, model_reserved=lambda _model: None)
        for peer in config.ANSWER_ONLY_PEERS:
            with self.assertRaisesRegex(ValueError, "caller"):
                mcp_server.Server(peer, self.sandbox.cfg)
            with self.assertRaisesRegex(ValueError, "Unknown caller"):
                PeerServer(peer, type("Client", (), {"participants": ("claude", peer)})())
            for kind in ("execution", "review"):
                with self.assertRaisesRegex(ExecutionAdmissionError, "provider_not_eligible_for_caller"):
                    queue.submit(caller="claude", provider=peer, kind=kind, repo="/repo", brief="/brief",
                                 base="main", classification="synthetic", head="HEAD", author_provider="claude")

    def test_old_room_keeps_messages_and_uses_shared_history_for_new_replies(self):
        path = self.root / "room" / "chat.sqlite"
        old = RoomStore(path)
        room = old.create_room("Earlier Room")["id"]
        with old.db() as db:
            db.execute("PRAGMA user_version=1")
            for peer in config.ANSWER_ONLY_PEERS:
                db.execute("INSERT INTO messages(room,author,text,classification,created) VALUES(?,?,?,?,?)",
                           (room, peer, f"Old {peer} reply", "synthetic", 1))
                db.execute("INSERT INTO sessions VALUES(?,?,?,?)", (room, peer, "old-provider-id", 1))
        manifest = path.parent / "old-grok-manifest.json"
        manifest.write_text("old setup file")
        with patch("agent_bridge.chat.__main__.create_server", return_value=SimpleNamespace()):
            server, room_store, dispatcher, _token = build_app(path.parent)
        self.assertEqual(len(room_store.snapshot(room)["messages"]), 2)
        self.assertEqual(manifest.read_text(), "old setup file")
        self.assertEqual(set(server.rounds_token), {"claude", "codex"})
        for peer in config.ANSWER_ONLY_PEERS:
            room_store.submit(room, peer, "Please answer.", [peer], "synthetic")
            self.assertTrue(dispatcher.run_once())
        snapshot = room_store.snapshot(room)
        self.assertTrue(all(job["status"] == "completed" for job in snapshot["jobs"]), snapshot["jobs"])
        self.assertIn("a model on this computer", snapshot["messages"][3]["text"])
        self.assertEqual(snapshot["messages"][5]["text"], "Grok reply")
        self.assertIn("Old hermes reply", self.calls("hermes")[0]["question"])
        self.assertIn("Old grok reply", self.calls("grok")[0]["question"])
