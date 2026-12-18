# Auto-response Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `mediaguru auto_response` answers, unattended, new comments on the account's own X posts, one at a time, with the whole thread as context and the humanizer prompt (vendored in the repo as `HUMANIZER_PROMPT`) in the system prompt.

**Architecture:** X read endpoints become methods of `XPlatform` (parsers in a new `platforms/x_read.py`). A `CommentSource` (mentions = default, timeline) returns candidate comments; a small JSON state (queue, done, per-thread reply counts, tweet cache) plus an atomic cursor file make the loop crash-safe; a responder builds the thread, asks the LLM, rejects links, fits the length and posts through the existing `MediaGuru.apost(Post(reply_to=...))`. The loop mirrors `scheduled_runner` (injectable sleep and rng).

**Tech Stack:** Python, httpx (`MockTransport` in tests), typer, pyllmrouter (lazy, via `drafting.default_chat`), pytest. No new dependency.

**Spec:** `docs/superpowers/specs/2026-12-17-auto-response-design.md` (read it first; confirmed by the user on 2026-12-17).

## Global Constraints

- The humanizer prompt text is a project constant: `HUMANIZER_PROMPT` in `src/mediaguru/humanizer_prompt.py` (already vendored by the controller before Task 1: verbatim body of the humanizer skill, frontmatter dropped, MIT attribution kept). No config key, code, test or doc may reference the external `SKILL.md` or any path outside the project; do not edit the vendored text.
- `tests/test_docs.py` runs in every task's full-suite run, so each task keeps it green as it goes: a task that adds a source module adds its one-line entry to `llms.txt` (same format as the neighbours); Task 1 mentions each new config key in `llms-full.txt`; Task 7 mentions the command in `llms-full.txt`. Task 8 writes the full prose.
- X only; LinkedIn untouched. `mediaguru review`, `fitting.py`, pyllmrouter and the scheduler are **not modified**.
- Files under `<data_dir>`: `x_mentions_cursor.json`, `x_users.json`, `auto_response/state.json`. Every write is atomic (temp file in the same folder, then rename).
- Defaults: `source="mentions"`, `interval=600`, `gap=60`, `jitter=30` (random 0-30 s added to the gap), `max_depth=3`, `posts=50`, `min_followers=0` (0 = never read an author profile), author cache reused for 30 days.
- Read requests send `tweet.fields` and **never `expansions`**. Mentions and timeline `max_results` clamp to 5-100; search to 10-100; id lookup takes at most 100 ids.
- Only comments whose `entities.mentions` contain our username are answered (X rule of 2026-02-23: replies only to posts that summoned us). A reply never contains a link (`platforms.x.x_links` is the detector), never starts with `@`, and stays within `settings.x_limit` via `fitting.fit_text`.
- `--dry` writes no state, no cursor, no cache, sends nothing and does not wait between replies.
- Errors: before any I/O raise (`ConfigError`, `AuthError`); during the loop log and record a sentinel, never abort on one comment (AGENTS.md section 4).
- Tests offline (`httpx.MockTransport`, a fake chat, injected `sleep`/`rng`); coverage >= 90 %; Google docstrings; lazy `%` logging; never remove an existing `noqa`; add one only when a rule fires (`random` will need `S311`).
- Branch `feat/auto-response`, in a worktree (`superpowers:using-git-worktrees`) so the unrelated uncommitted edits of the main tree (README tunnel note, `dist.cmd`, `_tunnel_hint`) stay out. Commit steps run **only if the user has allowed commits** (AGENTS.md section 7): ask once at the start.
- CI order after each task: `uv run ruff format .` -> `uv run ruff check . --fix` -> `uv run pyrefly check` -> `uv run pytest -x`.

## Review Focus

