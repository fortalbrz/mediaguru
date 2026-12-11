# Scheduled Posts on Disk Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Scheduling a post only saves it to disk (all text versions, subject, image); two new CLI commands list the saved posts (`scheduled_list`) and publish the due ones every 10 minutes (`run_scheduler`).

**Architecture:** A new `ScheduledStore` (one JSON file per post, plus a copy of its image, under `<data_dir>/scheduled/`) is the only link between the scheduling side and the publishing side. `SchedulerPost`, `/schedule HH:MM` and the "Schedule? [HH:MM]" answer now draft, make the image and save immediately, then return; nothing waits any more. `run_scheduler` loads the saved posts, publishes the due ones with the existing `publish_drafts`, and moves each to `done/`.

**Tech Stack:** Python, typer + rich (CLI), asyncio, pytest (offline, fake clock), ruff, pyrefly.

**Spec:** No spec file. The requirement is the user's message of 2026-12-11, restated in Global Constraints. It follows from the research that neither the X API (`POST /2/tweets`) nor the LinkedIn Posts API accepts a future publish time, so the app must hold the post itself.

## Global Constraints

- Scheduling commands (`mediaguru scheduler DAYS`, `/scheduler`, `/schedule HH:MM`, the "Schedule? [HH:MM]" answer) **only save** to disk: every text version (each platform and language, X thread parts included), the post subject and the image. They publish nothing and never wait for the time.
- `scheduled_list`: shows the saved posts in chronological order with scheduled date and time, subject, and whether an image is included (yes/no).
- `run_scheduler`: checks the disk every **10 minutes** and publishes **every** saved post whose date/time is **earlier than the current local time**.
- Typer turns `scheduled_list` into `scheduled-list` unless named: register with `@app.command("scheduled_list")` and `@app.command("run_scheduler")`.
- Repo rules (AGENTS.md, `ruff.toml`, `pyproject.toml`): Google docstrings, lazy `%` logging, never remove an existing `# noqa` / `# ruff: ignore`, coverage gate 90, offline tests. After each task run `uv run ruff format .`, `uv run ruff check . --fix`, `uv run pyrefly check`, `uv run pytest -x`.
- Out of scope: the older `mediaguru schedule add|list|cancel|run` text queue (`src/mediaguru/scheduler.py`) stays as it is; the web chat (`server/webchat.py`) is not changed.

## Review Focus

- Two `run_scheduler` processes at once: each saved post is published exactly once (claim by atomic rename).
- The process dies while a post is being published: that post is never re-published on the next round.
- A saved file that is corrupt or hand-edited: it is skipped with a warning and the other posts are still listed and published.
- The image file is gone when the post is due: the post goes out without it (warning), it is not lost.
- The machine was off for days: every overdue post is published, oldest first, none is dropped as "stale".

## File Structure

- Create `src/mediaguru/scheduled_posts.py`: `SavedPost`, `ScheduledStore` (disk only; imports nothing from `pipelines`).
- Create `src/mediaguru/pipelines/scheduled_runner.py`: `run_due`, `run_forever` (publishing side).
- Modify `src/mediaguru/pipelines/scheduler.py`: `SchedulerPost` saves instead of waiting.
- Modify `src/mediaguru/cli.py`: two commands, `_scheduler_command`, `/schedule`, `_confirm_or_schedule`, `_confirmer`.
- Modify docs (all of them): `README.md`, `AGENTS.md` (only if it describes the scheduler), `docs/llms.md`, `docs/architecture.md`, `docs/development.md`, `docs/api-reference.md` (only if they mention scheduling), `llms.txt`, `llms-full.txt`, `config.example.toml`.
- Tests: `tests/test_scheduled_posts.py`, `tests/pipelines/test_scheduled_runner.py`, rewrite `tests/pipelines/test_scheduler.py`, update `tests/test_cli.py`, `tests/test_cli_scheduler_input.py`, `tests/test_chat_e2e.py`.

---

### Task 1: The store

