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
                    "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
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
            "max_plan_read_turns": 4,
            "review_interval": 3,
            "error_escalation_threshold": 2,
            "catalog_fallback_path": str(self.fallback_path),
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

        # Next turn includes astra's reasoning item + mutating apply_patch call/output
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
                    {"type": "function_call", "name": "apply_patch", "arguments": "*** Begin Patch"},
                    {"type": "function_call_output", "output": "Success"},
                ],
            }
        )
        sent = self.upstream_state.recorded_requests[-1]["body"]
        self.assertEqual(sent["model"], "gpt-6.2-sol")
        self.assertEqual(sent["reasoning"]["effort"], "low")
        self.assertNotIn("previous_response_id", sent)
        self.assertFalse(any(i.get("id") == "rs_astra_1" for i in sent["input"]))
        self.assertTrue(any(i.get("name") == "apply_patch" for i in sent["input"]))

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
        for i in range(1, 5):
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
        # Handoff to executor
        self._post_responses(
            {
                "model": "orchestrator",
                "prompt_cache_key": "sess_err",
                "input": [
                    {"role": "user", "content": "Fix bug"},
                    {"type": "function_call", "name": "apply_patch", "arguments": "patch1"},
                    {"type": "function_call_output", "output": "Success"},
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
        self.assertIn("phase=EXECUTE", sent["instructions"])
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
        self.assertEqual(self.turn(key="four")["model"], self.cfg["executor_model"])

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


class ControllerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve() / "router's & test"
        self.home = root / "codex's & home"
        self.home.mkdir(parents=True)
        self.path = self.home / "config.toml"
        source = Path(__file__).resolve().parents[1]
        for file in ("scripts/orchestrator-ctl.sh", "router/orchestrator_router.py"):
            (root / file).parent.mkdir(exist_ok=True)
            shutil.copy2(source / file, root / file)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        cfg = json.loads((source / "router/router_config.json").read_text())
        cfg.update(port=self.port, upstream_proxy="none", upstream_base_url="http://127.0.0.1:1")
        (root / "router/router_config.json").write_text(json.dumps(cfg))
        (self.home / "models_cache.json").write_text(json.dumps({"models": [
            {"slug": cfg["planner_model"]}, {"slug": cfg["executor_model"]}]}))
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
        self.path.write_text(active.replace('model = "original"', 'model = "orchestrator"'))
        self.ctl("enable")
        self.ctl("restart")
        self.ctl("disable")
        self.assertEqual(tomllib.loads(self.path.read_text()), tomllib.loads(original))
        self.assertIn('model = "original" # keep', self.path.read_text())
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
