# `mediaguru review`: check and fix scheduled post texts (short design)

## Intent
Prompts, limits and languages change after posts are already saved in `<data_dir>/scheduled/`. `review` brings the
waiting queue in line with the **current** settings without redrafting from scratch and without touching images.

## Goals / non-goals / anti-goals
- Goals: read all pending posts; check each text against the current prompts; fix only what does not comply.
- Non-goals: regenerating images; changing `when`, `image`, `alt`, `subject`; checking pipeline-specific prompts (a saved
  post does not record its pipeline); publishing anything.
- Anti-goals: rewriting posts that are fine; losing the original text; one bad post stopping the rest; racing the publisher.

## Approaches
1. Deterministic checks only: cheap, cannot judge style prompts.
2. **Chosen.** Deterministic checks (limits, link placement via `place_links`, missing platform/language, thread shape)
   plus one LLM judge/fixer call per post using `build_system(settings)` (and `thread_rules` for threads). Reply is
   `NO ISSUES` or the corrected `===PLATFORM:lang===` blocks, parsed with `parse_reply`, re-measured with
   `DraftSession._draft`.
3. Redraft from `subject`: rewrites good posts, loses content.

## Behaviour
- `mediaguru review [ID ...] [--dry]`; global `--json` before the command. Without IDs: every pending post.
- Per post: deterministic checks -> LLM call (own chat, no shared context) -> if a text changed and is valid: `claim`,
  write new drafts, keep the old file as `scheduled/<id>.bak-<YYYYmmddTHHMMSS>` (`-2`, `-3`... never overwritten),
  `release` (atomic: rewrite `.running`, rename to `.json`). A claim lost to the runner is skipped (logged).
- A fix that is unparseable, errors, no longer fits the limits, changes a link or turns a single X post into a thread
  is discarded; original kept, result `unchanged`. An empty model reply is an error. Per-post failures are logged and
  reported, never abort the batch (AGENTS.md section 4).
- Output: rounded table (When, Subject, Result: ok/fixed/would fix/unchanged/error, Changes) plus a totals line.
  `--json` items carry `drafts` (the reviewed text) and `previous` (the saved text). `--dry` writes nothing. Progress for each post is printed to stderr as it is reviewed. Exit
  non-zero if any post errored; Ctrl+C prints `stopped` and exits 130.
- Known limit: a fixed post that is already due may still be published with its old text by a `run_scheduler` round
  that loaded it before the rewrite (reported as detail `due now: ...`).

## Constraints
Core imports must not require `pyllmrouter` (lazy import like the other pipelines). Offline tests use a fake chat.
Update `docs/llms.md`.

## Builder's calls (mine, not yours to have approved)
Default writes in place with `--dry` as opt-out; `.bak-<timestamp>` safety copies; new `pipelines/review.py`,
`ScheduledStore.replace_drafts`, `review` command in `cli.py`; IDs as optional positional arguments.
