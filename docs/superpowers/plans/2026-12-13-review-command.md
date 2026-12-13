# `mediaguru review` Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A `mediaguru review [ID ...] [--dry]` command that re-checks the texts of the posts waiting in `<data_dir>/scheduled/` against the current prompts and rewrites the ones that do not comply, never touching images.

**Architecture:** `DraftSession` (drafting.py) gains two public methods, `remeasure` (deterministic re-check: limits, link placement, thread shape) and `areview` (one LLM judge/fixer call: `NO ISSUES` or the corrected blocks). A new `pipelines/review.py` runs them per post on a *view* of the settings narrowed to that post's own platforms/languages, and persists a fix through a new race-safe `ScheduledStore.replace_drafts` (claim, verify, back up, release). `cli.py` adds the command, table and `--json`.

**Tech Stack:** Python 3.12+, typer/rich, pytest (offline, fake chat), ruff, pyrefly. `pyllmrouter` stays a lazy import.

**Spec:** `docs/superpowers/specs/2026-12-13-review-command-design.md`

## Global Constraints

- Core imports must not require `pyllmrouter`; the chat is only created through `default_chat` / the injected `chat_factory`.
- Never change a post's `when`, `subject`, `image`, `alt`, `created`, `sent`; never regenerate images; never publish.
- A fix that fails to parse, errors, or leaves any draft with `problems` is discarded: the original text stays (result `unchanged`).
- One failing post never stops the batch (log + sentinel, AGENTS.md section 4); results must not depend on order.
- Replaced file is kept as `scheduled/<id>.bak` (not matched by the `*.json` pending glob).
- Default tests offline; coverage gate 90%; Google-style docstrings (`D`, `DOC`), lazy `%` logging, no removal of existing `noqa`.
- CI fix order after each task: `uv run ruff format .` -> `uv run ruff check . --fix` -> `uv run pyrefly check` -> `uv run pytest -x`.

## Review Focus

1. A post the runner partly published between our `pending()` read and our claim (stale drafts would resurrect already-published drafts: double post): `replace_drafts` must detect it and refuse.
2. A saved post holding only some platforms/languages (retry leftovers, or settings changed since): the review must use the post's own slots, never add or drop a platform or language.
3. A saved X thread (`parts` set): stays a thread, each tweet re-validated; not collapsed to one post.
4. Fix is longer than the limit while the original fit (or limit shrank and fix still too long): original kept, status `unchanged`.
5. Model returns garbage / the LLM is unavailable: status `error`, other posts still reviewed, exit code non-zero.

---

### Task 1: `DraftSession.remeasure` and `DraftSession.areview`

**Files:**
- Modify: `src/mediaguru/drafting.py` (new methods on `DraftSession`, after `adraft`; new module constant `REVIEW_INSTRUCTION`)
- Test: `tests/test_review_drafting.py` (create)

**Interfaces:**
- Consumes: `Draft`, `NO_ISSUES`, `_marker`, `_say`, `_fit`, `_draft`, `_reminder`, `place_links`, `split_tweets`, `THREAD_SEPARATOR` (all in drafting.py); tests use `FakeChat`, `Router` from `tests.pipelines.test_arxiv`.
- Produces:
  - `DraftSession.remeasure(self, drafts: Sequence[Draft]) -> list[Draft]` — rebuilds each draft with current limits, link placement and validation; sets `self._thread` from `any(d.thread for d in drafts)`; keeps order; no LLM.
  - `async DraftSession.areview(self, drafts: Sequence[Draft]) -> list[Draft]` — `remeasure`, then one chat turn; returns the remeasured drafts when the reply is `NO ISSUES`, otherwise the parsed corrected drafts only if **every** one is `ok`, else the remeasured drafts. Raises `ValidationError` (unparseable reply) / `ConfigError` (LLM down) like `adraft`.

