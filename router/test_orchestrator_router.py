#!/usr/bin/env python3
"""Unit and integration tests for orchestrator_router.py."""

from __future__ import annotations

import gzip
import http.client
import json
import os
import shutil
import socket
import subprocess
import tomllib
from unittest import mock
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import orchestrator_router as router_mod


class MockUpstreamState:
    def __init__(self) -> None:
        self.models_status = 200
        self.model_headers = None
        self.replies = []
        self.full_stream_gate = None
        self.models_payload: dict = {
            "models": [
                {
                    "slug": "gpt-6.3-astra",
                    "display_name": "GPT-6.3-Astra",
                    "description": "Flagship model",
                    "priority": 1,
                    "visibility": "list",
                    "default_reasoning_level": "low",
                    "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}, {"effort": "xhigh"}],
                    "context_window": 272000,
                },
                {
                    "slug": "gpt-6.2-sol",
                    "display_name": "GPT-6.2-Sol",
                    "description": "Fast coding model",
                    "priority": 3,
                    "visibility": "list",
                    "default_reasoning_level": "low",
                },
            ]
        }
        self.recorded_requests: list[dict] = []
        self.reject_first_reasoning_400 = False
        self.sse_events_to_emit: list[dict] = []


class MockUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:
        return

    @property
    def state(self) -> MockUpstreamState:
        return self.server.state  # type: ignore[attr-defined]

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self) -> None:
        self.state.model_headers = self.headers
        if self.path.startswith("/empty/"):
            self.send_response(int(self.path.split("/")[-1]))
            self.send_header("Connection", "X-Hop, close")
            self.send_header("X-Hop", "filtered")
            self.end_headers()
            return
        if self.path.startswith("/models"):
            if self.state.models_status != 200:
                self.send_response(self.state.models_status)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            raw = json.dumps(self.state.models_payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            self.wfile.flush()
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b""
        body = json.loads(raw.decode("utf-8"))
        self.state.recorded_requests.append(
            {
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": body,
            }
        )

        if self.state.replies:
            reply = self.state.replies.pop(0)
            if reply == "disconnect":
                self.close_connection = True
                return
            code, media, data, compressed = reply
            self.send_response(code)
            if compressed:
                data = gzip.compress(data)
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Type", media)
            self.send_header("x-request-id", "trace")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if self.state.reject_first_reasoning_400:
            self.state.reject_first_reasoning_400 = False
            err = json.dumps(
                {"error": {"message": "The encrypted_content for item rs_bad could not be verified."}}
            ).encode("utf-8")
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err)))
            self.end_headers()
            self.wfile.write(err)
            self.wfile.flush()
            return

        events = self.state.sse_events_to_emit or [
            {"type": "response.created", "response": {"id": "resp_1"}},
            {
                "type": "response.output_item.done",
                "item": {"type": "message", "id": "msg_1", "content": [{"type": "output_text", "text": "ok"}]},
            },
            {"type": "response.completed", "response": {"id": "resp_1"}},
        ]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for ev in events:
            chunk = f"data: {json.dumps(ev)}\n\n".encode("utf-8")
            self.wfile.write(f"{len(chunk):X}\r\n".encode("ascii"))
            self.wfile.write(chunk)
            self.wfile.write(b"\r\n")
            self.wfile.flush()
        if self.state.full_stream_gate is not None:
            gate, self.state.full_stream_gate = self.state.full_stream_gate, None
            gate.wait(8)
        done_chunk = b"data: [DONE]\n\n"
        self.wfile.write(f"{len(done_chunk):X}\r\n".encode("ascii"))
        self.wfile.write(done_chunk)
        self.wfile.write(b"\r\n0\r\n\r\n")
        self.wfile.flush()


class OrchestratorRouterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self.tmp.name)

        self.upstream_state = MockUpstreamState()
        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstreamHandler)
        self.upstream.state = self.upstream_state  # type: ignore[attr-defined]
        self.upstream_thread = threading.Thread(target=self.upstream.serve_forever, args=(0.02,), daemon=True)
        self.upstream_thread.start()
        up_port = self.upstream.server_address[1]

        self.fallback_path = tmp_path / "fallback_catalog.json"
        self.fallback_path.write_text(
            json.dumps(self.upstream_state.models_payload), encoding="utf-8"
        )

        self.cfg = {
            "host": "127.0.0.1",
            "port": 0,
            "upstream_base_url": f"http://127.0.0.1:{up_port}",
            "upstream_proxy": "none",
            "virtual_model_slug": "orchestrator",
            "virtual_model_display_name": "Orchestrator (编排器)",
            "virtual_model_description": "Test Orchestrator",
            "planner_model": "gpt-6.3-astra",
            "planner_default_reasoning_effort": "high",
            "executor_model": "gpt-6.2-sol",
            "executor_reasoning_effort": "low",
            "max_plan_read_turns": 0,
            "review_interval": 3,
            "error_escalation_threshold": 2,
            "catalog_fallback_path": str(self.fallback_path),
            "state_file": str(tmp_path / "state.json"),
            "log_file": str(tmp_path / "router.log"),
        }
        self.router = router_mod.create_server(self.cfg)
        self.router_thread = threading.Thread(target=self.router.serve_forever, args=(0.02,), daemon=True)
        self.router_thread.start()
        self.router_url = f"http://127.0.0.1:{self.router.server_address[1]}"

    def tearDown(self) -> None:
        self.router.shutdown()
        self.router.server_close()
        self.upstream.shutdown()
        self.upstream.server_close()
        self.tmp.cleanup()

    def _get_json(self, path: str) -> dict:
        with self.opener.open(f"{self.router_url}{path}", timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _post_responses(self, payload: dict, headers: dict | None = None) -> tuple[int, str]:
        req = urllib.request.Request(
            f"{self.router_url}/responses",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", **(headers or {})},
            method="POST",
        )
        with self.opener.open(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")

    def test_01_health_and_status(self) -> None:
        h = self._get_json("/health")
        self.assertEqual(h["status"], "ok")
        self.assertEqual(h["virtual_model"], "orchestrator")
        st = self._get_json("/status")
        self.assertEqual(st["status"], "ok")

    def test_02_models_injection_preserves_upstream_models(self) -> None:
        res = self._get_json("/models?client_version=0.179.0")
        slugs = [m["slug"] for m in res["models"]]
        self.assertEqual(slugs, ["orchestrator", "gpt-6.3-astra", "gpt-6.2-sol"])
        self.assertEqual(res["models"][0]["display_name"], "Orchestrator (编排器)")
        self.assertEqual(res["models"][0]["priority"], 0)

    def test_model_pair_catalog_and_routes(self):
        cfg = router_mod.load_config(router_mod.DEFAULT_CONFIG_PATH)
        cfg["executor_model"] = "gpt-6.2-sol"
        cfg["executor_reasoning_effort"] = "medium"
        cfg["model_pairs"] = {
            "orchestrator-think-astra-exec-luna": ["gpt-6.3-astra", "gpt-6-luna"],
            "orchestrator-think-sol-exec-sol": ["gpt-6.2-sol", "gpt-6.2-sol"],
            "orchestrator-think-sol-exec-luna": ["gpt-6.2-sol", "gpt-6-luna"],
        }
        pairs = router_mod.model_pairs(cfg)
        self.assertEqual(set(pairs.values()), {(p, e) for p in
            ("gpt-6.3-astra", "gpt-6.2-sol") for e in ("gpt-6.2-sol", "gpt-6-luna")})
        self.cfg["model_pairs"] = cfg["model_pairs"]
        self.cfg["executor_reasoning_effort"] = cfg["executor_reasoning_effort"]
        self.router.app.state_machine.model_pairs = pairs
        models = self.upstream_state.models_payload["models"]
        models[0]["input_modalities"] = ["text", "image", "audio"]
        models[1].update(context_window=500000, input_modalities=["text", "image"])
        models.append({"slug": "gpt-6-luna", "display_name": "GPT-6-Luna",
                       "context_window": 272000, "input_modalities": ["text", "image"]})
        catalog = self._get_json("/models")["models"]
        self.assertEqual({m["slug"] for m in catalog[:4]}, set(pairs))
        self.assertEqual(catalog[4:], models)
        self.assertEqual(self._get_json("/health")["model_pairs"],
                         {key: list(pair) for key, pair in pairs.items()})
        by_slug = {m["slug"]: m for m in catalog}
        for slug, (planner, executor) in pairs.items():
            with self.subTest(slug=slug):
                if slug != "orchestrator":
                    names = {m["slug"]: m["display_name"].removeprefix("GPT-") for m in models}
                    self.assertEqual(by_slug[slug]["display_name"], f"编排器 · {names[planner]} → {names[executor]}")
                    self.assertNotIn("audio", by_slug[slug]["input_modalities"])
                    self.assertEqual(by_slug[slug]["context_window"],
                                     500000 if planner == executor == "gpt-6.2-sol" else 272000)
                sent = self.turn(key=slug, model=slug, reasoning={"effort": "high"},
                                 input=[{"role": "user", "content": "plan"}])
                self.assertEqual((sent["model"], sent["reasoning"]["effort"]), (planner, "high"))
                sent = self.turn("[EXIT_PLAN_MODE]", key=slug, model=slug)
                self.assertEqual((sent["model"], sent["reasoning"]["effort"]),
                                 (executor, "low" if executor == "gpt-6-luna" else "medium"))
                self.assertEqual("focused, easy-to-verify" in json.dumps(sent["input"]), executor == "gpt-6-luna")
                sent = self.turn(key=slug, model=slug, input=[
                    {"role": "user", "content": [{"type": "input_audio"}]},
                    {"type": "function_call_output", "output": "ok"}])
                self.assertEqual(sent["model"], "gpt-6.3-astra")
                self.assertEqual(self.turn("[PLAN_REVIEW]", key=slug, model=slug)["model"], planner)
                payload = {"model": slug, "prompt_cache_key": slug, "input": "compact"}
                self.assertEqual(self.request("POST", "/responses/compact", payload)[0], 200)
                self.assertEqual(self.upstream_state.recorded_requests[-1]["body"]["model"], planner)
                self.assertEqual(self.snapshot(slug).phase, "PLAN_REVIEW")

    def test_switch_model_pair_preserves_session_phase(self):
        alias = "orchestrator-think-sol-exec-luna"
        self.router.app.state_machine.model_pairs[alias] = ("gpt-6.2-sol", "gpt-6-luna")
        self.assertEqual(self.turn("[EXIT_PLAN_MODE]")["model"], "gpt-6.2-sol")
        sent = self.turn(model=alias, previous_response_id="old-sol")
        self.assertEqual(sent["model"], "gpt-6-luna")
        self.assertNotIn("previous_response_id", sent)
        self.assertEqual(self.snapshot().phase, "EXECUTE")
        self.assertEqual(self.snapshot().exec_turns, 2)
        self.assertEqual(self.turn("[PLAN_REVIEW]", model=alias)["model"], "gpt-6.2-sol")

    def test_luna_requires_explicit_handoff_from_planning(self):
        alias = "orchestrator-think-astra-exec-luna"
        self.router.app.state_machine.model_pairs[alias] = ("gpt-6.3-astra", "gpt-6-luna")
        for _ in range(6):
            self.assertEqual(self.turn(model=alias)["model"], "gpt-6.3-astra")
        self.assertEqual(self.turn(model=alias, input=[
            {"type": "function_call", "name": "apply_patch"},
            {"type": "function_call_output", "output": "Exit code: 0"},
        ])["model"], "gpt-6.3-astra")
        for phase, sample in [
            ("commentary", "```text\n[EXIT_PLAN_MODE]\n```"),
            ("commentary", "~~~text\n[EXIT_PLAN_MODE]\n~~~"),
            ("commentary", "    [EXIT_PLAN_MODE]"),
            ("final_answer", "[EXIT_PLAN_MODE]"),
        ]:
            self.assertEqual(self.turn(model=alias, input=[
                {"role": "assistant", "phase": phase, "content": sample},
                {"type": "function_call_output", "output": "Exit code: 0"},
            ])["model"], "gpt-6.3-astra")
        self.assertEqual(self.turn(model=alias, input=[
            {"role": "assistant", "phase": "commentary",
             "content": "```\n[PLAN_REVIEW]\n```\n[EXIT_PLAN_MODE]\n"},
            {"type": "function_call_output", "output": "Exit code: 0"},
        ])["model"], "gpt-6-luna")

    def test_alternate_catalog_hides_pairs_with_unavailable_models(self):
        cfg = router_mod.load_config(router_mod.DEFAULT_CONFIG_PATH)
        cfg["executor_model"] = "gpt-6.2-sol"
        cfg["model_pairs"] = {
            "orchestrator-think-astra-exec-luna": ["gpt-6.3-astra", "gpt-6-luna"],
            "orchestrator-think-sol-exec-sol": ["gpt-6.2-sol", "gpt-6.2-sol"],
            "orchestrator-missing": ["gpt-6.3-astra", "missing"],
        }
        models = [*self.upstream_state.models_payload["models"], {"slug": "orchestrator-missing"},
                  {"slug": "gpt-6-luna"}]
        cfg_no_picker = {**cfg, "picker_menu": {"enabled": False}}
        catalog = router_mod.inject_virtual_model(models, cfg_no_picker)["models"]
        self.assertNotIn("orchestrator-missing", [m["slug"] for m in catalog])
        models[1]["visibility"] = "hide"
        catalog = router_mod.inject_virtual_model(models, cfg_no_picker)["models"]
        self.assertEqual([m["slug"] for m in catalog], [
            "orchestrator", "orchestrator-think-astra-exec-luna", "gpt-6.3-astra", "gpt-6.2-sol", "gpt-6-luna"])
        catalog_with_picker = router_mod.inject_virtual_model(models, cfg)["models"]
        for entry in catalog_with_picker:
            if entry["slug"].startswith(("orchestrator", "codex_experiment:")):
                self.assertNotIn("gpt-6.2-sol", entry["slug"])
                self.assertNotIn("missing", entry["slug"])

    def test_03_passthrough_non_orchestrator_model_untouched(self) -> None:
        payload = {
            "model": "gpt-6.3-astra",
            "reasoning": {"effort": "ultra"},
            "input": [{"role": "user", "content": "hello"}],
        }
        status, _ = self._post_responses(payload, {"Authorization": "Bearer test-token"})
        self.assertEqual(status, 200)
        sent = self.upstream_state.recorded_requests[-1]
        self.assertEqual(sent["body"], payload)
        self.assertEqual(sent["headers"].get("authorization"), "Bearer test-token")

    def test_04_plan_phase_on_user_message_and_read_only_tools(self) -> None:
        self._post_responses(
            {
                "model": "orchestrator",
                "prompt_cache_key": "sess_plan",
                "reasoning": {"effort": "xhigh"},
                "input": [{"role": "user", "content": "Analyze repo"}],
            }
        )
        self.assertEqual(self.upstream_state.recorded_requests[-1]["body"]["model"], "gpt-6.3-astra")
        self.assertEqual(self.upstream_state.recorded_requests[-1]["body"]["reasoning"]["effort"], "xhigh")

        # Read-only tool output stays in PLAN on planner_model
        self._post_responses(
            {
                "model": "orchestrator",
                "prompt_cache_key": "sess_plan",
                "input": [
                    {"role": "user", "content": "Analyze repo"},
                    {"type": "function_call", "name": "exec_command", "arguments": '{"cmd":"rg foo"}'},
                    {"type": "function_call_output", "output": "Exit code: 0\nsrc/a.py:1"},
                ],
            }
        )
        self.assertEqual(self.upstream_state.recorded_requests[-1]["body"]["model"], "gpt-6.3-astra")

    def test_05_handoff_on_write_and_strip_foreign_reasoning(self) -> None:
        self.upstream_state.sse_events_to_emit = [
            {
                "type": "response.output_item.done",
                "item": {"type": "reasoning", "id": "rs_astra_1", "encrypted_content": "abc"},
            },
            {"type": "response.completed", "response": {"id": "r1"}},
        ]
        self._post_responses(
            {
                "model": "orchestrator",
                "prompt_cache_key": "sess_handoff",
                "input": [{"role": "user", "content": "Edit file"}],
            }
        )

        # Next turn includes astra's reasoning item + explicit exit_plan_mode handoff
        self.upstream_state.sse_events_to_emit = [
            {
                "type": "response.output_item.done",
                "item": {"type": "reasoning", "id": "rs_sol_1", "encrypted_content": "xyz"},
            },
            {"type": "response.completed", "response": {"id": "r2"}},
        ]
        self._post_responses(
            {
                "model": "orchestrator",
                "prompt_cache_key": "sess_handoff",
                "previous_response_id": "r1",
                "input": [
                    {"role": "user", "content": "Edit file"},
                    {"type": "reasoning", "id": "rs_astra_1", "encrypted_content": "abc"},
                    {"type": "function_call", "name": "mcp__orchestrator__exit_plan_mode", "arguments": '{"plan":"step 1"}'},
                    {"type": "function_call_output", "output": "ok"},
                ],
            }
        )
        sent = self.upstream_state.recorded_requests[-1]["body"]
        self.assertEqual(sent["model"], "gpt-6.2-sol")
        self.assertEqual(sent["reasoning"]["effort"], "low")
        self.assertNotIn("previous_response_id", sent)
        self.assertFalse(any(i.get("id") == "rs_astra_1" for i in sent["input"]))
        self.assertTrue(any(i.get("name") == "mcp__orchestrator__exit_plan_mode" for i in sent["input"]))

        # Following turn stays on gpt-6.2-sol and keeps sol's own reasoning item
        self._post_responses(
            {
                "model": "orchestrator",
                "prompt_cache_key": "sess_handoff",
                "input": [
                    {"role": "user", "content": "Edit file"},
                    {"type": "reasoning", "id": "rs_sol_1", "encrypted_content": "xyz"},
                    {"type": "function_call", "name": "exec_command", "arguments": '{"cmd":"pytest"}'},
                    {"type": "function_call_output", "output": "Exit code: 0\n3 passed"},
                ],
            }
        )
        sent2 = self.upstream_state.recorded_requests[-1]["body"]
        self.assertEqual(sent2["model"], "gpt-6.2-sol")
        self.assertTrue(any(i.get("id") == "rs_sol_1" for i in sent2["input"]))

    def test_06_scheduled_checkpoint_returns_to_planner(self) -> None:
        # review_interval is 3 in test cfg
        self._post_responses(
            {
                "model": "orchestrator",
                "prompt_cache_key": "sess_ckpt",
                "input": [{"role": "user", "content": "Build feature"}],
            }
        )
        self._post_responses(
            {
                "model": "orchestrator",
                "prompt_cache_key": "sess_ckpt",
                "input": [
                    {"role": "user", "content": "Build feature"},
                    {"type": "function_call", "name": "mcp__orchestrator__exit_plan_mode", "arguments": '{"plan":"build"}'},
                    {"type": "function_call_output", "output": "ok"},
                ],
            }
        )
        self.assertEqual(self.upstream_state.recorded_requests[-1]["body"]["model"], "gpt-6.2-sol")
        for i in range(2, 5):
            self._post_responses(
                {
                    "model": "orchestrator",
                    "prompt_cache_key": "sess_ckpt",
                    "input": [
                        {"role": "user", "content": "Build feature"},
                        {"type": "function_call", "name": "apply_patch", "arguments": f"step {i}"},
                        {"type": "function_call_output", "output": "Success"},
                    ],
                }
            )
            model = self.upstream_state.recorded_requests[-1]["body"]["model"]
            if i <= 3:
                self.assertEqual(model, "gpt-6.2-sol")
            else:
                self.assertEqual(model, "gpt-6.3-astra")

    def test_07_two_consecutive_errors_escalate_to_planner(self) -> None:
        self._post_responses(
            {
                "model": "orchestrator",
                "prompt_cache_key": "sess_err",
                "input": [{"role": "user", "content": "Fix bug"}],
            }
        )
        # Handoff to executor via exit_plan_mode
        self._post_responses(
            {
                "model": "orchestrator",
                "prompt_cache_key": "sess_err",
                "input": [
                    {"role": "user", "content": "Fix bug"},
                    {"type": "function_call", "name": "mcp__orchestrator__exit_plan_mode", "arguments": '{"plan":"fix"}'},
                    {"type": "function_call_output", "output": "ok"},
                ],
            }
        )
        self.assertEqual(self.upstream_state.recorded_requests[-1]["body"]["model"], "gpt-6.2-sol")

        # 1st tool failure stays on executor
        self._post_responses(
            {
                "model": "orchestrator",
                "prompt_cache_key": "sess_err",
                "input": [
                    {"role": "user", "content": "Fix bug"},
                    {"type": "function_call", "name": "exec_command", "arguments": '{"cmd":"pytest"}'},
                    {"type": "function_call_output", "output": "Exit code: 1\n1 failed"},
                ],
            }
        )
        self.assertEqual(self.upstream_state.recorded_requests[-1]["body"]["model"], "gpt-6.2-sol")

        # 2nd consecutive failure escalates to planner
        self._post_responses(
            {
                "model": "orchestrator",
                "prompt_cache_key": "sess_err",
                "input": [
                    {"role": "user", "content": "Fix bug"},
                    {"type": "function_call", "name": "exec_command", "arguments": '{"cmd":"pytest"}'},
                    {"type": "function_call_output", "output": "Exit code: 1\nstill failing"},
                ],
            }
        )
        self.assertEqual(self.upstream_state.recorded_requests[-1]["body"]["model"], "gpt-6.3-astra")

    def test_08_400_encrypted_content_auto_retry(self) -> None:
        self.upstream_state.reject_first_reasoning_400 = True
        status, body = self._post_responses(
            {
                "model": "orchestrator",
                "prompt_cache_key": "sess_retry",
                "previous_response_id": "resp_old",
                "input": [
                    {"role": "user", "content": "Retry test"},
                    {"type": "reasoning", "id": "rs_unknown", "encrypted_content": "bad"},
                ],
            }
        )
        self.assertEqual(status, 200)
        self.assertIn("data: [DONE]", body)
        self.assertEqual(len(self.upstream_state.recorded_requests), 2)
        retried_body = self.upstream_state.recorded_requests[-1]["body"]
        self.assertNotIn("previous_response_id", retried_body)
        self.assertFalse(any(i.get("type") == "reasoning" for i in retried_body["input"]))

    def test_09_sse_streaming_integrity(self) -> None:
        self.upstream_state.sse_events_to_emit = [
            {"type": "response.output_text.delta", "delta": "part-1 "},
            {"type": "response.output_text.delta", "delta": "part-2"},
            {"type": "response.completed", "response": {"id": "r_sse"}},
        ]
        status, body = self._post_responses(
            {
                "model": "orchestrator",
                "prompt_cache_key": "sess_sse",
                "input": [{"role": "user", "content": "Stream check"}],
            }
        )
        self.assertEqual(status, 200)
        self.assertIn('"delta": "part-1 "', body)
        self.assertIn('"delta": "part-2"', body)
        self.assertIn("data: [DONE]", body)

    def test_10_models_fallback_when_upstream_unavailable(self) -> None:
        self.upstream_state.models_status = 503
        res = self._get_json("/models")
        slugs = [m["slug"] for m in res["models"]]
        self.assertEqual(slugs, ["orchestrator", "gpt-6.3-astra", "gpt-6.2-sol"])


    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(*self.router.server_address, timeout=5)
        try:
            conn.request(method, path, json.dumps(body).encode() if body is not None else None, headers or {})
            resp = conn.getresponse()
            return resp.status, resp.headers, resp.read()
        finally:
            conn.close()

    def turn(self, text="", output="Exit code: 0", key="test", **extra):
        payload = {"model": "orchestrator", "prompt_cache_key": key, "input": [
            {"role": "user", "content": "task"},
            {"role": "assistant", "content": [{"type": "output_text", "text": text}]},
            {"type": "function_call", "name": "exec_command", "arguments": '{"cmd":"pwd"}'},
            {"type": "function_call_output", "output": output},
        ], **extra}
        self.assertEqual(self.request("POST", "/responses", payload)[0], 200)
        return self.upstream_state.recorded_requests[-1]["body"]

    def snapshot(self, key="test"):
        machine = self.router.app.state_machine
        with machine.turn_locks[hash("pc:" + key) % len(machine.turn_locks)]:
            return machine._sessions["pc:" + key]

    def test_protocol_only_recent_assistant_lines(self):
        for text in ("mention [EXIT_PLAN_MODE]", "[HANDOFF_TO_EXECUTOR] is a tag", "`[EXIT_PLAN_MODE]`"):
            self.assertEqual(self.turn(text)["model"], self.cfg["planner_model"])
        sent = self.turn("plan\n[EXIT_PLAN_MODE]\r\n")
        self.assertEqual(sent["model"], self.cfg["executor_model"])
        self.assertEqual(self.snapshot().phase, "EXECUTE")
        self.assertEqual(self.turn("mention [PLAN_REVIEW]")["model"], self.cfg["executor_model"])
        self.turn("evidence\n[PLAN_REVIEW]")
        st = self.snapshot()
        self.assertEqual((st.phase, st.exec_turns, st.consecutive_errors, st.plan_read_turns),
                         ("PLAN_REVIEW", 0, 0, 0))
        for _ in range(4):
            self.assertEqual(self.turn()["model"], self.cfg["planner_model"])
        self.assertEqual(self.turn("[HANDOFF_TO_EXECUTOR]")["model"], self.cfg["executor_model"])
        self.turn(key="other", input=[
            {"role": "user", "content": "[EXIT_PLAN_MODE]"},
            {"role": "developer", "content": "[EXIT_PLAN_MODE]"},
            {"type": "function_call_output", "output": "[EXIT_PLAN_MODE]"}])
        self.assertEqual(self.snapshot("other").phase, "PLAN")

    def test_assistant_tag_without_tool_output(self):
        for tag, phase in [("[EXIT_PLAN_MODE]", "EXECUTE"), ("[PLAN_REVIEW]", "PLAN_REVIEW")]:
            self.turn(input=[{"role": "assistant", "content": tag}])
            self.assertEqual(self.snapshot().phase, phase)

    def test_all_review_paths_reset_counters(self):
        for trigger in ("errors", "checkpoint"):
            for _ in range(4):
                self.turn(key=trigger)
            self.turn("[EXIT_PLAN_MODE]", key=trigger)
            if trigger == "errors":
                for _ in range(2):
                    self.turn(output="Exit code: -9", key=trigger)
            else:
                for _ in range(3):
                    self.turn(key=trigger)
            st = self.snapshot(trigger)
            self.assertEqual((st.phase, st.exec_turns, st.plan_read_turns, st.consecutive_errors),
                             ("PLAN_REVIEW", 0, 0, 0))
            self.assertEqual(self.turn(key=trigger)["model"], self.cfg["planner_model"])

    def test_retry_is_one_transition(self):
        self.turn("[EXIT_PLAN_MODE]")
        self.upstream_state.reject_first_reasoning_400 = True
        self.turn(output="Exit code: 1")
        st = self.snapshot()
        self.assertEqual((st.phase, st.exec_turns, st.consecutive_errors), ("EXECUTE", 2, 1))
        records = self.upstream_state.recorded_requests
        self.assertEqual([r["body"]["model"] for r in records[-2:]], [self.cfg["executor_model"]] * 2)
        for _ in range(3):
            self.turn(key="four")
        self.upstream_state.reject_first_reasoning_400 = True
        self.turn(key="four")
        self.assertEqual(self.snapshot("four").plan_read_turns, 4)
        self.assertEqual([r["body"]["model"] for r in records[-2:]], [self.cfg["planner_model"]] * 2)
        self.assertEqual(self.turn(key="four")["model"], self.cfg["planner_model"])

    def test_failed_requests_never_commit(self):
        self.turn()
        before = self.snapshot()
        body = {"model": "orchestrator", "prompt_cache_key": "test",
                "input": [{"role": "assistant", "content": "[EXIT_PLAN_MODE]"}]}
        for responses, expected in [
            ([400, "disconnect"], 502), (["disconnect"], 502), ([400, 400], 400), ([503], 503)
        ]:
            self.upstream_state.replies = [("disconnect" if code == "disconnect" else
                (code, "application/json", b'{"error":"invalid_encrypted_content"}', False)) for code in responses]
            self.assertEqual(self.request("POST", "/responses", body)[0], expected)
            self.assertEqual(self.snapshot(), before)
            self.assertEqual(self._get_json("/status")["recent_decisions"][-1]["status"], expected)

    def test_unsuccessful_stream_never_commits(self):
        for media, raw in [("text/event-stream", b'data: {"type":"response.created"}'),
                           ("text/event-stream", b'data: {"type":"response.failed"}'),
                           ("text/html", b"unavailable"), ("application/json", b'{"error":"bad"}')]:
            self.upstream_state.replies = [(200, media, raw, False)]
            self.request("POST", "/responses", {"model": "orchestrator"})
            self.assertEqual(self._get_json("/status")["active_sessions"], 0)

    def test_nonmatching_400_preserves_headers(self):
        raw = b'{"error":"unsupported reasoning.effort"}'
        self.upstream_state.replies = [(400, "application/problem+json", raw, True)]
        code, headers, data = self.request("POST", "/responses", {"model": "orchestrator"})
        self.assertEqual((code, data), (400, raw))
        self.assertEqual(headers["Content-Type"], "application/problem+json")
        self.assertEqual(headers["x-request-id"], "trace")
        self.assertNotIn("Content-Encoding", headers)
        self.assertEqual(len(self.upstream_state.recorded_requests), 1)
        self.assertEqual(self._get_json("/status")["active_sessions"], 0)

    def test_audio_locks_planner(self):
        self.turn("[EXIT_PLAN_MODE]")
        for kind in ("input_audio", "audio"):
            sent = self.turn(input=[{"role": "user", "content": [{"type": kind, "data": "sample"}]},
                                    {"role": "assistant", "content": "[EXIT_PLAN_MODE]"},
                                    {"type": "function_call_output", "output": "ok"}])
            self.assertEqual(sent["model"], self.cfg["planner_model"])
            self.assertEqual(sent["reasoning"]["effort"], "high")
        sent = self.turn("[EXIT_PLAN_MODE]", key="metadata-only", output=[{
            "type": "audio_metadata", "text": "audio metadata"
        }])
        self.assertEqual(sent["model"], self.cfg["executor_model"])

    def test_compact_and_cold_start_cleanup(self):
        body = {"model": "orchestrator", "prompt_cache_key": "test", "previous_response_id": "old",
                "input": [{"role": "user", "content": "keep"}, {"type": "reasoning", "id": "foreign"}]}
        self.request("POST", "/responses", body)
        sent = self.upstream_state.recorded_requests[-1]["body"]
        self.assertNotIn("previous_response_id", sent)
        self.assertEqual(sent["input"], body["input"][:1])
        self.turn("[EXIT_PLAN_MODE]")
        self.upstream_state.replies = [(400, "application/json", b'{"error":"encrypted_content"}', True)]
        self.assertEqual(self.request("POST", "/responses/compact", body)[0], 200)
        for r in self.upstream_state.recorded_requests[-2:]:
            self.assertEqual(r["path"], "/responses/compact")
            self.assertEqual(r["body"], {"model": "gpt-6.3-astra", "prompt_cache_key": "test",
                                         "input": body["input"][:1]})
        ev = self._get_json("/status")["recent_decisions"][-1]
        self.assertEqual((ev["reason"], ev["retried"]), ("compact", True))
        self.assertEqual(self.snapshot().exec_turns, 1)

    def test_models_cache_and_auth(self):
        for code in (200, 401, 403, 429):
            self.upstream_state.models_status = code
            status, _, raw = self.request("GET", "/models", headers={"If-None-Match": "old"})
            self.assertEqual(status, code)
            self.assertNotIn("If-None-Match", self.upstream_state.model_headers)
            if code != 200:
                self.assertEqual(raw, b"")

    def test_bodyless_and_dynamic_headers(self):
        for code, method in [(204, "GET"), (304, "GET"), (200, "HEAD")]:
            status, headers, data = self.request(method, f"/empty/{code}", headers={
                "Connection": "X-Hop", "X-Hop": "remove"})
            self.assertEqual((status, data), (code, b""))
            self.assertNotIn("X-Hop", self.upstream_state.model_headers)
            self.assertNotIn("X-Hop", headers)
            self.assertNotIn("Transfer-Encoding", headers)
            for name in ("Server", "Date"):
                self.assertEqual(len(headers.get_all(name)), 1)

    def test_sse_tail_json_and_gzip_ownership(self):
        for media in ("text/event-stream", "application/json"):
            for compressed in (False, True):
                rid = media + str(compressed)
                item = {"type": "reasoning", "id": rid}
                data = (b'data: {"type":"response.completed",\r\ndata: "response":'
                        + json.dumps({"output": [item]}).encode() + b'}'
                        if media == "text/event-stream" else json.dumps({"output": [item]}).encode())
                self.upstream_state.replies = [(200, media, data, compressed)]
                status, headers, received = self.request("POST", "/responses",
                    {"model": "orchestrator", "prompt_cache_key": "test", "input": "hello"})
                self.assertEqual((status, received), (200, data))
                self.assertNotIn("Content-Encoding", headers)
                self.assertEqual(self.snapshot().reasoning_models[rid], self.cfg["planner_model"])
                self.assertIn(item, self.turn(input=[item, {"role": "user", "content": "keep"}])["input"])

    def test_completion_commits_before_client_disconnect(self):
        gate = self.upstream_state.full_stream_gate = threading.Event()
        conn = http.client.HTTPConnection(*self.router.server_address, timeout=2)
        try:
            conn.request("POST", "/responses", json.dumps({"model": "orchestrator",
                "prompt_cache_key": "test", "input": [{"role": "assistant",
                "content": "[EXIT_PLAN_MODE]"}]}))
            with conn.getresponse() as resp:
                while b"response.completed" not in resp.readline():
                    self.assertFalse(resp.isclosed())
                self.assertEqual(self._get_json("/status")["active_sessions"], 1)
                self.assertEqual(self.turn()["model"], self.cfg["executor_model"])
        finally:
            conn.close()
            gate.set()
        self.assertEqual(self.turn()["model"], self.cfg["executor_model"])

    def test_partial_and_incomplete_responses_do_not_commit(self):
        payload = {"model": "orchestrator", "prompt_cache_key": "test"}
        for media, data in [
            ("text/event-stream", b'data: {"type":"response.output_item.done"}\n\n'),
            ("text/event-stream", b'data: {"type":"response.incomplete"}\n\n'),
            ("application/json", b'{"status":"incomplete","output":[]}'),
            ("application/json", b'{}'),
        ]:
            self.upstream_state.replies = [(200, media, data, False)]
            self.request("POST", "/responses", payload)
            self.assertEqual(self._get_json("/status")["active_sessions"], 0)

    def test_completion_in_sse_with_generic_media_type(self):
        raw = b'event: response.completed\ndata: {"type":"response.completed","response":{"output":[]}}\n\n'
        self.upstream_state.replies = [(200, "application/octet-stream", raw, False)]
        status, _, received = self.request("POST", "/responses",
            {"model": "orchestrator", "prompt_cache_key": "test"})
        self.assertEqual((status, received), (200, raw))
        self.assertEqual(self._get_json("/status")["active_sessions"], 1)
        self.assertEqual(self._get_json("/status")["recent_decisions"][-1]["stream"], "committed")

    def test_metadata_items_do_not_hide_turn_boundary(self):
        metadata = [{"type": "message", "role": "developer", "content": "runtime update"},
                    {"type": "agent_message"}]
        self.turn("[EXIT_PLAN_MODE]")
        for _ in range(2):
            sent = self.turn(input=[{"type": "function_call", "name": "exec_command",
                "arguments": '{"cmd":"pwd"}'}, {"type": "function_call_output",
                "output": "Exit code: 0"}, *metadata])
            self.assertEqual(sent["model"], self.cfg["executor_model"])
        self.assertEqual(self.snapshot().exec_turns, 3)
        self.assertEqual(self.turn(input=[{"type": "message", "role": "user",
            "content": "new user text"}, *metadata])["model"], self.cfg["planner_model"])
        self.assertEqual(self.snapshot().phase, "PLAN")

    def test_anonymous_requests_do_not_share_state(self):
        base = [{"role": "user", "content": "same task"}]
        handoff = [{"role": "assistant", "content": "[EXIT_PLAN_MODE]"}]
        self.assertEqual(self.turn(key=None, input=base + handoff)["model"], self.cfg["executor_model"])
        self.assertEqual(self.turn(key=None, input=base + [{"type": "function_call_output",
            "output": "Exit code: 0"}])["model"], self.cfg["planner_model"])
        self.assertEqual(self._get_json("/status")["active_sessions"], 0)

    def test_explicit_sessions_override_shared_cache_key(self):
        payload = {"model": "orchestrator", "prompt_cache_key": "shared", "input": [
            {"role": "assistant", "content": "[EXIT_PLAN_MODE]"}]}
        self.request("POST", "/responses", payload, {"session_id": "first"})
        payload["input"] = [{"type": "function_call_output", "output": "Exit code: 0"}]
        self.request("POST", "/responses", payload, {"session_id": "second"})
        self.assertEqual(self.upstream_state.recorded_requests[-1]["body"]["model"], self.cfg["planner_model"])
        self.request("POST", "/responses", payload, {"session_id": "first"})
        self.assertEqual(self.upstream_state.recorded_requests[-1]["body"]["model"], self.cfg["executor_model"])

    def test_raw_framing_expect_and_trailer(self):
        def connect():
            sock = socket.create_connection(self.router.server_address, timeout=4)
            self.addCleanup(sock.close)
            return sock
        for length in ("-2", "invalid"):
            sock = connect()
            sock.sendall(f"POST /responses HTTP/1.1\r\nHost: localhost\r\nContent-Length: {length}\r\n\r\n".encode())
            self.assertIn(b"400", sock.recv(4096))
        sock = connect()
        sock.sendall(b"POST /responses HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding: chunked\r\nExpect: 100-continue\r\n\r\n")
        self.assertIn(b"100 Continue", sock.recv(4096))
        sock.sendall(b"2;ext=y\r\n{}\r\n0\r\nX-Trailer: done\r\n\r\n")
        resp = http.client.HTTPResponse(sock)
        resp.begin()
        self.assertEqual(resp.status, 200)
        resp.read()
        self.assertNotIn("expect", self.upstream_state.recorded_requests[-1]["headers"])

    def test_log_rotation_and_privacy(self):
        log = Path(self.cfg["log_file"])
        log.write_bytes(b"x" * (5 * 1024 * 1024))
        self.request("POST", "/responses", {"model": "orchestrator", "prompt_cache_key": "private-key-label",
                     "input": "private-text", "reasoning": {"effort": "private-effort"}},
                     {"Cookie": "private-cookie", "Authorization": "private-header"})
        self.assertTrue(Path(str(log) + ".1").exists())
        text = log.read_text().lower() + json.dumps(self._get_json("/status")).lower()
        for word in ("authorization", "cookie", "private-"):
            self.assertNotIn(word, text)

    def test_proxy_refresh_and_bind_guard(self):
        app = self.router.app
        app.proxy_addr = ("127.0.0.1", 1234)
        app.cfg.update(upstream_base_url="https://example.invalid", upstream_proxy="auto")
        with mock.patch.dict(router_mod.os.environ, {}, clear=True), mock.patch.object(sys, "platform", "darwin"), \
             mock.patch.object(subprocess, "check_output", side_effect=subprocess.TimeoutExpired("scutil", 2)):
            self.assertEqual(app.refresh_proxy(), ("127.0.0.1", 1234))
        with self.assertRaises(ValueError):
            router_mod.create_server({**self.cfg, "host": "0.0.0.0"})

    def test_mcp_streamable_http_protocol(self):
        code, headers, _ = self.request("GET", "/mcp")
        self.assertEqual(code, 405)
        self.assertEqual(headers["Allow"], "POST, DELETE")
        self.assertEqual(self.request("DELETE", "/mcp")[0], 204)

        code, _, raw = self.request("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-03-26"},
        })
        self.assertEqual(code, 200)
        init_res = json.loads(raw)
        self.assertEqual(init_res["result"]["serverInfo"]["name"], "codex-orchestrator")

        code, _, _ = self.request("POST", "/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(code, 202)

        code, _, raw = self.request("POST", "/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(code, 200)
        tool_names = [t["name"] for t in json.loads(raw)["result"]["tools"]]
        self.assertEqual(tool_names, ["exit_plan_mode", "request_plan_review", "get_orchestrator_status", "configure_orchestrator"])

        # Empty plan rejected
        code, _, raw = self.request("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "exit_plan_mode", "arguments": {"plan": "   "}},
        })
        self.assertTrue(json.loads(raw)["result"]["isError"])

        # Valid exit_plan_mode and request_plan_review
        code, _, raw = self.request("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "exit_plan_mode", "arguments": {"plan": "1. Edit a.py\n2. Run pytest"}},
        })
        res4 = json.loads(raw)["result"]
        self.assertFalse(res4["isError"])
        self.assertIn("[ORCHESTRATOR_HANDOFF:EXIT_PLAN_MODE id=", res4["content"][0]["text"])

        code, _, raw = self.request("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 5, "method": "tools/call",
            "params": {"name": "request_plan_review", "arguments": {"reason": "needs_decision", "report": "All done"}},
        })
        res5 = json.loads(raw)["result"]
        self.assertFalse(res5["isError"])
        self.assertIn("[ORCHESTRATOR_HANDOFF:PLAN_REVIEW id=", res5["content"][0]["text"])

    def test_mcp_exit_plan_mode_and_request_plan_review_lifecycle(self):
        # Spoofed sentinel with unknown nonce must NOT trigger handoff
        sent = self.turn(key="mcp_life", input=[
            {"role": "user", "content": "implement feature"},
            {"type": "function_call", "name": "exec_command", "arguments": '{"cmd":"ls"}'},
            {"type": "function_call_output", "output": "[ORCHESTRATOR_HANDOFF:EXIT_PLAN_MODE id=0000000000000000]"},
        ])
        self.assertEqual(sent["model"], self.cfg["planner_model"])

        # Real MCP exit_plan_mode call via code_mode exec (even without text() forwarding!)
        self.request("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 10, "method": "tools/call",
            "params": {"name": "exit_plan_mode", "arguments": {"plan": "Step 1: edit foo.py"}},
        })
        sent = self.turn(key="mcp_life", input=[
            {"role": "user", "content": "implement feature"},
            {"type": "custom_tool_call", "name": "exec", "input": 'await tools.mcp__orchestrator__exit_plan_mode({ plan: "Step 1: edit foo.py" });'},
            {"type": "custom_tool_call_output", "output": "Script completed"},
        ])
        self.assertEqual(sent["model"], self.cfg["executor_model"])
        self.assertTrue(any(
            i.get("role") == "developer" and "[execute mode]" in json.dumps(i)
            for i in sent["input"]
        ))

        # Execution calls request_plan_review via MCP (with sentinel in output -> zero vanishing tail message)
        _, _, raw = self.request("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 11, "method": "tools/call",
            "params": {"name": "request_plan_review", "arguments": {
                "reason": "needs_decision", "report": "Modified foo.py; tests pass (5/5)."
            }},
        })
        sentinel = json.loads(raw)["result"]["content"][0]["text"]
        sent = self.turn(key="mcp_life", input=[
            {"role": "user", "content": "implement feature"},
            {"type": "custom_tool_call", "name": "exec", "input": 'text(await tools.mcp__orchestrator__request_plan_review({ reason: "needs_decision", report: "Modified foo.py" }))'},
            {"type": "custom_tool_call_output", "output": sentinel},
        ])
        self.assertEqual(sent["model"], self.cfg["planner_model"])
        self.assertEqual(self.snapshot("mcp_life").phase, "PLAN_REVIEW")
        self.assertFalse(any(i.get("role") == "developer" for i in sent["input"]))

        # When model forgets text() in exec, router injects tail [plan review] + report
        _, _, raw2 = self.request("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 12, "method": "tools/call",
            "params": {"name": "request_plan_review", "arguments": {
                "reason": "blocked", "report": "Need API key decision."
            }},
        })
        self.turn(key="mcp_life", input=[
            {"role": "user", "content": "implement feature"},
            {"type": "function_call", "name": "mcp__orchestrator__exit_plan_mode", "arguments": '{"plan":"p"}'},
            {"type": "function_call_output", "output": "ok"},
        ])
        sent2 = self.turn(key="mcp_life", input=[
            {"role": "user", "content": "implement feature"},
            {"type": "custom_tool_call", "name": "exec", "input": 'await tools.mcp__orchestrator__request_plan_review({ reason: "blocked", report: "Need API key decision." });'},
            {"type": "custom_tool_call_output", "output": "Script completed"},
        ])
        self.assertEqual(sent2["model"], self.cfg["planner_model"])
        self.assertTrue(any(
            i.get("role") == "developer"
            and "[plan review]" in json.dumps(i)
            and "Need API key decision." in json.dumps(i)
            for i in sent2["input"]
        ))

    def test_plan_mode_unlimited_reads_and_no_handoff_on_write(self):
        for _ in range(8):
            sent = self.turn(key="unlim")
            self.assertEqual(sent["model"], self.cfg["planner_model"])
        # Mutating tool in PLAN does NOT hand off to executor and injects guard reminder
        sent = self.turn(key="unlim", input=[
            {"role": "user", "content": "task"},
            {"type": "function_call", "name": "apply_patch", "arguments": "*** Begin Patch"},
            {"type": "function_call_output", "output": "ok"},
        ])
        self.assertEqual(sent["model"], self.cfg["planner_model"])
        self.assertEqual(self.snapshot("unlim").phase, "PLAN")
        self.assertTrue(any(
            i.get("role") == "developer" and "[plan mode guard]" in json.dumps(i)
            for i in sent["input"]
        ))

    def test_phase_tool_gating_code_mode_and_flat_tools(self):
        self.request("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        code_mode_input = [
            {
                "type": "additional_tools",
                "role": "developer",
                "tools": [{
                    "type": "namespace",
                    "name": "functions",
                    "tools": [{
                        "type": "custom",
                        "name": "exec",
                        "description": "### `apply_patch`\nPatch files.\n\n### `exec_command`\nRun cmd.",
                    }],
                }],
            },
            {"role": "user", "content": "plan this"},
        ]
        # Default strict_prefix mode: input[0] is 100% untouched across PLAN and EXECUTE
        self._post_responses({"model": "orchestrator", "prompt_cache_key": "gate_strict", "input": code_mode_input})
        sent_strict = self.upstream_state.recorded_requests[-1]["body"]
        self.assertEqual(sent_strict["input"][0], code_mode_input[0])

        # Explicit gate_tools mode: strips apply_patch in PLAN, keeps in EXECUTE
        self.cfg["cache_mode"] = "gate_tools"
        self._post_responses({"model": "orchestrator", "prompt_cache_key": "gate", "input": code_mode_input})
        sent_plan = self.upstream_state.recorded_requests[-1]["body"]
        exec_desc_plan = sent_plan["input"][0]["tools"][0]["tools"][0]["description"]
        self.assertNotIn("### `apply_patch`", exec_desc_plan)
        self.assertIn("### `mcp__orchestrator__exit_plan_mode`", exec_desc_plan)
        self.assertNotIn("### `mcp__orchestrator__request_plan_review`", exec_desc_plan)

        sent_exec = self.turn(key="gate", input=[
            code_mode_input[0],
            {"role": "user", "content": "plan this"},
            {"type": "function_call", "name": "mcp__orchestrator__exit_plan_mode", "arguments": '{"plan":"do it"}'},
            {"type": "function_call_output", "output": "ok"},
        ])
        exec_desc_exec = sent_exec["input"][0]["tools"][0]["tools"][0]["description"]
        self.assertIn("### `apply_patch`", exec_desc_exec)
        self.assertNotIn("### `mcp__orchestrator__exit_plan_mode`", exec_desc_exec)
        self.assertIn("### `mcp__orchestrator__request_plan_review`", exec_desc_exec)

    def test_prefix_cache_stability_across_phases_and_models(self):
        prefix_item = {"type": "additional_tools", "role": "developer", "tools": [{"type": "namespace", "name": "functions", "tools": []}]}
        _, _, raw_exit = self.request("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "exit_plan_mode", "arguments": {"plan": "1. Check\n2. Edit"}},
        })
        exit_sentinel = json.loads(raw_exit)["result"]["content"][0]["text"]
        _, _, raw_rev = self.request("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "request_plan_review", "arguments": {"reason": "checkpoint", "report": "Halfway"}},
        })
        rev_sentinel = json.loads(raw_rev)["result"]["content"][0]["text"]

        s_plan = self.turn(key="cache_stab", prompt_cache_key="stable-key", instructions="BASE", input=[
            prefix_item, {"role": "user", "content": "build"},
        ])
        s_exec = self.turn(key="cache_stab", prompt_cache_key="stable-key", instructions="BASE", input=[
            prefix_item, {"role": "user", "content": "build"},
            {"type": "function_call", "name": "mcp__orchestrator__exit_plan_mode", "arguments": '{"plan":"1. Check"}'},
            {"type": "function_call_output", "output": exit_sentinel},
        ])
        s_rev = self.turn(key="cache_stab", prompt_cache_key="stable-key", instructions="BASE", input=[
            prefix_item, {"role": "user", "content": "build"},
            {"type": "function_call", "name": "mcp__orchestrator__request_plan_review", "arguments": '{"reason":"checkpoint","report":"Halfway"}'},
            {"type": "function_call_output", "output": rev_sentinel},
        ])
        self.assertEqual(s_plan["instructions"], s_exec["instructions"])
        self.assertEqual(s_exec["instructions"], s_rev["instructions"])
        self.assertEqual(s_plan["input"][0], s_exec["input"][0])
        self.assertEqual(s_exec["input"][0], s_rev["input"][0])
        self.assertEqual(s_plan["prompt_cache_key"], "stable-key")
        self.assertEqual(s_exec["prompt_cache_key"], "stable-key")
        # Zero transient developer messages injected on normal MCP handoff turns (after prefix_item)
        self.assertFalse(any(i.get("role") == "developer" for i in s_plan["input"][1:]))
        self.assertFalse(any(i.get("role") == "developer" for i in s_exec["input"][1:]))
        self.assertFalse(any(i.get("role") == "developer" for i in s_rev["input"][1:]))

    def test_400_retry_tombstones_prevent_cache_oscillation(self):
        self.upstream_state.reject_first_reasoning_400 = True
        self._post_responses({
            "model": "orchestrator",
            "prompt_cache_key": "tomb",
            "input": [
                {"role": "user", "content": "hi"},
                {"type": "reasoning", "id": "rs_poison", "encrypted_content": "bad"},
            ],
        })
        self.assertIn("rs_poison", self.snapshot("tomb").tombstoned_reasoning)
        sent2 = self.turn(key="tomb", input=[
            {"role": "user", "content": "hi"},
            {"type": "reasoning", "id": "rs_poison", "encrypted_content": "bad"},
            {"type": "function_call_output", "output": "ok"},
        ])
        self.assertFalse(any(i.get("id") == "rs_poison" for i in sent2["input"]))

    def test_compaction_reattaches_active_plan(self):
        _, _, raw = self.request("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "exit_plan_mode", "arguments": {"plan": "UNIQUE_ACTIVE_PLAN_STEP_1"}},
        })
        sentinel = json.loads(raw)["result"]["content"][0]["text"]
        self.turn(key="cmp_plan", input=[
            {"role": "user", "content": "go"},
            {"type": "function_call", "name": "mcp__orchestrator__exit_plan_mode", "arguments": '{"plan":"UNIQUE_ACTIVE_PLAN_STEP_1"}'},
            {"type": "function_call_output", "output": sentinel},
        ])
        self.assertEqual(self.request("POST", "/responses/compact", {"model": "orchestrator", "prompt_cache_key": "cmp_plan", "input": "c"})[0], 200)
        sent_after = self.turn(key="cmp_plan", input=[
            {"type": "function_call_output", "output": "ok"},
        ])
        self.assertTrue(any(
            i.get("role") == "developer" and "UNIQUE_ACTIVE_PLAN_STEP_1" in json.dumps(i)
            for i in sent_after["input"]
        ))
        self.assertNotIn("UNIQUE_ACTIVE_PLAN_STEP_1", Path(self.cfg["state_file"]).read_text())

    def test_cache_usage_telemetry_and_stats_api(self):
        self.upstream_state.sse_events_to_emit = [
            {
                "type": "response.completed",
                "response": {
                    "id": "r_u1",
                    "usage": {"input_tokens": 10000, "input_tokens_details": {"cached_tokens": 8500}, "output_tokens": 200},
                },
            }
        ]
        self.turn(key="usage_k", input=[{"role": "user", "content": "hello"}])
        stats = self._get_json("/api/cache-stats")
        self.assertEqual(stats["total_turns_with_usage"], 1)
        self.assertEqual(stats["total_input_tokens"], 10000)
        self.assertEqual(stats["total_cached_tokens"], 8500)
        self.assertEqual(stats["overall_hit_pct"], 85.0)
        self.assertIn("gpt-6.3-astra", stats["by_model"])
        self.assertIn("PLAN", stats["by_phase"])

    def test_free_model_selection_api_and_mcp_configure(self):
        # Dashboard HTML
        code, headers, body = self.request("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn("Codex 双阶段编排器控制台".encode("utf-8"), body)

        # CSRF guard rejects external Origin
        code, _, _ = self.request("POST", "/api/config", {"planner_model": "gpt-6.2-sol"}, {"Origin": "https://evil.example"})
        self.assertEqual(code, 403)

        # Populate available models and test free global switching (same-model split-effort)
        self.router.app.update_supported_efforts([
            {"slug": "gpt-6.3-astra", "display_name": "GPT-6.3-Astra", "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}, {"effort": "xhigh"}]},
            {"slug": "gpt-6.2-sol", "display_name": "GPT-6.2-Sol", "supported_reasoning_levels": [{"effort": "low"}, {"effort": "medium"}, {"effort": "high"}, {"effort": "xhigh"}]},
            {"slug": "gpt-6-luna", "display_name": "GPT-6-Luna", "supported_reasoning_levels": [{"effort": "low"}, {"effort": "medium"}, {"effort": "max"}]},
        ])
        cfg_file = Path(self.tmp.name) / "live_cfg.json"
        cfg_file.write_text(json.dumps({k: v for k, v in self.cfg.items() if not k.startswith("_")}))
        self.router.app.config_path = cfg_file

        code, _, raw = self.request("POST", "/api/config", {
            "planner_model": "gpt-6.2-sol",
            "planner_effort_mode": "xhigh",
            "executor_model": "gpt-6.2-sol",
            "executor_reasoning_effort": "low",
            "review_interval": 15,
        })
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(cfg_file.read_text())["planner_model"], "gpt-6.2-sol")

        sent_p = self.turn(key="free_m", input=[{"role": "user", "content": "plan"}])
        self.assertEqual((sent_p["model"], sent_p["reasoning"]["effort"]), ("gpt-6.2-sol", "xhigh"))
        sent_e = self.turn(key="free_m", input=[
            {"role": "user", "content": "plan"},
            {"type": "function_call", "name": "mcp__orchestrator__exit_plan_mode", "arguments": '{"plan":"go"}'},
            {"type": "function_call_output", "output": "ok"},
        ])
        self.assertEqual((sent_e["model"], sent_e["reasoning"]["effort"]), ("gpt-6.2-sol", "low"))

        # MCP configure_orchestrator per-session override + get_orchestrator_status
        code, _, raw = self.request("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 30, "method": "tools/call",
            "params": {"name": "configure_orchestrator", "arguments": {
                "scope": "session", "session_id": "free_m", "executor_model": "gpt-6-luna", "executor_effort": "low"
            }},
        })
        self.assertFalse(json.loads(raw)["result"]["isError"])
        sent_ov = self.turn(key="free_m", input=[{"type": "function_call_output", "output": "ok"}])
        self.assertEqual((sent_ov["model"], sent_ov["reasoning"]["effort"]), ("gpt-6-luna", "low"))

        code, _, raw_st = self.request("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 31, "method": "tools/call",
            "params": {"name": "get_orchestrator_status", "arguments": {}},
        })
        st_json = json.loads(json.loads(raw_st)["result"]["content"][0]["text"])
        self.assertEqual(st_json["planner_model"], "gpt-6.2-sol")

    def test_codex_picker_menu_switches_and_matrix(self):
        models = [
            {
                "slug": "gpt-6.3-astra",
                "display_name": "GPT-6.3-Astra",
                "visibility": "list",
                "input_modalities": ["text", "image", "audio"],
                "context_window": 272000,
                "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}, {"effort": "xhigh"}],
            },
            {
                "slug": "gpt-6.2-sol",
                "display_name": "GPT-6.2-Sol",
                "visibility": "list",
                "input_modalities": ["text", "image"],
                "context_window": 500000,
                "supported_reasoning_levels": [{"effort": "low"}, {"effort": "medium"}, {"effort": "high"}, {"effort": "xhigh"}],
            },
            {
                "slug": "gpt-6.1-terra",
                "display_name": "GPT-6.1 Terra",
                "visibility": "list",
                "input_modalities": ["text", "image"],
                "context_window": 272000,
                "supported_reasoning_levels": [{"effort": "low"}, {"effort": "medium"}, {"effort": "high"}, {"effort": "xhigh"}],
            },
            {
                "slug": "gpt-6-luna",
                "display_name": "GPT-6-Luna",
                "visibility": "list",
                "input_modalities": ["text", "image"],
                "context_window": 272000,
                "supported_reasoning_levels": [{"effort": "low"}, {"effort": "medium"}, {"effort": "max"}],
            },
        ]
        self.upstream_state.models_payload = {"models": models}
        self.fallback_path.write_text(json.dumps({"models": models}), encoding="utf-8")
        self.router.app.update_supported_efforts(models)

        cfg_file = Path(self.tmp.name) / "picker_cfg.json"
        cfg_file.write_text(json.dumps({k: v for k, v in self.cfg.items() if not k.startswith("_")}), encoding="utf-8")
        self.router.app.config_path = cfg_file

        # 1) Default Antigravity-style clean mode: thinking-model choices only, executor=gpt-6.1-terra medium
        code, _, _ = self.request("POST", "/api/config", {
            "planner_model": "gpt-6.3-astra",
            "executor_model": "gpt-6.1-terra",
            "executor_reasoning_effort": "medium",
            "picker_menu": {
                "enabled": True,
                "group_mode": "experiments",
                "include_planner_switches": True,
                "include_executor_switches": False,
                "include_pair_matrix": False,
                "persist_single_side_selection": True,
                "planner_candidates": ["gpt-6.3-astra", "gpt-6.2-sol"],
                "executor_candidates": ["gpt-6.1-terra", "gpt-6-luna"],
            },
        })
        self.assertEqual(code, 200)
        clean_cat = self._get_json("/models")["models"]
        clean_exp = [m for m in clean_cat if m["slug"].startswith("codex_experiment:")]
        self.assertEqual(
            [(m["slug"], m["display_name"]) for m in clean_exp],
            [
                ("codex_experiment:orchestrator-think--gpt-6.3-astra", "编排器 · 6.3-Astra"),
                ("codex_experiment:orchestrator-think--gpt-6.2-sol", "编排器 · 6.2-Sol"),
            ],
        )
        # Selecting 编排器 · 6.2-Sol routes PLAN -> 6.2-sol, EXECUTE -> 6.1-terra (medium) & persists planner
        think_slug = "codex_experiment:orchestrator-think--gpt-6.2-sol"
        sent_tp = self.turn(key="pm_clean", model=think_slug, input=[{"role": "user", "content": "plan"}])
        self.assertEqual(sent_tp["model"], "gpt-6.2-sol")
        sent_te = self.turn(key="pm_clean", model=think_slug, input=[
            {"role": "user", "content": "plan"},
            {"type": "function_call", "name": "mcp__orchestrator__exit_plan_mode", "arguments": '{"plan":"go"}'},
            {"type": "function_call_output", "output": "ok"},
        ])
        self.assertEqual((sent_te["model"], sent_te["reasoning"]["effort"]), ("gpt-6.1-terra", "medium"))
        self.assertEqual(self.router.app.cfg["planner_model"], "gpt-6.2-sol")
        self.assertEqual(self.router.app.cfg["executor_model"], "gpt-6.1-terra")

        # 2) Expanded optional mode: executor switches + full pair matrix
        code, _, _ = self.request("POST", "/api/config", {
            "planner_model": "gpt-6.3-astra",
            "executor_model": "gpt-6.2-sol",
            "picker_menu": {
                "enabled": True,
                "group_mode": "experiments",
                "include_planner_switches": True,
                "include_executor_switches": True,
                "include_pair_matrix": True,
                "persist_single_side_selection": True,
                "planner_candidates": ["gpt-6.3-astra", "gpt-6.2-sol", "gpt-6-luna"],
                "executor_candidates": ["gpt-6.3-astra", "gpt-6.2-sol", "gpt-6-luna"],
            }
        })
        self.assertEqual(code, 200)
        cat = self._get_json("/models")["models"]
        slugs = [m["slug"] for m in cat]
        self.assertIn("codex_experiment:orchestrator-think--gpt-6.2-sol", slugs)
        self.assertIn("codex_experiment:orchestrator-exec--gpt-6-luna", slugs)
        self.assertIn("codex_experiment:orchestrator-pair--gpt-6.2-sol--gpt-6-luna", slugs)
        # Re-injecting from an already-injected catalog must be idempotent without duplicates
        rebuilt = router_mod.inject_virtual_model(cat, self.router.app.cfg)["models"]
        self.assertEqual([m["slug"] for m in rebuilt], slugs)

        # Pair matrix selection routes without overwriting global defaults
        pair_slug = "codex_experiment:orchestrator-pair--gpt-6.2-sol--gpt-6-luna"
        sent_p = self.turn(key="pm_pair", model=pair_slug, input=[{"role": "user", "content": "plan"}])
        self.assertEqual(sent_p["model"], "gpt-6.2-sol")
        sent_e = self.turn(key="pm_pair", model=pair_slug, input=[
            {"role": "user", "content": "plan"},
            {"type": "function_call", "name": "mcp__orchestrator__exit_plan_mode", "arguments": '{"plan":"go"}'},
            {"type": "function_call_output", "output": "ok"},
        ])
        self.assertEqual((sent_e["model"], sent_e["reasoning"]["effort"]), ("gpt-6-luna", "low"))
        self.assertEqual(self.router.app.cfg["planner_model"], "gpt-6.3-astra")
        self.assertEqual(self.router.app.cfg["executor_model"], "gpt-6.2-sol")

        # Single-side executor switch persists executor_model globally & updates catalog
        exec_slug = "codex_experiment:orchestrator-exec--gpt-6-luna"
        sent_ep = self.turn(key="pm_exec", model=exec_slug, input=[{"role": "user", "content": "plan"}])
        self.assertEqual(sent_ep["model"], "gpt-6.3-astra")
        self.assertEqual(self.router.app.cfg["executor_model"], "gpt-6-luna")
        self.assertEqual(json.loads(cfg_file.read_text())["executor_model"], "gpt-6-luna")

        # Validation rejects invalid group_mode and virtual slugs in candidate lists
        bad_code, _, _ = self.request("POST", "/api/config", {"picker_menu": {"group_mode": "invalid"}})
        self.assertEqual(bad_code, 400)
        bad_code2, _, _ = self.request("POST", "/api/config", {"picker_menu": {"planner_candidates": ["orchestrator"]}})
        self.assertEqual(bad_code2, 400)

        # group_mode="main" drops codex_experiment: prefix and MCP configure_orchestrator works
        code, _, raw_mcp = self.request("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 32, "method": "tools/call",
            "params": {"name": "configure_orchestrator", "arguments": {
                "scope": "global",
                "picker_menu": {"group_mode": "main"},
            }},
        })
        self.assertFalse(json.loads(raw_mcp)["result"]["isError"])
        main_slugs = [m["slug"] for m in self._get_json("/models")["models"]]
        self.assertIn("orchestrator-think--gpt-6.2-sol", main_slugs)
        self.assertFalse(any(s.startswith("codex_experiment:") for s in main_slugs))

        # Dashboard HTML contains the new Codex model picker configuration card
        code, _, html_body = self.request("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("Codex 模型选择页切换选项配置".encode("utf-8"), html_body)

    def test_user_interrupts_execution_triggers_plan_review(self):
        self.turn(key="intr", input=[
            {"role": "user", "content": "start"},
            {"type": "function_call", "name": "mcp__orchestrator__exit_plan_mode", "arguments": '{"plan":"run"}'},
            {"type": "function_call_output", "output": "ok"},
        ])
        self.assertEqual(self.snapshot("intr").phase, "EXECUTE")
        # User interrupts mid-execution (preceding item is tool output, not final_answer)
        sent = self.turn(key="intr", input=[
            {"role": "user", "content": "start"},
            {"type": "function_call_output", "output": "ok"},
            {"role": "user", "content": "stop and change approach"},
        ])
        self.assertEqual(sent["model"], self.cfg["planner_model"])
        self.assertEqual(self.snapshot("intr").phase, "PLAN_REVIEW")
        self.assertTrue(any(
            i.get("role") == "developer" and "user_interrupted_execution" in json.dumps(i)
            for i in sent["input"]
        ))

    def test_effort_clamping_and_ultra_logging(self):
        self.router.app.update_supported_efforts([
            {"slug": "gpt-6.3-astra", "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}, {"effort": "ultra"}]},
            {"slug": "gpt-6-luna", "supported_reasoning_levels": [{"effort": "low"}, {"effort": "medium"}, {"effort": "max"}]},
        ])
        self.router.app.state_machine.model_pairs["orchestrator-think-luna-exec-luna"] = ("gpt-6-luna", "gpt-6-luna")
        sent_astra = self.turn(key="eff1", model="orchestrator", reasoning={"effort": "ultra"}, input=[{"role": "user", "content": "hi"}])
        self.assertEqual(sent_astra["reasoning"]["effort"], "ultra")
        ev = self._get_json("/status")["recent_decisions"][-1]
        self.assertEqual(ev["effort"], "ultra")

        sent_luna = self.turn(key="eff2", model="orchestrator-think-luna-exec-luna", reasoning={"effort": "ultra"}, input=[{"role": "user", "content": "hi"}])
        self.assertEqual(sent_luna["reasoning"]["effort"], "max")

    def test_state_persistence_across_router_restart(self):
        self.turn(key="persist", input=[
            {"role": "user", "content": "go"},
            {"type": "function_call", "name": "mcp__orchestrator__exit_plan_mode", "arguments": '{"plan":"secret plan"}'},
            {"type": "function_call_output", "output": "ok"},
        ])
        self.assertEqual(self.snapshot("persist").phase, "EXECUTE")
        state_path = Path(self.cfg["state_file"])
        self.assertTrue(state_path.is_file())
        raw_state = state_path.read_text()
        self.assertNotIn("secret plan", raw_state)
        fresh = router_mod.OrchestratorStateMachine(self.cfg)
        st = fresh.lookup_session_for_hook("persist")
        self.assertIsNotNone(st)
        self.assertEqual(st.phase, "EXECUTE")

    def test_single_line_sse_commit_before_blank_line(self):
        # Single-line response.completed without trailing \n\n should still commit immediately
        raw = b'data: {"type":"response.completed","response":{"output":[{"type":"reasoning","id":"rs_single"}]}}\n'
        self.upstream_state.replies = [(200, "text/event-stream", raw, False)]
        self._post_responses({
            "model": "orchestrator",
            "prompt_cache_key": "single_sse",
            "input": [
                {"role": "user", "content": "go"},
                {"type": "function_call", "name": "mcp__orchestrator__exit_plan_mode", "arguments": '{"plan":"p"}'},
                {"type": "function_call_output", "output": "ok"},
            ],
        })
        self.assertEqual(self.snapshot("single_sse").phase, "EXECUTE")
        self.assertEqual(self.snapshot("single_sse").reasoning_models.get("rs_single"), self.cfg["executor_model"])

    def test_plan_mode_guard_hook(self):
        guard = Path(__file__).resolve().parent / "plan_mode_guard.py"
        cfg_file = Path(self.tmp.name) / "hook_cfg.json"
        cfg_file.write_text(json.dumps({"port": self.router.server_address[1]}))

        def run_guard(payload: dict) -> subprocess.CompletedProcess:
            return subprocess.run(
                [sys.executable, str(guard), "--config", str(cfg_file)],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                timeout=5,
            )

        # Unmanaged session -> fail open
        r = run_guard({"session_id": "unknown-sess", "tool_name": "apply_patch", "tool_input": "*** Begin Patch"})
        self.assertEqual((r.returncode, r.stdout), (0, ""))

        # Put hook_sess into PLAN
        self.turn(key="hook_sess", input=[{"role": "user", "content": "plan"}])
        self.assertEqual(run_guard({"session_id": "hook_sess", "tool_name": "exec_command", "tool_input": {"cmd": "git status"}}).returncode, 0)
        # exit_plan_mode with mutating words inside plan prose MUST NOT false-positive!
        r_plan = run_guard({
            "session_id": "hook_sess",
            "tool_name": "exec",
            "tool_input": {"input": 'text(await tools.mcp__orchestrator__exit_plan_mode({ plan: "call tools.apply_patch() and rm -rf dist" }))'},
        })
        self.assertEqual((r_plan.returncode, r_plan.stdout), (0, ""))

        # apply_patch & mutating shell in PLAN MUST be denied with exit 2
        r_deny = run_guard({"session_id": "hook_sess", "tool_name": "apply_patch", "tool_input": "*** Begin Patch"})
        self.assertEqual(r_deny.returncode, 2)
        self.assertEqual(json.loads(r_deny.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(run_guard({"session_id": "hook_sess", "tool_name": "exec_command", "tool_input": {"cmd": "rm -rf build"}}).returncode, 2)
        self.assertEqual(run_guard({"session_id": "hook_sess", "tool_name": "exec", "tool_input": {"input": 'await tools.apply_patch("x")'}}).returncode, 2)

        # Switch hook_sess to EXECUTE -> apply_patch allowed
        self.turn(key="hook_sess", input=[
            {"role": "user", "content": "plan"},
            {"type": "function_call", "name": "mcp__orchestrator__exit_plan_mode", "arguments": '{"plan":"go"}'},
            {"type": "function_call_output", "output": "ok"},
        ])
        self.assertEqual(run_guard({"session_id": "hook_sess", "tool_name": "apply_patch", "tool_input": "*** Begin Patch"}).returncode, 0)

    def test_same_model_same_effort_direct_passthrough_no_handoff(self):
        self.router.app.update_supported_efforts([
            {"slug": "gpt-6.2-sol", "display_name": "GPT-6.2-Sol", "supported_reasoning_levels": [{"effort": "low"}, {"effort": "medium"}, {"effort": "high"}, {"effort": "xhigh"}]},
        ])
        cfg_file = Path(self.tmp.name) / "direct_cfg.json"
        cfg_file.write_text(json.dumps({k: v for k, v in self.cfg.items() if not k.startswith("_")}))
        self.router.app.config_path = cfg_file
        code, _, _ = self.request("POST", "/api/config", {
            "planner_model": "gpt-6.2-sol",
            "planner_effort_mode": "medium",
            "executor_model": "gpt-6.2-sol",
            "executor_reasoning_effort": "medium",
        })
        self.assertEqual(code, 200)

        sent = self.turn(key="direct_1", instructions="BASE", input=[{"role": "user", "content": "hi"}])
        self.assertEqual((sent["model"], sent["reasoning"]["effort"]), ("gpt-6.2-sol", "medium"))
        self.assertEqual(self.snapshot("direct_1").phase, "DIRECT")
        self.assertNotIn("<plan_execute_protocol>", sent.get("instructions", ""))
        hook_state = self._get_json("/hook/phase?session_id=direct_1")
        self.assertEqual(hook_state["phase"], "DIRECT")
        self.assertTrue(hook_state["direct_mode"])

        guard = Path(__file__).resolve().parent / "plan_mode_guard.py"
        guard_cfg = Path(self.tmp.name) / "direct_hook_cfg.json"
        guard_cfg.write_text(json.dumps({"port": self.router.server_address[1]}))
        r_direct = subprocess.run(
            [sys.executable, str(guard), "--config", str(guard_cfg)],
            input=json.dumps({"session_id": "direct_1", "tool_name": "apply_patch", "tool_input": "*** Begin Patch"}),
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(r_direct.returncode, 0)

        # follow_client resolving to the same effort also enters DIRECT
        code, _, _ = self.request("POST", "/api/config", {"planner_effort_mode": "follow_client"})
        self.assertEqual(code, 200)
        sent_fc = self.turn(key="direct_fc", instructions="BASE", reasoning={"effort": "medium"}, input=[{"role": "user", "content": "hi"}])
        self.assertEqual((sent_fc["model"], sent_fc["reasoning"]["effort"]), ("gpt-6.2-sol", "medium"))
        self.assertEqual(self.snapshot("direct_fc").phase, "DIRECT")
        self.assertNotIn("<plan_execute_protocol>", sent_fc.get("instructions", ""))

        # Switching to split-effort restores two-phase PLAN + protocol + guard denial
        code, _, _ = self.request("POST", "/api/config", {"planner_effort_mode": "xhigh"})
        self.assertEqual(code, 200)
        sent_split = self.turn(key="direct_1", instructions="BASE", input=[{"role": "user", "content": "plan again"}])
        self.assertEqual((sent_split["model"], sent_split["reasoning"]["effort"]), ("gpt-6.2-sol", "xhigh"))
        self.assertEqual(self.snapshot("direct_1").phase, "PLAN")
        self.assertIn("<plan_execute_protocol>", sent_split.get("instructions", ""))
        r_deny = subprocess.run(
            [sys.executable, str(guard), "--config", str(guard_cfg)],
            input=json.dumps({"session_id": "direct_1", "tool_name": "apply_patch", "tool_input": "*** Begin Patch"}),
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(r_deny.returncode, 2)

    def test_verification_failure_escalates_across_edit_and_read_turns(self):
        self.cfg["review_interval"] = 20
        # Enter EXECUTE -> pytest fails (1) -> apply_patch ok -> rg ok -> pytest fails (2) -> PLAN_REVIEW
        self.turn(key="err_gap", input=[
            {"role": "user", "content": "fix"},
            {"type": "function_call", "name": "mcp__orchestrator__exit_plan_mode", "arguments": '{"plan":"fix"}'},
            {"type": "function_call_output", "output": "ok"},
        ])
        self.assertEqual(self.snapshot("err_gap").phase, "EXECUTE")
        self.turn(key="err_gap", input=[
            {"type": "function_call", "name": "exec_command", "arguments": '{"cmd":"pytest"}'},
            {"type": "function_call_output", "output": "Exit code: 1\n1 failed"},
        ])
        self.assertEqual(self.snapshot("err_gap").consecutive_errors, 1)
        self.turn(key="err_gap", input=[
            {"type": "function_call", "name": "apply_patch", "arguments": "*** Begin Patch"},
            {"type": "function_call_output", "output": "Exit code: 0\nupdated"},
        ])
        self.assertEqual(self.snapshot("err_gap").consecutive_errors, 1)
        self.turn(key="err_gap", input=[
            {"type": "function_call", "name": "exec_command", "arguments": '{"cmd":"rg foo router"}'},
            {"type": "function_call_output", "output": "Exit code: 0\nmatch"},
        ])
        self.assertEqual(self.snapshot("err_gap").consecutive_errors, 1)
        sent_esc = self.turn(key="err_gap", input=[
            {"type": "function_call", "name": "exec_command", "arguments": '{"cmd":"pytest"}'},
            {"type": "function_call_output", "output": "Exit code: 1\nstill failing"},
        ])
        self.assertEqual(self.snapshot("err_gap").phase, "PLAN_REVIEW")
        self.assertEqual(sent_esc["model"], self.cfg["planner_model"])
        self.assertEqual(self.snapshot("err_gap").review_trigger, "tool_error_2x")

        # Separate session: passing verification command resets consecutive_errors to 0
        self.turn(key="err_reset", input=[
            {"role": "user", "content": "fix"},
            {"type": "function_call", "name": "mcp__orchestrator__exit_plan_mode", "arguments": '{"plan":"fix"}'},
            {"type": "function_call_output", "output": "ok"},
        ])
        self.turn(key="err_reset", input=[
            {"type": "function_call", "name": "exec_command", "arguments": '{"cmd":"pytest"}'},
            {"type": "function_call_output", "output": "Exit code: 1\n1 failed"},
        ])
        self.turn(key="err_reset", input=[
            {"type": "function_call", "name": "apply_patch", "arguments": "*** Begin Patch"},
            {"type": "function_call_output", "output": "Exit code: 0"},
        ])
        self.turn(key="err_reset", input=[
            {"type": "function_call", "name": "exec_command", "arguments": '{"cmd":"pytest"}'},
            {"type": "function_call_output", "output": "Exit code: 0\n1 passed"},
        ])
        self.assertEqual(self.snapshot("err_reset").consecutive_errors, 0)
        sent_stay = self.turn(key="err_reset", input=[
            {"type": "function_call", "name": "exec_command", "arguments": '{"cmd":"pytest"}'},
            {"type": "function_call_output", "output": "Exit code: 1\nnew failure"},
        ])
        self.assertEqual(self.snapshot("err_reset").phase, "EXECUTE")
        self.assertEqual(self.snapshot("err_reset").consecutive_errors, 1)
        self.assertEqual(sent_stay["model"], self.cfg["executor_model"])

    def test_completed_assistant_turn_without_phase_resets_to_plan(self):
        self.turn(key="done_turn", input=[
            {"role": "user", "content": "start"},
            {"type": "function_call", "name": "mcp__orchestrator__exit_plan_mode", "arguments": '{"plan":"run"}'},
            {"type": "function_call_output", "output": "ok"},
        ])
        self.assertEqual(self.snapshot("done_turn").phase, "EXECUTE")
        # Completed assistant message without phase field -> next user prompt resets to PLAN
        sent = self.turn(key="done_turn", input=[
            {"role": "user", "content": "start"},
            {"role": "assistant", "content": "Done."},
            {"role": "user", "content": "next task"},
        ])
        self.assertEqual(self.snapshot("done_turn").phase, "PLAN")
        self.assertEqual(self.snapshot("done_turn").active_plan, "")
        self.assertFalse(any("user_interrupted_execution" in json.dumps(i) for i in sent["input"]))

        # Assistant commentary message followed by user message -> still triggers PLAN_REVIEW
        self.turn(key="intr_commentary", input=[
            {"role": "user", "content": "start"},
            {"type": "function_call", "name": "mcp__orchestrator__exit_plan_mode", "arguments": '{"plan":"run"}'},
            {"type": "function_call_output", "output": "ok"},
        ])
        sent_intr = self.turn(key="intr_commentary", input=[
            {"role": "user", "content": "start"},
            {"role": "assistant", "phase": "commentary", "content": "working on it"},
            {"role": "user", "content": "stop and rethink"},
        ])
        self.assertEqual(self.snapshot("intr_commentary").phase, "PLAN_REVIEW")
        self.assertTrue(any("user_interrupted_execution" in json.dumps(i) for i in sent_intr["input"]))

    def test_session_effort_override_follow_client_and_validation(self):
        self.router.app.update_supported_efforts([
            {"slug": "gpt-6.3-astra", "display_name": "GPT-6.3-Astra", "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}, {"effort": "xhigh"}]},
            {"slug": "gpt-6.2-sol", "display_name": "GPT-6.2-Sol", "supported_reasoning_levels": [{"effort": "low"}, {"effort": "medium"}, {"effort": "high"}]},
        ])
        cfg_file = Path(self.tmp.name) / "ov_cfg.json"
        cfg_file.write_text(json.dumps({k: v for k, v in self.cfg.items() if not k.startswith("_")}))
        self.router.app.config_path = cfg_file
        self.request("POST", "/api/config", {"planner_effort_mode": "xhigh"})
        self.turn(key="ov_sess", input=[{"role": "user", "content": "init"}])

        # Session planner_effort="follow_client" overrides global xhigh
        code, _, _ = self.request("POST", "/api/session/override", {
            "session": "ov_sess", "planner_effort": "follow_client",
        })
        self.assertEqual(code, 200)
        sent = self.turn(key="ov_sess", reasoning={"effort": "low"}, input=[{"role": "user", "content": "plan"}])
        self.assertEqual(sent["reasoning"]["effort"], "low")

        # executor_effort="follow_client" must be rejected on both API and MCP
        code, _, _ = self.request("POST", "/api/session/override", {
            "session": "ov_sess", "executor_effort": "follow_client",
        })
        self.assertEqual(code, 400)
        code, _, raw = self.request("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 99, "method": "tools/call",
            "params": {"name": "configure_orchestrator", "arguments": {
                "scope": "session", "session_id": "ov_sess", "executor_effort": "follow_client",
            }},
        })
        self.assertTrue(json.loads(raw)["result"]["isError"])

    def test_gate_tools_works_with_same_model_split_effort(self):
        self.router.app.update_supported_efforts([
            {"slug": "gpt-6.2-sol", "display_name": "GPT-6.2-Sol", "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}, {"effort": "xhigh"}]},
        ])
        cfg_file = Path(self.tmp.name) / "gate_same_cfg.json"
        cfg_file.write_text(json.dumps({k: v for k, v in self.cfg.items() if not k.startswith("_")}))
        self.router.app.config_path = cfg_file
        self.request("POST", "/api/config", {
            "planner_model": "gpt-6.2-sol",
            "planner_effort_mode": "xhigh",
            "executor_model": "gpt-6.2-sol",
            "executor_reasoning_effort": "low",
            "cache_mode": "gate_tools",
        })
        tools = [
            {"type": "function", "name": "apply_patch"},
            {"type": "function", "name": "read_file"},
        ]
        sent_plan = self.turn(key="gate_same", tools=tools, input=[{"role": "user", "content": "plan"}])
        self.assertEqual(self.snapshot("gate_same").phase, "PLAN")
        self.assertEqual([t["name"] for t in sent_plan["tools"]], ["read_file"])
        sent_exec = self.turn(key="gate_same", tools=tools, input=[
            {"role": "user", "content": "plan"},
            {"type": "function_call", "name": "mcp__orchestrator__exit_plan_mode", "arguments": '{"plan":"go"}'},
            {"type": "function_call_output", "output": "ok"},
        ])
        self.assertEqual(self.snapshot("gate_same").phase, "EXECUTE")
        self.assertEqual([t["name"] for t in sent_exec["tools"]], ["apply_patch", "read_file"])

    def test_mcp_status_includes_sessions_and_neutral_handoff_text(self):
        self.turn(key="mcp_sess", input=[{"role": "user", "content": "plan"}])
        code, _, raw_st = self.request("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 50, "method": "tools/call",
            "params": {"name": "get_orchestrator_status", "arguments": {}},
        })
        self.assertEqual(code, 200)
        st = json.loads(json.loads(raw_st)["result"]["content"][0]["text"])
        self.assertTrue(st["same_model_same_effort_passthrough"])
        self.assertTrue(isinstance(st["sessions"], list) and len(st["sessions"]) >= 1)
        self.assertIn("session", st["sessions"][0])
        self.assertIn("direct_mode", st["sessions"][0])

        _, _, raw_exit = self.request("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 51, "method": "tools/call",
            "params": {"name": "exit_plan_mode", "arguments": {"plan": "do work"}},
        })
        exit_text = json.loads(raw_exit)["result"]["content"][0]["text"]
        self.assertIn("[ORCHESTRATOR_HANDOFF:EXIT_PLAN_MODE id=", exit_text)
        self.assertIn("configured execution model", exit_text)
        self.assertNotIn(self.cfg["executor_model"], exit_text)

        _, _, raw_rev = self.request("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 52, "method": "tools/call",
            "params": {"name": "request_plan_review", "arguments": {"reason": "blocked", "report": "stuck"}},
        })
        rev_text = json.loads(raw_rev)["result"]["content"][0]["text"]
        self.assertIn("[ORCHESTRATOR_HANDOFF:PLAN_REVIEW id=", rev_text)
        self.assertIn("configured planning model", rev_text)
        self.assertNotIn(self.cfg["planner_model"], rev_text)


class DetectionTests(unittest.TestCase):
    def test_command_fields_and_boundaries(self):
        for cmd in ("rm -rf build", "sed -i '' s/a/b/ x", "git commit -m demo", "mkdir -p a",
                    "git -C repo commit", "echo ok > build.log", "echo ok >>file"):
            for key in ("arguments", "input"):
                for field in ("cmd", "command"):
                    self.assertTrue(router_mod.has_mutating_tool_call([{"type": "function_call",
                        "name": "exec_command", key: json.dumps({field: cmd})}]), cmd)
        for cmd in ("ls 2>&1", "echo hi >&2", "1 > 0", "test 1 >= 0", "echo hi >/dev/null", "git status"):
            self.assertFalse(router_mod.has_mutating_tool_call([{"type": "function_call",
                        "name": "exec_command", "arguments": json.dumps({"cmd": cmd})}]), cmd)
        for name in ("get_credit_info", "write_stdin"):
            self.assertFalse(router_mod.has_mutating_tool_call([{"type": "function_call", "name": name}]))
        self.assertTrue(router_mod.has_mutating_tool_call([{"type": "custom_tool_call",
            "name": "exec", "input": 'text(await tools.apply_patch("patch"))'}]))
        self.assertFalse(router_mod.has_mutating_tool_call([{"type": "custom_tool_call",
            "name": "exec", "input": 'text(3 > 2); text("remove item")'}]))
        for cmd, writes in (("pwd", False), ("echo ok > out.log", True)):
            self.assertEqual(router_mod.has_mutating_tool_call([{"type": "custom_tool_call",
                "name": "exec", "input": f'text(await tools.exec_command({{cmd:{json.dumps(cmd)}}}))'}]), writes)
        for command in ('tools.exec_command({cmd:"pwd"}); tools.exec_command({cmd:"touch tmp"})',
                        "tools.exec_command({cmd:'mkdir tmp'})",
                        "tools.exec_command({cmd:`echo ok > out`})"):
            self.assertTrue(router_mod.has_mutating_tool_call([{
                "type": "custom_tool_call", "name": "exec", "input": command}]))

    def test_exit_code_precedence(self):
        for output in ("Exit code: 0\n3 passed, 0 failed", "Exit code: 0\nVALIDATION FAILED:",
                       {"exit_code": 0, "stdout": "failed"}, {"returncode": 0, "stderr": "FAILED"},
                       '{"exit_code":0,"output":"failed"}'):
            self.assertFalse(router_mod.outputs_have_error([{"output": output}]))
        for output in ("Exit code: -9", "exited with code -1", {"returncode": -9}, "verification failed"):
            self.assertTrue(router_mod.outputs_have_error([{"output": output}]))

    def test_multisegment_tool_exit_and_false_positives(self):
        def output(*parts):
            return [{"type": "custom_tool_call_output",
                     "output": [{"type": "input_text", "text": p} for p in parts]}]
        self.assertFalse(router_mod.outputs_have_error(output(
            "Script completed\nOutput:", 'if status == "failed":\n    pass',
            "curl: Failed to connect once; retry succeeded")))
        self.assertFalse(router_mod.outputs_have_error(output("Verification failed", '{"exit":0}')))
        self.assertTrue(router_mod.outputs_have_error(output("Script completed", '{"exit":1}')))
        self.assertTrue(router_mod.outputs_have_error(output("Script completed", "Exit code: -2")))
        self.assertTrue(router_mod.outputs_have_error(output(
            "Script completed", '{"exit":0}', "Process exited with code 7")))
        self.assertFalse(router_mod.outputs_have_error(output(
            "Process exited with code 0\nOutput:\nExit code: 7")))
        self.assertTrue(router_mod.outputs_have_error([{"output": {"status": "failed"}}]))
        self.assertTrue(router_mod.outputs_have_error(output('{"isError":true}')))

    def test_hardened_mutating_command_and_js_detection(self):
        for cmd in (
            "git add .",
            "git stash",
            "patch -p1 < a.diff",
            "rsync -a a/ b/",
            "curl -o out.txt https://example.com",
            "python3 -c \"import os\nos.remove('x')\"",
        ):
            self.assertTrue(router_mod.command_is_mutating(cmd), cmd)
        for cmd in (
            "git status",
            "git diff",
            "git log -n 5",
            "pytest -q",
            "curl -sS http://127.0.0.1:18787/health",
        ):
            self.assertFalse(router_mod.command_is_mutating(cmd), cmd)
        self.assertTrue(router_mod.exec_js_is_mutating('await tools["apply_patch"]("x")'))
        self.assertTrue(router_mod.exec_js_is_mutating('await tools.exec_command({ cmd: `rm -rf ${dir}` })'))
        self.assertFalse(
            router_mod.exec_js_is_mutating(
                'text(await tools.mcp__orchestrator__exit_plan_mode({ plan: "tools[\'apply_patch\'] and git add ." }))'
            )
        )


class ControllerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve() / "router's & test"
        self.home = root / "codex's & home"
        self.home.mkdir(parents=True)
        self.path = self.home / "config.toml"
        source = Path(__file__).resolve().parents[1]
        for file in ("scripts/orchestrator-ctl.sh", "router/orchestrator_router.py", "router/dashboard_ui.py"):
            (root / file).parent.mkdir(exist_ok=True)
            shutil.copy2(source / file, root / file)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        cfg = json.loads((source / "router/router_config.json").read_text())
        cfg.update(port=self.port, upstream_proxy="none", upstream_base_url="http://127.0.0.1:1")
        (root / "router/router_config.json").write_text(json.dumps(cfg))
        cached_slugs = list(dict.fromkeys([cfg["planner_model"], cfg["executor_model"], "gpt-6.2-sol", "gpt-6-luna"]))
        (self.home / "models_cache.json").write_text(json.dumps({"models": [{"slug": s} for s in cached_slugs]}))
        self.argv = ["/bin/bash", str(root / "scripts/orchestrator-ctl.sh"),
                     "--codex-home", str(self.home), "--no-launchd"]
        self.pid = self.home / "orchestrator-router.pid"
        self.addCleanup(self.cleanup_router)

    def cleanup_router(self):
        if self.pid.exists():
            self.ctl("stop")

    def ctl(self, action, expected=0):
        p = subprocess.run([*self.argv, action], capture_output=True, text=True, timeout=20)
        self.assertEqual(p.returncode, expected, p.stdout + p.stderr)

    def test_enable_disable_without_provider(self):
        original = """# top
matrix = [
  [1, 2],
  [3, 4],
]
notes = '''
[not.a.table]
model = "leave"
'''
model = "original" # keep

# server settings
[mcp_servers.node_repl.env]
SKY_AUDIO_MODEL_ALLOWLIST = '["other"]'
"""
        self.path.write_text(original)
        self.ctl("enable")
        self.assertTrue(self.pid.exists())
        active = self.path.read_text()
        self.assertIn("# server settings\n[mcp_servers.node_repl.env]", active)
        cfg = tomllib.loads(active)
        self.assertEqual(cfg["model_provider"], "orchestrator_local")
        self.assertEqual(cfg["matrix"], [[1, 2], [3, 4]])
        self.assertEqual(cfg["notes"], tomllib.loads(original)["notes"])
        self.assertEqual(json.loads(Path(cfg["model_catalog_json"]).read_text())["models"][0]["slug"], "orchestrator")
        self.assertIn("orchestrator", json.loads(cfg["mcp_servers"]["node_repl"]["env"]["SKY_AUDIO_MODEL_ALLOWLIST"]))
        # Verify MCP server and hooks.json were also created and then cleanly removed
        self.assertIn("orchestrator", cfg.get("mcp_servers", {}))
        hooks_data = json.loads((self.home / "hooks.json").read_text())
        self.assertTrue(hooks_data["hooks"]["PreToolUse"])
        self.path.write_text(active.replace('model = "original"', 'model = "orchestrator"'))
        self.ctl("enable")
        self.ctl("restart")
        self.ctl("disable")
        self.assertEqual(tomllib.loads(self.path.read_text()), tomllib.loads(original))
        self.assertIn('model = "original" # keep', self.path.read_text())
        self.assertFalse((self.home / "hooks.json").exists())
        self.assertFalse(self.pid.exists())
        self.assertIn(original, [p.read_text() for p in self.home.glob("config.toml.bak.*")])
        with socket.socket() as s:
            self.assertNotEqual(s.connect_ex(("127.0.0.1", self.port)), 0)

    def test_restore_previous_provider_and_catalog(self):
        original = 'model_provider = "old"\nmodel_catalog_json = "/tmp/a#b" # path\nmodel = "start"\n'
        self.path.write_text(original)
        self.ctl("enable")
        self.path.write_text(self.path.read_text().replace('"start"', '"orchestrator"'))
        self.ctl("disable")
        self.assertEqual(self.path.read_text(), original)

    def test_disable_legacy_and_missing_provider(self):
        (self.home / "orchestrator-router.prev-provider").write_text("old\n")
        self.path.write_text('model_provider = "orchestrator_local"\nmodel = "orchestrator"\n')
        self.ctl("disable")
        self.assertEqual(tomllib.loads(self.path.read_text()), {"model_provider": "old", "model": "gpt-6.3-astra"})
        self.path.write_text('model = "orchestrator"\nSKY_AUDIO_MODEL_ALLOWLIST = ["other", "orchestrator"]\n')
        self.ctl("disable")
        self.assertEqual(tomllib.loads(self.path.read_text()), {"model": "gpt-6.3-astra", "SKY_AUDIO_MODEL_ALLOWLIST": ["other"]})

    def test_start_failure_restores_config(self):
        # Simulate failure after the config has been switched, without launchd.
        script = Path(self.argv[1])
        script.write_text(script.read_text().replace("cmd_start() {", "cmd_start() {\n  exit 1"))
        original = 'model = "start"\nmodel_provider = "old"\n'
        self.path.write_text(original)
        self.ctl("enable", expected=1)
        self.assertEqual(self.path.read_text(), original)
        self.assertEqual(len(list(self.home.glob("config.toml.bak.*"))), 2)
        self.assertFalse(self.pid.exists())

    def test_reject_unrelated_pid(self):
        self.pid.write_text(str(os.getpid()))
        try:
            self.ctl("stop", expected=1)
        finally:
            self.pid.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
