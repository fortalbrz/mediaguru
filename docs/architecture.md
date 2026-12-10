# Architecture

`mediaguru` is one small, async-first Python package that publishes to **X** and **LinkedIn**. The same core is
exposed four ways: the Python SDK, a CLI, an optional REST API and an optional MCP server.

```
            ┌────────── SDK (import mediaguru) ──────────┐
 CLI ───────┤                                            │
 REST API ──┤            MediaGuru  (client.py)          ├── History / TokenStore / Scheduler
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
| `config.py` | `Settings.load()` (TOML + env), `credentials(platform)`, `redirect_uri(platform)`. |
| `tokens.py` | `Token`, `TokenStore` (JSON file + `*_ACCESS_TOKEN` / `*_REFRESH_TOKEN` env seed; rotated tokens are saved to the file and win while the env refresh token is unchanged). |
| `http.py` | `send()`: retries 429/5xx/network, truncates and redacts error bodies. All platform I/O goes through it. |
| `history.py` | Append-only JSONL publish log. |
| `platforms/base.py` | `Platform` ABC + `AuthRequest`. |
| `platforms/x.py` | `XPlatform`: OAuth2 PKCE, tweets, chunked media/video, threads, delete, whoami. |
| `platforms/linkedin.py` | `LinkedInPlatform`: OAuth2 code flow, `/rest/posts`, images, multi-image, video multipart, delete. |
| `client.py` | `MediaGuru`: validate → token refresh → concurrent publish → history; OAuth begin/complete. |
| `oauth.py` | PKCE/state helpers and the one-shot loopback callback server used by `mediaguru auth`. |
| `markup.py` | Markdown-ish → platform text (Unicode bold/italic, LinkedIn reserved-character escaping), `split_thread()`. |
| `drafting.py` | LLM drafting: `DraftSession` (one chat), prompts with the always-on limits, marker parser, one shorten-retry, `Draft`. `pyllmrouter` imported lazily (extra `llm`). |
| `images.py` | `agenerate_image(settings, prompt)`: `pyllmrouter` image generation (lazy import) saved under `media_dir` or `<data_dir>/images`; `alt_for()`. Used by `post --generate-image`, chat `/image`, REST/MCP publish. |
| `diagnose.py` | `mediaguru doctor`: `diagnose()` returns `Finding`s (optional `Fix`), `probe_llm()` / `llm_info()` ask pyllmrouter what is usable / selected. |
| `wizard.py`, `files.py` | `mediaguru init`: config document helpers, `.env` merge, TOML dump, backups, masking, git-ignore check. |
| `_version.py` | `__version__` from `pyproject.toml` (checkout) or package metadata. |
| `scheduler.py` | JSON-file queue of future posts; `due()`, `run_once()`, `run_forever()`. |
| `cli.py` / `__main__.py` | Typer app (`mediaguru`). |
| `server/` | `routes.py` (shared auth + publish handlers), `api.py` (FastAPI), `mcp.py` (FastMCP), `serve.py` (waitress + a2wsgi). |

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
Drafting never publishes: the CLI publishes only on `/post` (one `MediaGuru.post` per post), REST/MCP only return drafts.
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

### Scheduling

`scheduler.py` stores `{id, at, text, media paths, platforms}` in `<data_dir>/queue.json`. `mediaguru schedule run`
loops (or `--once` for cron/Task Scheduler), posting due items through `MediaGuru`; a failed item is marked and
logged, never blocks the rest. Before publishing, a due job is claimed by setting its status to `running`; a job
interrupted mid-publish therefore stays `running` and is never re-posted automatically (at-most-once: a duplicate
public post is worse than a missed one). `schedule add` formats Markdown like `post` and queues one job per distinct
platform text.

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

`mediaguru.toml` (see [mediaguru.example.toml](../mediaguru.example.toml)): `data_dir`, `platforms`,
`[server] host/port/public_url/media_dir`, `[http] timeout/max_retries`, `[x] scopes`, `[linkedin] version/scopes`, `[llm] languages/provider/model/image_provider/image_model/linkedin_prompt/x_prompt/x_thread_prompt/x_tier/image` (unset provider/model keys fall back to pyllmrouter's own environment variables).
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
