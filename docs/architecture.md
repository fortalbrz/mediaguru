# Architecture

`mediaguru` is one small, async-first Python package that publishes to **X** and **LinkedIn**. The same core is
exposed four ways: the Python SDK, a CLI, an optional REST API and an optional MCP server.

```
            ┌────────── SDK (import mediaguru) ──────────┐
 CLI ───────┤                                            │
 REST API ──┤            MediaGuru  (client.py)          ├── History / TokenStore / Scheduler / ScheduledStore
 MCP ───────┤  validate → token → publish (concurrent)   │
            └───────┬──────────────────────────┬─────────┘
                    │ Platform contract        │
              platforms/x.py            platforms/linkedin.py
                    └──────────── http.py (retry, redaction) ───────────► api.x.com / api.linkedin.com
```

## 1. Design rules

| Rule | Consequence |
|---|---|
| **One core, thin shells** | CLI, API and MCP contain no business logic: they parse input, call `MediaGuru`, format output. |
| **Async core, sync convenience** | Every operation is `async` (`apost`); blocking twins (`post`) are one-line `asyncio.run` wrappers. |
| **Platforms are stateless** | A `Platform` receives `http`, `token`, `post` per call. No globals, no caching, safe to share between tasks. |
| **Two error tiers** | *Fatal, raised before any work*: `ConfigError`, `AuthError` (no token), `ValidationError`. *Recoverable, returned*: every remote failure becomes `PostResult(ok=False, error=...)`; one platform failing never stops the other (non-stop batch). |
| **Secrets in the environment** | `X_CLIENT_ID/SECRET`, `LINKEDIN_CLIENT_ID/SECRET`. Config file holds only non-secret settings. User tokens are runtime data, not configuration: persisted in `<data_dir>/tokens.json` (default `~/.mediaguru`, outside the repo). Tokens and secrets are never logged, never in exception text, never returned by API/MCP. |
| **Immutable value objects** | `Post`, `Media`, `PostResult`, `Report`, `Token`, `Settings` are frozen dataclasses. |
| **Lazy heavy imports** | Core depends only on `httpx`, `typer`, `rich`. `fastapi`, `fastmcp`, `waitress`, `a2wsgi` are imported only inside the `serve` code paths (extras `api`, `mcp`). |
| **Loopback by default** | Servers bind `127.0.0.1`. They can post to real accounts: exposing them is an explicit act, and a non-loopback bind requires an API key (`MEDIAGURU_API_KEY`). |

## 2. Modules (`src/mediaguru/`)