1. First run with an old backlog (no cursor, no counts): nothing is answered; the cursor starts at the newest item.
2. Crash between the POST and recording it: the comment stays `sending`, becomes `failed: unknown` at the next start and is never sent twice.
3. A reply with a link in any form (`https://...`, bare `example.com/x`, a trailing `.`/`)` after it): rejected after one retry, recorded `skipped: link`, nothing posted.
4. A comment by our own account, under a thread whose root is not ours, without our @mention, or empty once @mentions are removed: skipped with no LLM call.
5. A 403/429 on the reply, an LLM failure, a corrupt `state.json`, more than 100 pending mentions: one comment fails, the others are still answered; a corrupt state stops the run before any I/O; paging follows `next_token`.

---

## File map

| File | Responsibility |
|---|---|
| `src/mediaguru/config.py` (modify) | `AutoResponseConfig` + `[auto_response]` parsing |
| `src/mediaguru/platforms/x_read.py` (create) | `XPost`, `XUser`, `XPage`, pure parsers, field/param constants |
| `src/mediaguru/platforms/x.py` (modify) | read methods of `XPlatform` |
| `src/mediaguru/client.py` (modify) | `MediaGuru.acall` (authenticated call with 401 refresh) |
| `src/mediaguru/pipelines/auto_state.py` (create) | `AutoState`, `CursorStore`, `UserCache`, `write_json_atomic` |
| `src/mediaguru/pipelines/auto_sources.py` (create) | `Fetched`, `CommentSource`, `MentionsSource`, `TimelineSource`, `eligible` |
| `src/mediaguru/humanizer_prompt.py` (exists) | `HUMANIZER_PROMPT`, the vendored humanizer text |
| `src/mediaguru/pipelines/auto_reply.py` (create) | system prompt, thread building, `compose_reply` |
| `src/mediaguru/pipelines/auto_response.py` (create) | `Outcome`, `run_cycle`, `run_forever` |
| `src/mediaguru/cli.py` (modify) | `auto_response` command |
| docs, `config.example.toml`, `tests/live/` | Task 8 |

### Task 1: `[auto_response]` settings

**Files:** Modify `src/mediaguru/config.py` (`Settings`, `_build`, `EXAMPLE_TOML`); Test `tests/test_config.py`.

**Interfaces:**
- Produces: `AutoResponseConfig` (frozen, slots) with `source: str = "mentions"`, `interval: float = 600.0`, `gap: float = 60.0`, `jitter: float = 30.0`, `max_depth: int = 3`, `posts: int = 50`, `min_followers: int = 0`; `Settings.auto_response: AutoResponseConfig` (default instance).

- [ ] **Step 1: Write failing tests** in `tests/test_config.py`: `test_auto_response_defaults` (a default `Settings().auto_response` equals the defaults above); `test_auto_response_table_is_parsed` (TOML `[auto_response] source="timeline" max_depth=5` -> `source=="timeline"`, `max_depth==5`); `test_auto_response_rejects_bad_values` (parametrized: `source="rss"`, `max_depth=0`, `posts=4`, `posts=101`, `interval=0`, `gap=-1`, `jitter=-1`, `min_followers=-1`, a bool as an int, `[auto_response]` not a table -> `ConfigError` whose message starts with `[auto_response]`).
- [ ] **Step 2:** `uv run pytest tests/test_config.py -k auto_response -v` -> FAIL (no attribute).
- [ ] **Step 3: Implement** the dataclass and a `_auto_response(raw) -> AutoResponseConfig` helper called from `_build` (same validation style as the `[arxiv]` block; `source` in `{"mentions","timeline"}`; `max_depth >= 1`; `5 <= posts <= 100`; durations `interval > 0`, `gap >= 0`, `jitter >= 0`). Add the commented `[auto_response]` block to `EXAMPLE_TOML` with every key.
- [ ] **Step 4:** run the same command -> PASS; `uv run pytest tests/test_config.py -q`.
- [ ] **Step 5: Commit** `feat: [auto_response] settings`.

### Task 2: X read layer and `MediaGuru.acall`

**Files:** Create `src/mediaguru/platforms/x_read.py`; Modify `src/mediaguru/platforms/x.py`, `src/mediaguru/client.py`; Test `tests/platforms/test_x_read.py`, `tests/test_client.py`.

