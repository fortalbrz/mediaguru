# Auto-response: answer comments on our X posts (design)

Status: design written 2026-12-17, **not coded yet**. The user has chosen the approaches and the three cost guards
(below) but has not yet read this document as a whole: confirm it, then go to `superpowers:writing-plans` and TDD.

## Intent
Run `mediaguru auto_response` unattended. It finds new comments on the account's own X posts (not LinkedIn) and answers
them one at a time: informed, humble, funny in an elegant way, in the language of the comment, written with the whole
thread as context and the humanizer prompt in the system prompt so the reply sounds natural. The humanizer text is copied
into the repo (`HUMANIZER_PROMPT` in `src/mediaguru/humanizer_prompt.py`); nothing refers to the external SKILL.md file.

## Decisions made with the user
- **Two ways to find comments, both implemented, default B**: `--source mentions` (B, default) and
  `--source timeline` (A). Everything after discovery is shared.
  - **B mentions**: `GET /2/users/:id/mentions` with `since_id` (cursor persisted, see below).
  - **A timeline**: `GET /2/users/:id/tweets?max_results=<posts, default 50>&exclude=retweets,replies` with
    `public_metrics`; a post whose `reply_count` rose since the last cycle is looked at with
    `GET /2/tweets/search/recent?query=conversation_id:<id>` (7 days only).
- **Replies on their own**, no approval step. Safety valves: `--dry` and a per-thread depth limit.
- **`--dry`**: builds and prints the reply that would be sent; posts nothing, writes no state and no cursor. In-memory
  "seen" set so one dry process does not repeat itself. No waits between replies in dry mode.
- **Depth limit**: the number of our replies already sent in a conversation; default 3, `--max-depth N`. A thread at the
  limit is skipped (logged once).
- **Loop**: each cycle reads, answers **one** comment; if more are pending wait 60 s + random 0-30 s and answer the
  next; when the queue is empty wait 10 minutes and start again. Oldest comment first.
- **Cost guards the user asked for** (X pay-per-use, verified in `docs.x.com/x-api/getting-started/pricing`):
  1. **Cursor**: the highest processed tweet id goes to `<data_dir>/x_mentions_cursor.json` (atomic: temp file in the
     same folder, then rename) after every successful round, so an empty poll returns no resource and costs $0.00.
  2. **No `expansions=author_id`** while polling (it bills each user object at $0.010). Use `tweet.fields=author_id`
     only. The author's profile is read **only when `min_followers > 0`** (default 0 = never) and cached forever-ish in
     `<data_dir>/x_users.json` (`author_id -> username, followers, fetched_at`; reused for 30 days), because X
     deduplicates reads only inside one UTC day.
  3. **No URL in a reply** (a post with a URL costs $0.200 instead of $0.015, or $0.010 for a "summoned" reply).
     Check every draft with the existing `platforms.x.x_links`; the system prompt forbids links; one retry that tells the
     model to rewrite without them; still a link: the comment is recorded as `skipped: link` (never posted, never
     re-asked). This lives in the auto-response pipeline's own check. `mediaguru review` and pyllmrouter are **not
     changed**: scheduled posts legitimately carry links, and pyllmrouter is an external package.

## Verified X facts that shape the design (add them to `docs/api-reference.md`, mark what stays UNVERIFIED)
- Scopes already requested are enough: `tweet.read tweet.write users.read` (mentions, timeline, search, reply).
- **Since 2026-02-23 (changelog "Addressing LLM-generated spam") a programmatic reply on self-serve tiers is allowed only
  when the post being answered has "summoned" us (it @mentions our account or quotes our post).** A comment replying to
  our post carries our @mention, so it qualifies; a reply nested under someone else's comment may not. Consequence: the
  candidate filter keeps only comments whose `entities.mentions` contains our username (a 403 on reply is a sentinel,
  not a crash). This also shrinks A's advantage over B.
- Mentions and timeline are "owned reads" ($0.001 per resource); other post reads $0.005; user read $0.010; reads are
  deduplicated inside a 24 h UTC window ("soft guarantee"). Search recent: 7 days, `conversation_id:` operator, 10-100
  results. Rate limits: mentions 300/15 min per user, timeline 900, search 300. `max_results` min 5, max 100.
- UNVERIFIED (isolate behind helpers and cover with a live test): whether the mentions endpoint returns replies without
  the leading @ in `text`; `public_metrics.reply_count` name; field names `tweet.fields` vs the docs' `post.fields`;
  the exact shape of an empty result (no `newest_id`).

