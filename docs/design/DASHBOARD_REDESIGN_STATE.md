# Dio Dashboard — Visual Redesign (State Ledger)

**Date:** 2026-06-25
**Artifact:** `docs/design/dio-dashboard.html` (self-contained static comp; mirror of `~/Downloads/dio-dashboard(1).html`)
**Status:** Design comp only — **not yet wired into the live app** (`app/templates/dashboard.html` is untouched).
**Original preserved:** `~/Downloads/dio-dashboard(1).original.bak.html`

---

## What this is

A facelift of the standalone Dio dashboard mockup. Same information
architecture and content as the previous comp (student "academic command
center" for Maya Krishnamurthy — briefing, work queue, coach gaps, calendar,
goals, inbox triage, alerts, skills). The redesign is **purely visual** — no
layout sections were added or removed, so it can be dropped back onto the same
data bindings when wired into `app/templates/`.

## Design direction — "The Marked-Up Planner"

**Thesis:** Dio is the AI that *read your day and marked what matters*. The
brand moment is a real **highlighter swipe** — students highlight their
planners; here the AI does the highlighting. The signature animates a draw-on
across the briefing headline on load.

### Token system
| Role | Token | Hex | Use |
|------|-------|-----|-----|
| Ink | `--ink` | `#16181D` | text, sidebar |
| Paper | `--paper` | `#FBFAF6` | canvas (warm off-white, **not** the cream-serif cliché) |
| Hairline | `--rule` | `#E7E4DA` | ruled dividers / borders |
| **Highlighter** | `--marker` | `#D8F23A` | **signature** — marks what Dio flagged / urgent-today |
| Fountain-pen blue | `--inkblue` | `#283C7A` | Dio's "voice" + primary action (deliberately *not* SaaS indigo) |
| Stamp red | `--stamp` | `#C0412B` | overdue / late (rubber-stamp semantics) |
| Ink green | `--quill` | `#3F7A4E` | done |

### Typography (3 deliberate roles)
- **Fraunces** — editorial display/voice; used sparingly (brand, briefing, big ledger numbers, the "my why" quote).
- **Archivo** — crisp grotesque for UI/body.
- **JetBrains Mono** — all ledger data (due times, points, dates, labels, counts) → "command-center precision" against the warm serif.

### De-templating moves (what changed from the old comp)
1. **Killed every emoji** (📋📅🧠🔥 …) → one consistent inline-SVG line-icon set (36 icons, 1.6px stroke, `currentColor`). This was the biggest "AI/templated" tell.
2. Replaced the generic **dark indigo gradient hero** with a **light paper masthead** carrying the highlighted statement + a red notebook-margin rule. Drama moved from a gradient to typography + the highlighter.
3. Flattened the floating-shadow white cards into **ruled notebook sections** (hairline headers, no drop shadows).
4. Three stat cards → a single **ledger strip** with mono numbers and hairline dividers.
5. Semantic colors collapsed onto the three expressive marks: overdue = stamp red, due-today = citron marker, this-week = ink-blue.
6. Copy tightened to active voice and the AI's first-person register ("I held 7 PM tonight…", "HELD BY DIO", "FOUND BY DIO").

### Signature element
`mark.hl` — a multiply-blended citron band sitting at ~84% baseline behind key
phrases, drawn on via a `background-size: 0→100%` keyframe with staggered
delays. A `.stamp` variant uses the red for the overdue phrase.

### Quality floor
Responsive (sidebar collapses < 760px, ledger stacks, grid single-column <
1080px); visible `:focus-visible` outlines on nav/buttons; `prefers-reduced-motion`
disables the draw-on and shows marks fully painted.

## Verification done
- Structural lint: all tags balanced (223/223 `<div>`, 9/9 `<section>`, 36/36 `<svg>`), zero emoji, 3 highlighter marks. ✅
- **Not done:** pixel screenshot — the on-box `chromedp/headless-shell` container would not terminate in screenshot mode in this session. Open the HTML in a browser to view. ⚠️

## Follow-ups (not in this pass)
- Wire the design system into the live `app/templates/dashboard.html` + `base.html` (currently independent).
- Per [[feedback_dio_no_static_prose]]: when wired, the briefing prose must be Qwen-synthesised through the content-hash cache — the comp's copy is placeholder.
- Icon set could be extracted to a shared partial when ported into Jinja templates.

---

## Platform runtime state (started this session, 2026-06-25)

Brought the dio stack online from cold (all containers had been `Exited` for 8 days):
- **vLLM** relaunched on the 4090 via `/mnt/projects/dev/local-llm-server/serve.sh` → serving `qwen3-30b` (Qwen3-30B-A3B-Instruct-2507-AWQ) at host `:8000`. Required for all of dio's prose synthesis.
- **Core stack up:** `falkordb`, `mongodb`, `redis`, `web`, `worker` via `docker compose up -d`. Web on host `:8080` → `200 OK`.
- **Bridge verified:** `web` container reaches host vLLM at `http://172.17.0.1:8000/v1` (returns `qwen3-30b`).
- **Not started:** `agents` / `openclaw` / `chromium` — still need the `openclaw:local` image that isn't built on this box.