**Interfaces:**
- Produces in `x_read.py`:
  - `@dataclass(frozen=True, slots=True) class XPost`: `id: str`, `text: str`, `author_id: str`, `conversation_id: str`, `created_at: str | None`, `lang: str | None`, `parent_id: str | None` (the `replied_to` reference), `mentions: tuple[str, ...]` (lowercase usernames from `entities.mentions`), `reply_count: int | None`; `to_dict()` / `XPost.from_dict(d)` (JSON round trip).
  - `@dataclass(frozen=True, slots=True) class XUser`: `id: str`, `username: str`, `followers: int | None`.
  - `@dataclass(frozen=True, slots=True) class XPage`: `posts: tuple[XPost, ...]`, `newest_id: str | None`, `next_token: str | None`.
  - `POST_FIELDS: str` = `"author_id,conversation_id,created_at,entities,lang,public_metrics,referenced_tweets"`; `parse_page(payload: dict[str, Any]) -> XPage`; `parse_posts(payload) -> tuple[XPost, ...]` (for `GET /2/tweets?ids=`); `parse_user(payload) -> XUser`. Missing `data` -> empty page, `newest_id=None`.
- Produces on `XPlatform` (all `async`, args `(self, http: httpx.AsyncClient, token: Token, ...)`): `mentions(user_id, *, since_id=None, max_results=100, pagination_token=None) -> XPage`; `user_posts(user_id, *, max_results=50) -> XPage` (sends `exclude=retweets,replies`); `search_conversation(conversation_id, *, max_results=100) -> XPage` (query `conversation_id:<id>`); `get_posts(ids: Sequence[str]) -> tuple[XPost, ...]` (empty input makes no request; > 100 ids raise `ValueError`); `user_by_id(user_id) -> XUser` (`user.fields=public_metrics`). Ids are validated with the existing `_ID_RE`; bad id -> `PlatformError`.
- Produces on `MediaGuru`: `async def acall(self, platform: str, op: Callable[[Platform, httpx.AsyncClient, Token], Awaitable[T]]) -> T` (uses `_client()`, `platform(name)`, `_authed`; raises `AuthError` when not authorized).

- [ ] **Step 1: Write failing tests.** `test_x_read.py` with `MockTransport`: `test_parse_page_maps_fields` (a payload with one reply carrying `entities.mentions=[{"username":"Me"}]`, `referenced_tweets=[{"type":"replied_to","id":"9"}]`, `public_metrics.reply_count=2` -> `parent_id=="9"`, `mentions==("me",)`, `reply_count==2`, `newest_id` from `meta`); `test_empty_result_is_an_empty_page` (`{"meta":{"result_count":0}}` -> `posts==()`, `newest_id is None`); `test_mentions_request_shape` (path `/2/users/42/mentions`, query has `since_id`, `max_results=100`, `tweet.fields==POST_FIELDS`, Bearer header, and **`"expansions" not in query`**); `test_max_results_is_clamped` (`mentions(max_results=1)` sends 5; `search_conversation(max_results=1)` sends 10; 500 -> 100); `test_user_posts_excludes_retweets_and_replies`; `test_search_query_is_conversation_id`; `test_get_posts_batches_ids_and_skips_empty` (no request for `[]`; `ids=1,2`); `test_user_by_id_reads_followers`; `test_bad_id_is_rejected_before_any_request`; `test_http_error_becomes_platform_error` (429 -> `PlatformError`, status kept). In `test_client.py`: `test_acall_runs_op_with_a_fresh_token` and `test_acall_refreshes_once_on_401` (use `make_mg`; first call 401 then ok), `test_acall_without_token_raises_auth_error`.
- [ ] **Step 2:** run both files -> FAIL.
- [ ] **Step 3: Implement.** Put every read through `self._send(http, "GET", url, token, params=...)` so retries and the 402 mapping apply; keep `FIELDS_PARAM = "tweet.fields"` in `x_read.py` (UNVERIFIED name, isolated). Build `acall` next to `_publish_one` using `_authed`.
- [ ] **Step 4:** run -> PASS; then `uv run pytest tests/platforms tests/test_client.py -q`.
- [ ] **Step 5: Commit** `feat: X read endpoints and MediaGuru.acall`.

