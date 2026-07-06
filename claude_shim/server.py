"""Claude Code subscription → OpenAI-compatible shim (host-side).

Runs ON THE HOST, where the `claude` CLI and its Claude Code subscription auth
live. Exposes a minimal OpenAI-compatible `POST /v1/chat/completions` that the
containerised app calls over the docker gateway (172.17.0.1 / 172.18.0.1). Each
request is fulfilled by a headless `claude -p` invocation — so the app rides on
the Claude Code SUBSCRIPTION, not a metered ANTHROPIC_API_KEY.

Why a host shim (not an in-container subprocess): the app runs in Docker, but the
`claude` binary + its OAuth credentials live on the host. This mirrors the
existing "local LLM on the host, app calls it over the gateway" pattern exactly —
only the port and the backend change.

TESTING-PHASE tool. Single-user / low-concurrency. Not hardened for 10k students:
`claude -p` spawns a full CLI per call and draws on subscription rate limits.

Run:  ./serve.sh        (or: python3 server.py)
Env:
  CLAUDE_SHIM_HOST   bind host          (default 0.0.0.0)
  CLAUDE_SHIM_PORT   bind port          (default 8099)
  CLAUDE_MODEL       model alias        (default haiku)  -- haiku|sonnet|opus
  CLAUDE_BIN         claude binary path (default: `claude` on PATH)
  CLAUDE_TIMEOUT     per-call seconds   (default 240)
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("claude_shim")

HOST = os.environ.get("CLAUDE_SHIM_HOST", "0.0.0.0")
PORT = int(os.environ.get("CLAUDE_SHIM_PORT", "8099"))
CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")
CLAUDE_TIMEOUT = float(os.environ.get("CLAUDE_TIMEOUT", "240"))
DEFAULT_MODEL = os.environ.get("CLAUDE_MODEL", "haiku")

# Global override: when set, EVERY call uses this model regardless of what the
# caller requested ("force <model> for the whole thing"). Value is a claude CLI
# model alias or full ID (e.g. "claude-opus-4-8", "opus", "sonnet").
# NOTE: claude-fable-5 is NOT entitled on this Claude Code subscription — the CLI
# silently downgrades it to Opus 4.8. Opus 4.8 is the strongest available tier.
FORCE_MODEL = (os.environ.get("CLAUDE_FORCE_MODEL") or "").strip() or None

# Only these aliases may be passed straight through as --model; anything else
# (e.g. a leftover "qwen3-30b" from a caller) falls back to CLAUDE_MODEL.
KNOWN_ALIASES = {"haiku", "sonnet", "opus"}

DEFAULT_SYSTEM = (
    "You are a precise assistant. Follow the user's instructions exactly. "
    "When asked for JSON, output only the JSON object with no prose or code fences."
)


class ShimError(RuntimeError):
    pass


def _split_messages(messages: list[dict]) -> tuple[str, str]:
    """OpenAI `messages` → (system_prompt, user_prompt).

    System messages are concatenated into the `--system-prompt` override (this
    also strips Claude Code's large default system prompt — see the header).
    Remaining turns become the `-p` prompt; a lone user turn is passed verbatim,
    multi-turn history is role-labelled.
    """
    system_parts: list[str] = []
    convo: list[dict] = []
    for m in messages:
        role = (m.get("role") or "").lower()
        content = m.get("content") or ""
        if role == "system":
            if content.strip():
                system_parts.append(content)
        else:
            convo.append({"role": role, "content": content})

    system_prompt = "\n\n".join(system_parts).strip() or DEFAULT_SYSTEM

    if len(convo) == 1 and convo[0]["role"] == "user":
        user_prompt = convo[0]["content"]
    else:
        user_prompt = "\n\n".join(
            f"{c['role'].upper()}: {c['content']}" for c in convo
        )
    return system_prompt, user_prompt


def _resolve_model(requested: str | None) -> str:
    if FORCE_MODEL:                       # global override wins over everything
        return FORCE_MODEL
    if requested and requested.lower() in KNOWN_ALIASES:
        return requested.lower()
    return DEFAULT_MODEL


def _call_claude(system_prompt: str, user_prompt: str, model: str) -> str:
    cmd = [
        CLAUDE_BIN, "-p", user_prompt,
        "--system-prompt", system_prompt,
        "--exclude-dynamic-system-prompt-sections",
        "--output-format", "json",
        "--model", model,
        "--disallowedTools", "*",
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=CLAUDE_TIMEOUT,
    )
    if proc.returncode != 0:
        raise ShimError(
            f"claude exited {proc.returncode}: {(proc.stderr or proc.stdout)[:500]}"
        )
    try:
        envelope = json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise ShimError(f"claude non-JSON output: {proc.stdout[:500]}") from e
    if envelope.get("is_error") or envelope.get("subtype") != "success":
        raise ShimError(f"claude error envelope: {str(envelope)[:500]}")
    result = envelope.get("result")
    if not isinstance(result, str):
        raise ShimError(f"claude envelope missing string result: {str(envelope)[:500]}")
    return result


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send_json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):  # quieter default access log
        log.info("%s - %s", self.address_string(), fmt % args)

    def do_GET(self):
        if self.path.rstrip("/") in ("/health", "/healthz", ""):
            self._send_json(200, {
                "status": "ok",
                "model": FORCE_MODEL or DEFAULT_MODEL,
                "forced": bool(FORCE_MODEL),
            })
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self):
        if self.path.rstrip("/") != "/v1/chat/completions":
            self._send_json(404, {"error": {"message": "unknown endpoint"}})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError) as e:
            self._send_json(400, {"error": {"message": f"bad request: {e}"}})
            return

        messages = payload.get("messages") or []
        if not messages:
            self._send_json(400, {"error": {"message": "messages required"}})
            return

        model = _resolve_model(payload.get("model"))
        system_prompt, user_prompt = _split_messages(messages)

        t0 = time.time()
        try:
            content = _call_claude(system_prompt, user_prompt, model)
        except subprocess.TimeoutExpired:
            log.warning("claude call timed out after %.0fs", CLAUDE_TIMEOUT)
            # 5xx so the client's retry logic kicks in.
            self._send_json(504, {"error": {"message": "claude timeout"}})
            return
        except ShimError as e:
            log.warning("claude call failed: %s", e)
            self._send_json(502, {"error": {"message": str(e)}})
            return
        except Exception as e:  # noqa: BLE001 — never leak a stack to the client
            log.exception("shim internal error")
            self._send_json(500, {"error": {"message": f"shim error: {e}"}})
            return

        dt = time.time() - t0
        log.info("ok model=%s %.1fs chars=%d", model, dt, len(content))
        self._send_json(200, {
            "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
            "object": "chat.completion",
            "created": int(t0),
            "model": model,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }],
            # Token accounting isn't surfaced OpenAI-style here; callers in this
            # app don't read usage. Left as zeros rather than faked.
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        })


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    log.info("claude_shim listening on %s:%d  (model=%s%s, bin=%s)",
             HOST, PORT, FORCE_MODEL or DEFAULT_MODEL,
             " [FORCED]" if FORCE_MODEL else "", CLAUDE_BIN)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("shutting down")
        server.shutdown()


if __name__ == "__main__":
    main()
