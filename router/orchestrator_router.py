#!/usr/bin/env python3
"""Local Responses API router that exposes an `orchestrator` model in Codex.

Features:
- Pure Python 3 standard library (no external dependencies).
- Reuses Codex's own ChatGPT Plus / OpenAI auth headers (never reads auth.json).
- Injects a virtual `Orchestrator (编排器)` model into GET /models and fallback catalog.
- Dynamically routes `orchestrator` turns between a strong Planner model and a fast
  Executor model based on conversation phase, mutating tool calls, checkpoints, and errors.
- Strips foreign `reasoning` (`encrypted_content`) items across model switches and
  auto-retries once if upstream returns a 400 reasoning/encrypted_content error.
- Passes all non-orchestrator models through untouched byte-for-byte.
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import copy
import datetime
import gzip
import hashlib
import http.client
import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import zlib
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "router_config.json"

HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}

TOOL_OUTPUT_TYPES = {
    "function_call_output",
    "custom_tool_call_output",
    "local_shell_call_output",
    "computer_call_output",
}

TOOL_CALL_TYPES = {
    "function_call",
    "custom_tool_call",
    "local_shell_call",
    "computer_call",
}

MUTATING_NAMES = {
    "apply_patch", "write", "write_file", "edit", "edit_file", "delete", "delete_file",
    "remove", "remove_file", "create_file", "replace", "replace_file", "patch", "patch_file",
}
MUTATING_SHELL_RE = re.compile(
    r"(?:^|[;&|(\s])(?:sed\s+(?:-\w*i\w*|--in-place)\b|"
    r"(?:rm|mv|cp|mkdir|touch|chmod|chown|tee)\b|"
    r"git\s+(?:-C\s+(?:\"[^\"]*\"|'[^']*'|\S+)\s+)*(?:commit|checkout|switch|merge|rebase|reset|apply|am|push)\b|"
    r"(?:npm|pnpm|pip)\s+install\b|(?:yarn|uv)\s+add\b)", re.I
)
REDIRECT_RE = re.compile(r"(?<![>\-=])>>?(?![>=&])\s*([^\s&>]+)")
EXIT_CODE_RE = re.compile(
    r"^(?:(?:process )?exit code:|(?:process )?exited with code\b)[ \t]*(-?\d+)\b", re.I | re.M
)
ERROR_OUTPUT_RE = re.compile(
    r"^(?:Traceback \(most recent call last\):|FAILED(?:\b|:)|"
    r"(?:validation|verification|test|command|script) failed\b)", re.I | re.M
)


def load_config(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def parse_proxy_url(proxy_url: str) -> tuple[str, int] | None:
    if not proxy_url:
        return None
    if "://" not in proxy_url:
        proxy_url = f"http://{proxy_url}"
    parsed = urllib.parse.urlparse(proxy_url)
    if not parsed.hostname:
        return None
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return parsed.hostname, port


def detect_upstream_proxy(
    upstream_url: str, configured_proxy: str = "auto"
) -> tuple[str, int] | None:
    parsed_upstream = urllib.parse.urlparse(upstream_url)
    host = (parsed_upstream.hostname or "").lower()
    if host in {"127.0.0.1", "localhost", "::1"}:
        return None

    mode = (configured_proxy or "auto").strip()
    if mode.lower() in {"none", "off", "direct", ""}:
        return None
    if mode.lower() != "auto":
        return parse_proxy_url(mode)

    for env_key in (
        "ORCHESTRATOR_UPSTREAM_PROXY",
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
    ):
        val = os.environ.get(env_key, "").strip()
        if val:
            return parse_proxy_url(val)

    if sys.platform == "darwin":
        try:
            out = subprocess.check_output(
                ["scutil", "--proxy"], text=True, stderr=subprocess.DEVNULL, timeout=2
            )
            kv: dict[str, str] = {}
            for line in out.splitlines():
                m = re.match(r"^\s*([A-Za-z0-9_]+)\s*:\s*(.+?)\s*$", line)
                if m:
                    kv[m.group(1)] = m.group(2)
            if kv.get("HTTPSEnable") == "1" and kv.get("HTTPSProxy") and kv.get("HTTPSPort"):
                return kv["HTTPSProxy"], int(kv["HTTPSPort"])
            if kv.get("HTTPEnable") == "1" and kv.get("HTTPProxy") and kv.get("HTTPPort"):
                return kv["HTTPProxy"], int(kv["HTTPPort"])
        except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
            raise RuntimeError("proxy detection failed") from exc
    return None


def inject_virtual_model(models_list: list[dict[str, Any]], cfg: dict[str, Any]) -> dict[str, Any]:
    slug = cfg["virtual_model_slug"]
    planner_slug = cfg["planner_model"]
    filtered = [copy.deepcopy(m) for m in models_list if isinstance(m, dict) and m.get("slug") != slug]

    template: dict[str, Any] | None = None
    for m in filtered:
        if m.get("slug") == planner_slug:
            template = copy.deepcopy(m)
            break
    if template is None and filtered:
        template = copy.deepcopy(filtered[0])
    if template is None:
        template = {
            "slug": slug,
            "supported_reasoning_levels": [
                {"effort": "low", "description": "Fast responses"},
                {"effort": "medium", "description": "Balanced"},
                {"effort": "high", "description": "Deep reasoning"},
            ],
            "shell_type": "unified_exec",
            "input_modalities": ["text", "image"],
            "context_window": 272000,
            "supported_in_api": True,
        }

    template["slug"] = slug
    template["display_name"] = cfg["virtual_model_display_name"]
    template["description"] = cfg["virtual_model_description"]
    template["priority"] = 0
    template["visibility"] = "list"
    template["default_reasoning_level"] = cfg.get("planner_default_reasoning_effort", "high")
    template["upgrade"] = None
    template["availability_nux"] = None
    return {"models": [template, *filtered]}


def _extract_text_from_item(item: dict[str, Any]) -> str:
    content = item.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for c in content:
            if isinstance(c, dict):
                txt = c.get("text") or c.get("output_text") or c.get("input_text") or ""
                if isinstance(txt, str):
                    parts.append(txt)
            elif isinstance(c, str):
                parts.append(c)
        return "\n".join(parts)
    if isinstance(item.get("output"), str):
        return item["output"]
    if isinstance(item.get("text"), str):
        return item["text"]
    return ""


def outputs_have_error(trailing_outputs: list[dict[str, Any]]) -> bool:
    for item in trailing_outputs:
        raw = item.get("output", item)
        parts = ([c.get("text") for c in raw if isinstance(c, dict)]
                 if isinstance(raw, list) else [raw])
        def exit_codes(obj):
            return [obj[k] for k in ("exit_code", "returncode", "exit") if type(obj.get(k)) is int]

        def failed(obj):
            return obj.get("isError") is True or str(obj.get("status", "")).lower() in {"error", "failed"}

        if failed(item):
            return True
        codes = exit_codes(item)
        texts = []
        for part in parts:
            if isinstance(part, str):
                texts.append(part)
                try:
                    decoded = json.loads(part)
                except ValueError:
                    decoded = None
                if isinstance(decoded, dict):
                    if failed(decoded):
                        return True
                    codes.extend(exit_codes(decoded))
                else:
                    metadata = re.split(r"^(?:Output|Final output):", part, maxsplit=1, flags=re.M)[0]
                    codes.extend(int(rc) for rc in EXIT_CODE_RE.findall(metadata))
            elif isinstance(part, dict):
                if failed(part):
                    return True
                codes.extend(exit_codes(part))
        text = "\n".join(texts)
        if any(codes) or (not codes and ERROR_OUTPUT_RE.search(text)):
            return True
    return False


def has_mutating_tool_call(preceding_items: list[dict[str, Any]]) -> bool:
    def writes(command):
        return MUTATING_SHELL_RE.search(command) is not None or any(
            match[1] != "/dev/null" and not match[1].isdecimal()
            for match in REDIRECT_RE.finditer(command)
        )

    for item in preceding_items:
        if item.get("type") not in TOOL_CALL_TYPES:
            continue
        name = str(item.get("name", "")).lower().split(".")[-1].split("__")[-1]
        if name in MUTATING_NAMES:
            return True
        args = item.get("arguments") or item.get("input") or item.get("action")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                pass
        if isinstance(args, dict):
            args = args.get("cmd") or args.get("command")
        if isinstance(args, list):
            args = " ".join(map(str, args))
        if name == "exec" and item.get("type") == "custom_tool_call":
            if isinstance(args, str) and re.search(r"\btools\.apply_patch\s*\(", args):
                return True
            # Inspect literal command arguments only. The surrounding wrapper
            # is JavaScript, so its operators are not shell redirects.
            if not isinstance(args, str):
                continue
            pattern = r"""\btools\.exec_command\s*\(\s*\{\s*(?:["']cmd["']|cmd)\s*:\s*(["'`])((?:\\[\s\S]|(?!\1)[^\\])*)\1"""
            for match in re.finditer(pattern, args):
                delimiter, command = match.groups()
                if delimiter == '"':
                    try:
                        command = json.loads(match[1] + match[2] + match[1])
                    except ValueError:
                        continue
                elif delimiter == "`" and "${" in command:
                    continue
                else:
                    command = command.replace("\\" + delimiter, delimiter)
                if writes(command):
                    return True
            continue
        if not isinstance(args, str) or name == "write_stdin":
            continue
        if writes(args):
            return True
    return False


def contains_audio(value: Any) -> bool:
    if not isinstance(value, list):
        return False
    for item in value:
        if not isinstance(item, dict) or not _is_user_message(item):
            continue
        content = item.get("content")
        if isinstance(content, list) and any(
            isinstance(part, dict) and part.get("type") in ("input_audio", "audio")
            for part in content
        ):
            return True
    return False


def hop_headers(headers: Any) -> set[str]:
    return HOP_BY_HOP_HEADERS | {
        part.strip().lower() for line in headers.get_all("Connection", [])
        for part in line.split(",")
    }


def _is_tool_output_item(item: dict[str, Any]) -> bool:
    return item.get("type") in TOOL_OUTPUT_TYPES or item.get("role") == "tool"


def _is_user_message(item: dict[str, Any]) -> bool:
    return item.get("role") == "user" and item.get("type") in (None, "message")


def _is_routing_item(item: Any) -> bool:
    return (isinstance(item, dict)
            and item.get("type") not in {"reasoning", "agent_message", "additional_tools"}
            and item.get("role") not in {"developer", "system"})


@dataclass
class SessionState:
    phase: str = "PLAN"
    last_model: str = ""
    plan_read_turns: int = 0
    exec_turns: int = 0
    consecutive_errors: int = 0
    reasoning_models: dict[str, str] = field(default_factory=dict)
    updated_at: float = field(default_factory=time.time)


@dataclass
class RouteDecision:
    target_model: str
    effort: str | None
    phase: str
    reason: str
    model_switched: bool
    pending: SessionState


class OrchestratorStateMachine:
    """Thread-safe per-conversation state machine for dual-model routing."""

    def __init__(self, cfg: dict[str, Any], max_sessions: int = 200) -> None:
        self.cfg = cfg
        self.max_sessions = max_sessions
        self._lock = threading.Lock()
        # Bound the lock table while serializing overlapping requests for one session.
        self.turn_locks = [threading.Lock() for _ in range(256)]
        self._sessions: "collections.OrderedDict[str, SessionState]" = collections.OrderedDict()
        self.recent_events: "collections.deque[dict[str, Any]]" = collections.deque(maxlen=50)

    def extract_session_key(self, body: dict[str, Any], headers: Any) -> str | None:
        for h in ("x-codex-conversation-id", "conversation_id", "session_id"):
            val = headers.get(h) if headers else None
            if isinstance(val, str) and val.strip():
                return f"hdr:{val.strip()}"
        pc_key = body.get("prompt_cache_key")
        if isinstance(pc_key, str) and pc_key.strip():
            return f"pc:{pc_key.strip()}"
        # Equal prompts do not identify the same conversation. Anonymous
        # requests can still use the handoff marker in their own input.
        return None

    def decide(self, session_key: str | None, body: dict, compact: bool = False) -> RouteDecision:
        """Propose one transition on a private snapshot. No session is created here."""
        with self._lock:
            st = copy.deepcopy(self._sessions.get(session_key, SessionState()))
        previous = st.last_model
        items = body.get("input")
        items = [i for i in items if _is_routing_item(i)] if isinstance(items, list) else []
        end = len(items)
        while end and _is_tool_output_item(items[end - 1]):
            end -= 1
        start = end
        while start and not (_is_user_message(items[start - 1]) or _is_tool_output_item(items[start - 1])):
            start -= 1
        preceding, outputs = items[start:end], items[end:]
        marker = next((
            line.strip() for item in reversed(preceding) if item.get("role") == "assistant"
            for line in reversed(_extract_text_from_item(item).splitlines())
            if line.strip() in {"[EXIT_PLAN_MODE]", "[HANDOFF_TO_EXECUTOR]", "[PLAN_REVIEW]"}
        ), None)

        def reset(phase: str) -> None:
            st.phase = phase
            st.plan_read_turns = st.exec_turns = st.consecutive_errors = 0

        limit = int(self.cfg.get("max_plan_read_turns", 4))
        interval = int(self.cfg.get("review_interval", 6))
        threshold = int(self.cfg.get("error_escalation_threshold", 2))
        if compact:
            # Compaction is a maintenance request, not a new conversation turn.
            reason = "compact"
        elif items and _is_user_message(items[-1]):
            reset("PLAN")
            reason = "user_message"
        elif marker == "[PLAN_REVIEW]":
            reset("PLAN_REVIEW")
            reason = "explicit_plan_review"
        elif marker and st.phase in {"PLAN", "PLAN_REVIEW"}:
            reset("EXECUTE")
            st.exec_turns = 1
            st.consecutive_errors = int(outputs_have_error(outputs))
            reason = "explicit_handoff"
        elif outputs:
            st.consecutive_errors = st.consecutive_errors + 1 if outputs_have_error(outputs) else 0
            if st.consecutive_errors >= threshold:
                reset("PLAN_REVIEW")
                reason = f"tool_error_{threshold}x"
            elif st.phase == "EXECUTE":
                st.exec_turns += 1
                reason = f"exec_turn_{st.exec_turns}/{interval}"
                if st.exec_turns > interval:
                    reset("PLAN_REVIEW")
                    reason = f"checkpoint_{interval}"
            elif has_mutating_tool_call(preceding):
                st.phase, st.exec_turns = "EXECUTE", 1
                reason = "handoff_on_write"
            else:
                st.plan_read_turns += 1
                reason = f"plan_read_{st.plan_read_turns}/{limit}"
                if st.plan_read_turns > limit:
                    st.phase, st.exec_turns = "EXECUTE", 1
                    reason = "plan_read_cap"
        elif not marker and not (previous and items and body.get("previous_response_id")):
            reset("PLAN")
            reason = "default_planner"
        else:
            reason = "already_executing" if marker else "continuation"

        audio = contains_audio(body.get("input"))
        execute = st.phase == "EXECUTE" and not compact and not audio
        target = self.cfg["executor_model" if execute else "planner_model"]
        reasoning = body.get("reasoning")
        requested = reasoning.get("effort") if isinstance(reasoning, dict) else None
        effort = self.cfg.get("planner_default_reasoning_effort", "high")
        if isinstance(requested, str) and requested:
            effort = requested
        if execute:
            effort = self.cfg.get("executor_reasoning_effort", "low")
        if audio and not compact:
            reason = "audio_planner"
        st.last_model = target
        return RouteDecision(target, effort, st.phase, reason, bool(previous and previous != target), st)

    @staticmethod
    def prepare(body: dict, decision: RouteDecision, strip_all: bool = False) -> tuple[dict, int]:
        out = copy.deepcopy(body)
        out["model"] = decision.target_model
        compact = decision.reason == "compact"
        if not compact:
            if not isinstance(out.get("reasoning"), dict):
                out["reasoning"] = {}
            out["reasoning"]["effort"] = decision.effort
            # The real model name alone cannot tell the client which mode is active.
            instructions = out.get("instructions") or ""
            if isinstance(instructions, str):
                out["instructions"] = instructions + (
                    f"\nLocal Orchestrator (编排器) phase={decision.phase}. "
                    "Use this thread for serial work. PLAN and PLAN_REVIEW are read-only. "
                    "For implementation, hand off with [EXIT_PLAN_MODE] alone on a commentary line. "
                    "At an execution checkpoint use [PLAN_REVIEW] alone on a commentary line. "
                    "After either marker make a harmless read-only tool call to continue the turn. "
                    "Answer questions directly without markers."
                )
        stripped = 0
        if isinstance(out.get("input"), list):
            kept = []
            for item in out["input"]:
                if isinstance(item, dict) and item.get("type") == "reasoning":
                    rid = item.get("id")
                    owner = decision.pending.reasoning_models.get(rid) if isinstance(rid, str) else None
                    if strip_all or owner != decision.target_model:
                        stripped += 1
                        continue
                kept.append(item)
            out["input"] = kept
        if stripped or strip_all or decision.model_switched or compact:
            out.pop("previous_response_id", None)
        return out, stripped

    def commit(self, key: str, decision: RouteDecision) -> None:
        with self._lock:
            st = decision.pending
            st.updated_at = time.time()
            self._sessions[key] = st
            self._sessions.move_to_end(key)
            while len(self._sessions) > self.max_sessions:
                self._sessions.popitem(last=False)

    def record_event(self, event: dict[str, Any]) -> None:
        with self._lock:
            self.recent_events.append(event)


class OrchestratorRouterApp:
    """Shared runtime state for the HTTP server."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self.state_machine = OrchestratorStateMachine(cfg)
        self.ssl_ctx = ssl.create_default_context()
        self.log_lock = threading.Lock()
        self.proxy_addr = None
        self.refresh_proxy()

    def refresh_proxy(self) -> tuple[str, int] | None:
        try:
            self.proxy_addr = detect_upstream_proxy(
                self.cfg["upstream_base_url"], self.cfg.get("upstream_proxy", "auto")
            )
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError):
            pass
        return self.proxy_addr

    def log_decision(self, event: dict[str, Any]) -> None:
        self.state_machine.record_event(event)
        log_path_str = self.cfg.get("log_file", "")
        if not log_path_str:
            return
        log_path = Path(log_path_str).expanduser()
        line = json.dumps(event, ensure_ascii=False)
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_lock:
                if log_path.exists() and log_path.stat().st_size + len(line.encode()) + 1 > 5 * 1024 * 1024:
                    os.replace(log_path, str(log_path) + ".1")
                with log_path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
        except Exception:
            pass

    def open_upstream_connection(
        self, timeout: float = 300.0
    ) -> tuple[http.client.HTTPConnection, str]:
        parsed = urllib.parse.urlparse(self.cfg["upstream_base_url"])
        scheme = parsed.scheme.lower()
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if scheme == "https" else 80)
        base_path = parsed.path.rstrip("/")

        proxy = self.proxy_addr
        if scheme == "https":
            if proxy is not None:
                conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                    proxy[0], proxy[1], context=self.ssl_ctx, timeout=timeout
                )
                conn.set_tunnel(host, port)
            else:
                conn = http.client.HTTPSConnection(
                    host, port, context=self.ssl_ctx, timeout=timeout
                )
        else:
            if proxy is not None:
                conn = http.client.HTTPConnection(proxy[0], proxy[1], timeout=timeout)
            else:
                conn = http.client.HTTPConnection(host, port, timeout=timeout)
        return conn, base_path


class RouterHTTPHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def app(self) -> OrchestratorRouterApp:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:
        # Keep stdout clean; routing decisions go to orchestrator-router.log
        return

    def _send_json(self, code: int, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)
        self.wfile.flush()

    def _read_body(self) -> bytes:
        # BaseHTTPRequestHandler handles Expect: 100-continue under HTTP/1.1.
        lengths = self.headers.get_all("Content-Length", [])
        transfer = self.headers.get_all("Transfer-Encoding", [])
        if len(lengths) > 1 or (lengths and transfer):
            raise ValueError("ambiguous framing")
        if lengths:
            value = lengths[0].strip()
            if not re.fullmatch(r"[0-9]+", value):
                raise ValueError("bad length")
            size = int(value)
            data = self.rfile.read(size)
            if len(data) != size:
                raise ValueError("truncated body")
            return data
        if not transfer:
            return b""
        if len(transfer) != 1 or transfer[0].lower().strip() != "chunked":
            raise ValueError("unsupported transfer")
        chunks = []
        while True:
            line = self.rfile.readline(65537)
            token = line.split(b";", 1)[0].strip()
            if not line.endswith(b"\r\n") or not re.fullmatch(rb"[0-9a-fA-F]+", token):
                raise ValueError("bad chunk")
            size = int(token, 16)
            if not size:
                while True:
                    line = self.rfile.readline(65537)
                    if line == b"\r\n":
                        return b"".join(chunks)
                    if not line.endswith(b"\r\n"):
                        raise ValueError("bad trailer")
            chunk = self.rfile.read(size)
            if len(chunk) != size or self.rfile.read(2) != b"\r\n":
                raise ValueError("truncated chunk")
            chunks.append(chunk)

    def _forward_headers(self, force_identity: bool = False) -> dict[str, str]:
        out: dict[str, str] = {}
        blocked = hop_headers(self.headers) | {"expect"}
        for k, v in self.headers.items():
            if k.lower() in blocked:
                continue
            if force_identity and k.lower() == "accept-encoding":
                continue
            out[k] = v
        if force_identity:
            out["Accept-Encoding"] = "identity"
        return out

    def _upstream_request(
        self,
        method: str,
        path: str,
        body: bytes | None,
        headers: dict[str, str],
    ) -> http.client.HTTPResponse:
        conn, base_path = self.app.open_upstream_connection()
        target_path = f"{base_path}{path}" if path.startswith("/") else f"{base_path}/{path}"
        if body is not None:
            headers = dict(headers)
            headers["Content-Length"] = str(len(body))
        try:
            conn.request(method, target_path, body=body, headers=headers)
            resp = conn.getresponse()
        except Exception:
            conn.close()
            raise
        resp._router_conn = conn  # type: ignore[attr-defined]
        return resp

    @staticmethod
    def _close(resp: http.client.HTTPResponse) -> None:
        resp.close()
        conn = getattr(resp, "_router_conn", None)
        if conn:
            conn.close()

    def _read_response(self, resp: http.client.HTTPResponse) -> bytes:
        try:
            data = resp.read()
            if resp.getheader("Content-Encoding", "").lower() == "gzip":
                data = gzip.decompress(data)
            return data
        finally:
            self._close(resp)

    def _stream_upstream_response(
        self, resp: http.client.HTTPResponse, session_key: str | None = None,
        decision: RouteDecision | None = None, buffered: bytes | None = None,
        report: Callable[[str], None] | None = None,
        release_turn: Callable[[], None] | None = None,
    ) -> str:
        outcome = "no_completion"
        io_stage = "downstream"
        def finish(result: str) -> str:
            nonlocal report
            if report:
                report(result)
                report = None
            return result

        try:
            no_body = self.command == "HEAD" or resp.status < 200 or resp.status in (204, 304)
            encoding = resp.getheader("Content-Encoding", "").lower()
            media = resp.getheader("Content-Type", "").split(";")[0].strip().lower()
            if decision:
                outcome = ("unsupported_media" if media not in ("application/json", "text/event-stream")
                           else "unsupported_encoding" if encoding not in ("identity", "gzip", "")
                           else "no_event")
            decode = encoding == "gzip" and not no_body and (decision is not None or buffered is not None)
            blocked = hop_headers(resp.headers) | {"date", "server"}
            if decode:
                blocked.add("content-encoding")
            self.send_response(resp.status, resp.reason)
            for key, value in resp.getheaders():
                if key.lower() not in blocked:
                    self.send_header(key, value)
            length = None if decode or resp.chunked else resp.getheader("Content-Length")
            if buffered is not None:
                length = str(len(buffered))
            if no_body and length is not None and resp.status >= 200 and resp.status != 204:
                self.send_header("Content-Length", length)
            if not no_body:
                if length is None:
                    self.send_header("Transfer-Encoding", "chunked")
                else:
                    self.send_header("Content-Length", length)
            self.send_header("Connection", "close")
            self.end_headers()
            if no_body:
                return finish("no_body")

            valid = 200 <= resp.status < 300
            completed = False
            saw_output = False

            def observe(payload: bytes) -> None:
                nonlocal valid, completed, saw_output, outcome
                if not decision or not valid:
                    return
                if payload == b"[DONE]":
                    completed |= saw_output
                    return
                try:
                    event = json.loads(payload)
                except ValueError:
                    valid = False
                    return
                if not isinstance(event, dict):
                    valid = False
                    return
                outcome = "no_completion"
                if event.get("type") in ("response.failed", "error") or event.get("error") or event.get("status") == "failed":
                    valid = False
                    return
                response = event.get("response") or event
                output = response.get("output") if isinstance(response, dict) else None
                if isinstance(response, dict) and response.get("status") in {"failed", "incomplete", "cancelled"}:
                    valid = False
                    return
                kind = event.get("type")
                if kind in {"response.incomplete", "response.cancelled"}:
                    valid = False
                    return
                saw_output |= kind == "response.output_item.done"
                completed |= kind == "response.completed" or (
                    media == "application/json" and isinstance(output, list)
                    and response.get("status") in {None, "completed"}
                )
                items = output if isinstance(output, list) else [event.get("item")]
                for item in items:
                    if isinstance(item, dict) and item.get("type") == "reasoning" and isinstance(item.get("id"), str):
                        owners = decision.pending.reasoning_models
                        owners[item["id"]] = decision.target_model
                        if len(owners) > 500:
                            decision.pending.reasoning_models = dict(list(owners.items())[-250:])

            def send(data: bytes) -> None:
                if not data:
                    return
                if length is None:
                    self.wfile.write(f"{len(data):X}\r\n".encode() + data + b"\r\n")
                else:
                    self.wfile.write(data)
                self.wfile.flush()

            def commit() -> None:
                nonlocal decision, outcome
                if completed and valid and decision:
                    if session_key:
                        self.app.state_machine.commit(session_key, decision)
                    outcome = "committed" if session_key else "anonymous"
                    decision = None
                    if release_turn:
                        release_turn()

            if buffered is not None:
                if media == "application/json":
                    observe(buffered)
                commit()
                finish(outcome if valid else "unsuccessful")
                send(buffered)
            else:
                decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if decode else None
                sse_buf = bytearray()
                event_data: list[bytes] = []
                while True:
                    io_stage = "upstream"
                    raw = resp.read1(16384)
                    if decoder:
                        data = decoder.decompress(raw) if raw else decoder.flush()
                    else:
                        data = raw
                    # Codex's upstream can deliver SSE under another media type.
                    # Only structured data fields can advance the state.
                    if decision and valid and encoding in ("", "gzip", "identity"):
                        sse_buf.extend(data)
                        if not raw and sse_buf:
                            sse_buf.extend(b"\n")
                        while b"\n" in sse_buf:
                            idx = sse_buf.index(b"\n")
                            line = bytes(sse_buf[:idx])
                            del sse_buf[:idx + 1]
                            line = line.rstrip(b"\r")
                            if line.startswith(b"data:"):
                                event_data.append(line[5:].removeprefix(b" "))
                            elif not line and event_data:
                                observe(b"\n".join(event_data).strip())
                                event_data.clear()
                        if not raw and event_data:
                            observe(b"\n".join(event_data).strip())
                        if len(sse_buf) + sum(map(len, event_data)) > 8 * 1024 * 1024:
                            valid = False
                            sse_buf.clear()
                            event_data.clear()
                        # The client can close the HTTP connection immediately
                        # after it receives response.completed. Commit before
                        # forwarding that event, without waiting for HTTP EOF.
                        commit()
                    io_stage = "downstream"
                    send(data)
                    if not raw:
                        break
                if resp.length or (decoder and not decoder.eof):
                    io_stage = "upstream"
                    raise http.client.IncompleteRead(b"")
            if length is None:
                finish(outcome if valid else "unsuccessful")
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            return finish(outcome if valid else "unsuccessful")
        except (OSError, http.client.HTTPException, EOFError, zlib.error):
            self.close_connection = True
            return finish(outcome if outcome in {"committed", "anonymous"} else f"{io_stage}_interrupted")
        finally:
            self._close(resp)

    def do_HEAD(self) -> None:
        self._passthrough("HEAD")

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/health":
            self._send_json(
                200,
                {
                    "status": "ok",
                    "virtual_model": self.app.cfg["virtual_model_slug"],
                    "planner_model": self.app.cfg["planner_model"],
                    "executor_model": self.app.cfg["executor_model"],
                    "upstream": self.app.cfg["upstream_base_url"],
                    "proxy": (
                        f"{self.app.proxy_addr[0]}:{self.app.proxy_addr[1]}"
                        if self.app.proxy_addr
                        else "direct"
                    ),
                },
            )
            return

        if parsed.path == "/status":
            with self.app.state_machine._lock:
                sessions = len(self.app.state_machine._sessions)
                events = list(self.app.state_machine.recent_events)
            self._send_json(
                200,
                {
                    "status": "ok",
                    "virtual_model": self.app.cfg["virtual_model_slug"],
                    "planner_model": self.app.cfg["planner_model"],
                    "executor_model": self.app.cfg["executor_model"],
                    "active_sessions": sessions,
                    "recent_decisions": events,
                },
            )
            return

        if parsed.path == "/models" or parsed.path.endswith("/models"):
            self._handle_models()
            return

        self._passthrough("GET")

    def do_POST(self) -> None:
        try:
            raw_body = self._read_body()
        except (ValueError, OverflowError, MemoryError):
            self._send_json(400, {"error": "Invalid request body framing"})
            return
        if self.command != "POST":
            self._passthrough(self.command, raw_body)
            return
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.endswith("/responses") or parsed.path.endswith("/responses/compact"):
            try:
                body_json = json.loads(raw_body.decode("utf-8"))
            except Exception:
                body_json = None

            if (
                isinstance(body_json, dict)
                and body_json.get("model") == self.app.cfg["virtual_model_slug"]
            ):
                self._handle_orchestrator_responses(body_json, parsed.path.endswith("/responses/compact"))
                return

        self._passthrough("POST", raw_body)

    do_PUT = do_DELETE = do_PATCH = do_POST

    def _handle_models(self) -> None:
        headers = {k: v for k, v in self._forward_headers(True).items() if k.lower() != "if-none-match"}
        try:
            resp = self._upstream_request("GET", self.path, None, headers)
            if resp.status != 200 and resp.status < 500:
                try:
                    self._stream_upstream_response(resp)
                except (OSError, http.client.HTTPException):
                    self.close_connection = True
                return
            if resp.status == 200:
                raw = self._read_response(resp)
                try:
                    data = json.loads(raw)
                except ValueError:
                    data = None
                if isinstance(data, dict) and isinstance(data.get("models"), list):
                    self._send_json(200, inject_virtual_model(data["models"], self.app.cfg))
                else:
                    self._send_json(502, {"error": "Invalid upstream catalog"})
                return
            self._close(resp)
        except (OSError, http.client.HTTPException, EOFError, zlib.error):
            self.app.refresh_proxy()

        fallback = self.app.cfg.get("catalog_fallback_path")
        if fallback:
            try:
                data = json.loads(Path(fallback).expanduser().read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("models"), list):
                    self._send_json(200, inject_virtual_model(data["models"], self.app.cfg))
                    return
            except (OSError, ValueError):
                pass
        self._send_json(502, {"error": "Model catalog unavailable"})

    def _handle_orchestrator_responses(self, body: dict, compact: bool) -> None:
        machine = self.app.state_machine
        key = machine.extract_session_key(body, self.headers)
        lock = machine.turn_locks[hash(key) % len(machine.turn_locks)] if key else threading.Lock()
        with contextlib.ExitStack() as turn:
            turn.enter_context(lock)
            decision = machine.decide(key, body, compact)
            headers = self._forward_headers(force_identity=True)
            retried = False
            stripped = 0
            buffered = None
            def log_result(status: int, stream: str) -> None:
                self.app.log_decision({
                    "ts": datetime.datetime.now().isoformat(timespec="seconds"),
                    "session": hashlib.sha256(key.encode()).hexdigest()[:14] if key else None,
                    "phase": decision.phase,
                    "target_model": decision.target_model,
                    "effort": decision.effort if decision.effort in ("none", "minimal", "low", "medium", "high", "xhigh", "max") else None,
                    "reason": decision.reason,
                    "stripped_reasoning": stripped,
                    "retried": retried,
                    "status": status,
                    "stream": stream,
                })

            try:
                while True:
                    out, stripped = machine.prepare(body, decision, strip_all=retried)
                    payload = json.dumps(out, ensure_ascii=False).encode()
                    resp = self._upstream_request("POST", self.path, payload, headers)
                    if resp.status != 400:
                        break
                    error = self._read_response(resp)
                    if retried or not re.search(rb"encrypted_content|previous_response_id", error, re.I):
                        buffered = error
                        break
                    retried = True
                if resp.getheader("Content-Type", "").split(";")[0].strip().lower() == "application/json" and buffered is None and resp.status not in (204, 304):
                    buffered = self._read_response(resp)
            except (OSError, http.client.HTTPException, EOFError, zlib.error, ValueError):
                self.app.refresh_proxy()
                log_result(502, "upstream_error")
                self._send_json(502, {"error": {"message": "Upstream connection failed"}})
                return

            self._stream_upstream_response(resp, key, decision, buffered,
                                           lambda result: log_result(resp.status, result),
                                           turn.close)

    def _passthrough(self, method: str, body: bytes | None = None) -> None:
        headers = self._forward_headers(force_identity=False)
        try:
            resp = self._upstream_request(method, self.path, body, headers)
        except Exception:
            self.app.refresh_proxy()
            self._send_json(502, {"error": {"message": "Upstream connection failed"}})
            return
        try:
            self._stream_upstream_response(resp)
        except (OSError, http.client.HTTPException):
            self.close_connection = True


def create_server(cfg: dict[str, Any]) -> ThreadingHTTPServer:
    if cfg["host"] != "127.0.0.1":
        raise ValueError("router may only bind 127.0.0.1")
    server = ThreadingHTTPServer((cfg["host"], int(cfg["port"])), RouterHTTPHandler)
    server.daemon_threads = True
    server.app = OrchestratorRouterApp(cfg)  # type: ignore[attr-defined]
    return server


def main() -> int:
    parser = argparse.ArgumentParser(description="Codex Orchestrator Local Router")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    parser.add_argument("--upstream")
    parser.add_argument("--proxy")
    parser.add_argument("--catalog-fallback")
    parser.add_argument("--log-file")
    args = parser.parse_args()

    cfg = load_config(Path(args.config))
    if args.host:
        cfg["host"] = args.host
    if args.port is not None:
        cfg["port"] = args.port
    if args.upstream:
        cfg["upstream_base_url"] = args.upstream
    if args.proxy:
        cfg["upstream_proxy"] = args.proxy
    if args.catalog_fallback:
        cfg["catalog_fallback_path"] = args.catalog_fallback
    if args.log_file:
        cfg["log_file"] = args.log_file

    server = create_server(cfg)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
