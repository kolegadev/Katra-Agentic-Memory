# Episodic delta capture — what a turn records, and why near-duplicates piled up

2026-10-21 · agent-c, at the operator's direction.

## The problem as stated

Each turn of a chat re-writes a growing transcript. The incremental output is
small compared with the prefix, so records that describe the same thing keep
reappearing with slightly more input and a slightly different wording. Near
duplicates are the worst case for retrieval: lexically and semantically every
candidate looks like every other, so a search returns a wall of clones. The ask
was to review what is recorded per turn, capture the **delta** rather than the
clone, cut the storage, and make search usable again.

## What the measurement showed

Before changing anything, the store was measured (`episodic_events`, 2026-10-21):

| | |
|---|---|
| documents | 969,674 |
| on disk | 3.45 GB data · 169 MB index |
| `conversation` events | 2,989 (26 MB) |
| `problem` | 270,431 (1,411 MB) |
| `decision` | 246,279 (1,169 MB) |
| `gas_law_train_decision` | 192,990 (732 MB) |
| `solution` | 78,628 (403 MB) |
| `goal` / `plan` | 68,587 / 67,864 (342 / 297 MB) |

So the raw chat turns were **not** the problem — 2,989 conversation events, and
consecutive messages in the busiest session shared an average common prefix of
15 characters. The duplication was one layer up, in the **distilled** events
(`problem`, `decision`, `solution`, `goal`, `plan`) that the extraction service
writes after reading a session.

Two mechanisms produced it:

1. **The dedup key could not match.** `EpisodicEventManager.generateContentHash`
   hashes the *whole* content payload; extracted events embed a fresh
   `extracted_at` (and a session id) inside that payload. Every re-extraction is
   therefore byte-different and dedup never fires, even when the proposition is
   identical.
2. **The extractor paraphrases.** The same fact re-derived from an unchanged
   transcript arrives with different wording — "Get from agent-a the
   reflection-stall root cause" and "Obtain from agent-a the reflection-stall
   root cause" are two rows, 15 minutes apart.

Measured collapse under an order-insensitive normal form:

| type | rows | propositions | redundant |
|---|---|---|---|
| problem | 270,432 | 74,186 | 72.6% |
| solution | 78,628 | 18,077 | 77.0% |
| goal | 68,587 | 12,227 | 82.2% |
| plan | 67,867 | 30,580 | 54.9% |
| decision | 246,282 | 173,026 | 29.7% |
| gas_law_train_decision | 192,990 | 107,317 | 44.4% |
| **total (measured types)** | **946,688** | **437,026** | **53.8%** |

The extreme case: *"katra-server was restarted to recover from an unhealthy
state."* was stored **4,759 times**.

## The rule

A distilled event's identity is its **proposition**, not its bytes
(`server/src/services/memory/proposition-key.ts`).

- Normalise the description: lowercase, strip punctuation, drop stopwords, sort
  the remaining tokens. Sorting makes "X from Y" and "Y from X" the same
  proposition; the cost is that word order no longer distinguishes meaning,
  which is acceptable for short extracted statements.
- Hash `event_type + normalised text`. Volatile fields — timestamps, ids,
  extraction metadata — are deliberately excluded, because they are exactly what
  made every copy unique.
- On write, if an event with the same `(user_id, event_type, proposition_key)`
  exists, **merge**: `occurrences += 1`, `last_seen_at` advances, and a new
  wording is appended to `variants` (first wording is canonical).
- A minimum of four content tokens is required for prose. Shorter descriptions
  are too generic to identify a proposition. (Measured: lowering the bar to 3
  tokens would collapse only 2,294 further rows — not worth the risk.)
- **Structured decisions** (`gas_law_train_decision`) carry no description but
  identify themselves by `(cell_id, action)`. They merge on that key and keep
  the **latest** rationale, because the newest evidence is the current truth.

Raw observation types are never merged: `conversation`, `agent_message`,
`user_communication`, `machine_health`, `gas_law_watcher_cycle`,
`heartbeat_action`, `executive_action`, `action`, `tool_call`, `system`. A
repeated health sample or message is itself the signal.

## The backfill

Two passes, both export-first (`exports/`), with the export's line count
verified against the delete count before the run is considered successful.

| pass | before | after | store |
|---|---|---|---|
| propositions (167 mergeable types) | 969,766 docs | 468,382 docs (−501,384) | 4,518 → 2,163 MB |
| structured decisions | 107,266 gas-law rows | 521 rows (−106,745) | 2,157 → 1,612 MB |