**Files:**
- Create: `src/mediaguru/scheduled_posts.py`
- Test: `tests/test_scheduled_posts.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True, slots=True) class SavedPost`: `id: str`, `when: datetime` (naive local), `subject: str`, `drafts: tuple[Draft, ...]`, `image: Path | None`, `alt: str | None`, `created: datetime`; property `has_image -> bool`.
  - `class ScheduledStore`: `__init__(self, data_dir: Path)`; `add(self, when: datetime, subject: str, drafts: Sequence[Draft], *, image: Path | None = None, alt: str | None = None) -> SavedPost`; `pending(self) -> list[SavedPost]` (by `when`, then `created`); `due(self, now: datetime) -> list[SavedPost]` (those with `when <= now`); `claim(self, post: SavedPost) -> bool`; `finish(self, post: SavedPost, *, ok: bool, results: list[dict[str, object]]) -> None`.
- Layout: `<data_dir>/scheduled/<id>.json`, images in `<data_dir>/scheduled/images/<id><suffix>`, claimed posts renamed `<id>.running`, finished ones written to `<data_dir>/scheduled/done/<id>.json`.

- [ ] **Step 1: Write the failing tests** in `tests/test_scheduled_posts.py` (use `tmp_path`, `Draft(...)` literals incl. one X thread draft with `parts` and one non-ASCII/emoji text):
  - `test_add_then_pending_round_trips_every_draft`: the drafts, subject, `when` and `has_image` come back equal after a new `ScheduledStore(tmp_path)`.
  - `test_add_copies_the_image`: delete the source file after `add`; `post.image` still exists and `has_image` is True; `alt` kept.
  - `test_pending_is_chronological`: add at 09:00, 07:00, 08:00 → `[07:00, 08:00, 09:00]`.
  - `test_due_includes_equal_and_earlier_only`: `due(now)` with posts at `now - 1 day`, `now`, `now + 1 s` → first two.
  - `test_claim_succeeds_once`: `claim(post)` is True then False; `pending()` is empty afterwards.
  - `test_finish_writes_done_and_removes_running`: `<id>.running` gone, `done/<id>.json` holds `ok` and `results`.
  - `test_corrupt_file_is_skipped_with_warning` (`caplog`): garbage in `bad.json` and a good post; `pending()` returns only the good one.
  - `test_empty_drafts_rejected`: `add` raises `ValidationError`.

- [ ] **Step 2: Run** `uv run pytest tests/test_scheduled_posts.py -q`. Expected: FAIL (module missing).

- [ ] **Step 3: Implement** `src/mediaguru/scheduled_posts.py`. Serialise drafts with `dataclasses.asdict` and rebuild with `Draft(**d)` (lists back to tuples); `when` as `isoformat`; JSON `ensure_ascii=False`, UTF-8; write atomically (temp file in the same folder, `Path.replace`); `claim` is `os.replace(<id>.json, <id>.running)` and returns False on `FileNotFoundError`; no lock file needed. Unreadable files: `logger.warning("skipping unreadable scheduled post %s: %s", ...)`.

- [ ] **Step 4: Run** the same command. Expected: PASS.

- [ ] **Step 5: Commit** `git add src/mediaguru/scheduled_posts.py tests/test_scheduled_posts.py && git commit -m "feat: store scheduled posts on disk"`

---

### Task 2: The runner

**Files:**
- Create: `src/mediaguru/pipelines/scheduled_runner.py`
- Test: `tests/pipelines/test_scheduled_runner.py`

