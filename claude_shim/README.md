# claude_shim — Claude Code subscription as the app's LLM backend (testing phase)

Replaces the local LLM with **Claude**, authenticated via the **Claude Code
subscription** (no metered `ANTHROPIC_API_KEY`). Testing-phase only.

## How it fits

```
container (web/worker)                     HOST
  app/qwen.py  ──HTTP──►  172.18.0.1:8099  ──►  claude_shim/server.py
  chat / chat_json /      (docker gateway,        │ subprocess
  understand_material     ufw-allowed)            ▼
                                            claude -p --output-format json
                                            --model haiku --system-prompt <sys>
                                            --exclude-dynamic-system-prompt-sections
                                            --disallowedTools '*'
                                            (uses Claude Code SUBSCRIPTION auth)
```

The shim speaks an OpenAI-compatible `POST /v1/chat/completions`, so
`app/qwen.py`'s transport is unchanged in shape — only `QWEN_URL` moved. All ~37
importers of `app.qwen` are untouched.

Why a host shim (not an in-container subprocess): the `claude` binary + its
subscription auth live on the host, not in the container. This mirrors the
prior "local LLM on host, app calls it over the docker gateway" pattern.

## Run

```bash
cd claude_shim && ./serve.sh          # nohup background → shim.log
curl -s http://127.0.0.1:8099/health  # {"status":"ok","model":"haiku"}
```

Env: `CLAUDE_MODEL` (haiku|sonnet|opus, default haiku), `CLAUDE_SHIM_PORT`
(8099), `CLAUDE_TIMEOUT` (240), `CLAUDE_BIN`.

## Wiring (already applied)

- `docker-compose.yml`: `QWEN_URL=http://172.18.0.1:8099/v1`, `QWEN_MODEL=haiku`
  on **web** and **worker** (both attached to `pac-student-platform_default`,
  gateway `172.18.0.1`). `ANTHROPIC_API_KEY: ''` kept so nothing hits
  api.anthropic.com.
- `docker-compose.override.yml`: `QWEN_MODEL=haiku` (was pinning qwen3-30b).
- Host firewall: `ufw allow from 172.18.0.0/16 to any port 8099 proto tcp`
  (ufw INPUT policy is DROP; without this the container→host path times out).

After changing `app/qwen.py` or the env, rebuild — a `docker cp` does NOT reload
uvicorn's imported modules:
```bash
sudo docker compose build web worker && sudo docker compose up -d --no-deps web worker
```

## Model / cost

**Currently FORCED to `claude-opus-4-8` for every call** via `CLAUDE_FORCE_MODEL`
(set in `serve.sh`) — overrides whatever model the app requests. `/health`
reports `"forced": true`.

- **Fable 5 is NOT entitled** on this Claude Code subscription: requesting
  `claude-fable-5` / `fable` makes the CLI *silently downgrade to Opus 4.8* (the
  `modelUsage` never shows a `claude-fable-5` key). Opus 4.8 is the strongest
  tier actually available. Available tiers: `haiku` (4.5), `sonnet` (5),
  `opus` (4.8).
- Switch the forced model: edit `CLAUDE_FORCE_MODEL` in `serve.sh` (e.g.
  `claude-sonnet-5` if Opus is too slow/costly), or `export CLAUDE_FORCE_MODEL=''`
  to disable the force and honour per-call `CLAUDE_MODEL` / request `model`.
- `CLAUDE_MODEL` (default `haiku`) is the fallback used only when the force is
  off. Overriding the system prompt (done) strips Claude Code's ~6.3k-token
  default prompt, cutting per-call cost ~5×.

⚠️ Opus 4.8 across the document graphs (many `chat_json` calls each) is much
slower and heavier on subscription usage than haiku. Fine for quality-first
testing; drop to `sonnet` if generation drags.

## Revert to a local/other LLM

Point `QWEN_URL` back at an OpenAI-compatible endpoint and set `QWEN_MODEL`; stop
the shim (`pkill -f claude_shim/server.py`); optionally
`ufw delete allow from 172.18.0.0/16 to any port 8099 proto tcp`.

## Not for production

`claude -p` spawns a full CLI per call and draws on subscription rate limits —
fine for testing, not for concurrent 10k-student load. For production, swap the
shim internals for the Anthropic SDK (API key or `ant auth` profile) behind the
same `/v1/chat/completions` interface.