### Task 3: State, cursor and user cache

**Files:** Create `src/mediaguru/pipelines/auto_state.py`; Test `tests/pipelines/test_auto_state.py`.

**Interfaces:**
- Consumes: `XPost`, `XUser` (Task 2).
- Produces:
  - `write_json_atomic(path: Path, payload: dict[str, object]) -> None` (temp file `.<name>.<uuid>.tmp` in the folder, then `replace`).
  - `class CursorStore(path: Path, *, persist: bool = True)`: `get() -> str | None`; `advance(newest_id: str) -> None` (only moves forward by integer value; no-op when `persist=False`; unreadable file -> `None` and a warning).
  - `class UserCache(path: Path, *, persist: bool = True, now: Callable[[], float] = time.time, ttl: float = 30 * 86400)`: `get(author_id) -> XUser | None` (None when older than `ttl`), `put(user: XUser) -> None`.
  - `class AutoState`: `AutoState.open(data_dir: Path, *, persist: bool = True) -> AutoState` (corrupt or unreadable JSON -> `ConfigError` naming the file; missing -> empty); `save() -> None` (no-op if not `persist`); `me: dict[str, str] | None` + `set_me(id, username)`; `enqueue(posts: Sequence[XPost]) -> int` (skips ids already in `queue` or `done`; returns how many were added); `next_pending() -> XPost | None` (lowest integer id); `status(comment_id) -> str | None`; `mark(comment_id: str, status: str, *, reason: str | None = None, reply_id: str | None = None) -> None` (removes it from the queue; `status` in `sending|replied|skipped|failed`); `recover_unknown() -> list[str]` (every `sending` becomes `failed` with reason `unknown outcome after a crash`); `replies_in(conversation_id) -> int`; `bump_thread(conversation_id) -> None`; `reply_counts: dict[str, int]`; `timeline_started: bool`; `remember(post: XPost) -> None` / `recall(post_id) -> XPost | None` (tweet cache).

- [ ] **Step 1: Write failing tests:** `test_cursor_only_moves_forward` (advance 10, then 5 -> `get()=="10"`; compares as integers so `"9"` < `"10"`); `test_cursor_write_is_atomic` (no `.tmp` left; the file is valid JSON after `advance`); `test_dry_stores_write_nothing` (`persist=False`: no file created by `advance`, `save`, `put`); `test_user_cache_expires_after_30_days` (fake `now`); `test_enqueue_skips_known_ids` (queued and done ids); `test_next_pending_is_oldest_first`; `test_state_round_trips_through_disk`; `test_sending_becomes_failed_unknown_on_recovery`; `test_corrupt_state_raises_config_error_naming_the_file`; `test_thread_reply_counter`; `test_recall_returns_what_was_remembered`.
- [ ] **Step 2:** run -> FAIL. **Step 3:** implement (JSON layout: keys `me`, `queue` (list of `XPost.to_dict()`), `done` (id -> `{status, reason, reply_id, at}`), `threads`, `reply_counts`, `timeline_started`, `tweets`). **Step 4:** run -> PASS. **Step 5: Commit** `feat: auto-response state, cursor and user cache`.

### Task 4: Comment sources

**Files:** Create `src/mediaguru/pipelines/auto_sources.py`; Test `tests/pipelines/test_auto_sources.py`.