**Interfaces:**
- Consumes: `ScheduledStore`, `SavedPost` (Task 1); `publish_drafts(mg, drafts, *, dry_run, image: PostImage | None) -> list[tuple[Draft, list[PostResult]]]` and `PostImage(path: Path, alt: str)` from `pipelines/publishing.py`.
- Produces:
  - `CHECK_SECONDS = 600.0`
  - `@dataclass(frozen=True, slots=True) class DueResult`: `post: SavedPost`, `results: list[PostResult]`, `error: str | None`, `warning: str | None`; property `ok` (no error and every result ok and at least one result).
  - `async def run_due(mg: MediaGuru, store: ScheduledStore, *, now: Callable[[], datetime] = datetime.now) -> list[DueResult]`
  - `async def run_forever(mg: MediaGuru, store: ScheduledStore, *, interval: float = CHECK_SECONDS, now=datetime.now, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, on_round: Callable[[list[DueResult]], None] | None = None, rounds: int | None = None) -> None` (`rounds` ends the loop in tests; None runs until cancelled).

- [ ] **Step 1: Write the failing tests** using a fake `mg` (see how `tests/pipelines/test_scheduler.py` fakes the client) and a fake clock:
  - `test_run_due_publishes_only_due_posts_oldest_first`: three posts (yesterday, 2 days ago, tomorrow) → two published, order `[2 days ago, yesterday]`, tomorrow still pending.
  - `test_run_due_attaches_the_image_to_every_draft`: `publish_drafts` receives a `PostImage` with the saved path and alt.
  - `test_missing_image_posts_without_it_and_warns`: delete the stored image; post still published, `warning` mentions the image.
  - `test_partial_failure_is_finished_not_retried`: one platform fails → `ok` False, `done/<id>.json` has `ok: false`, a second `run_due` publishes nothing.
  - `test_one_crash_does_not_stop_the_others`: `publish_drafts` raises `RuntimeError` for the first post → `error` set, the second still published.
  - `test_two_runners_publish_once`: call `run_due` twice concurrently with `asyncio.gather` on the same store → each post published once in total.
  - `test_run_forever_checks_every_ten_minutes`: with `rounds=3` and a recording `sleep`, the sleeps are `[600.0, 600.0]`; a post that becomes due between rounds goes out in the later round.

- [ ] **Step 2: Run** `uv run pytest tests/pipelines/test_scheduled_runner.py -q`. Expected: FAIL.

- [ ] **Step 3: Implement** the module. For each `store.due(now())` post: `store.claim` (skip when False), publish with `publish_drafts(mg, post.drafts, image=...)`, then `store.finish(post, ok=..., results=[r.to_dict() ...])` (use the existing `PostResult` serialisation; if it has none, `dataclasses.asdict`). Catch `MediaGuruError` → `error=str(exc)`; a bare `Exception` → `error=f"{type(exc).__name__}: {exc}"` with `# noqa: BLE001` and `logger.exception`; both still call `finish(ok=False)`. `run_forever` sleeps `interval` between rounds, not after the last.

- [ ] **Step 4: Run** the same command. Expected: PASS.

- [ ] **Step 5: Commit** `git add src/mediaguru/pipelines/scheduled_runner.py tests/pipelines/test_scheduled_runner.py && git commit -m "feat: publish due saved posts"`

---

### Task 3: CLI commands `scheduled_list` and `run_scheduler`

**Files:**
- Modify: `src/mediaguru/cli.py` (new commands next to the `schedule` section near line 1601; also the command-name tuple near line 214, which lists `"schedule"` and `"scheduler"`: read why it exists and add both names if it is a list of known commands)
- Test: `tests/test_cli.py`

**Interfaces:**
- Consumes: `ScheduledStore`, `run_due`, `run_forever`, `CHECK_SECONDS`, `DueResult`; the existing helpers `_guard`, `_mg(ctx)`, `_json(ctx)`, `_emit`, `_exit_for`, `out`, `err`.
- Produces: `scheduled_list(ctx)` and `run_scheduler(ctx, *, once: bool = False)` (option `--once`: one round, exit code 0 only if every post went out).

