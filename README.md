# Media Guru


![media guru](docs/img/logo.jpeg)

Publish to **X** and **LinkedIn** from one small Python package: text, Markdown-style formatting, images and video,
sent to both platforms **concurrently**. Use it as a library, a CLI, a local REST API or an MCP server for AI agents.

```python
from mediaguru import MediaGuru

report = MediaGuru().post("Shipping v1 today 🚀", media="chart.png", alt="Q3 revenue chart")
print(report["x"].url, report["linkedin"].url)  # one platform failing never stops the other
```

```bash
mediaguru auth x && mediaguru auth linkedin       # once per account (browser)
mediaguru post "Hello from the CLI" --media chart.png --alt "Q3 chart"
```

- **Simple**: `post()` / `await apost()`; per-platform results as plain values, never a half-raised batch.
- **Safe by default**: secrets only in environment variables, tokens stored outside your repo, servers bind loopback, `--dry-run` everywhere.
- **Lightweight**: core needs only `httpx`, `typer`, `rich`. API/MCP servers are optional extras.
- **Social-media toolbox**: Markdown → Unicode styling, X thread splitting with exact character weighting, scheduling queue, publish history, delete, account status.

> Platform rules change. [docs/api-reference.md](docs/api-reference.md) records what was verified against the official
> docs (and what was **not**). X is pay-per-use: check current prices before automating.

## Contents

