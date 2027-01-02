# llms.md - map of mediaguru for agents

Single source of orientation. Keep it short and current; update it whenever a module or public API changes.

## What it is

Async-first Python package publishing text, images and video to **X** and **LinkedIn**. Surfaces: SDK, CLI
(`mediaguru`), optional REST API (FastAPI) and MCP server (FastMCP), both served by waitress.

Docs: [architecture](architecture.md) (why/how) - [development](development.md) (workflow, tests) -
[api-reference](api-reference.md) (verified remote API facts: **read before changing request shapes**).

## Public API (everything importable from `mediaguru`)

```python
from mediaguru import MediaGuru, Post, Media, PostResult, Report, Settings

mg = MediaGuru()                                        # Settings.load(): config.toml + env
report = mg.post("Hello", media="chart.png", alt="Q3 chart", to=["x", "linkedin"])   # sync
report = await mg.apost(Post(text="Hi"), dry_run=True)  # async; Report.ok / .any_ok / report["x"].url
mg.delete("x", "1234567890"); mg.status()

from mediaguru.drafting import draft          # needs mediaguru[llm]; drafts only, never publishes
from mediaguru.images import generate_image   # needs mediaguru[llm]; saves a file: .path/.provider/.model
picture = generate_image(mg.settings, "a lighthouse at dawn, flat illustration")
posts = draft(mg.settings, "create a post about market risk management")   # list[Draft]: platform, language, text, length, limit
```

Exceptions (`mediaguru.errors`): `ConfigError`, `AuthError`, `ValidationError` are raised before any I/O;
remote failures come back as `PostResult(ok=False, error=...)`.

## Where to change what

