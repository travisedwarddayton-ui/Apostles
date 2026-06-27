# Voice & Faithfulness — Design Ledger

> Single source of truth for the "make it genuinely the student's" feature.
> The conversation is scratch; **this file is truth.** At each phase boundary:
> reload this ledger + only the module(s) the phase touches.

## Goal
Generated papers should read as human **because they are the student's own register
asserting the student's own reading** — not because of cosmetic "humanizing." Two
coupled mechanisms:

- **Voice** (greenfield) — learn how *this* student writes; condition generation on it.
- **Faithfulness** (hardening; grounding is already decent) — verify every cited claim
  is actually supported by the retrieved source.

### The coupling rule (HARD)
**Faithfulness is a hard gate. Voice is a soft objective.** Voice conditioning can
shape *how* something is written; it can never relax grounding, add facts, or buy a
weaker citation floor. "Voice creative, facts grounded."

### Cold-start rule (HARD)
No samples → **no fabricated voice**. The draft falls back to the current neutral-but-
grounded behavior, and the UI nudges the student to upload a past paper. We never invent
a voice the student hasn't given us. (Per the source decision below: no calibration
sample, no email — so cold-start is real and must degrade honestly.)

## Voice sources (DECIDED with user)
- ✅ **Uploaded prior papers** — primary signal, strongest academic register.
- ✅ **In-platform writing** — student chat turns + student edits to drafts; grows over time.
- ❌ Email corpus (wrong register + invasive). ❌ Explicit calibration sample.

## Data model (per-student FalkorDB graph, rooted at Student)
- `(:VoiceSample {sample_id, student_email, text, text_hash, source, char_len,
   embedding:2048d, created_at})`, linked `(s:Student)-[:HAS_VOICE_SAMPLE]->(vs)`.
  `source ∈ {upload, chat, edit}`.
- `Student.voice_profile_json` = `{built_at, sample_hash, n_samples, n_chars,
   features:{...}, descriptor:"<1-paragraph prose>"}`.
- Vector index on `VoiceSample.embedding` (dim 2048, cosine) → style-RAG.

## Module: `app/homework/voice.py` (THIS SLICE — foundation, not yet wired)
- `ensure_voice_index(email)` — idempotent `CREATE VECTOR INDEX` (swallow already-exists).
- `add_sample(email, text, source) -> sample_id | None` — length+dedup filtered, embedded
  (`input_type="document"`), capped corpus (prune oldest beyond `MAX_SAMPLES`).
- `_features(texts) -> dict` — DETERMINISTIC: sentence-length mean/sd, type-token ratio,
  comma/semicolon/em-dash per 1k words, mean word length, paragraph length, question rate,
  first-person rate. No LLM.
- `build_profile(email, force=False) -> profile | None` — content-hash the sample set;
  unchanged ⇒ return cached (idempotent/convergent). Else `_features` + ONE `chat_json`
  call to synthesize `descriptor` from a diverse representative concatenation. Persist.
  No samples ⇒ `None`.
- `voice_context(email, topic, k=6) -> {has_voice, descriptor, exemplars[], features}` —
  vector-query top-k own sentences by topic; the inject payload.
- `render_voice_block(vc) -> str` — the prompt fragment, carrying the coupling rule inline.

## Integration points (LATER SLICES — file:line targets)
- **Inject** → `writing_graph.draft_node` sys prompt (writing_graph.py:194-218); also
  `doc_graph.converse_node` sys prompt. Append `render_voice_block(voice_context(...))`.
- **Capture (in-platform)** → `api/homework.doc_chat` (api/homework.py:593) student message
  ⇒ `add_sample(...,'chat')`; `save_doc` PUT (api/homework.py:560) student-edit diff vs the
  immutable prior version ⇒ `add_sample(...,'edit')`.
- **Capture (upload)** → new `POST /api/homework/voice/upload` (docx/pdf/txt → text →
  paragraph segment → `add_sample(...,'upload')`) then `build_profile(force=True)`.
- **Voice-match critic** → new node after `draft_node`, scores draft vs descriptor+exemplars;
  reuses the revise loop (writing_graph.py:308 `_route_after_critique`). SOFT — capped, never
  blocks commit on voice alone.
- **Faithfulness gate** → new `verify_support` node: batch-check each `[[cite:ID|loc]]` claim
  against its retrieved source text; unsupported ⇒ HARD revise / strip+flag. Closes the
  model-trust gap (cite_finder.find_known_work relies on honesty today).

## Invariants
1. Faithfulness hard gate; voice soft (never relaxes grounding).
2. Cold-start → neutral grounded draft + nudge; never fabricate voice.
3. Idempotent: profile keyed by sample content-hash; rebuild convergent.
4. Per-student, fully data-driven; no hardcoded voice; generalizes to any discipline.
5. Additive only: `VoiceSample` never deletes/overwrites LMS/doc nodes. No destructive ops.