## Architecture
```
cli.py            auto_response [--source mentions|timeline] [--dry] [--once] [--max-depth N]
                  [--since-id ID]                    -> pipelines/auto_response.py
platforms/x.py    + mentions(), user_posts(), search_conversation(), get_posts(ids), user_by_id()
                  reply = existing publish() with Post(reply_to=...)   (no new write code)
pipelines/auto_response.py
   Comment            frozen dataclass: id, conversation_id, author_id, text, lang, created_at, parent_id
   CommentSource      protocol: async fetch(state) -> list[Comment]
     MentionsSource   B  (since_id from the cursor file)
     TimelineSource   A  (reply_count deltas kept in state)
   Thread context     walk ancestors of the comment by batched id lookups (never the whole conversation), root first;
                      fetched tweets cached in state so later days do not pay again
   Responder          system prompt = persona + humanizer text + rules (no links, no leading @, language of the comment,
                      280-limit via platform.validate then fitting.fit_text); one LLM call; link check; depth check
   AutoResponseState  JSON in <data_dir>/auto_response/state.json: queue, replied/skipped/failed per comment id,
                      replies per conversation, reply_counts (A), tweet cache, own user id (one /users/me)
   run_cycle / run_forever  injectable sleep, rng, clock; same shape as scheduled_runner.run_due / run_forever
config.py         [auto_response] source, interval=600, gap=60, jitter=30, max_depth=3, posts=50,
                  min_followers=0
```
- **Humanizer**: the prompt is vendored as the constant `HUMANIZER_PROMPT` (user decision 2026-12-17: copy it with the
  other prompts, no reference to the external SKILL file). Body verbatim, frontmatter dropped, MIT attribution in the
  module docstring. It is ~27 KB (~7k tokens) per call, so it goes first in the system prompt (stable prefix, cache
  friendly) and our rules go after it, so they win over its own "Output Format" section.
- **State and crash safety** (same philosophy as the scheduler): enqueue fetched comments in `state.json` first, then
  advance the cursor, so a crash in between only re-fetches (ids dedupe). Before the POST write the comment as
  `sending`; after it, `replied` with the reply id. A comment found `sending` at start is "outcome unknown": recorded as
  `failed: unknown`, never re-sent. A failing comment (LLM error, 403, 429, link) is logged, recorded and never stops
  the others; transient errors (429/5xx) retry up to 3 rounds.
- **Skips**: comments by our own account, empty text after removing mentions, conversations at the depth limit,
  comments that do not mention us, authors below `min_followers` (only when set).
- **First run** (no cursor / no counts): initialise the cursor from the newest item and answer nothing (no answering an
  old backlog); `--since-id ID` starts from a given id instead.

## Goals / non-goals / anti-goals
- Goals: unattended answers that read as a person; thread-aware; cheap when nothing happened; never replies twice;
  works offline in tests with `httpx.MockTransport` and a fake chat; `--dry` is side-effect free.
- Non-goals: LinkedIn; approval UI (chat/app); sentiment analysis; likes/follows; changing `review`, `fitting`, pyllmrouter
  or the scheduler; answering older-than-7-days comments in mode A.
- Anti-goals (a failure even if it "works"): an unprompted URL in a reply; answering our own comments; a runaway
  ping-pong with a bot; replying twice after a crash; reading the whole conversation or author profiles every cycle;
  secrets or tokens in logs or state.

## Constraints
Offline tests by default; live test marked `@pytest.mark.live` (reads mentions, posts nothing without an explicit
opt-in and deletes what it creates); coverage >= 90 %; Google docstrings; lazy `%` logging; never remove an existing
`noqa`; core imports must not need `pyllmrouter` (chat created lazily). Update `docs/llms.md` (where-to-change row),
`docs/api-reference.md`, `README.md`, `llms.txt`/`llms-full.txt` and `config.example.toml`; `tests/test_docs.py` enforces
that every CLI command, config key and source module is documented. Branch off `main` as `feat/...`; commit only when the
user asks. The working tree already has unrelated uncommitted edits (README tunnel note, `dist.cmd`, `cli.py`
`_tunnel_hint`, `tests/test_cli.py`): do not mix them into this feature.

## Approaches considered
A timeline + conversation search (the user's original description): sees the whole thread, but most nested replies are
not answerable under the 2026 reply rule, and it reads 50 posts per cycle. B mentions with `since_id`: cheapest, only
what summoned us, nothing to read when idle. C (rejected) approve-first drafts in chat/app: the user chose unattended
replies with `--dry` and a depth limit. Both A and B are built behind one `CommentSource` protocol, default B.

## My calls (not agreed with the user, change freely)
Depth default 3; 30-day cache for author data; first run answers nothing; the vendored prompt lives in its own module
(`humanizer_prompt.py`) because 27 KB would triple `drafting.py`; `--since-id` option; `--dry` on a first start (no cursor) previews the 5 newest comments instead of answering nothing (`preview` flag of the sources); ancestors-only context; search is used only by A; retries 3 rounds; reply text goes through
`fit_text` when over 280; the link check lives in the pipeline, not in `review`.

## Left to the builder
Module and function names beyond the map above, exact prompt wording and persona text, state file schema details, log
wording, pagination of mentions (`next_token`) when more than 100 are pending, how `--once` reports (exit code 1 when a
reply failed).

## Not done on purpose
The "builder check" subagent review was skipped because the session had to be closed; run it (or read this as a builder
would) before planning.