**Interfaces:**
- Consumes: `MediaGuru.acall`, `XPlatform` read methods, `AutoState`, `CursorStore`.
- Produces:
  - `@dataclass(frozen=True, slots=True) class Fetched`: `posts: tuple[XPost, ...] = ()`, `newest_id: str | None = None`, `reply_counts: Mapping[str, int] = {}`.
  - `class CommentSource(Protocol)`: `async def fetch(self, mg: MediaGuru, state: AutoState, cursor: CursorStore, *, me_id: str) -> Fetched`.
  - `class MentionsSource(*, max_pages: int = 5, preview: bool = False)`: no cursor -> one page of 5, returns `Fetched(newest_id=page.newest_id)` with **no posts** (bootstrap), except with `preview=True` (used by `--dry`, which never persists a cursor) where those 5 newest mentions are returned as `posts` so a dry run on a first start shows something; with a cursor -> pages with `since_id=cursor.get()` following `next_token` up to `max_pages`; `newest_id` = max over pages.
  - `class TimelineSource(posts: int = 50, *, preview: bool = False)`: reads `user_posts`; if `state.timeline_started` is false it only records `reply_counts` (bootstrap, no posts), except with `preview=True` where the 5 newest posts that have `reply_count > 0` are searched as if their previous count were 0; afterwards, for every post whose `reply_count` is greater than `state.reply_counts.get(id, 0)` it calls `search_conversation(post.id)` and returns the results (our own posts excluded by `eligible` later) and the new counts.
  - `def eligible(post: XPost, *, me_id: str, my_username: str) -> str | None`: reason it must be skipped (`"own comment"`, `"does not mention us"`, `"empty"`) or `None`; the text counts as empty when nothing is left after removing `@handles` and whitespace; username comparison is case-insensitive.
  - `def make_source(name: str, posts: int, *, preview: bool = False) -> CommentSource`.

- [ ] **Step 1: Write failing tests** (MockTransport through `make_mg`): `test_mentions_first_run_sets_cursor_and_returns_nothing`; `test_mentions_preview_without_cursor_returns_the_newest_five`; `test_timeline_preview_searches_the_newest_posts_with_replies`; `test_mentions_follow_next_token_and_report_newest_id` (two pages, 150 mentions, `since_id` sent on both); `test_mentions_empty_poll_returns_no_newest_id` (cursor untouched); `test_timeline_first_run_records_counts_only`; `test_timeline_searches_only_posts_whose_reply_count_grew` (one of three posts changed -> exactly one search request); `test_eligible_skips_own_comment`, `test_eligible_requires_our_mention_case_insensitive`, `test_eligible_skips_text_that_is_only_mentions`; `test_make_source_rejects_unknown_name` (`ValidationError`).
- [ ] **Step 2:** run -> FAIL. **Step 3:** implement. **Step 4:** run -> PASS. **Step 5: Commit** `feat: auto-response comment sources`.

### Task 5: Thread context and reply composition

**Files:** Create `src/mediaguru/pipelines/auto_reply.py`; Test `tests/pipelines/test_auto_reply.py`.

**Interfaces:**
- Consumes: `XPost`, `AutoState.remember/recall`, `drafting.ChatLike`/`default_chat`, `fitting.fit_text`, `platforms.x.x_links`, `x_read` (via `mg.acall`).
- Produces:
  - `def build_system() -> str`: persona (informed, humble, funny in an elegant way) and `HUMANIZER_PROMPT` first (stable prefix), then our rules last so they win over the humanizer's own "Output Format": "answer in the language of the last comment", "no links or domains", "no leading @", "reply with the text only, no audit, no draft/final labels"; the post/thread is given to the model as data between `<thread>` markers (same idea as `fitting`).
  - `async def build_thread(mg: MediaGuru, state: AutoState, comment: XPost, *, max_hops: int = 12) -> list[XPost]`: root first, comment last; walks `parent_id` upwards, using `state.recall` before any request and `get_posts` for the missing ids (batched), `state.remember`ing each fetched post; stops at a missing parent (deleted) with what it has.
  - `class ReplyRejected(Exception)` with `.reason: str` (`"link"`, `"empty"`, `"too long"`).
  - `async def compose_reply(settings: Settings, thread: Sequence[XPost], *, me_id: str, chat_factory: Callable[[Settings], ChatLike] | None = None) -> str`: formats the thread as lines `ME:` / `THEM:` (author ids only, **no profile lookups**), one chat turn, strips leading `@handles`; if `x_links(text)` is non-empty asks once ("rewrite it without any link or domain"); still a link -> `ReplyRejected("link")`; empty -> `ReplyRejected("empty")`; over `settings.x_limit` -> `fit_text(settings, text, "x", chat_factory=chat_factory)`, `ValidationError` -> `ReplyRejected("too long")`; the final text is re-checked for links.

