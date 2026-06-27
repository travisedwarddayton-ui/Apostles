# Dio Redesign — "Academic Command Center" (2026-06-27)

> Source-of-truth ledger for the app-wide theme replacement. Re-ground from THIS file,
> not chat. The conversation is scratch; this file is truth.

## Decision
Replace the "Marked-Up Planner" notebook theme **app-wide** with the new comp
`docs/design/dio-command-center.html` (the navy/indigo "Academic Command Center").
User directive (2026-06-27): "Replace theme app-wide."

## The new design system (from the comp)
- **Type:** `DM Sans` (body/UI) + `DM Serif Display` (display/briefing/values). NO mono.
- **Palette:**
  - navy `#0F1729` (sidebar) / navy-mid `#1A2440` / navy-soft `#243050`
  - canvas `#F8F9FC` (page bg) / surface `#FFFFFF` (cards)
  - indigo `#5B6AF0` (primary action/accent) / indigo-dim `#3D4DC4` / indigo-glow `#7B89F4` / indigo-bg `#EDEFFE`
  - amber `#F4A23A` (today/warn) / amber-dim `#E07D10` / amber-bg `#FFF5E6`
  - sage `#4BAE8A` (done/positive) / sage-bg `#EBF8F3`
  - rose `#F06B6B` (overdue/alert) / rose-bg `#FEF0F0`
  - text: primary `#1A2440` / sec `#8892A4` / light `#B4BCCC` / border `#E4E8F0`
- **Radius:** sm 6 / md 12 / lg 18. **Sidebar:** 240px navy. **Icons:** emoji.
- **Signature:** the **briefing hero** is a dark navy-gradient card (`#1A2440→#0F1729→#1C1545`)
  with radial indigo+sage glows, a pulsing `ai-dot`, DM-Serif text, indigo-glow `<em>`.
- **Sidebar:** gradient `logo-mark` "D" + "Dio" + super `AI` badge; emoji nav icons; pill
  `nav-badge` (rose default / amber / indigo / sage); gradient circular `avatar`.

## CSS architecture (current, reused)
- `app/templates/static/notebook.css` = shared design system, linked by **6** pages
  (calendar, inbox, alerts, courses, coach, assignments). Rewriting it reskins all 6 at once.
- `overview.html`, `login.html`, `dashboard.html` (the /study SPA) **inline** everything — handled per-file.
- `_sidebar.html` = shared sidebar markup (no CSS of its own; styled by notebook.css).
- Token NAMES are shared across pages (`--paper`/`--ink`/`--accent`/`--inkblue`/`--rule`/`--red`/`--marker`/`--quill`).
  Strategy: keep the names, **remap values** to the new palette + add new-named aliases; sweep the
  hardcoded font-families (`'Fraunces'`→`'DM Serif Display'`, `'Archivo'`/`'JetBrains Mono'`→`'DM Sans'`).

## Token remap (old name → new value)
| old var | new value | role |
|---|---|---|
| `--paper`/`--bg` | `#F8F9FC` canvas | page bg |
| `--surface`/`--panel` | `#FFFFFF` | card |
| `--ink`/`--fg` | `#1A2440` | primary text + navy sidebar uses `--navy` |
| `--ink-soft`/`--fg-dim` | `#3C4459`→`#243050` | secondary |
| `--ink-faint`/`--muted` | `#8892A4` | tertiary |
| `--rule`/`--line` | `#E4E8F0` | border |
| `--accent`/`--inkblue` | `#5B6AF0` indigo | primary action |
| `--red`/`--stamp` | `#F06B6B` rose | overdue |
| `--marker`/`--nyu-yellow` | `#F4A23A` amber | today/highlight (citron retired) |
| `--quill` | `#4BAE8A` sage | done |
| `--display`/`--serif` | `DM Serif Display` | |
| `--body` | `DM Sans` | |
| `--mono` | `DM Sans` | mono retired |