- [ ] **Step 1: Write the failing tests** in `tests/test_review_drafting.py`. Build `Settings(env={}, data_dir=tmp_path, platforms=("linkedin","x"), languages=())`, a `Draft` helper, and `DraftSession(settings, Router(FakeChat(...)))`:
  - `test_remeasure_moves_link_to_end`: draft text `"see https://a.io now #t"` -> `remeasure` returns text with the link on its own line before `#t`; `length` recomputed; `problems == ()`.
  - `test_remeasure_flags_over_limit`: linkedin draft of 3001 chars -> `problems` non-empty.
  - `test_remeasure_keeps_thread`: x draft with `parts=("a","b")`, text `"a\n---\nb"` -> result still `thread`, `parts == ("a","b")`.
  - `test_areview_no_issues_returns_remeasured`: reply `"NO ISSUES"` -> same texts; exactly one prompt sent.
  - `test_areview_returns_fixed_blocks`: reply `"===LINKEDIN===\nfixed li\n===X===\nfixed x\n"` -> texts `fixed li` / `fixed x`.
  - `test_areview_prompt_lists_posts_and_problems`: `FakeChat.prompts[0]` contains `===LINKEDIN===`, the draft text, and the `problems` text of an over-limit draft.
  - `test_areview_discards_fix_that_does_not_fit`: reply puts a 3001-char linkedin post (and the shorten retry reply does the same) -> returns the originals (remeasured).
  - `test_areview_garbage_raises_validation_error`: reply `"nope"` -> `pytest.raises(ValidationError)`.
- [ ] **Step 2: Run** `uv run pytest tests/test_review_drafting.py -v` — Expected: FAIL (`AttributeError: remeasure`).
- [ ] **Step 3: Implement `remeasure`** — convert drafts to `(platform, language, text)` tuples and reuse `self._draft(...)` (it already handles links, thread splitting and validation). Set `self._thread = any(d.thread for d in drafts)` first.
- [ ] **Step 4: Implement `areview`** — `REVIEW_INSTRUCTION` (module constant) states: check each post against the system instructions (style per platform, limits, language/localization, link at the end before hashtags, emoji and hashtag rules); reply exactly `NO ISSUES` if all comply, otherwise reply with ALL posts, changing only what does not comply, keeping facts, language and meaning. The prompt is `REVIEW_INSTRUCTION`, then one `_marker(platform, language)` + `d.text` block per draft (thread: `d.text` already holds the `---` form; add `self._reminder()` so the thread rules are restated), then a line `Known problems: ...` only when some draft has `problems`. Reply `NO ISSUES` check mirrors `_review` (`critique.upper().rstrip(".! ") == NO_ISSUES`). Otherwise `fixed = await self._fit(chat, reply)`; return `fixed` only if `all(d.ok for d in fixed)`, else the remeasured drafts. `chat = self._ask()` (system prompt = `build_system`). `self.image_prompt` must be left as it was (restore it after `_fit`).
- [ ] **Step 5: Run** `uv run pytest tests/test_review_drafting.py -v` — Expected: PASS.
- [ ] **Step 6: Commit**

```bash
git add src/mediaguru/drafting.py tests/test_review_drafting.py
git commit -m "feat: DraftSession.remeasure and areview"
```

---

### Task 2: `ScheduledStore.replace_drafts` (race-safe, with backup)

**Files:**
- Modify: `src/mediaguru/scheduled_posts.py` (new method on `ScheduledStore`, after `release`)
- Test: `tests/test_scheduled_posts.py` (append)

**Interfaces:**
- Consumes: `ScheduledStore.claim/_load/_path/release`, `SavedPost`, `Draft`.
- Produces: `ScheduledStore.replace_drafts(self, post: SavedPost, drafts: Sequence[Draft]) -> bool` — `True` when the post's drafts were replaced; `False` when it could not be (claimed by another runner, or its file no longer holds `post.drafts`). On `True` the previous file content is in `<id>.bak`. Raises `ValidationError` for an empty `drafts` or an escaping id (like `release`).