- [ ] **Step 1: Write failing tests** with a fake chat (records the system message and prompts, returns scripted replies): `test_humanizer_prompt_is_vendored` (non-empty, starts with `# Humanizer`, has no `name: humanizer` frontmatter); `test_nothing_in_the_project_references_the_external_skill` (no file under `src/` or `config.example.toml` contains `SKILL.md` or `thesis`); `test_system_prompt_contains_the_humanizer_prompt_and_our_rules_after_it` (our rules come after the humanizer text; no-link rule present); `test_thread_is_root_first_and_uses_the_cache` (second call makes no request); `test_thread_stops_when_a_parent_is_gone`; `test_prompt_marks_our_lines_and_theirs`; `test_leading_mentions_are_stripped`; `test_link_is_retried_once_then_rejected` (parametrized replies: `"see https://a.com"`, `"see example.com/x"`, `"see example.com/x)."`; one retry observed in the fake chat); `test_link_removed_on_retry_is_accepted`; `test_empty_reply_is_rejected`; `test_long_reply_goes_through_fit_text` (monkeypatch `fit_text`).
- [ ] **Step 2:** run -> FAIL. **Step 3:** implement. **Step 4:** run -> PASS. **Step 5: Commit** `feat: auto-response thread and reply composition`.

### Task 6: Cycle and loop

**Files:** Create `src/mediaguru/pipelines/auto_response.py`; Test `tests/pipelines/test_auto_response.py`.

**Interfaces:**
- Consumes: Tasks 2-5.
- Produces:
  - `@dataclass(frozen=True, slots=True) class Outcome`: `comment: XPost`, `status: str` (`"replied"|"skipped"|"failed"|"dry"`), `reply: str | None`, `reply_id: str | None`, `reason: str | None`.
  - `@dataclass(frozen=True, slots=True) class Options`: `source: CommentSource`, `max_depth: int`, `gap: float`, `jitter: float`, `interval: float`, `min_followers: int`, `dry: bool`.
  - `async def run_cycle(mg: MediaGuru, state: AutoState, cursor: CursorStore, users: UserCache, options: Options, *, chat_factory=None, sleep=asyncio.sleep, rng: random.Random | None = None, on_outcome: Callable[[Outcome], None] | None = None) -> list[Outcome]`.
  - `async def run_forever(..same.., rounds: int | None = None, on_round=None) -> None`: `run_cycle`, then `sleep(options.interval)`; an exception of a round is logged and the next round runs (as `scheduled_runner.run_forever`).

Behaviour of `run_cycle`: (1) `state.recover_unknown()`; resolve `me` once (`whoami` through `acall`, cached in state); (2) `fetched = source.fetch(...)`; `state.enqueue` the eligible posts, merge `reply_counts`/`timeline_started`, `state.save()`, **then** `cursor.advance(fetched.newest_id)` if present; (3) while `state.next_pending()`: process one comment (below); if another is pending and not dry, `await sleep(gap + rng.uniform(0, jitter))`; (4) return the outcomes. Processing one comment: thread (`build_thread`); root author != me -> `skipped: not our thread`; `replies_in(conversation_id) >= max_depth` -> `skipped: depth limit`; `min_followers > 0` -> `UserCache`/`user_by_id` (below the minimum -> `skipped: followers`); `compose_reply` (`ReplyRejected` -> `skipped: <reason>`); dry -> `Outcome("dry", reply=text)` and nothing written; otherwise `state.mark(id, "sending")` + `save()`, `mg.apost(Post(text, reply_to=id), to=["x"])`, then `mark(..., "replied", reply_id=...)` + `bump_thread` + `save()`, or `mark(..., "failed", reason=error)`. Any `MediaGuruError` or other exception while processing one comment becomes `failed` for that comment only.