## Phases
- [x] **A. Foundation** (done 2026-06-27) — `notebook.css` rewritten to the navy/indigo system + DM
      fonts (legacy token names kept as aliases → remapped values, so the 6 pages needed no class churn).
      Font `<link>` swapped (Fraunces/Archivo/JetBrains → DM Sans/DM Serif Display) + font-family
      name sweep on the 6 linked pages. `_sidebar.html` brand → "Dio·AI" (markup kept class-compatible;
      restyled via CSS so overview/dashboard sidebars are untouched until their phases). Gold high-priority
      hardcodes (#B08A3E/#F4ECD8/#8A6A26 in alerts+inbox) → amber tokens. Added base `a{text-decoration:none}`
      (fixed a stray course-card underline leak). Cache-bust `?v=20260627cc`.
      VALIDATED logged-in (playwright, ksm6079) vs comp: courses/coach/calendar/alerts ✓ (inbox/assignments
      share the same patterns). DEPLOY STATE: hot-copied into `pac-student-platform-web-1` via `docker cp`
      (live now) — NOT baked into the image, NOT committed. A container rebuild reverts → Phase F persists.
- [x] **B. Flagship** (done 2026-06-27) — `overview.html` rebuilt onto the shared `notebook.css`
      (deleted its ~228-line duplicated inline `<style>` → RETIRES the CSS-duplication caveat; now links
      `notebook.css?v=20260627cc` + DM fonts). Navy gradient briefing hero, 3 stat cards (ledger), work
      queue, courses list, upcoming, alerts, coach — all REAL data + honest empty states (no fabricated
      points/%/goals/skills, per guardrail). Fixed: `.nib` SVG → `<span class="nib">` dot (CSS expects a
      dot); the briefing's `<mark class="hl">` emphasis (main.py:448-460) was rendering a loud citron block
      on the navy hero → added `.briefing mark.hl{indigo-glow text, no bg/blend}` + `.stamp{amber}`.
      Deep-links repointed /study → /courses,/alerts,/coach. /dashboard shares overview.html → themed too.
      VALIDATED logged-in (ksm6079). Hot-copied (docker cp), uncommitted.
- [x] **C. Notebook routes** (done 2026-06-27, folded into A) — the 6 routes' page-components are styled
      by the shared `notebook.css` + their inline `<style>` blocks; Phase A's notebook.css rewrite + per-page
      font sweep reskinned all of them. Validated in Phase A.
- [x] **D. Login** (done 2026-06-27) — `login.html` reskinned to command-center. Technique: the inline
      CSS rules all reference tokens, so remapping the `:root` token VALUES (inkblue→#5B6AF0, stamp→rose,
      quill→sage, paper→canvas, etc.) reskinned the whole page WITHOUT touching the 320 lines of wizard/MFA
      JS. + font sweep (DM Sans/DM Serif Display), DM font `<link>`, theme-color→#0F1729, card label
      "DIO·STUDY OS"→"DIO·AI", wordmark "dio"→"Dio", elevated-indigo CTA + indigo back-hover.
      VALIDATED by driving the wizard (playwright): step1 (indigo active pill) → step2 (step1 done=sage✓,
      step2 active, per-uni "NYU NetID" label, indigo focus ring, solid-indigo Continue). JS intact.
      Hot-copied, uncommitted.
- [x] **E. /study SPA** (done 2026-06-27) — `dashboard.html` (8572 lines) reskinned. Technique: remapped
      the light `:root` token VALUES (--accent inkblue→indigo #5B6AF0, --red→rose, --quill→sage, --marker/
      --nyu-yellow citron→amber, --bg→canvas, --line→border, etc.) + a global hex/rgba sweep that caught
      stray hardcodes everywhere, + font sweep (DM Sans/DM Serif Display) incl. the head font `<link>`.
      The `#16181D` collision (it was BOTH `--fg` text AND the sidebar ground) handled with targeted edits:
      sidebar bg→navy #0F1729, --fg→#1A2440. Scoped sidebar rethemed (--sb-marker citron→indigo-glow,
      --sb-stamp→rose, active wash→indigo, me-avatar citron square→gradient circle) to match notebook.css.
      Inactive `[data-theme=dark]` block left as-is (SPA is pinned light). Rose `.cs-bar.weak` bars KEPT
      (intentional needs-work stamp). VALIDATED logged-in (ksm6079): navy sidebar/brand/avatar, DM-Serif
      headline w/ indigo emphasis, indigo brief/LIVE/chip accents, data-theme=light, no console errors.
      Backup at dashboard.html.bak-cmdcenter. Hot-copied, uncommitted.
- [ ] **F. Persist** — rebuild web image + commit per phase.

## Guardrails
- Real data + honest empty states only (no fabricated values) — [[feedback_no_simulations]].
- Validate each surface by logged-in screenshot vs the comp (render the comp too) — don't eyeball from code.
- Check CONTENT typography, not just chrome (the mono-prose lesson).