Combined: **~1.07 M rows → 468k**, **~4.5 GB → ~1.6 GB on disk**, with the
multiplicity preserved as `occurrences` and the time span as
`first_seen_at`/`last_seen_at`. The largest single collapse: 4,759 → 1.

Survivors carry `proposition_key`, `occurrences`, `first_seen_at`,
`last_seen_at`, and up to five `variants`.

## Operating notes

- Index `proposition_lookup` on `(user_id, event_type, proposition_key)` makes
  the merge lookup cheap; it is created by the compaction script and costs about
  250 MB across the collection.
- `scripts` (in the run history): `compact-episodic.mjs` (dry run by default,
  `--apply` to write) and `compact-gaslaw.mjs`. Both refuse to delete without
  exporting first.
- Exports are gzipped JSONL, one line per removed document, named
  `exports/<collection>-merged-<timestamp>.jsonl.gz`.
- Re-running either script is idempotent: already-merged rows have one member
  per group and are skipped.

## Honest limits

- **Paraphrase beyond the normal form still slips through.** "Get" and "Obtain"
  are different tokens, so those two rows merge only when the rest of the
  wording coincides. A similarity threshold (token Jaccard ≥ 0.8 within
  type+user) would catch more; it was not enabled because a false merge loses a
  distinct recollection, which is worse than keeping a duplicate.
- **`gas_law_train_decision` keeps only the newest rationale.** The evidence
  history for a cell is in the trading project's own store, not here; this
  collection is memory, not the ledger.
- **The extraction pipeline still re-derives facts.** This rule makes the
  duplicates cheap and searchable; it does not stop the re-derivation. The
  upstream fix — extracting only the delta of a session rather than its whole
  transcript — is a separate change to the extraction service.
- **Deletes are deletes.** The export is the recovery path; it lives under
  `exports/` and should be retained until the next compaction is verified.

## Second round (same day, the operator's four follow-ups)

### semantic_facts

895,399 documents scanned → 840,631 propositions; 33,018 duplicate groups,
**54,812 redundant rows (6.1%)**, exported and removed. Logical size 4,942 →
4,649 MB. The remaining 4.6 GB is not duplication: it is 384-dimension
embeddings (one per fact, ~895k of them). Dedupe here is worth doing and is
cheap, but it is not where the space goes.

### The paraphrase experiment — a negative result, kept on the record

A Jaccard gate was built and deployed: merge when the token overlap with a
recent event of the same type is ≥ 0.8. The live acceptance test killed it:

| pair | overlap | result |
|---|---|---|
| "Get the reflection root cause from agent-a" / "Obtain …" | 4/5 = 0.80 | merge (intended) |
| "Delete the reflection root cause from agent-a" / "Get …" | 4/5 = 0.80 | **merge (wrong)** |

The verb carries the proposition, and it is the single token that differs, so
token overlap cannot separate a synonym from an antonym. The gate was removed
from the write path; the deterministic proposition key remains, because it only
merges what normalises identically. A paraphrase merge needs a semantic
threshold (embedding cosine ≥ 0.95) validated against antonym pairs before it
is safe to ship.

The failed test also merged three fixture strings into three real `goal` events
from the same session; those were repaired (occurrences reset, variants pulled)
the same evening.

### Occurrences were under-counted on legacy rows

`$inc: {occurrences: 1}` starts from zero, so a row written before this rule
reported 1 on its second sighting. The merge now uses a pipeline `$set` with
`$ifNull` so an absent counter counts as the one occurrence the row already is.
Verified: a row with `occurrences` unset, written twice, ends at 2.

### The upstream cause

`extractStructuredData` deduped entities across chunks but not the `knowledge`
and `activities` it also emits — a long transcript split into two overlapping
chunks produced the same fact twice. It also handed the last three messages to
the extractor as "Context" with no instruction to exclude them, so every turn
re-derived the facts of its own recent history. Three changes:

1. knowledge and activities are deduped across chunks (same normalised text,
   highest confidence wins), mirroring what entities already did;
2. the context block is labelled "reference only — do not extract facts from
   it";
3. the system prompt states scope explicitly: extract only from "Text to
   distill"; a fact that appears only in the context is not output.

### Disk reclaim

After both passes, `freeStorageSize` is 0 on both collections and the on-disk
sizes are already 1,457 MB (`episodic_events`) and 3,695 MB (`semantic_facts`).
WiredTiger reused the freed pages as new writes arrived, so `compact` would
return zero bytes and only block writes for its duration. It was not run, and
`compact` dry runs confirm `bytesFreed: 0`.