- [ ] **Step 1: Write the failing tests** with typer's `CliRunner` and a store in `tmp_path` (look at how `tests/test_cli.py` points `MEDIAGURU_HOME`):
  - `test_scheduled_list_chronological_with_image_column`: three saved posts out of order, one with an image → output rows in time order, the subject visible, the image column reads `yes` / `no`.
  - `test_scheduled_list_empty`: prints `no scheduled posts`, exit 0.
  - `test_scheduled_list_json`: `--json` gives a list with `id`, `when`, `subject`, `image` (bool).
  - `test_run_scheduler_once_publishes_due_posts`: a due and a future post, fake client → due one published, future one still listed; exit 0.
  - `test_run_scheduler_once_failure_exit_code`: a failing platform → non-zero exit.
  - `test_run_scheduler_loop_uses_ten_minutes`: monkeypatch `run_forever` to record `interval` → `600.0`; Ctrl+C prints `stopped`.

- [ ] **Step 2: Run** `uv run pytest tests/test_cli.py -q -k "scheduled_list or run_scheduler"`. Expected: FAIL.

- [ ] **Step 3: Implement.** `scheduled_list` prints a rich `Table` with columns When (`%Y-%m-%d %H:%M`), Subject (as `Text`, so brackets are not markup), Image (`yes`/`no`). `run_scheduler` without `--once` prints `checking every 10 minutes (Ctrl+C stops)`, runs `run_forever` with an `on_round` that prints one line per published post (`OK` / `FAILED`, subject, platforms), and handles `KeyboardInterrupt` like `schedule_run`.

- [ ] **Step 4: Run** the same command. Expected: PASS.

- [ ] **Step 5: Commit** `git add src/mediaguru/cli.py tests/test_cli.py && git commit -m "feat: scheduled_list and run_scheduler commands"`

---

### Task 4: `SchedulerPost` saves instead of waiting

**Files:**
- Modify: `src/mediaguru/pipelines/scheduler.py`
- Modify: `src/mediaguru/cli.py` (`_scheduler_command`, `_scheduler_args`, `scheduler`, `CHAT_COMMANDS` text for `/scheduler`)
- Test: rewrite `tests/pipelines/test_scheduler.py`; update `tests/test_cli_scheduler_input.py`, and the `/scheduler` tests in `tests/test_cli.py` and `tests/test_chat_e2e.py`

**Interfaces:**
- Consumes: `ScheduledStore.add`, `publish_drafts`, `try_make_image`, the existing pipelines' `prepare` methods (`CommonTopicPost.prepare`, `ArxivResumePost.prepare`, `LinkResumePost.prepare`, `GithubPost.prepare`, `DraftSession.adraft` for `/write`) and their blacklists.
- Produces:
  - `@dataclass(frozen=True, slots=True) class Prepared`: `subject: str`, `drafts: list[Draft]`, `after_save: Callable[[], None] | None = None`.
  - `Runner = Callable[[bool], Awaitable[Prepared]]` (argument: `thread`).
  - `SchedulerPost.__init__(self, mg, *, schedule=None, runners=None, now=datetime.now, store: ScheduledStore | None = None)` (default store: `ScheduledStore(mg.settings.data_dir)`); `sleep`, `WAKE_SECONDS`, `GRACE` and `_wait_until` are removed.
  - `ScheduledResult`: `item: ScheduledPost`, `saved: SavedPost | None`, `results: list[tuple[Draft, list[PostResult]]]` (dry run only), `error: str | None`, `warning: str | None`; `ok` is True when `error` and `warning` are None and (`saved` is set or, on a dry run, every result is ok).
  - `async SchedulerPost.arun(self, days: int, *, plan=None, dry_run=False, thread=False, on_start=None, on_result=None) -> SchedulerRun`; `plan()` is unchanged.
- Subject per command: `/write` the argument; `/common_topic` the topic; `/arxiv` the paper title; `/resume` the document title (link when empty); `/github` the repository `full_name`.