**Bounded retries (ruling after the Task 4 security review; the sources are fail-closed so a comment is never lost, and the cycle must make that fail-closed state finite).** Task 6 also: (a) adds two fields to `Fetched` in `auto_sources.py`: `truncated: bool = False` (a mentions poll hit `max_pages` with `next_token` left) and `incomplete: tuple[str, ...] = ()` (ids of timeline posts whose search returned fewer replies than the growth or hit the 100 cap), set by the sources in those cases (a minimal change, with tests); (b) adds to `AutoState` (with tests and a load/save round trip): `truncated_polls: int` and `search_attempts: dict[str, int]`; (c) after **3 consecutive truncated mentions polls** the cycle advances the cursor to `newest_id` anyway and logs a warning with the skipped range (`since_id` .. newest), then resets the counter; a non-truncated poll resets it; (d) a timeline post listed in `incomplete` keeps its old count for at most **3 polls**; on the third it records the new count anyway and logs a warning; (e) when a non-dry **mentions bootstrap** (no cursor) returns no posts and no `newest_id` (the account has no mentions at all), the cycle seeds the cursor with `"1"` so the first mention that ever arrives is answered, not swallowed by another bootstrap. Tests: `test_three_truncated_polls_advance_the_cursor_with_a_warning`, `test_a_clean_poll_resets_the_truncation_counter`, `test_incomplete_timeline_post_is_accepted_after_three_attempts`, `test_empty_bootstrap_seeds_the_cursor_so_the_first_mention_is_answered`.

- [ ] **Step 1: Write failing tests** (fake `sleep` recording values, `rng = random.Random(1)`, fake chat, `make_mg` handler that routes by path): `test_first_run_answers_nothing_and_sets_the_cursor` (Review Focus 1); `test_answers_one_comment_per_step_and_waits_between` (3 mentions -> 3 replies, 2 sleeps each in `[60, 90]`); `test_no_wait_when_the_queue_is_empty_after_the_last_reply`; `test_reply_is_posted_as_a_reply_to_the_comment` (body has `reply.in_reply_to_tweet_id`); `test_depth_limit_skips_the_thread` (3 earlier replies in state); `test_foreign_thread_is_skipped_without_llm_call` (Review Focus 4: fake chat call count 0); `test_link_in_reply_is_never_posted` (no POST request, `done[id].status=="skipped"`); `test_crash_after_sending_is_not_resent` (state with a `sending` comment -> next cycle marks `failed` and makes no POST; Review Focus 2); `test_403_on_reply_is_recorded_and_next_comment_is_answered` (Review Focus 5); `test_llm_error_fails_only_that_comment`; `test_answered_comment_is_not_answered_again_next_cycle`; `test_dry_run_sends_nothing_writes_no_files_and_does_not_sleep` (assert `data_dir` has no `auto_response/` and no cursor file, no POST, `sleep` never called); `test_min_followers_zero_never_reads_a_profile` (no `/2/users/<id>` request) and `test_min_followers_uses_the_cache_across_cycles` (second cycle: no request); `test_empty_poll_does_not_rewrite_the_cursor` (mtime unchanged); `test_run_forever_sleeps_interval_between_rounds_and_survives_a_failing_round` (`rounds=3`).
- [ ] **Step 2:** run -> FAIL. **Step 3:** implement. **Step 4:** run -> PASS. **Step 5: Commit** `feat: auto-response cycle and loop`.

### Task 7: CLI command

**Files:** Modify `src/mediaguru/cli.py` (new command beside `run_scheduler`, plus the root help text that lists commands, line ~86-94); Test `tests/test_cli_auto_response.py`.

**Interfaces:**
- Consumes: `Settings.auto_response`, `make_source`, `AutoState`, `CursorStore`, `UserCache`, `run_cycle`, `run_forever`.
- Produces: `mediaguru auto_response [--source mentions|timeline] [--dry] [--once] [--max-depth N] [--since-id ID]`. `--source` and `--max-depth` default to the settings. `--dry` builds the source with `make_source(..., preview=True)`. `--since-id` writes the cursor before the first cycle (ignored with `--dry`). Prints `checking every N minutes (Ctrl+C stops)`, one line per outcome (`replied` green, `skipped` yellow with reason, `failed` red, `dry` shows the reply text); `--once` runs one cycle and exits 1 if any outcome failed; Ctrl+C prints `stopped`. Errors go through `_guard` (exit 2).