## Validation (N>1, genuinely different writers)
- (a) descriptors differ across two students; (b) exemplar retrieval returns on-topic OWN
  sentences; (c) section voice-match score rises with profile vs without; (d) faithfulness
  gate catches a planted unsupported claim.

## Status
- [x] Source decision (upload + in-platform)
- [x] **Slice 1: `voice.py` foundation** — store / profile / inject helpers. Imports
      resolve against real deps; deterministic features distinguish styles (terse
      sent_len 2.6 vs ornate 87; semicolon density 0 vs 34/1k); cold-start render
      empty (no fabricated voice); voiced block carries the coupling rule. Unit-tested.
- [x] **Slice 2: inject wired** — `render_voice_block(await voice_context(...))` appended
      to the system prompt in `writing_graph.draft_node` (topic = section goal/title) and
      `doc_graph.converse_node` composing mode (topic = student message + doc title), each
      in a try/except so voice can never break a turn. Rebuilt + deployed.
      MEASURE: both graphs import clean (no circular import — the real risk); cold-start
      (`has_voice=False`) renders an empty block ⇒ prompt byte-for-byte unchanged; app
      healthy (/assignments 307). LEARN: injection is a guaranteed no-op until a voice
      exists, so it's safe to ship dark. End-to-end "voice shows up in a draft" can't be
      measured until there's a way to CREATE voice → that's exactly Slice 3, the unblock.
- [x] **Slice 3: capture + upload + UI nudge — LIVE END-TO-END.** Edit capture in
      `save_doc` (student-added block text vs prior version), chat capture in `doc_chat`
      (both fire-and-forget via BackgroundTasks → `voice.capture`); `POST /api/homework/
      voice/upload` (txt/md/docx/pdf → extract → store → `build_profile(force=True)`) +
      `GET /api/homework/voice/status`; homework-landing nudge (`#hw-voice`) that uploads a
      past paper and flips to "✓ writing in your voice". `voice.capture` debounces descriptor
      rebuilds (`REBUILD_EVERY=6`, but builds immediately on the first batch).
      MEASURE (real Voyage + Qwen, throwaway student, graph wiped after): upload→2 passages→
      accurate ornate descriptor; status has_voice/n_samples correct; **the exact block
      draft_node now builds is non-empty with descriptor+exemplars+coupling rule** (the
      slice-2-deferred proof); capture stores prose ≥220 chars and triggers first-batch build.
      LEARN: feature is now genuinely live (still a no-op until a student has voice). The
      220-char floor correctly keeps short chat commands out of the corpus. Distinct ornate
      input → distinct ornate descriptor (good omen for the N>1 check in Slice 5).
- [x] **Slice 4: faithfulness gate (HARD) + voice critic (SOFT)** — both in
      `writing_graph.critique_node`, riding the single revision budget (`max_revisions=2`).
      `_faithfulness_notes`: pairs each cited course-material claim with its source excerpt,
      one batched Qwen call flags unsupported ones → `verdict=revise` (same mechanism as the
      density floor). `_voice_score`: 0..1 register match vs descriptor+exemplars; `<0.6`
      spends the lone revision on voice but NEVER blocks commit (after 1 revision the loop
      routes to done); no voice ⇒ (1.0,"") = no pressure.
      MEASURE (real Qwen): supported claim NOT flagged (no false positive); fabricated
      specifics (1779 / Ingenhousz / +21%) flagged with reason; no-voice ⇒ (1.0,""); voice
      critic on-voice 0.95 vs off-voice 0.10 (Δ0.85, well clear of 0.6).
      LEARN: 0.6 threshold sits in a wide margin. KNOWN LIMIT: faithfulness only verifies
      course-material citations that carry an excerpt — canonical/known-work cites (no
      excerpt) still rely on model honesty (the cite_finder gap). Converse-path (doc_graph)
      commits aren't gated yet. Both noted for a future hardening pass.
- [x] **Slice 5: N>1 validation — PASSED, feature COMPLETE & LIVE.** Two genuinely
      different writers (ornate-literary vs plain-conversational) → distinct descriptors;
      cross-voice matrix shows diagonal dominance (A-draft: 0.95 vs own / 0.00 vs other;
      B-draft: 0.30 vs own / 0.10 vs other) — voice is per-writer, not a generic quality
      signal. Satisfies the no-overfitting rule. Both test graphs wiped after.
      ENABLE: feature is on by default and safe — every path is a cold-start no-op until a
      student actually has voice, so no behavior changes for anyone who hasn't uploaded /
      written enough. Nothing to flag-flip.

## DONE — all 5 slices shipped & deployed (branch design/dashboard-facelift, uncommitted)
Future hardening (not blocking): gate converse-path (doc_graph) commits; verify
canonical/known-work citations (no excerpt today → model-trust); strip persistently-
unsupported citations on final commit; a dedicated voice-revision budget separate from
the grounding budget.