- [Install](#install) 
- [Set up the platforms](#set-up-the-platforms)
- [Configuration](#configuration)
- [Authorize](#authorize)
- [SDK](#sdk)
- [CLI](#cli)
- [Draft posts with an LLM](#draft-posts-with-an-llm)
- [REST API](#rest-api)
- [MCP server](#mcp-server)
- [Testing](#testing)
- [Project docs](#project-docs)

## Install

```bash
pip install mediaguru            # SDK + CLI
pip install "mediaguru[api]"     # + REST API  (fastapi, waitress)
pip install "mediaguru[mcp]"     # + MCP server (fastmcp, waitress)
pip install "mediaguru[llm]"     # + LLM drafting: `mediaguru chat`, POST /draft (pyllmrouter)
pip install "mediaguru[all]"
```

From a clone: `uv sync` (includes both extras and the dev tools).

## Set up the platforms

Both platforms use OAuth 2.0. You create one developer app per platform, then export its credentials:

| Environment variable | From |
|---|---|
| `X_CLIENT_ID`, `X_CLIENT_SECRET` | X developer console → app → *Keys and tokens* → OAuth 2.0 |
| `LINKEDIN_CLIENT_ID`, `LINKEDIN_CLIENT_SECRET` | LinkedIn developer portal → app → *Auth* |

Copy [.env.example](.env.example) to `.env` (git-ignored) or export them in your shell. **Secrets are never read from
the config file.**

The **redirect URIs** you register must match character for character. With the defaults:

```
http://127.0.0.1:8083/x/auth
http://127.0.0.1:8083/linkedin/auth
```

`mediaguru auth <platform>` prints the exact URI it uses, so a mismatch is easy to spot.

<details>
<summary><strong>X (Twitter)</strong> step by step</summary>

| | |
|---|---|
| Pricing | Pay-per-use: $0.015 per post, $0.20 per post containing a URL (about 13x). Check current prices and set a spending limit. |
| Endpoint | `POST https://api.x.com/2/tweets`, media via `/2/media/upload` |
| Limits | 280 weighted characters (any URL counts 23, emoji 2) |
| Auth | OAuth 2.0 Authorization Code + PKCE; scopes `tweet.read tweet.write users.read media offline.access` |

1. In the X developer console, create an app inside a project with pay-per-use access (a 403 `client-forbidden` means the app is not enrolled or lacks access).
2. Enable OAuth 2.0 user authentication with **Read and write** permissions and a confidential client type (gives a Client ID *and* Client Secret).
3. **Callback URI**: `http://127.0.0.1:8083/x/auth`. Use `127.0.0.1`, not `localhost`; it must match exactly.
4. Copy the OAuth 2.0 **Client ID** and generate the **Client Secret**. The App-only Bearer Token cannot post.
5. Buy credits and set a spending limit (HTTP 402 `credits-depleted` means the balance is empty).

Whether X accepts a non-default port or a path in the callback is not stated in its docs; the live test suite checks
it. Console menu names and app-type labels are not covered by [api-reference.md](docs/api-reference.md); follow the
console's current wording.

</details>

<details>
<summary><strong>LinkedIn</strong> step by step</summary>

| | |
|---|---|
| Pricing | Free for standard posting |
| Endpoint | `POST https://api.linkedin.com/rest/posts` (+ Images / Videos APIs) |
| Limits | 3000 characters (soft client-side limit, unconfirmed); daily cap: 150 per member for the legacy UGC API, **unverified** for `/rest/posts` |
| Auth | OAuth 2.0 Authorization Code; scopes `openid profile w_member_social`; tokens last **60 days** and normally cannot be refreshed |

1. Create a LinkedIn **Company Page** (required to verify the app, even if you only post as yourself): *For Business* → *Create a Company Page*.
2. [developer.linkedin.com](https://developer.linkedin.com) → create the app and link that Page. *Settings* → **Verify**: open the URL as the Page's super admin.
3. *Products* → request **Share on LinkedIn** (`w_member_social`) and **Sign In with LinkedIn using OpenID Connect** (`openid profile`). Both are self-serve. Posting *as the Company Page* needs the separately vetted Community Management API: not supported yet.
4. *Auth* → copy **Client ID** and **Primary Client Secret**; under *Authorized redirect URLs* add `http://127.0.0.1:8083/linkedin/auth` (exact, no trailing slash).
5. After the first `mediaguru auth linkedin` the package stores your `urn:li:person:…` automatically.

Every API call sends `Linkedin-Version: 202611` (configurable: LinkedIn sunsets versions after about a year) and
`X-Restli-Protocol-Version: 2.0.0`.

</details>

## Configuration

General settings live in an optional TOML file, searched in this order: `--config` (root option, see [CLI](#cli)),
`$MEDIAGURU_CONFIG`, `./mediaguru.toml`, `$MEDIAGURU_HOME/config.toml` (default `~/.mediaguru/config.toml`).
Generate one with `mediaguru config init`; see [mediaguru.example.toml](mediaguru.example.toml).

```toml
platforms = ["x", "linkedin"]          # default targets
[server]
host = "127.0.0.1"
port = 8083
# media_dir = "~/media"                # optional: MCP image_path must be inside this directory
[linkedin]
version = "202611"
[llm]                                  # LLM drafting, see "Draft posts with an LLM"
languages = ["pt-BR", "en-US"]
x_tier = "free"                        # or "premium"
```

Environment variables:

| Variable | Purpose |
|---|---|
| `X_CLIENT_ID`, `X_CLIENT_SECRET`, `LINKEDIN_CLIENT_ID`, `LINKEDIN_CLIENT_SECRET` | OAuth app credentials (required) |
| `X_AUTHORIZED_REDIRECT_URL`, `LINKEDIN_AUTHORIZED_REDIRECT_URL` | The redirect URL registered in the developer console (default `http://127.0.0.1:8083/<platform>/auth`). When set, the OAuth redirect is served by the FastAPI server at exactly that URL, and `mediaguru auth` starts that server if none is running on its host:port (needs `mediaguru[api]`; local `http` URLs only) |
| `MEDIAGURU_HOME` | Data dir (default `~/.mediaguru`): `tokens.json`, `queue.json`, `history.jsonl` |
| `MEDIAGURU_CONFIG` | Path of the config file |
| `MEDIAGURU_API_KEY` | Key for the servers (`Authorization: Bearer <key>`); **required** when binding a non-loopback host |
| `MEDIAGURU_LIVE_VIDEO`, `MEDIAGURU_LIVE_AUTH` | Opt-in switches of the live tests only (see [Testing](#testing)) |
| `X_ACCESS_TOKEN` (valid 2 h), `X_REFRESH_TOKEN`, `LINKEDIN_ACCESS_TOKEN`, `LINKEDIN_REFRESH_TOKEN`, `LINKEDIN_PERSON_URN` | Token seed for CI/containers, no browser needed. Access token alone: used as is, not refreshable. With a refresh token: renewed automatically (also when the access token is missing or rejected with 401). X refresh tokens are single use, so the rotated tokens are saved to `tokens.json` and win over the env values until you put a new refresh token in the environment |

User tokens are runtime data, not configuration: they are saved in the data dir (never in the repo), never logged
and never returned by the servers.

## Authorize

```bash
mediaguru auth x
mediaguru auth linkedin
mediaguru status            # who am I on each platform?
```

`auth` opens your browser, catches the redirect on the loopback port and stores the token. Lifetimes: X access tokens
last about 2 hours and refresh automatically; LinkedIn tokens last 60 days — re-run `mediaguru auth linkedin` when
`status` says it expired. With the API or MCP server running you can instead open
`http://127.0.0.1:8083/x/auth` or `http://127.0.0.1:8083/linkedin/auth` in a browser (same redirect URI).

## SDK

```python
import asyncio
from mediaguru import MediaGuru, Post, Media

mg = MediaGuru()  # reads mediaguru.toml + environment

# blocking
report = mg.post("Plain text", to=["linkedin"])  # one platform
report = mg.post("Look!", media=["a.png", "b.png"], alt="Two charts")  # images (X: up to 4)
report = mg.post("Demo", media="demo.mp4")  # video (chunked upload handled)
report = mg.post("Preview only", dry_run=True)  # validate, send nothing

# results
report.ok, report.any_ok
report["x"].url, report["linkedin"].error  # PostResult(ok, id, url, error)


# async, concurrent to both platforms
async def main() -> None:
    r = await mg.apost(Post(text="Hello", media=(Media.from_path("chart.png", alt="Chart"),)))
    await mg.adelete("x", r["x"].id)


asyncio.run(main())

# markup and threads
from mediaguru.markup import format_text, split_thread

mg.post(format_text("**Big** news, *really*", platform="linkedin"), to=["linkedin"])
mg.thread(open("long.txt").read())  # X thread, split by exact weighted length
```

Errors come in two tiers: configuration, missing authorization and invalid posts **raise** (`ConfigError`,
`AuthError`, `ValidationError`) before anything is sent; failures while publishing are **returned**
(`PostResult(ok=False, error=...)`). In an async program use `apost` (the blocking `post` refuses to run inside a
running event loop).

## CLI

```text
mediaguru [--json] [--config FILE] [-v] COMMAND ...     # root options go BEFORE the command
mediaguru auth <x|linkedin> [--no-browser]
mediaguru post TEXT [--media PATH ...] [--alt TEXT] [--to x --to linkedin] [--visibility PUBLIC|CONNECTIONS]
                    [--file PATH] [--markdown|--plain] [--dry-run]
mediaguru thread TEXT            # split a long text into an X thread
mediaguru chat [--yes]            # chat with an LLM that drafts LinkedIn + X posts and publishes them on request
mediaguru preview TEXT           # validation, platform-formatted text and lengths (X: weighted), no network
mediaguru status                 # authorization state and account per platform
mediaguru delete <x|linkedin> POST_ID
mediaguru history [-n 20]
mediaguru schedule add TEXT --at "2026-12-25 09:00" [--media ...] [--to ...] [--markdown|--plain]
mediaguru schedule list | cancel ID | run [--once] [--interval 30]
mediaguru serve api|mcp [--host 127.0.0.1] [--port 8083]
mediaguru config show | init
```

`--json` and `--config` are **root options**: write `mediaguru --json post "Hi" --plain` or
`mediaguru --config my.toml status`; after the subcommand they are rejected (exit 2). Markdown is converted by default;
`--plain` sends the text as typed. `schedule add` queues one job per distinct platform text.

Exit codes: `0` success · `1` at least one platform failed · `2` bad arguments, configuration, authorization or validation.
`schedule run --once` fits cron / Windows Task Scheduler. A due job is first claimed as `running`; if the process
dies mid-publish the job stays `running` and is **never re-posted automatically** (check `schedule list` and the
history, then re-queue by hand if it did not go out).

## Draft posts with an LLM

Needs `pip install "mediaguru[llm]"` ([pyllmrouter](https://pypi.org/project/pyllmrouter/): it uses whichever LLM you
have, such as a Claude/Gemini/Codex login, an API key, Ollama or llama.cpp).

```text
$ mediaguru chat
you > create a post about market risk management
[one panel per post: platform | language | length/limit]
you > make the X ones shorter and funnier
you > /post            # asks "Publish 4 posts (2 LinkedIn, 2 X)? [y/N]"
```

The LLM writes a professional LinkedIn post and an informal X post, both with plenty of emoji. Chat commands:
`/post [x|linkedin] [lang ...]` publishes (all drafts, or only those matching the filters, e.g. `/post x pt-BR`) after
a confirmation (`--yes` skips it), `/dry` only validates, `/help`, `/quit`. Every post is published by itself to its
own platform, a failure never stops the others, and **nothing is ever published without `/post`**.

Settings in the `[llm]` section of `mediaguru.toml`:

| Key | Meaning | Default |
|---|---|---|
| `languages` | e.g. `["pt-BR", "en-US"]`. The first is the primary language; the post is localized (not translated word for word) for every other one, as a native of that country would write it. Each language yields its own post on each platform | `[]`: one post per platform, in the language you write in |
| `linkedin_prompt` | style instructions for LinkedIn | built-in professional prompt |
| `x_prompt` | style instructions for X | built-in informal prompt |
| `x_tier` | `"free"` (280 characters) or `"premium"` (25000) | `"free"` |
| `image` | create a post image (stored for a future version, not used yet) | `false` |
| `provider`, `model` | `pyllmrouter` provider and model | auto-detect |

The limits are always enforced: LinkedIn 3000 characters, X by tier (emoji count as 2 on X). They are appended to the
prompt by code, so a custom prompt cannot remove them. A post that is too long is sent back to the LLM once to be
shortened; if it is still too long it is flagged and cannot be published (text is never cut).
With two languages you get four posts, so one account receives several posts in a row.

The same drafting is available as `POST /draft` (REST) and `draft_post` (MCP); they only return the drafts.

## REST API

```bash
mediaguru serve api            # http://127.0.0.1:8083   (no OpenAPI/Swagger pages are served)
```

| Route | |
|---|---|
| `GET /x/auth`, `GET /linkedin/auth` | start OAuth (no `code`) / finish it (OAuth redirect URI) |
| `POST /publish` | multipart: `text`, `platforms=x,linkedin`, `alt`, `visibility`, `dry_run`, `markdown` (default true), `image`, `video` |
| `POST /draft` | JSON `{"instruction": "create a post about market risk management"}`: LLM drafts per platform and language, nothing is published (needs `mediaguru[llm]`) |
| `GET /status`, `GET /history`, `GET /health` | |
| `DELETE /{platform}/posts/{id}` | |

```bash
curl -X POST http://127.0.0.1:8083/publish -F "text=Hello" -F "platforms=x,linkedin" -F "image=@chart.png"
```

Served by `waitress` (WSGI) through `a2wsgi`. The server can post to your real accounts: it binds loopback by default,
and a non-loopback `--host` refuses to start without `MEDIAGURU_API_KEY` (then send `Authorization: Bearer <key>`).

Server protections (API and MCP):

* **API key on OAuth start**: when `MEDIAGURU_API_KEY` is set, starting authorization (`GET /x/auth`, `/linkedin/auth`
  without `code`) also needs the key, as `Authorization: Bearer <key>` or `?key=<key>`. Only the provider redirect
  back (with `code`) is exempt.
* **Host / Origin allowlist**: requests whose `Host` or `Origin` is not an expected one (the configured host and
  `public_url`) are rejected, against DNS rebinding and cross-site POSTs from a browser.
* **Callback bound to the browser**: the OAuth callback is accepted only from the browser that started the flow
  (a cookie set at start), so a forged link cannot attach someone else's account.

## MCP server

```bash
mediaguru serve mcp            # streamable HTTP at http://127.0.0.1:8083/mcp
```

Tools: `publish_post`, `delete_post`, `status`, `history`, `preview_post`, `draft_post` (LLM drafts, publishes nothing). `publish_post` converts Markdown by
default (`markdown=true`). Its `image_path` may be confined to a directory with `[server] media_dir` in the config
(unset: no confinement). The same API key and Host/Origin rules as the REST API apply. The OAuth pages
(`/x/auth`, `/linkedin/auth`) are served on the same port. Stateless HTTP with JSON responses (no SSE) because
`waitress` does not stream. Example Claude Desktop / client entry: `{"url": "http://127.0.0.1:8083/mcp"}`.

## Testing

```bash
uv run pytest                                  # offline, mocked HTTP, coverage gate 90 %
uv run pytest -m live --no-cov -s tests/live   # LIVE: real accounts, opt-in
```

Live tests cover authorization, `whoami`, text / image / video posts, threads, deletion and the servers against the
real platforms. They skip themselves when credentials or tokens are missing, post unique URL-free text, and delete
what they publish. Video tests are opt-in: set `MEDIAGURU_LIVE_VIDEO=<path to a small .mp4>`; interactive OAuth
tests need `MEDIAGURU_LIVE_AUTH=1`. They **publish publicly and X bills per post**: use a test account. Details in
[docs/development.md](docs/development.md).

## Project docs

| | |
|---|---|
| [docs/architecture.md](docs/architecture.md) | design, modules, flows, decisions |
| [docs/development.md](docs/development.md) | setup, conventions, testing, live-test rules |
| [docs/api-reference.md](docs/api-reference.md) | verified X / LinkedIn API facts |
| [docs/llms.md](docs/llms.md), [AGENTS.md](AGENTS.md) | map and rules for AI agents |


## Author

**[Jorge Albuquerque](mailto:quantamentalguy@gmail.com)**, Ph.D. [ [LinkedIn](https://www.linkedin.com/in/jorgealbuquerque) ] [ [X](https://x.com/quantamentalguy) ]

 - GitHub: [fortalbrz/mediaguru](https://github.com/fortalbrz/mediaguru)
- Companion project: [fortalbrz/pyllmrouter](https://github.com/fortalbrz/pyllmrouter) (the LLM layer, reusable in other projects)

Also, check out the [ollama2cpp](https://github.com/fortalbrz/ollama2cpp) project for a simple and optimized migration from the local LLM server [ollama](https://ollama.com/) to [llama-cpp](https://llama-cpp.com/) (increase your local token generation rate by tunning algorithm).


## License

[MIT](LICENSE)

The companion project [pyllmrouter](https://github.com/fortalbrz/pyllmrouter) is MIT-licensed too.