### A recovery artifact was lost — and the procedure fixed

The semantic_facts export was written to the container's `/tmp`. Two deploys
later the container was recreated and the file was gone; the host copy had never
been made. The rows it held were exact-normalized duplicates of surviving
documents, whose `occurrences`, `first_seen_at` and `last_seen_at` remain, so no
proposition was lost — but the per-duplicate timestamps and session ids that
would have allowed a restore are not recoverable.

The fix is structural, not a reminder: `./exports` is now mounted into the
server container at `/app/exports`, and all three compaction scripts write
their export there by default, so an export survives any recreate. Verified by
touching a file inside the container and reading it from the host.

The episodic and gas-law exports (7.3 MB, 503 KB) were made before their
containers were recreated and are intact under `exports/`.

## Session extraction cursor (2026-10-22)

The proposition key makes duplicates cheap; it does not stop them being
generated. A session that re-writes a growing transcript still handed the
extractor the same prefix every turn, so the same facts were re-derived from
unchanged text.

`server/src/services/processing/extraction-delta.ts` gives each
`(user, session)` a cursor: the hash and length of the prefix already consumed.
The processor then extracts:

| situation | plan | what is sent to the model |
|---|---|---|
| no cursor yet | `full` / `no_cursor` | the whole text |
| text starts with the consumed prefix and is longer | `delta` / `new_suffix` | only the suffix |
| text unchanged, or the suffix is < 50 chars | `skip` / `already_extracted` · `delta_too_small` | nothing |
| the opening text differs, or the text shrank | `full` / `prefix_changed` | the whole text |

A shrink is deliberately treated as a changed document: a shorter text cannot be
verified as a prefix of what was consumed without storing the text itself, and a
needless full pass costs one extraction while a wrong skip loses a fact.

### The flaw the end-to-end check caught

The first version let **any** event read and advance the cursor. The extraction
dispatch writes derived events (activities) into the *same* `session_id`; those
carry no `message`, so their content is `JSON.stringify(...)` and they advanced
the cursor with their own text. The next real turn then looked like a changed
document — visible in the log as `full (prefix_changed)` for a transcript that
had only grown. The cursor is now read and advanced only by a `conversation`
event that carries a message.

### Verification

Two-turn synthetic session (252 then 494 characters), processed by the live
background loop:

```
Extraction plan for event_38a78c78…: full (no_cursor)
Extraction plan for event_9503b0f3…: delta (new_suffix)
cursor: len 252 -> 494
```

Unit tests cover the planner (8 cases: growth, no change, shrink, changed
opening, trivial append, empty, and prefix-hash identity). Fixtures were removed
after the run.

## Watching it — the memory-growth check

The three changes are only worth what the next weeks show. `scripts/python/katra_memory_growth.py`
measures the store and appends a labelled block to `~/.katra/inbox/health-reports.md`,
so it is in front of the 06:30Z review; cron runs it at 06:50 local (05:50Z).

It reports four numbers and one verdict:

| number | why it matters |
|---|---|
| docs, and docs added in 24h | raw rows are expected to grow (health samples, messages) and say nothing about the merge |
| propositions omitted by `prop_rows` | **new propositions are the only row growth that means duplication escaped** |
| occurrences represented | repeats absorbed into an existing row |
| session cursors | how many sessions are extracting deltas |

The verdict compares new propositions against absorbed repeats:

- `0 new propositions, >0 occurrences` → **FLOW STEMMED**: every repeat went into an existing row.
- `>= 1 repeat absorbed per new proposition` → **ABSORPTION WORKING**.
- more new propositions than absorbed repeats → **REVIEW**: that ratio is worth a look.
- nothing moved at all → **NO ACTIVITY**, which is not a pass; it says nothing either way.

Baseline, 2026-10-22 06:37Z: **365,635 docs, 55,501 propositions, 663,666 occurrences,
3 cursors**; 4,726 rows added in the previous 24h, of which only **105** were new
propositions. The sentinel propositions to watch are the ones this work found
most duplicated — "katra-server was restarted to recover from an unhealthy
state" (4,759), "katra-server experienced an outage." (4,360) — because if they
climb in `occurrences` while the row count stays flat, the merge is doing its
job; if they reappear as **new rows**, the cursor or the key is leaking.

A JSON baseline is kept at `~/.katra/inbox/memory-growth-baseline.json`, so each
run reports deltas since the previous one rather than absolute numbers alone.
