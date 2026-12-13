# Fit posts to the platform limit (design)

## Intent
A post must never fail because it is a few characters over its platform limit when the LLM can shorten it. Before a post
is published, saved for later, reviewed, or finished by the drafting step, a shared "fit" step checks it against the
limit and, when it is over, asks the LLM to compress it until it fits. Text is **never truncated** (existing invariant).

## Decisions made with the user
- Approach A: one shared fit step that works on `Draft` objects (each platform and language has its own text).
- Automatic for **generated and saved drafts**: drafting output, saving to the schedule, `run_scheduler` at publish time
  (unattended), `review`.
- For **typed text** (`mediaguru post "..."`) only with a new `--fit` flag; without it behaviour is unchanged and the
  error says `--fit` exists.
- SDK, REST and MCP typed text: unchanged (non-goal; a `fit` parameter can come later).

## Goals / non-goals / anti-goals
- Goals: a draft over its limit is shortened by the LLM (up to 3 attempts) and verified; every hook point uses the same
  code; a draft that cannot be fitted fails exactly as it does today.
- Non-goals: rule-based trimming; changing the SDK/REST/MCP; rewriting a draft that already fits; persisting the fitted
  text of a post that `run_scheduler` published (the `done/` record keeps the results; a retry of a half-published post
  keeps the fitted drafts because `release` stores the drafts that remain).
- Anti-goals: truncating text; calling the LLM when nothing is over the limit; changing meaning, language, hashtags or
  links; blocking an otherwise valid post because the LLM is unavailable (it then fails as today, never worse).

## Behaviour
- A draft is "over" when, measured with the current settings, any of its texts (a thread: any tweet) fails the platform
  validator for length (X weighted: emoji 2, URL 23; LinkedIn 3000; X limit from the account tier).
- Shortening: one fresh chat per over-limit draft (thread: per over-limit tweet), up to 3 attempts; each retry tells the
  model how long its last try was against the limit. Accepted only if the platform validator passes, the set of URLs
  (after `trim_url`) is unchanged, the reply is non-empty, and a thread keeps its number of tweets. System prompt: keep
  meaning, key facts, tone, language, emoji style, hashtags and every link exactly; add nothing; reply with the text only.
- Result per draft: fitted / unchanged-because-ok / failed (reason). A failed draft is returned untouched (still with its
  `problems`), logged, and the caller fails the post as it does today. One failing draft never stops the others.
- Hook points (all call the same `fit_drafts`):
  1. End of `DraftSession.adraft` (after proofreader and translator): covers every pipeline, `/write`, REST/MCP drafting.
  2. `publish_drafts` before its pre-flight dry run: covers the pipelines' publishing and `run_scheduler`; the drafts it
     returns are the fitted ones.
  3. `_save_for_later` in `cli.py` (the one place that writes the schedule store).
  4. `review`: a saved post that is over its (current) limit is fitted instead of reported `unchanged`.
  5. `mediaguru post --fit [--dry-run]`: per platform, over-limit typed text is fitted; prints one line per fitted
     platform (`x: 312 -> 278/280`); with `--dry-run` it shows the result and sends nothing. Without `--fit`, an
     over-limit text raises the existing validation error plus the hint "pass --fit to shorten it with the LLM".
- No new setting. Core imports must not require `pyllmrouter` (the chat is created lazily, only when something is over).

## Constraints
Offline tests with a fake chat; coverage gate 90%; Google docstrings; lazy `%` logging; never remove existing `noqa`;
update `docs/llms.md`, the README and `llms-full.txt` where commands/behaviour are described.

## Approaches considered
A (chosen) shared fit step on drafts, hooked at the choke points. B inside `MediaGuru.apost`: one call sends one text to
several platforms with different limits, makes the core client depend on the LLM, and would rewrite typed text silently
(contradicts the `--fit` decision). C rule-based shortener (hashtags, emoji, filler): cannot keep the meaning.

## Left to the builder (my calls)
Module name and placement (`src/mediaguru/fitting.py`), attempt count 3, exact prompt wording, log wording.

## My calls after the builder check (mark as mine, not agreed)
1. `review`: the fit step shortens a SAVED post that is over its current limit. An over-limit text proposed by
   `areview` stays refused (the saved text fits, so it is kept). When a saved post is over its limit and `areview` has
   nothing to change, the fitted text is written like any fix (`replace_drafts`, timestamped backup), status `fixed`,
   `changes` lists the shortened drafts; `--dry` reports it as `would fix`.
2. Repetition: `fit_drafts` is idempotent and calls the LLM only for drafts still over their limit, so the later hooks
   do nothing for a draft an earlier hook fitted. A draft that could not be fitted is NOT remembered (no module state):
   it is retried at the next hook, and `run_scheduler` retries a hopeless post every 10-minute round (worst case: one
   3-attempt fit per such post per round). Accepted cost, to be documented.
3. LLM: the same backend and model as drafting (`default_chat(settings)`); no new setting. `fit_drafts(settings, drafts,
   *, chat_factory=None)` builds a fresh chat lazily, only when something is over; tests inject `chat_factory`.
4. `post --fit`: typed text is fitted per platform with the shared single-text function (`fit_text`), so platforms can
   end with different texts; `_group_by_text` then groups by the fitted text and `mg.post` is called once per group as
   today. `--to`, media and `--dry-run` behave as today.
5. API: `async fit_text` / `async fit_drafts` plus sync wrappers `fit_text_sync` / `fit_drafts_sync` (`asyncio.run`) for
   the synchronous CLI code (`_save_for_later`, `post`).