- [ ] **Step 1: Write the failing tests** (inject `runners` returning `Prepared`, a fake clock and a `ScheduledStore` in `tmp_path`):
  - `test_arun_saves_one_post_per_plan_item_and_publishes_nothing`: fake `mg` records zero `apost` calls; `store.pending()` has one `SavedPost` per item with `when == item.when`, the runner's subject and every draft.
  - `test_arun_does_not_wait`: the run finishes with no sleeping and a clock that never advances.
  - `test_image_is_saved_when_enabled`: `[llm] image` on and `try_make_image` monkeypatched → `saved.has_image` and `alt` set; image failing → saved without image, still `ok`.
  - `test_dry_run_saves_nothing_and_validates`: store empty, `results` filled by a dry `publish_drafts`.
  - `test_failing_runner_is_reported_and_the_rest_saved`: first item raises `ValidationError` → `error` set, second item saved.
  - `test_after_save_failure_is_a_warning`: `after_save` raises `ConfigError` → post still saved, `warning` set, later `/arxiv` items skipped as today.
  - `test_plan_unchanged`: the existing `plan` tests (days validation, past hours dropped, prerequisites) kept as they are.

- [ ] **Step 2: Run** `uv run pytest tests/pipelines/test_scheduler.py -q`. Expected: FAIL.

- [ ] **Step 3: Implement.** In `_runner`, each default runner returns `Prepared` from the pipeline's `prepare` (no publishing); for `/arxiv` and `/github` set `after_save` to `lambda: service.blacklist.add(run.article)` / `add(run.repo)`, so a saved paper or repository is not picked again. `arun`: per item, runner, then image via `try_make_image` when `settings.create_image` and not a dry run, then `store.add(item.when, prepared.subject, prepared.drafts, image=..., alt=...)`, then `after_save`. Update the module docstring (nothing waits; the saved posts are published by `run_scheduler`).

- [ ] **Step 4: Update `_scheduler_command`.** Confirmation text becomes `Draft and save these N posts for run_scheduler to publish?`; remove the waiting/ticking spinner callbacks; `on_result` prints the subject, `saved <when>`, the image yes/no, and a final line `N posts saved; start run_scheduler to publish them`. Update the `/scheduler` line in `CHAT_COMMANDS`, the `scheduler` command help and `_scheduler_args` docstring accordingly. Adapt the CLI and chat tests that expect waiting/publishing so they assert saving.

- [ ] **Step 5: Run** `uv run pytest tests/pipelines/test_scheduler.py tests/test_cli_scheduler_input.py tests/test_cli.py tests/test_chat_e2e.py -q`. Expected: PASS.

- [ ] **Step 6: Commit** `git add -A src tests && git commit -m "feat: scheduler saves posts to disk instead of waiting"`

---

### Task 5: `/schedule HH:MM` and "Schedule? [HH:MM]" save to disk

**Files:**
- Modify: `src/mediaguru/cli.py` (`_wait_until`, `_wait_for_slot`, `_confirm_or_schedule`, `_publish_drafts`, `_confirmer`, the four pipeline commands near lines 553-740, the `/schedule` branch near line 935, `CHAT_COMMANDS` text for `/schedule`)
- Test: `tests/test_cli.py`, `tests/test_chat_e2e.py`