- [ ] **Step 1: Write failing tests** (monkeypatch `mediaguru.pipelines.auto_response.run_cycle`/`run_forever` as `tests/test_cli.py` does for the scheduler): `test_auto_response_is_registered_and_in_the_root_help`; `test_once_dry_prints_the_reply_and_exits_0`; `test_once_exits_1_when_a_reply_failed`; `test_source_option_overrides_settings` (the source passed is a `TimelineSource`); `test_invalid_source_is_a_usage_error`; `test_since_id_sets_the_cursor_only_when_not_dry`; `test_dry_builds_the_source_in_preview_mode`; `test_ctrl_c_prints_stopped`.
- [ ] **Step 2:** run -> FAIL. **Step 3:** implement with lazy imports (`# noqa: PLC0415`, as the neighbours do). **Step 4:** run -> PASS. **Step 5: Commit** `feat: mediaguru auto_response command`.

### Task 8: Docs, live test, graph, full check

**Files:** Modify `docs/api-reference.md`, `docs/llms.md`, `llms.txt`, `llms-full.txt`, `README.md`, `config.example.toml` (the TOML mirrored in `EXAMPLE_TOML` if the repo keeps both), `AGENTS.md` only if a rule changed; Create `tests/live/test_x_read_live.py`.

- [ ] **Step 1:** add to `docs/api-reference.md` a section "X read endpoints" with exactly the verified facts of the spec (scopes, `max_results`, rate limits, owned reads $0.001 / post read $0.005 / user read $0.010, 24 h UTC dedup, search 7 days, reply rule of 2026-02-23, summoned reply $0.010, URL post $0.200) and mark as UNVERIFIED: `tweet.fields` vs `post.fields`, `reply_count`, mention text, empty-result shape.
- [ ] **Step 2:** add the where-to-change row and the four new modules (`platforms/x_read.py`, `pipelines/auto_state.py`, `auto_sources.py`, `auto_reply.py`, `auto_response.py`) to `docs/llms.md`; document the command and every `[auto_response]` key in `llms-full.txt` and the README (include the cost guards and the `--dry`/depth behaviour).
- [ ] **Step 3:** write `tests/live/test_x_read_live.py` marked `@pytest.mark.live`, skipped without an authorized X token: reads `whoami`, then `mentions(max_results=5)` and `user_posts(max_results=5)`, asserts the parse yields `XPost`s (or an empty page) and that `reply_count` is an `int` on timeline posts; posts nothing. Run on purpose: `uv run pytest -m live --no-cov -s tests/live/test_x_read_live.py`, and write what it shows for the UNVERIFIED items into `docs/api-reference.md`.
- [ ] **Step 4:** `uv run pytest tests/test_docs.py -q` -> PASS (it enforces commands, config keys and modules are documented); then `graphify update src`.
- [ ] **Step 5:** full CI order (Global Constraints); coverage stays >= 90 %; show the output (`superpowers:verification-before-completion`). Then `superpowers:requesting-code-review`.
- [ ] **Step 6: Commit** `docs: auto_response`.

## Self-review

- **Spec coverage:** both sources + default B (Tasks 4, 7); `--dry` (3, 6, 7); depth limit (6, 7); loop 60 s + 0-30 s / 10 min (6); cursor guard (3, 6); no `expansions` + author cache + `min_followers` (2, 3, 6); link block (5, 6); summoned-reply filter (4); first-run behaviour and `--since-id` (4, 7); crash safety (3, 6); vendored humanizer prompt (pre-step, 5); docs/api-reference/live test (8).
- **Types:** `XPost`, `XUser`, `XPage` (Task 2) are the only data types; `Fetched`, `Outcome`, `Options` are defined once (Tasks 4, 6); `acall` signature identical in Tasks 2 and 6.
- **Not in the plan on purpose:** changes to `review`, `fitting`, pyllmrouter, LinkedIn.