- [ ] **Step 1: Write the failing tests** (reuse that file's existing helpers/fixtures to add a post with `store.add(...)`):
  - `test_replace_drafts_rewrites_and_backs_up`: after `replace_drafts(post, new)` returns `True`, `pending()[0].drafts == tuple(new)`, `<id>.bak` exists and parses to the old drafts, no `.running` left, `when/subject/image/alt/created` unchanged.
  - `test_replace_drafts_false_when_claimed`: `store.claim(post)` first -> returns `False`, no `.bak`.
  - `test_replace_drafts_false_when_file_changed_since_read`: read `post`, then `store.claim(post)` + `store.release(post, remaining_subset, [])` (runner partly published) -> `replace_drafts(post, new)` returns `False`, file still holds `remaining_subset`, no `.running` left (claim undone), no `.bak`.
  - `test_replace_drafts_empty_raises`: `pytest.raises(ValidationError)`.
- [ ] **Step 2: Run** `uv run pytest tests/test_scheduled_posts.py -k replace_drafts -v` — Expected: FAIL.
- [ ] **Step 3: Implement** — empty check first; `claim(post)` -> `False` if lost; then load the claimed `.running` file with `_load` and compare its `drafts` with `post.drafts`; on mismatch or load error rename `.running` back to `.json` and return `False`; otherwise copy `.running` to `<id>.bak` (`shutil.copyfile`), `release(post, drafts, [])`, return `True`. Any `OSError` after the claim must rename the `.running` back to `.json` before re-raising.
- [ ] **Step 4: Run** the same command — Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add src/mediaguru/scheduled_posts.py tests/test_scheduled_posts.py
git commit -m "feat: ScheduledStore.replace_drafts"
```

---

### Task 3: `pipelines/review.py`

**Files:**
- Create: `src/mediaguru/pipelines/review.py`
- Test: `tests/pipelines/test_review.py` (create)

**Interfaces:**
- Consumes: Task 1 `DraftSession.areview`, Task 2 `ScheduledStore.replace_drafts`, `ScheduledStore.pending()`, `Settings` (frozen dataclass; `dataclasses.replace`), `ChatLike`, `default_chat`.
- Produces:

```python
@dataclass(frozen=True, slots=True)
class ReviewResult:
    post: SavedPost
    status: Literal["ok", "fixed", "unchanged", "error"]
    drafts: tuple[Draft, ...]      # what the post holds after the review (new drafts when fixed and applied or dry)
    changes: tuple[str, ...]       # "platform" or "platform/lang" of every draft whose text changed
    applied: bool                  # True only when the file was rewritten
    detail: str | None = None      # error text, or why a fix was discarded

def post_view(settings: Settings, drafts: Sequence[Draft]) -> Settings: ...
async def review_post(settings: Settings, store: ScheduledStore, post: SavedPost, *, dry: bool = False,
                      chat_factory: Callable[[Settings], ChatLike] | None = None) -> ReviewResult: ...
async def review_all(settings: Settings, store: ScheduledStore, ids: Sequence[str] = (), *, dry: bool = False,
                     chat_factory: Callable[[Settings], ChatLike] | None = None) -> list[ReviewResult]: ...
```

`post_view`: `dataclasses.replace(settings, platforms=<LinkedIn, X order, only those present in drafts>, languages=<distinct draft languages in order, none if all None>, create_image=False)`.
`review_post` never raises (except `KeyboardInterrupt`/cancellation): `status` rules — `error` when `areview` raised or the store raised; `ok` when the reviewed drafts equal `post.drafts`; `fixed` when they differ and (dry, or `replace_drafts` returned `True`); `unchanged` with `detail` when they differ but `replace_drafts` returned `False` ("changed or claimed meanwhile") or when the model's fix was discarded (reviewed drafts still have `problems`: detail "fix does not fit the limits"). `review_all` returns one result per pending post, `pending()` order; with `ids`, only those, raising `ValidationError("no scheduled post with id X")` for an unknown id before any LLM call.

- [ ] **Step 1: Write the failing tests** (`StubMG` not needed; use `ScheduledStore(tmp_path)` and `Router(FakeChat(...))`; a fresh `FakeChat` per post):
  - `test_post_view_keeps_only_post_slots`: drafts only x/en + x/pt -> `platforms == ("x",)`, `languages == ("en","pt")`, `create_image is False`.
  - `test_ok_when_no_issues`: reply `NO ISSUES` -> status `ok`, `applied False`, file untouched.
  - `test_fixed_is_written`: reply with corrected blocks -> status `fixed`, `applied True`, `changes == ("linkedin",)`, `pending()` shows new text, `.bak` exists, image path and `when` unchanged.
  - `test_dry_does_not_write`: same reply with `dry=True` -> `fixed`, `applied False`, file and `.bak` untouched.
  - `test_link_only_fix_needs_no_model_change`: post text with link mid-sentence, reply `NO ISSUES` -> status `fixed` (deterministic `remeasure` change), link now at the end.
  - `test_thread_stays_thread`: saved thread, fixed reply with `---` separators -> saved draft has `parts`.
  - `test_unfittable_fix_keeps_original`: reply too long for LinkedIn (twice) -> `unchanged`, original text on disk.
  - `test_llm_down_is_error_and_batch_continues`: first post's chat raises `ConfigError` (a `FakeChat` subclass whose `achat` raises), second post fixed -> results `["error", "fixed"]`.
  - `test_unknown_id_raises_before_any_llm_call`: `Router()` empty, `ids=("nope",)` -> `ValidationError`.
  - `test_ids_filter_reviews_only_those`.
  - `test_runner_race_is_unchanged`: monkeypatch/stub `store.replace_drafts` to return `False` -> `unchanged` with `detail`.
- [ ] **Step 2: Run** `uv run pytest tests/pipelines/test_review.py -v` — Expected: FAIL (module missing).
- [ ] **Step 3: Implement the module** per the Interfaces block. `review_post`: `session = DraftSession(post_view(settings, post.drafts), chat_factory)`; `new = await session.areview(post.drafts)`; compare `tuple(new)` with `post.drafts`; `changes` from drafts whose `text` differs (same index; slots are identical). Catch `(MediaGuruError, OSError)` -> `error` with `str(exc)`; a final `except Exception` (`# noqa: BLE001`, `logger.exception`) -> `error` with `f"{type(exc).__name__}: {exc}"`. `replace_drafts` is sync: call it directly.
- [ ] **Step 4: Run** the same command — Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add src/mediaguru/pipelines/review.py tests/pipelines/test_review.py
git commit -m "feat: review pipeline for scheduled posts"
```

---

### Task 4: CLI command, output, docs

**Files:**
- Modify: `src/mediaguru/cli.py` (new `review` command after `run_scheduler`, plus `_review_table`; extend the two help strings that mention `scheduled_list`/`run_scheduler` near lines 78 and 86)
- Modify: `docs/llms.md` (the scheduled-posts row of "Where to change what" and the module list)
- Test: `tests/test_cli_review.py` (create; `CliRunner` as in `tests/pipelines/test_hardening.py`)

**Interfaces:**
- Consumes: Task 3 `review_all`, `ReviewResult`; CLI helpers `_guard`, `_settings`, `_scheduled_store`, `_json`, `_emit`, `_exit_for`, `out`.
- Produces: command `review` with signature `review(ctx: typer.Context, ids: Annotated[list[str] | None, typer.Argument(help="Post ids (see scheduled_list); default: all.")] = None, *, dry: Annotated[bool, typer.Option("--dry", help="Report only: write nothing.")] = False) -> None`. Table title `Reviewed posts`, columns `When`, `Subject`, `Result` (`ok` / `fixed` / `would fix` / `unchanged` / `error`, coloured green/cyan/cyan/yellow/red), `Changes` (changes joined by `, `, or `detail`); caption `N reviewed · N fixed · N unchanged · N errors`. `--json`: list of `{"id","when","subject","status","applied","changes","detail"}`. Exit 1 when any status is `error`. Empty queue prints `no scheduled posts`. The LLM chat factory is the default (`default_chat`); tests monkeypatch `mediaguru.pipelines.review.default_chat`-equivalent seam (the `chat_factory` default resolves through `mediaguru.drafting.default_chat`, so patch that name).

- [ ] **Step 1: Write the failing tests** (config via `--config`/`MEDIAGURU_HOME` pointing at `tmp_path` as the existing CLI tests do; saved posts via `ScheduledStore(...).add`; patch `mediaguru.drafting.default_chat` with a `Router`):
  - `test_review_no_posts` -> exit 0, output contains `no scheduled posts`.
  - `test_review_fixes_and_reports`: one post, fixing reply -> exit 0, `fixed` in output, file rewritten.
  - `test_review_dry_writes_nothing`: output contains `would fix`; file unchanged.
  - `test_review_json`: `--json review --dry` -> parsed list with keys above.
  - `test_review_error_exit_code`: chat raises `ConfigError` -> exit 1, `error` in output.
  - `test_review_unknown_id_exit_2`: exit code 2, `error:` line.
- [ ] **Step 2: Run** `uv run pytest tests/test_cli_review.py -v` — Expected: FAIL (no such command).
- [ ] **Step 3: Implement** the command: lazy-import `review_all` (`# noqa: PLC0415`), `asyncio.run(review_all(settings, store, tuple(ids or ()), dry=dry))`, then JSON or table, then `_exit_for(all(r.status != "error" for r in results))`. `--dry` labels `fixed` results as `would fix` in the table only (JSON keeps `fixed` with `applied: false`).
- [ ] **Step 4: Update `docs/llms.md`**: add to the scheduled-posts row `mediaguru review [ID ...] [--dry]` (checks saved texts against the current prompts, fixes in place, original kept as `scheduled/<id>.bak`) with files `pipelines/review.py`, `ScheduledStore.replace_drafts`, `DraftSession.areview`, `review` in `cli.py`.
- [ ] **Step 5: Run the full CI order**: `uv run ruff format .` -> `uv run ruff check . --fix` -> `uv run pyrefly check` -> `uv run pytest -x`. Expected: all green, coverage >= 90%.
- [ ] **Step 6: Commit**

```bash
git add src/mediaguru/cli.py docs/llms.md tests/test_cli_review.py
git commit -m "feat: review CLI command"
```