| Module | Responsibility |
|---|---|
| `models.py` | `Post`, `Media`, `PostResult`, `Report`, `Visibility`. |
| `errors.py` | `MediaGuruError` → `ConfigError`, `AuthError`, `ValidationError`, `PlatformError`. |
| `config.py` | `Settings.load()` (TOML + env), `credentials(platform)`, `redirect_uri(platform)`; the `scheduler` setting is parsed and validated here into `ScheduleEntry`s (`SCHEDULER_COMMANDS`). |
| `tokens.py` | `Token`, `TokenStore` (JSON file + `*_ACCESS_TOKEN` / `*_REFRESH_TOKEN` env seed; rotated tokens are saved to the file and win while the env refresh token is unchanged). |
| `http.py` | `send()`: retries 429/5xx/network, truncates and redacts error bodies. All platform I/O goes through it. |
| `history.py` | Append-only JSONL publish log. |
| `platforms/base.py` | `Platform` ABC + `AuthRequest`. |
| `platforms/x.py` | `XPlatform`: OAuth2 PKCE, tweets, chunked media/video, threads, delete, whoami. |
| `platforms/x_read.py` | `XPost`, `XUser`, `XPage` and the pure parsers of the X read endpoints (mentions, timeline, search, lookup by id); the UNVERIFIED field names live here (`api-reference.md` section 9). |
| `platforms/linkedin.py` | `LinkedInPlatform`: OAuth2 code flow, `/rest/posts`, images, multi-image, video multipart, delete. |
| `client.py` | `MediaGuru`: validate → token refresh → concurrent publish → history; OAuth begin/complete. |
| `oauth.py` | PKCE/state helpers and the one-shot loopback callback server used by `mediaguru auth`. |
| `markup.py` | Markdown-ish → platform text (Unicode bold/italic, LinkedIn reserved-character escaping), `split_thread()`. |
| `drafting.py` | LLM drafting: `DraftSession` (one chat), prompts with the always-on limits, marker parser, one shorten-retry, `Draft`. `pyllmrouter` imported lazily (extra `llm`). |
| `pipelines/arxiv.py` | `ArxivResumePost`: the `/arxiv` pipeline (see "arXiv pipeline" below); chat and scheduler only, no CLI command of its own. |
| `pipelines/common_topic.py` | `CommonTopicPost`: the `/common_topic` pipeline (see "Common topic pipeline" below); chat and scheduler only. |
| `pipelines/link_resume.py` | `LinkResumePost`: the `/resume` pipeline (see "Link resume pipeline" below); chat only, no CLI command. |
| `pipelines/web.py` | Shared web reading: `fetch_page` (size-capped, retried GET returning a `Page`), `drive_download_url`, `pdf_text`, `html_text`, `decode`. |
| `pipelines/publishing.py` | `publish_drafts` (dry-run pre-flight, per-draft isolation), `ensure_link` (the link exactly once, before the hashtags) and `strip_links`, shared by the pipelines. |
| `pipelines/scheduler.py` | `SchedulerPost`: the `/scheduler` pipeline and `mediaguru scheduler`: drafts and saves, publishes nothing (see "Scheduler pipeline" below). Not `scheduler.py`. |
| `pipelines/scheduled_runner.py` | `run_due()` / `run_forever()`: publish the oldest saved post that is due, one per round, and postpone the other due ones (`mediaguru run_scheduler`; see "Scheduler pipeline" below). |
| `pipelines/auto_response.py`, `auto_sources.py`, `auto_reply.py`, `auto_state.py`, `humanizer_prompt.py` | `mediaguru auto_response`: `run_cycle()` / `run_forever()` answer the comments that @mention the account (sources: mentions after a cursor, or the timeline's reply counts; thread context; reply from the vendored `HUMANIZER_PROMPT`; no link, no `@mention`; `--dry` writes and sends nothing). State under `<data_dir>`: `x_mentions_cursor.json`, `x_users.json`, `auto_response/state.json`, written atomically; a comment saved as `sending` is never re-sent after a crash. One process per data dir: `InstanceLock` / `hold_instance_lock` (`auto_state.py`) take an OS lock on `auto_response/.lock` for a real run (the CLI for the whole command, `run_cycle` / `run_forever` for SDK callers); `preflight()` checks the LLM and the X token once before the loop. |
| `scheduled_posts.py` | `ScheduledStore` / `SavedPost`: the posts saved under `<data_dir>/scheduled/` (one JSON file each, `images/`, `.running`, `done/`). Unrelated to `scheduler.py`. |
| `images.py` | `agenerate_image(settings, prompt)`: `pyllmrouter` image generation (lazy import) saved under `media_dir` or `<data_dir>/images`; `alt_for()`. Used by `post --generate-image`, chat `/image`, REST/MCP publish. |
| `diagnose.py` | `mediaguru doctor`: `diagnose()` returns `Finding`s (optional `Fix`), `probe_llm()` / `llm_info()` ask pyllmrouter what is usable / selected. |
| `wizard.py`, `files.py` | `mediaguru init`: config document helpers, `.env` merge, TOML dump, backups, masking, git-ignore check. |
| `_version.py` | `__version__` from `pyproject.toml` (checkout) or package metadata. |
| `scheduler.py` | `Scheduler`: JSON-file queue of future one-off posts (`mediaguru schedule ...`); `due()`, `run_once()`, `run_forever()`. Unrelated to `pipelines/scheduler.py`. |
| `cli.py` / `__main__.py` | Typer app (`mediaguru`). |
| `server/` | `routes.py` (shared auth + publish handlers), `api.py` (FastAPI), `mcp.py` (FastMCP), `serve.py` (waitress + a2wsgi), `webchat.py` (the `serve app` web chat: FastAPI, markdown-it with raw HTML off, per-browser sessions, two-step publishing) and `webpage.py` (its HTML). |

## 3. Key flows

### Authorization (OAuth 2.0 authorization-code, PKCE for X)

One URL scheme everywhere: **`<public_url>/<platform>/auth`** (default `http://127.0.0.1:8083/x/auth`,
`.../linkedin/auth`). That exact string is the *redirect URI* to register in each developer console.

```
GET /x/auth            (no code)  → MediaGuru.begin_auth("x") → 302 to provider (state + PKCE kept in memory, 10 min TTL)
GET /x/auth?code&state            → MediaGuru.acomplete_auth(...) → token saved → small HTML "authorized"
```

With `X_AUTHORIZED_REDIRECT_URL` / `LINKEDIN_AUTHORIZED_REDIRECT_URL` set, that exact URL is the redirect URI and the
FastAPI/MCP apps serve its path too (API-key guard, Host allowlist and the browser-binding cookie follow it);
`oauth.run_server_auth` probes `<origin>/health`, starts the API server in-process when none answers (and stops it
afterwards), opens the start URL and polls `tokens.json` until the new token appears.

Without those variables `mediaguru auth x` does the same without a server of your own: it starts a one-shot loopback server on the
redirect URI's port, opens the browser, captures `code`, exchanges it. API and MCP servers mount the same two
handlers (`server/routes.py`), so the redirect URI is identical whichever one is running. Only one process may own
the port at a time.

Token lifecycle: X access tokens last ~2 h and refresh tokens **rotate** (always persist the response);
LinkedIn self-serve tokens last 60 days and normally have no refresh token → `AuthError` telling the user to re-run
`mediaguru auth linkedin`. `MediaGuru._fresh_token` refreshes transparently.

### Publish

1. `build_post` (attach `Media`, check files exist / types).
2. Every target `Platform.validate(post)` (length with X URL weighting, media count/size/type, one video, …).
   Any problem → `ValidationError`, **nothing is sent**.
3. Token present for every target (else `AuthError`, nothing sent). `dry_run=True` stops here.
4. `asyncio.gather` of `_publish_one` per platform: refresh token if needed → upload media → create post.
   Failure → sentinel `PostResult`. Every result is appended to the history log.

Media: X uses v2 `initialize → append (≤4 MB chunks) → finalize → poll STATUS (video)`; LinkedIn uses
`initializeUpload → PUT (single, or multipart for video) → finalize/poll`. Details and field names live in
[api-reference.md](api-reference.md) (verified against the official docs; read it before touching a platform).

### Drafting (`mediaguru chat`, `POST /draft`, `draft_post`)

`DraftSession.adraft(instruction)`: one LLM call returns every (language x platform) post delimited by
`===LINKEDIN:pt-BR===` markers; `parse_reply` splits it, each text is validated with the platform's own `validate`
(so the X tier limit is the same one publishing uses), over-limit posts get one shorten request, the rest is flagged.
Drafting never publishes: the chat publishes a draft only on `/post` (one `MediaGuru.post` per post), REST/MCP only return drafts; the pipelines below publish after their own confirmation (answering an HH:MM to it saves the posts instead); the scheduler only saves, and `run_scheduler` publishes what was saved, unattended.
Every draft goes through `place_links`, which moves its links to the end of the post, once, just before the trailing hashtags (`trim_url` strips trailing punctuation, markdown and quotes the model glued to a link, but keeps a closing `)` that belongs to the link, Wikipedia style). `ensure_link` keeps a thread's link on the last tweet only and drops a tweet that was only the link or its `2/` number.
Proofreader (`[llm] proofreader`): after `_fit`, `_proofread` asks one fresh reviewer chat per platform (system prompt: the
`proofreader_prompt` persona, the platform's own style brief and limit, and the fixed "numbered list or NO ISSUES" format) to
critique that platform's drafts in every language; the critiques are sent back to the author chat for one revision, which goes
through `_fit` again. Failures and revisions that no longer fit leave the first drafts untouched.
Translation reviewer (`[llm] translator`, needs 2+ languages): after the proofreader, `_translate_review` asks one fresh chat per
localized post (`translator_prompt` persona, target/original language, platform limit, same reply format) to compare it with the
primary-language post; critiques go back to the author for one revision of the localized posts, through the shared `_revise`.
Localization: the primary language (first of `languages`) is written first, the others are written natively for the
target culture, not translated literally.

Images: the post carries either a file or a generated image, never both. Generation happens before the platform
preflight (an unavailable generator raises, nothing is sent); with `[llm] image = true` the model also returns an
`===IMAGE===` prompt (`DraftSession.image_prompt`) that chat turns into a picture.

Threads: `adraft(instruction, thread=True)` keeps the system prompt (with `x_prompt`) and adds, to that turn only,
`thread_rules` (`x_thread_prompt`, tweets separated by a `---` line, each tweet within the X limit). `Draft.parts` holds
the tweets and `length` the longest one; each tweet is validated on its own. Publishing a thread draft calls
`MediaGuru.apost_thread(parts)` (a reply chain, no splitting or counters added; `athread` is the same chain after
`split_thread`). LinkedIn stays a single post.

### arXiv pipeline (`/arxiv`)

`pipelines/arxiv.py`: `ArxivResumePost(mg)` with `search -> select -> download -> extract_text -> summarize -> draft ->
publish` (`prepare` runs the first five, `arun` all). It is reachable from the chat command `/arxiv` and as an entry of the
scheduler (no CLI command of its own, REST route or MCP tool). `/arxiv LINK` (`prepare(link)`) processes one given paper instead (an arXiv link, or any http(s) PDF link such as a Google Drive "view" link,
which `external_article` turns into a direct download, the title being read from the PDF):
`article_from_link` reads arXiv metadata from the API `id_list` query, search and selection are skipped and the blacklist does not veto it. arXiv's Atom feed is parsed with `defusedxml`; the LLM chooses among the
non-blacklisted candidates (invalid answers: one retry, then keyword matching on `[arxiv] topics`); the PDF is read with
`pypdf`; drafting reuses `DraftSession` (thread mode when `x_limit < summary_chars`) and `ensure_link` guarantees every post
carries the PDF link. Publishing goes through `MediaGuru.apost` / `apost_thread`; the paper is added to
`<data_dir>/arxiv_blacklist.json` only when at least one platform accepted a post (dry runs and declined
confirmations never blacklist). Everything before publishing raises (`ConfigError` / `ValidationError`); a failing
platform afterwards only yields `PostResult(ok=False)`.

### Common topic pipeline (`/common_topic`)

`pipelines/common_topic.py`: `CommonTopicPost(mg)` with `pick -> [trending] -> draft -> publish` (`prepare` = pick + optional
trending + draft, `arun` = all). With `trend=True` (`/common_topic trend`), `trending(topic)` opens a separate chat with
pyllmrouter's `web_search` switched on (native search on the Claude, Gemini and Anthropic backends, injected DuckDuckGo
results elsewhere), asks for the most trending subject and its key facts, and `draft` then writes from that research with the
normal chat (no search). The finding is kept in `CommonTopicRun.trend` and shown before the posts. Not available from the scheduler.
`pick` is `random.Random().choice` over `[llm] common_topics` (a `;`-separated string parsed into `Settings.common_topics`;
the RNG is injectable for tests). Drafting reuses `DraftSession` and `ensure_valid`. Publishing is shared with the arXiv
pipeline: `pipelines/publishing.publish_drafts` dry-run validates every draft first (tier-1 errors raise before anything is
sent), then sends them one by one, turning later errors into failed `PostResult`s. Chat and scheduler only, like `/arxiv`.

### Link resume pipeline (`/resume`)

`pipelines/link_resume.py`: `LinkResumePost(mg)` with `read -> summarize -> draft -> publish` (`prepare` = the first three,
`arun` = all). Chat-only (`/resume [dry] URI`; no CLI command, REST route or MCP tool). `read` accepts only well-formed `http(s)` links without
credentials (`check_link`) and downloads through `pipelines/web.fetch_page` (capped at 60 MB, retried on 429/5xx like `http.send`): HTML becomes
title + visible text (`html_text`), a body starting with `%PDF` goes through `pypdf` (`pdf_text`; needs extra `arxiv`), `text/*` is
decoded as is, a Google Drive view link is rewritten to its direct download by `drive_download_url` (the file must be shared with
anyone with the link), and an X/Twitter status link is read through `https://publish.twitter.com/oembed` (the page itself needs
JavaScript; only the tweet's own `<p>` is used, and a 403/404 means "deleted or protected": `ValidationError`). Safety: `web.refuse_private` (an httpx request hook, also used for `/arxiv LINK` downloads) refuses non-public addresses (loopback, private, link-local/cloud metadata) on every request including each redirect hop; links with `user:password@` are refused (also for `/arxiv LINK`) and malformed addresses are a one-line error; posts may carry only the original link, matched case-insensitively and with `www.` ignored; terminal escape sequences are removed from titles, text and summaries and titles are capped at 200 characters; HTML is parsed up to 5 MB and PDFs up to 300 pages; untrusted text cannot close the prompt fences; a page built by JavaScript contributes its meta description; the log never contains the link's query string (httpx's own INFO log lines do contain request URLs). Binary data, other content types and Drive's
virus-scan page are `ValidationError`s; so is less than 80 readable characters. `html_text` always drops script/style/svg/iframe-like elements and drops nav/footer/aside
only when something else is left; `<form>` content is kept. URLs are stripped from the source text, which is untrusted:
it is fenced as data in the prompts, and `draft` rejects any post carrying a link other than the original (`ensure_link` guarantees the
original one exactly once, at the end before the hashtags and on the last tweet of a thread; it repairs a decorated link through `trim_url` and replaces a
shortened copy of it). The summary targets `min(2000, len(text) // 2)` characters (a short source gets
a short free summary). X is a thread only when the caller asks (`/thread on`). Nothing is blacklisted. `ensure_link` lives in
`pipelines/publishing.py`; `pipelines/arxiv.py` re-imports it, and the web helpers moved from `arxiv.py` to `web.py`.

### Scheduling (the `schedule` queue)

`scheduler.py` stores `{id, at, text, media paths, platforms}` in `<data_dir>/queue.json`. `mediaguru schedule run`
loops (or `--once` for cron/Task Scheduler), posting due items through `MediaGuru`; a failed item is marked and
logged, never blocks the rest. Before publishing, a due job is claimed by setting its status to `running`; a job
interrupted mid-publish therefore stays `running` and is never re-posted automatically (at-most-once: a duplicate
public post is worse than a missed one); once it is older than `STALE_RUNNING` (1 h) the next run marks it `failed`. `schedule add` formats Markdown like `post` and queues one job per distinct
platform text.

### Scheduler pipeline (`/scheduler`, `mediaguru scheduler`, `scheduled_list`, `run_scheduler`)

Scheduling only **saves**; a separate process publishes. Nothing waits for an hour any more.

**Saving.** `pipelines/scheduler.py` (`plan` appends: it only plans entries after `max(now, the latest waiting post)`, starting on that post's day, or the next day when none of its entries is left, so a second run continues after the first): `SchedulerPost(mg, *, schedule=None, runners=None, now=..., store=None)` with `plan(days) -> arun(days, *, plan=None, dry_run, thread, on_start, on_result)`. `schedule=` (a sequence of `ScheduleEntry`) replaces `Settings.scheduler`, e.g. a file given to `--input`; entries always run in time-of-day order. `arun(plan=)` takes the plan already shown to the user, so the confirmed plan is the one that runs. The `scheduler` setting (top level or `[llm]`, a JSON string of `{"hour": "HH:MM", "post": "/write SUBJECT" | "/common_topic [trend]" | "/arxiv [LINK]" | "/resume LINK" | "/github ..."}`, parsed by `config.parse_schedule` into `Settings.scheduler`, a tuple of `ScheduleEntry` sorted by hour) says what to draft and for when. `plan(days)` lists every entry for each of the next `days` days (1 to `MAX_DAYS` = 31), today included, minus today's hours that are not after `now`. `arun` drafts every post at once, one after the other: each runner returns a `Prepared(subject, drafts, after_save)` (the pipeline's `prepare()`, **no confirmation callback**), then `run_one` makes the image when `[llm] image` is on (a failure means no image) and `ScheduledStore.add(when, subject, drafts, image=, alt=)` writes it. `after_save` (the `/arxiv` and `/github` blacklist) runs only after the post is saved; if it fails the post stays saved, the result carries a `warning` and counts as not OK, and the remaining `/arxiv` entries without a link are skipped. A `MediaGuruError` (or any other exception, logged) becomes `ScheduledResult(error=...)`: one failing post never stops the schedule (non-stop batch). `dry_run` validates the drafts against the platforms and saves, sends and blacklists nothing. The CLI side (`cli._scheduler_command`, shared by the chat command and `mediaguru scheduler DAYS [--dry-run] [--yes] [--thread] [--input|-i FILE]`; `--input` reads a JSON file in the `scheduler` format through `cli._read_schedule`, used instead of the setting: an unreadable file, invalid JSON/entry or an empty list is a `ConfigError`, exit 2; `/scheduler` in chat has no file option) shows the plan, asks one up-front confirmation (skipped by `--yes` / `dry`; no answer prints `nothing scheduled: no confirmation (use --yes to skip the question)` and exits 1, while `n` exits 0), prints progress and exits 1 when a post was not saved or on Ctrl+C (the posts already saved stay saved). `plan` refuses up front (`ConfigError`) a schedule whose commands cannot run (`/common_topic` without `common_topics`; `/arxiv` without defusedxml and pypdf). `/scheduler DAYS` in chat accepts at most 4 digits, else the usage line; the web chat (`webchat.py`) confirms with `/post`, saves in the background and `/dry` after it validates only. Other ways to save: the chat's `/schedule [x|linkedin] [lang ...] HH:MM` and an `HH:MM` answer to a pipeline's "Publish N posts?" question both go through `cli._save_for_later` (the only place in the CLI that writes the store; the next occurrence of HH:MM, tomorrow if it has passed).

**Store.** `scheduled_posts.py`: `ScheduledStore(data_dir)` under `<data_dir>/scheduled/`: `add()` copies the image to `images/<id><suffix>` and writes `<id>.json` atomically (temp file, then rename), with every draft (platform x language, X thread parts), the subject, the alt text, `when` (naive local time) and `created`. `pending()` lists the waiting posts, oldest `when` first (unreadable files are logged and skipped), `due(now)` those with `when <= now`, `claim()` renames `<id>.json` to `<id>.running` (the atomic claim: it returns False when someone else took it) and dates the `.running` file, `finish(post, *, ok, results, error=None, warning=None)` writes `done/<id>.json` with the outcome (including the error and the warning) and removes the `.running` file, `reschedule(post, when) -> bool` changes only the time of a pending post (claimed while it is rewritten; False, and nothing changed, when another runner holds it, its time is no longer `post.when` or it cannot be read), `stale_running(older_than=1 h)` lists the `.running` files a runner left behind. Files are read as a user may have edited them: the id is always the file name (a copy whose stored `id` differs is skipped, so `claim`/`finish` can never touch another post or leave the folder), an aware `when`/`created` (`...Z`, `+01:00`) becomes naive local time, the image must be a bare file name inside `images/`, and a UTF-8 BOM is accepted.

**Publishing.** `pipelines/scheduled_runner.py`: `run_due(mg, store, now=)` publishes one post per call: it takes the oldest due post, claims it, publishes its drafts through `publish_drafts` with the saved image (a missing image file means publishing without it, with a warning) and finishes it; it never raises per post. Once something of a post is public, or may be (`DueResult.went_out`: a result is ok, or nothing is left to retry, as after a crash mid-send), the call ends and `_postpone` moves the other due posts, in order, to the next hours of `Settings.scheduler` (`store.reschedule`, one warning per move); a post waiting for exactly one of those hours moves to the following one, until an hour is free, and posts saved for any other time are not moved. Without `scheduler` hours nothing moves and each round publishes one post. When nothing of the oldest post was published it stays due and the next due post is tried; when none goes out nothing is postponed. A due post that another runner has just claimed ends the call too (that runner postpones the others). A draft counts as published when any of its results is ok; the drafts with no confirmed publication (`DueResult.remaining`) stay saved: `store.release(post, drafts, results, error)` rewrites `<id>.json` with only those drafts (time unchanged, earlier results kept under `sent`, the failure under `last_error`) and drops the claim, so the next round retries just them (a post that reached LinkedIn but not X is retried on X only). A `MediaGuruError` from the pre-flight validation sent nothing, so every draft stays; a thread that stopped half way is not retried (it would repeat its first tweets); any other exception becomes the post's `error` (outcome unknown) and is recorded in `done/` with the warning, not retried. An interruption during a publish (Ctrl+C, cancellation) finishes that post as failed (`"interrupted; may or may not have been posted"`) and then propagates. A post is claimed before it is published; only a post of unknown outcome (a crash mid-send, an interruption) is recorded in `done/` and not retried (at-most-once for what may already be public: a duplicate is worse than a missed one); a `.running` file left by a killed process is not picked up again, and `scheduled_list` and every `run_scheduler` round warn about one older than an hour (check the account, then delete it or rename it back to `<id>.json` to retry). An overdue post (the runner was down, the machine slept) is never dropped as late: the rule is `when <= now`, and a backlog goes out one post at a time, as above. `run_forever(..., interval=CHECK_SECONDS)` repeats this every 600 s (`rounds` and `sleep` are injected by tests); an exception of a round is logged and the loop goes on. `mediaguru run_scheduler [--once]` (`cli.run_scheduler`) runs it, printing an OK / FAILED line per post and one line per failed platform with its error; `--once` exits 1 when a post failed. `mediaguru scheduled_list [--json]` prints `store.pending()` (when, subject, image yes/no; `--json`: id, when, subject, image). The `schedule` queue above is unrelated and unchanged.

### Markup note

`escape_commentary` (LinkedIn reserved-character escaping) is **not idempotent**: applying it twice double-escapes.
Escape exactly once, at the end of formatting (`format_text` does).

## 4. Servers

* **REST API** (`pip install mediaguru[api]`): `GET /x/auth`, `GET /linkedin/auth`, `GET /status`,
  `POST /publish` (multipart: `text`, `platforms`, `image`/`video`, `alt`, `dry_run`), `DELETE /{platform}/posts/{id}`,
  `POST /draft` (JSON, LLM drafts, publishes nothing), `GET /history`, `GET /health`.
* **MCP** (`pip install mediaguru[mcp]`): streamable-HTTP at `/mcp` (stateless, JSON responses) with tools
  `publish_post`, `delete_post`, `status`, `history`, `preview_post`, `draft_post`, plus the same `/x/auth` and `/linkedin/auth`
  custom routes.
* **waitress** is WSGI and both frameworks are ASGI. `server/serve.py` bridges with `a2wsgi.ASGIMiddleware` running the
  app on one dedicated event-loop thread **and enters the ASGI lifespan on that loop first** (FastMCP's session
  manager fails without it: verified with a real `initialize` + `tools/list` round-trip). Streaming/SSE responses
  are not supported behind waitress, hence `stateless_http=True, json_response=True`.
* No OpenAPI/Swagger/ReDoc pages are served (`docs_url`, `redoc_url`, `openapi_url` are disabled in `api.py`).
* Responses never contain tokens or client secrets. Non-loopback hosts require `MEDIAGURU_API_KEY`. When a key is
  configured it is checked (`Authorization: Bearer <key>`, or `?key=` for the browser OAuth start) on every route,
  including the start of the OAuth flow; only the provider redirect back (with `code`) is exempt.
* A Host/Origin allowlist (configured host and `public_url`) rejects DNS-rebinding and cross-site POST requests.
* The OAuth callback is bound to the initiating browser by a cookie set when the flow starts; a callback without it
  is refused.
* `REST POST /publish` and MCP `publish_post` accept `markdown` (default true). Optional `[server] media_dir`
  confines the MCP `image_path` to one directory (unset: no confinement).

## 5. Configuration

`config.toml` (see [config.example.toml](../config.example.toml)): `data_dir`, `platforms`,
`[server] host/port/public_url/media_dir`, `[http] timeout/max_retries`, `[x] scopes`, `[linkedin] version/scopes`, `[llm] languages/provider/model/image_provider/image_model/linkedin_prompt/x_prompt/x_thread_prompt/proofreader/proofreader_prompt/translator/translator_prompt/common_topics/x_tier/image` (unset provider/model keys fall back to pyllmrouter's own environment variables),
`[arxiv] categories/topics/candidates/summary_chars` and `scheduler` (top level or `[llm]`: a JSON string, see "Scheduler pipeline").
Environment: the four client variables, optional `MEDIAGURU_CONFIG`, `MEDIAGURU_HOME`, `MEDIAGURU_API_KEY`,
and `*_ACCESS_TOKEN` / `*_REFRESH_TOKEN` seeds for CI. A 401 with a refresh token available triggers one refresh and one retry (`MediaGuru._authed`). See `.env.example`.

## 6. Testing strategy

* **Unit** (default, offline, ≥ 90 % coverage): `httpx.MockTransport` injected through `MediaGuru(http=...)`;
  fake token stores in `tmp_path`; no sockets except loopback tests of the local callback server.
* **Live** (`-m live`, opt-in): real accounts; skipped when credentials/tokens are missing. Text is unique and
  URL-free (X bills URL posts about 13x: $0.20 vs $0.015), posts are deleted in `finally`. See [development.md](development.md).

## 7. Decisions and known limits

* LinkedIn posts as the member (`urn:li:person:{sub}`, scope `w_member_social`); Company Pages (`w_organization_social`)
  are out of scope for 0.x.
* X quote posts need an Enterprise plan; not exposed. Polls are not exposed.
* `localhost` is rejected by X as a redirect host: use `127.0.0.1`. Whether X accepts a non-default port or a
  `/x/auth` path is **UNVERIFIED** in the docs, so `mediaguru auth x` prints the exact URI it uses and the live test
  suite is the arbiter.
* The `Linkedin-Version` header is configuration (`[linkedin] version`), default `202611`; LinkedIn sunsets versions
  after ~12 months.