**Interfaces:**
- Consumes: `ScheduledStore.add`.
- Produces: `_save_for_later(mg: MediaGuru, drafts: Sequence[Draft], when: datetime, *, subject: str, image: PostImage | None) -> SavedPost` (prints `saved for <when>: <subject>`; the CLI's one place that writes the store). `_confirm_or_schedule` returns `Literal["now", "saved", "no"]`-equivalent (any clear type); only `"now"` publishes. `_confirmer(*, yes: bool, mg, subject: str, image: PostImage | None)` saves `run.drafts` when the user answers an HH:MM.
- `_wait_until`, `_wait_for_slot` are deleted (no remaining caller).

- [ ] **Step 1: Write the failing tests:**
  - `test_schedule_command_saves_and_sends_nothing`: in chat, `/write topic` then `/schedule 14:30` → `store.pending()` holds the drafts with `when` the next 14:30, subject `topic`, no `apost` call, no waiting.
  - `test_schedule_with_filter_saves_only_the_selection`: `/schedule x en 14:30` saves only the X English draft.
  - `test_publish_prompt_hhmm_answer_saves`: answer `n` then `09:00` at `_confirm_or_schedule` → saved, nothing sent; a non-time answer saves nothing.
  - `test_pipeline_confirm_hhmm_saves_with_image`: `/common_topic` with an image and the answer `09:00` → the saved post `has_image`.
  - `test_schedule_invalid_time_still_prints_usage`: existing behaviour kept.

- [ ] **Step 2: Run** `uv run pytest tests/test_cli.py tests/test_chat_e2e.py -q -k schedule`. Expected: FAIL.

- [ ] **Step 3: Implement.** `/write`'s subject: remember the argument of the last `/write` in the chat loop; when there is none, use the first 80 characters of the first draft. Pipeline commands pass their own subject (topic, article title, document title or link, repository name) to `_confirmer`. Update the `/schedule` text in `CHAT_COMMANDS` (`save the drafts to publish at HH:MM; run_scheduler sends them`).

- [ ] **Step 4: Run** `uv run pytest tests/test_cli.py tests/test_chat_e2e.py -q`. Expected: PASS.

- [ ] **Step 5: Commit** `git add -A src tests && git commit -m "feat: /schedule and the HH:MM answer save posts to disk"`

---

### Task 6: Docs and full gate

**Files:**
- Modify: every doc that describes scheduling or the CLI: `README.md` (commands, scheduler section, the `schedule` vs `scheduler` explanation), `docs/llms.md`, `docs/architecture.md`, `docs/development.md`, `llms.txt`, `llms-full.txt`, `config.example.toml` (the `scheduler` comment), and `AGENTS.md` / `docs/api-reference.md` only where they mention the scheduler.
- Test: `tests/test_docs.py` (drift checks between `llms.txt`, `llms-full.txt`, the code and the templates; read it first and extend it so both new commands are checked).

- [ ] **Step 1:** Find every mention: `grep -rniE "scheduler|/schedule|schedule\b" README.md AGENTS.md docs/*.md llms.txt llms-full.txt config.example.toml`. In each, say that scheduling only saves to `<data_dir>/scheduled/` (all text versions, subject, image), that `scheduled_list` lists the saved posts and `run_scheduler` (`--once`) publishes the due ones every 10 minutes, and that nothing waits any more. `docs/llms.md`: add a row for `scheduled_posts.py` + `pipelines/scheduled_runner.py`, reword the daily-scheduler row and the Invariants line (`the scheduler drafts and saves; run_scheduler publishes, unattended`). `llms-full.txt` gets the full command reference (options, exit codes, on-disk layout).
- [ ] **Step 2:** Extend `tests/test_docs.py`: `scheduled_list` and `run_scheduler` appear in `llms.txt`, `llms-full.txt` and `README.md`; the commands are registered in the CLI.
- [ ] **Step 3:** Run `uv run ruff format . && uv run ruff check . --fix && uv run pyrefly check && uv run pytest -x`. Expected: all green, coverage at or above 90.
- [ ] **Step 4: Commit** `git add -A && git commit -m "docs: scheduled posts on disk"`

---

## Self-Review

- **Coverage:** save-only scheduling (Tasks 4, 5); stored text versions, subject, image (Task 1); `scheduled_list` columns and order (Task 3); `run_scheduler` 10-minute loop and "earlier than now" rule (Tasks 2, 3).
- **Types:** `SavedPost` and `ScheduledStore` are defined in Task 1 and used with the same names in Tasks 2 to 5; `Prepared` and `Runner` in Task 4 only; `PostImage` stays in `publishing.py`, and the store takes `Path` plus `alt` so `scheduled_posts.py` never imports `pipelines`.
- **Decisions the implementer must not reopen:** a saved paper or repository goes to the blacklist when saved, not when published; failed or partial posts are never retried; the old text queue is untouched.
- **Known cost:** `/scheduler 7` now makes all its LLM and image calls at once, not spread over the week.