| To change... | Edit |
|---|---|
| a request/response shape of X or LinkedIn | `platforms/x.py` / `platforms/linkedin.py` (+ update `api-reference.md`) |
| limits / validation | `Platform.validate` of that platform |
| retry / error redaction | `http.py` |
| OAuth callback server, PKCE helpers | `oauth.py` |
| Markdown → text conversion, thread splitting | `markup.py` |
| `init` / `doctor` / `--version` / `status` extras | `wizard.py` + `files.py` (init), `diagnose.py` (doctor, `llm_info`), `_version.py` |
| fit step: over-limit posts are shortened with the LLM, never truncated: `fit_text` / `fit_drafts` (+ `_sync` wrappers; 3 attempts, links and thread size verified: the same links, scheme-less ones as X sees them included (`platforms.x.x_links`; a case change in a bare domain also counts as a change; a bare domain with a TLD outside `_TLDS` is not seen as a link), and no new `@mention`: mentions may be dropped but never added, full-width `＠` included (NFKC, and no more `@`/`＠` characters than the original); the post is given to the model as data between `<post>` markers; a draft that cannot be fitted stays as it was and fails as before). Automatic hooks: drafting (`DraftSession.adraft`), publishing (`publish_drafts`; `run_scheduler` fits first (`_fit`; an interrupted fit puts the post back to pending untouched) and keeps the fitted text when the pre-flight or a send fails, so a retry makes no new LLM call, logs a warning for each shortened post, and records in `done/<id>.json` the text that was sent as `drafts` and the saved one as `fitted_from` (only when something was shortened); chat `/post` never fits: it refuses a draft that still has problems), saving (`_save_for_later`, with a stderr note when a fit fails) and `review`; a post that stays hopeless is retried every `run_scheduler` round, at up to 3 LLM attempts each. Typed text only with `mediaguru post TEXT --fit` (per platform: only a platform whose text is over its own limit is shortened, the others keep the original, so platforms may send different texts; no link is moved; `x: 312 -> 278/280` per fitted platform on stderr, `--json` stdout stays pure; if it cannot be shortened the validation error stays, exit 2, nothing sent; without `--fit` that error adds `pass --fit to shorten it with the LLM`) | `fitting.py` (`fit_text`, `fit_drafts`, `is_over`, `FitResult`), `post` / `_fit_texts` / `_group_texts` in `cli.py` |
| the post queue (`mediaguru schedule add\|list\|cancel\|run`: one-off future posts) | `scheduler.py` |
| the daily scheduler (`/scheduler [dry] DAYS` in chat, `mediaguru scheduler DAYS [--input|-i FILE]`, a JSON file in the `scheduler` format used instead of the setting): drafts the `scheduler` entries now and only SAVES them, nothing waits | `pipelines/scheduler.py` (`SchedulerPost`, `Prepared` runners), `_scheduler_command` / `_scheduler_args` / `_read_schedule` in `cli.py`, `ScheduleEntry` / `parse_schedule` / `SCHEDULER_COMMANDS` in `config.py` |
| scheduled posts on disk (`<data_dir>/scheduled/`: `<id>.json`, `<id>.running`, `done/`, `images/`) and the publisher (`mediaguru scheduled_list [--json]`; `mediaguru run_scheduler [--once]` checks every 10 minutes and publishes the oldest due post only, moving the other due ones to the next `scheduler` hours (without hours they wait, one per round), never re-publishes a claimed post; both warn about a `.running` left for over an hour; `mediaguru review [ID ...] [--dry]` checks the saved texts against the current prompts and fixes them in place (a saved text over its limit is first shortened with the LLM via `fitting.fit_drafts`, which counts as a fix, and `_save_for_later` does the same before saving; a fix that changes a link, turns a single X post into a thread or does not fit is refused; only a text change is written), every original kept as `scheduled/<id>.bak-<timestamp>` (never overwritten), progress for each post is printed to stderr as it is reviewed (`[i/n] status  subject`, plus a spinner on a terminal; `--json` stdout stays pure JSON), `--json` items carry `drafts` (reviewed) and `previous` (saved), exit 1 when a post errors, Ctrl+C prints `stopped` and exits 130; a fixed post that is already due may still go out with its old text if a `run_scheduler` round loaded it before the rewrite (row detail `due now: ...`); cancel a post by deleting `scheduled/<id>.json`, id from `mediaguru --json scheduled_list`; a saved post stays queued across restarts; the id is always the file name, the image a bare name in `images/`) | `scheduled_posts.py` (`ScheduledStore`, `SavedPost`), `pipelines/scheduled_runner.py` (`run_due`, `run_forever`), `pipelines/review.py` (`review_all` with `on_start` / `on_result`, `ReviewResult`), `ScheduledStore.replace_drafts`, `ScheduledStore.reschedule`, `DraftSession.areview`, `scheduled_list` / `run_scheduler` / `review` / `_save_for_later` / `_confirm_or_schedule` in `cli.py` |
| `mediaguru auto_response [--source mentions\|timeline] [--dry] [--once] [--max-depth N] [--since-id ID]` (answers the comments on the account's X posts, UNATTENDED and PUBLIC, one reply at a time: 60 s + 0-30 s between replies, 10 min when the queue is empty; sources `mentions` (default; `since_id` cursor) or `timeline` (`reply_count` growth + conversation search); files under `<data_dir>`: `x_mentions_cursor.json` (cursor), `x_users.json` (author cache, 30 days, only read when `min_followers > 0`), `auto_response/state.json` (queue, outcomes, replies per thread, cached posts, our id); every write atomic and fsynced; ONE process per data dir (OS lock on `auto_response/.lock`, a second one exits 2; `--dry` takes none); `preflight()` checks the LLM and the X token before the loop (exit 2); a reply with a link (any domain-shaped token), an `@` or the humanizer report format is retried once, then skipped; conversation = everything under one of your posts, across all commenters; `--since-id` needs a real post id and the mentions source; `--dry` prints each reply and writes nothing, sends nothing, never waits; depth limit = most replies we send in one conversation (default 3, then the thread is skipped); cost guards: cursor (an empty poll costs $0), no `expansions` (no author object billed), no link in a reply (a URL post costs $0.200); only comments that @mention us are answered (2026-02-23 reply rule); a reply never has a link or any `@mention`, is shortened to the X limit by the LLM with `fit_text` (never truncated); a comment left `sending` by a crash becomes `failed` and is never re-sent; transient errors before the POST retry up to 3 cycles, a truncated mentions poll up to 3 polls and an incomplete timeline search up to 3 polls before they give up; the humanizer prompt is the vendored constant `HUMANIZER_PROMPT`, no setting) | `pipelines/auto_response.py` (`run_cycle`, `run_forever`, `preflight`, `Options`, `Outcome`), `pipelines/auto_sources.py` (`MentionsSource`, `TimelineSource`, `eligible`, `Fetched`), `pipelines/auto_reply.py` (`build_system`, `build_thread`, `compose_reply`, `ReplyRejected`, `printable`), `pipelines/auto_state.py` (`AutoState`, `CursorStore`, `UserCache`, `write_json_atomic`, `InstanceLock`, `hold_instance_lock`, `snowflake_at`), `humanizer_prompt.py` (`HUMANIZER_PROMPT`), read side of X in `platforms/x_read.py` (`XPost`, `XUser`, `XPage`, parsers, UNVERIFIED field names) and the read methods of `XPlatform` in `platforms/x.py` (`mentions`, `user_posts`, `search_conversation`, `get_posts`, `user_by_id`), `MediaGuru.acall` in `client.py`, `auto_response` in `cli.py`, `AutoResponseConfig` / `[auto_response]` in `config.py` |
| image generation (`--generate-image`, `/image`, `generate_image`) | `images.py` |
| common-topic pipeline (`/common_topic [dry] [trend]` in chat; `trend` web-searches what is trending on the topic first; the scheduler runs it without `trend`) and the shared `publish_drafts` (first shortens over-limit drafts with the LLM via `fitting.fit_drafts`, and returns the fitted drafts; `DraftSession.adraft` does the same at its end) / `ensure_link` / `strip_links` | `pipelines/common_topic.py`, `pipelines/publishing.py` (`common_topics` in `config.py`) |
| arXiv pipeline (`/arxiv` in chat or the scheduler: search, select, PDF, summary, posts, blacklist) | `pipelines/arxiv.py` (`[arxiv]` keys in `config.py`) |
| GitHub pipeline (`/github URI`, `/github trend [SUBJECT;...]`: README summary + link + 2-4 hashtags; trend skips and then blacklists posted repositories) | `pipelines/github.py` (blacklist `github_blacklist.json`) |
| link-resume pipeline (`/resume URI` in chat: read a page, PDF, Drive file or X post, summary, posts with the original link exactly once) | `pipelines/link_resume.py` |
| reading the web for the pipelines (size-capped fetch, Drive links, PDF and HTML text) | `pipelines/web.py` |
| LLM drafting (prompts, languages, limits, proofreader, translation reviewer, link placement, `chat` backend) | `drafting.py` (`[llm]` keys in `config.py`) |
| CLI commands and chat commands (`CHAT_COMMANDS`, `/write`, `/schedule [x\|linkedin] [lang ...] HH:MM` = save the drafts for the next HH:MM (`run_scheduler` publishes them), `/scheduler`, ...); free text is a plain `TalkSession` (`drafting.py`), only `/write` drafts | `cli.py` |
| REST / MCP endpoints, serving, the `serve app` web chat (`webchat.py`, `webpage.py`) | `server/` |
| settings keys | `config.py` + `config.example.toml` |
| licensing (code Apache-2.0, the rest CC-BY-4.0, vendored `humanizer_prompt.py` MIT) | `REUSE.toml` (file → licence), `LICENSES/`, `LICENSE-APACHE`, `LICENSE-CC-BY`, `NOTICE`, `license` in `pyproject.toml`, `scripts/check_licenses.py` (allow-list) |

## Knowledge graph (graphify)

A graph of `src/` is built into `graphify-out/` (git-ignored; rebuild any time). Query it **before** searching raw
files for "where is / what calls / how does" questions:

```bash
graphify query "how does a post reach X?"   # broad: scoped subgraph across files
graphify def MediaGuru                      # where a symbol is defined (file:line)
graphify callers _publish_one --depth 2    # who reaches it
graphify callees apost                      # what it calls
graphify chain apost XPlatform.publish      # call path between two symbols
graphify importers mediaguru.http           # files importing a module
graphify tests escape_commentary            # tests exercising a symbol
graphify outline src/mediaguru/client.py    # a file's symbols with line numbers
```

Artifacts: `graphify-out/GRAPH_REPORT.md` (god nodes, communities, import cycles), `graph.html` (interactive),
`graph.json` (raw). Core hubs today: `MediaGuru`, `Token`, `Settings`, `LinkedInPlatform`, `PostResult`.

* Build/refresh: `/graphify src` (full) or `/graphify src --update` / `graphify update src` (incremental).
  Always scope to `src/` (or another explicit code folder): **never point graphify at the repo root, because it would
  scan the private `notes/` folder.**
* After structural changes (new, moved or renamed modules or public functions) refresh the graph and update the
  maps in this file. Read source only to change or debug it, or when the graph is stale or lacks the detail.

## Invariants

* Platforms are stateless; no module-level mutable state.
* Secrets only from env (`X_CLIENT_ID`, `X_CLIENT_SECRET`, `LINKEDIN_CLIENT_ID`, `LINKEDIN_CLIENT_SECRET`);
  tokens only in `<data_dir>/tokens.json`; neither is ever logged or returned remotely.
* Redirect URI = `<public_url>/<platform>/auth` (default `http://127.0.0.1:8083/...`).
* Core imports must not require `fastapi`/`fastmcp`/`waitress`/`pyllmrouter`.
* LinkedIn 3000 / X (tier) limits are always part of the drafting system prompt (and of the translation reviewer's, whatever `translator_prompt` says) and re-checked with `Platform.validate`; text is never truncated.
* Default tests are offline; live tests are `@pytest.mark.live`.
* Pipelines publish after a confirmation (`--yes` skips it); answering an HH:MM to it saves the posts instead. The scheduler drafts and saves, never publishes and never waits; `run_scheduler` publishes, unattended and without asking again (the save was the confirmation); a claimed post is never published twice; a post leaves the waiting list only once every draft is confirmed published, so one that failed on a platform (say X) stays saved with just the failed drafts and is retried every round, while a post whose outcome is unknown (a crash or Ctrl+C mid-send) is not retried and is recorded in `done/<id>.json` with its error. One scheduled post goes out per round: a post of which nothing was published lets the next due one go in its place; once one is (or may be) public the round ends and the other due posts move to the next `scheduler` hours.
* `auto_response` replies publicly and unattended: it answers only comments that @mention the account, never sends a link or an `@mention`, never replies twice (`sending` is saved before the POST, and nothing is posted when that save fails; one process per data dir through an OS lock), and `--dry` writes and sends nothing.
* Chat free text is only a conversation (`TalkSession`); drafting starts with `/write SUBJECT` and a pipeline only with its own command (`/common_topic`, `/arxiv`, `/resume`, `/scheduler`).
* `notes/` is private: never read it.
