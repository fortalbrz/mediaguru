# Media Guru


![media guru logo](docs/img/logo.jpeg)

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
- **Social-media toolbox**: Markdown → Unicode styling, X thread splitting with exact character weighting, scheduling queue, daily scheduler (posts saved on disk, published when due), publish history, delete, account status.

> Platform rules change. [docs/api-reference.md](docs/api-reference.md) records what was verified against the official
> docs (and what was **not**). X is pay-per-use: check current prices before automating.

> Machine-readable docs for LLMs and agents: [`llms.txt`](llms.txt) (index), [`llms-full.txt`](llms-full.txt)
> (complete reference), [`docs/llms.md`](docs/llms.md) and [`AGENTS.md`](AGENTS.md).

<img alt="Follow on X" src="https://img.shields.io/badge/Follow%20us%20on%20X-000000?style=for-the-badge&logo=x&logoColor=white" height="40"></a>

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
pip install "mediaguru[app]"     # + web chat (fastapi, waitress, markdown-it-py; drafting needs [llm])
pip install "mediaguru[llm]"     # + LLM drafting: `mediaguru chat`, POST /draft (pyllmrouter)
pip install "mediaguru[arxiv]"   # + `/arxiv` (chat or a scheduler entry) and `/resume` of a PDF link (pypdf, defusedxml; includes llm)
pip install "mediaguru[all]"
```

From a clone: `uv sync` (core, the dev tools and the `api` and `mcp` extras); add `--all-extras` for `llm` and `arxiv` (drafting, the pipelines).

## Set up the platforms

![CLI config show](docs/img/cli_status.png)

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

![CLI config show](docs/img/cli_config_show.png)

General settings live in an optional TOML file, searched in this order: `--config` (root option, see [CLI](#cli)),
`$MEDIAGURU_CONFIG`, `./config.toml`, `$MEDIAGURU_HOME/config.toml` (default `~/.mediaguru/config.toml`).
Generate one with `mediaguru config init`; see [config.example.toml](config.example.toml).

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
x_tier = "free"                        # "free", "pro" or "premium"
# scheduler = """...JSON..."""         # `/scheduler DAYS` saves these posts for later, see "Scheduled posts" (top level or here)
```

Environment variables:

| Variable | Purpose |
|---|---|
| `X_CLIENT_ID`, `X_CLIENT_SECRET`, `LINKEDIN_CLIENT_ID`, `LINKEDIN_CLIENT_SECRET` | OAuth app credentials (required) |
| `X_AUTHORIZED_REDIRECT_URL`, `LINKEDIN_AUTHORIZED_REDIRECT_URL` | The redirect URL registered in the developer console (default `http://127.0.0.1:8083/<platform>/auth`). When set, the OAuth redirect is served by the FastAPI server at exactly that URL, and `mediaguru auth` starts that server if none is running on its host:port (needs `mediaguru[api]`; local `http` URLs only) |
| `MEDIAGURU_HOME` | Data dir (default `~/.mediaguru`, or `data_dir` in the config): `tokens.json`, `queue.json`, `history.jsonl`, `images/`, `arxiv/` (downloaded PDFs and summaries) and `arxiv_blacklist.json` |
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

mg = MediaGuru()  # reads config.toml + environment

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

![CLI ux](docs/img/cli_ux.png)

```text
mediaguru [--json] [--config FILE] [-v] [--version|-V] COMMAND ...   # root options go BEFORE the command
mediaguru init [--env-file F] [--dry-run]   # guided setup: platforms, credentials (.env), LLM options (config.toml)
mediaguru doctor [--fix] [--env-file F]     # diagnose config, credentials, authorization, servers, LLM; --fix repairs
mediaguru auth <x|linkedin> [--no-browser]
mediaguru post TEXT [--media PATH ...] [--alt TEXT] [--to x --to linkedin] [--visibility PUBLIC|CONNECTIONS]
                    [--file PATH] [--markdown|--plain] [--dry-run] [--generate-image PROMPT] [--fit]
mediaguru thread TEXT            # split a long text into an X thread
mediaguru chat [--yes]            # chat with an LLM that drafts LinkedIn + X posts and publishes them on request
mediaguru scheduler DAYS [--dry-run] [--yes] [--thread] [--input|-i FILE]   # draft and SAVE what the `scheduler` setting (or the JSON FILE, instead of it) lists, at its hours, for DAYS days (1-31)
mediaguru scheduled_list         # the saved posts that wait: when, subject, image (--json: id, when, subject, image)
mediaguru run_scheduler [--once] # publish the saved posts when their time comes (checks every 10 minutes, Ctrl+C stops)
mediaguru review [ID ...] [--dry] # check the saved posts against the current prompts and limits, fix them in place (every original kept as scheduled/<id>.bak-<timestamp>); --dry writes nothing; progress for each post is printed to stderr as it is reviewed; --json shows the reviewed text (drafts) and the saved one (previous); exit 1 when a post errors
mediaguru auto_response [--source mentions|timeline] [--dry] [--once] [--max-depth N] [--since-id ID]   # answer the comments on your X posts, unattended and public (try --dry --once first)
mediaguru preview TEXT           # validation, platform-formatted text and lengths (X: weighted), no network
mediaguru status                 # colour-coded authorization and account per platform + mediaguru / pyllmrouter versions, LLM provider and model, image provider and model
mediaguru delete <x|linkedin> POST_ID
mediaguru history [-n 20]
mediaguru schedule add TEXT --at "2026-12-25 09:00" [--media ...] [--to ...] [--markdown|--plain]   # the queue of one-off posts
mediaguru schedule list | cancel ID | run [--once] [--interval 30]
mediaguru serve api|mcp|app [--host 127.0.0.1] [--port 8083] [--show]
mediaguru config show | init      # show also lists the mediaguru / pyllmrouter versions and the LLM and image provider/model
```

**Authorizing on a server without a browser** (headless Ubuntu, a VM, a container): `mediaguru auth` waits for the
provider to redirect the browser to `http://127.0.0.1:8083/<platform>/auth` (the redirect URI), so the browser must
reach that port on the server. Forward it over SSH from the machine that has the browser:

```bash
ssh -L 8083:127.0.0.1:8083 user@your-server       # keep this session open
mediaguru auth x --no-browser                     # in that session: prints the "Authorize at:" URL
```

Open the printed URL in the local browser and approve; the redirect travels through the tunnel and the token is
stored on the server. Forward the port of your redirect URI if you changed it (`X_AUTHORIZED_REDIRECT_URL`,
`LINKEDIN_AUTHORIZED_REDIRECT_URL`); `mediaguru auth` prints the exact `ssh -L` command. A text browser such as lynx
cannot do the provider login. Alternatives: run `mediaguru auth` on a desktop and copy `~/.mediaguru/tokens.json`
to the server (X refresh tokens are single use, so use the token from one machine only), or seed the tokens from the
environment (`X_REFRESH_TOKEN`, `LINKEDIN_ACCESS_TOKEN`, see Configuration).

**`mediaguru init`** asks for the platforms, the OAuth credentials (secrets are typed hidden and stored in `.env`, never
shown) and the `[llm]` options, shows a review (secrets masked) and writes only after you confirm. Existing files are
backed up (`*.bak-<timestamp>`) and `.env` keeps its comments and other variables; comments of `config.toml` are not
kept. **`mediaguru doctor`** checks the config file, data dir, credentials (names only), authorization, redirect URIs,
the server host/API key, whether `.env` is git-ignored and, with `pyllmrouter` installed, whether the chosen chat and
image providers are usable. It exits 1 on errors; `--fix` repairs what it can (unreadable config, `.gitignore`).
`mediaguru --version` prints the version from `pyproject.toml`.

`--json` and `--config` are **root options**: write `mediaguru --json post "Hi" --plain` or
`mediaguru --config my.toml status`; after the subcommand they are rejected (exit 2). `--json` applies to the `post`, `status`, `history`, `scheduled_list` style commands only (the ones that print a report or a list), not to `chat`, `scheduler` or `run_scheduler`. Root help: "Publish to X and LinkedIn: post, thread, schedule (the queue.json of typed posts), serve, chat (LLM drafts and pipelines), scheduler; scheduled_list, run_scheduler and review list, publish and re-check the posts saved by /schedule or scheduler; auto_response answers the comments on the account's X posts." The `schedule` group help says it is the separate queue (`queue.json`) and points to `scheduled_list` / `run_scheduler` for the saved posts. Markdown is converted by default;
`--plain` sends the text as typed. `schedule add` queues one job per distinct platform text. `mediaguru scheduler` is a different
feature (generated posts saved on disk and published by `run_scheduler`, see [Scheduled posts](#scheduled-posts-scheduler-schedule-scheduled_list-run_scheduler)); `arxiv`, `resume` and
`common_topic` have no command of their own: they are chat commands (and can be scheduled).

Exit codes: `0` success · `1` at least one platform failed · `2` bad arguments, configuration, authorization or validation.
`schedule run --once` fits cron / Windows Task Scheduler. A due job is first claimed as `running`; if the process
dies mid-publish the job stays `running` (after an hour the next run marks it `failed`) and is **never re-posted
automatically** (check `schedule list` and the history, then re-queue by hand if it did not go out).

## Draft posts with an LLM

Needs `pip install "mediaguru[llm]"` ([pyllmrouter](https://pypi.org/project/pyllmrouter/): it uses whichever LLM you
have, such as a Claude/Gemini/Codex login, an API key, Ollama or llama.cpp).

```text
$ mediaguru chat
you > hi
Hello! How can I help?                  # free text is only a conversation: nothing is drafted or published
you > /write create a post about market risk management
[one panel per post: platform | language | length/limit]
you > /write make the X ones shorter and funnier
you > /post            # asks "Publish 4 posts (2 LinkedIn, 2 X)? [y/N]"
```

The chat starts with the mediaguru and pyllmrouter versions and the LLM and image provider/model in use. Free text is
**only a conversation**: nothing is drafted and no pipeline starts unless you type its command. `/write SUBJECT` writes a
professional LinkedIn post and an informal X post, both with plenty of emoji; `/write` again revises them. Chat commands:

| Command | What it does |
|---|---|
| `/write SUBJECT` | write the posts about SUBJECT (one per platform and language); `/write make it shorter` revises them |
| `/post [x\|linkedin] [lang ...]` | publish the drafts (all, or only those matching the filters, e.g. `/post x pt-BR`) after a confirmation (`--yes` skips it) |
| `/schedule [x\|linkedin] [lang ...] HH:MM` | save the drafts (all, or only those matching the filters) to publish at HH:MM (24 h, local; tomorrow if it has passed); nothing is sent now, [`run_scheduler`](#scheduled-posts-scheduler-schedule-scheduled_list-run_scheduler) publishes it |
| `/dry [x\|linkedin] [lang ...]` | validate against the platforms, send nothing |
| `/thread [on\|off]` | draft the X post as a thread (`x_thread_prompt`) instead of one post (`x_prompt`); without argument it toggles |
| `/image PATH \| gen [prompt] \| off` | attach a file or a generated image (see [Images](#images)) |
| `/arxiv [dry] [LINK]` | [arXiv paper](#arxiv-paper-of-the-day-arxiv): the paper you link, or one it finds |
| `/resume [dry] URI` | [summarize any link](#link-summary-resume) and post it with the original link |
| `/common_topic [dry] [trend]` | [post about a random topic](#random-topic-post-common_topic) of `common_topics`; with `trend`, about what is trending on it now (web search) |
| `/scheduler [dry] DAYS` | [draft and save the daily schedule](#scheduled-posts-scheduler-schedule-scheduled_list-run_scheduler) for DAYS days now; `run_scheduler` publishes it |
| `/help`, `/quit` (`/exit`) | show this list; leave the chat |

A leading backslash works too (`\arxiv` = `/arxiv`, easier to type on Windows). Every post is published by itself to its
own platform and a failure never stops the others. **Nothing is published without your say-so**: a chat draft goes out
only on `/post`, and the pipelines (`/arxiv`, `/resume`, `/common_topic`) show what they wrote and ask first (`mediaguru chat --yes`
skips every confirmation: `/post`, the pipelines and `/scheduler`). Answering `n` to "Publish N posts?" (`/post`, `/common_topic`, `/arxiv`, `/resume`, `/github`) offers to save the posts for later: type an `HH:MM` (same as `/schedule`) or press Enter to drop them. Scheduled posts are published later by `mediaguru run_scheduler`, without asking again. Wherever a post carries a link, the link is placed once, at the end, just before the trailing hashtags (on the last tweet of a thread; a tweet that was only the link or its `2/` number is dropped). A closing `)` that belongs to the link (Wikipedia style) is kept; trailing punctuation, markdown and quotes are removed.

Settings in the `[llm]` section of `config.toml`:

| Key | Meaning | Default |
|---|---|---|
| `languages` | e.g. `["pt-BR", "en-US"]`. The first is the primary language; the post is localized (not translated word for word) for every other one, as a native of that country would write it. Each language yields its own post on each platform | `[]`: one post per platform, in the language you write in |
| `linkedin_prompt` | style instructions for LinkedIn | built-in professional prompt |
| `x_prompt` | style instructions for a regular X post | built-in informal prompt |
| `x_thread_prompt` | style instructions for an X thread (`/thread` in the chat, `"thread": true` in REST/MCP) | built-in thread prompt |
| `x_tier` | `"free"` (280 characters), `"pro"` (4000 characters) or `"premium"` (25000) | `"free"` |
| `translator`, `translator_prompt` | `true`: with 2+ languages, a translation editor critiques each localized post against the primary one (see [Translation reviewer](#translation-reviewer)); the prompt sets its persona | `false`, built-in persona |
| `proofreader`, `proofreader_prompt` | `true`: an adversarial reviewer critiques the drafts first (see [Proofreader](#proofreader-adversarial-review)); the prompt sets the reviewer's persona | `false`, built-in persona |
| `common_topics` | topics for `/common_topic`, one string separated by `;` (see [Random topic post](#random-topic-post-common_topic)) | none |
| `image` | `true`: the LLM also writes an image prompt for the posts and `mediaguru chat` generates the picture with it (see [Images](#images)) | `false` |
| `provider`, `model` | `pyllmrouter` chat provider and model | unset: pyllmrouter's own variables, else auto-detect |
| `image_provider`, `image_model` | `pyllmrouter` image provider (`gemini`, `openai`, `antigravity`, `claude`, `codex`, `diffusers`) and model | unset: pyllmrouter's own variables, else the first usable backend |

**Provider and model variables.** Anything you leave unset in `[llm]` is decided by `pyllmrouter` from its own
environment variables, the same ones for chat and images: `LLMROUTER_PROVIDER`, the per-provider model variable
(`CLAUDE_MODEL`, `ANTHROPIC_MODEL`, `GEMINI_MODEL`, `CODEX_MODEL`, `OLLAMA_MODEL` ...), `LLMROUTER_IMAGE_PROVIDER`,
`GEMINI_IMAGE_MODEL`, `OPENAI_IMAGE_MODEL`, `DIFFUSERS_IMAGE_MODEL` and the API keys. Put them in the environment or in
`./.env` (pyllmrouter loads it by itself; see [.env.example](.env.example)). A value set in `[llm]` is passed as an
explicit argument and therefore wins over the environment. Executable paths and servers (`*_CLI_PATH`, `*_SERVER`,
`*_HOST`, `CODEX_HOME`) are ignored in `./.env` by pyllmrouter; set them in `~/.llmrouter/.env`.

The limits are always enforced: LinkedIn 3000 characters, X by tier (emoji count as 2 on X). They are appended to the
prompt by code, so a custom prompt cannot remove them. A post that is too long is sent back to the LLM once to be
shortened; if it is still too long it is flagged and cannot be published (text is never cut).
Posts that are over their limit are also shortened automatically with the LLM (up to 3 attempts, links kept exactly) when they are
drafted, published (the pipelines and `run_scheduler`; chat `/post` never fits: it refuses a draft that still has problems), saved for later and checked by `mediaguru review`; a post that cannot be
fitted stays as it was and fails as before. `run_scheduler` fits first and keeps the fitted text when a pre-flight check or a send fails, so a retry makes no new LLM call; the `done/` record holds the text that was sent, with the saved text as `fitted_from` when it was shortened; a hopeless saved post is tried again at each round (up to 3 LLM attempts each time). A shortened text is accepted only with exactly the same links (scheme-less ones such as `example.com/x` included; a case change in a bare domain also counts as a change) and no new `@mention`: a fitted text may drop mentions but never add any, full-width `＠` included. A bare domain with a TLD outside X's list is not seen as a link (X does not link it either), so it is not checked. Ctrl+C while a scheduled post is being fitted puts it back to pending untouched.
Typed text is shortened only on request: `mediaguru post "..." --fit` shortens, per platform, the text of each platform that is over *its*
limit (the others keep your text, so X and LinkedIn may get different texts), prints `x: 312 -> 278/280` per shortened platform on stderr
(`--json` stdout stays pure; the fitted text is also printed, on stderr when it is really sent; `--dry-run` shows it, not with `--json`, and sends nothing) and does not move your links. Without `--fit` an over-limit text
is refused with the hint `pass --fit to shorten it with the LLM`; if the LLM cannot shorten it the same error stays and nothing is sent.
With two languages you get four posts, so one account receives several posts in a row.

### Proofreader (adversarial review)

`proofreader = true` in `[llm]` makes every draft go through a critic before you see it: an "associate editor of a quantitative
journal with the attitude of a cynical risk manager" reads the first draft of each platform (judging it against that
platform's own `linkedin_prompt` / `x_prompt` / `x_thread_prompt` and limit) and checks consistency, accuracy, empirical coherence,
mathematical veracity and the viability of any code. Its findings go back to the model that wrote the posts, which revises them.
Set `proofreader_prompt` to change the critic's persona. If the critic finds nothing, is unavailable, or the revision no longer fits
the limits, you get the first draft. It costs extra LLM calls (one per platform plus the revision) and applies everywhere drafts are
made: `mediaguru chat`, `POST /draft`, MCP `draft_post`, `/arxiv`, `/resume` and `/common_topic`.

### Translation reviewer

`translator = true` in `[llm]` (with two or more `languages`) adds a second reviewer after the proofreader: a high-level editor
and adapter of translations compares each localized post with the primary-language original and flags calques and rigid
syntax, idioms and local conventions (dates, separators, units, tone) that were not adapted, technical terms that were translated
generically (it keeps industry-standard English such as "overfitting", or pairs the local term with the original on first use, e.g.
"reversão à média (mean reversion)"), numbers, formulas or claims that changed meaning, and inconsistent terminology. Its findings go
back to the model that wrote the posts, which revises only the localized ones. Set `translator_prompt` to change its persona. Same
safeguards as the proofreader; it costs one extra call per localized post plus the revision.

### Images

A post can carry one image, **either** a file you point to **or** one generated with `pyllmrouter` (the same image
goes to every post of the batch):

| Where | Use a file | Generate |
|---|---|---|
| `mediaguru post` | `--media PATH` | `--generate-image "a red lighthouse at dawn"` (`-g`; alt text defaults to the prompt; `--dry-run` does not generate) |
| `mediaguru chat` | `/image PATH` | `/image gen [prompt]` (no prompt: the image prompt the LLM wrote, else one built from your last message); `/image` shows it, `/image off` removes it. With `[llm] image = true` the picture is generated automatically after every draft, and `/arxiv`, `/resume` and `/common_topic` generate one for their posts and attach it to all of them (none on `dry`; if it cannot be made they post without it) |
| `POST /publish` | multipart `image` / `video` | form field `generate_image` (prompt) |
| MCP `publish_post` | `image_path` | `generate_image` (prompt) |

Giving both a file and a prompt is an error. Generation runs before anything is sent, so a failure publishes nothing.
Generated files are saved in `[server] media_dir` (when set) or `<data_dir>/images`. Needs `pip install "mediaguru[llm]"`
and at least one usable image backend (`pyllmrouter providers --images` lists them; Gemini or OpenAI keys, Antigravity,
Claude Code, Codex or local diffusers).

`/thread on` drafts the X post as a thread instead: tweets split by `---`, each within the X limit, published as a reply chain
with no image, using `x_thread_prompt` instead of `x_prompt`; LinkedIn stays a single post.

The same drafting is available as `POST /draft` (REST) and `draft_post` (MCP); they only return the drafts (plus `image_prompt` when `[llm] image` is on).

### arXiv paper of the day (`/arxiv`)

Inside `mediaguru chat`, `/arxiv` runs the `ArxivResumePost` pipeline (needs `pip install "mediaguru[arxiv]"`; it is only
a chat command, there is no `mediaguru arxiv`, but it can be a [scheduler](#scheduled-posts-scheduler-schedule-scheduled_list-run_scheduler) entry):

1. searches the newest quantitative-finance papers on [arXiv q-fin](https://arxiv.org/archive/q-fin);
2. the LLM picks the one that matters most to a quantitative researcher on a trading desk (trading, derivatives
   strategies and AI come first; see `[arxiv] topics`), never one that is already in the blacklist;
3. downloads its PDF and writes a summary of about 4000 characters (`[arxiv] summary_chars`);
4. drafts the posts (one per platform and language, with the PDF link before the hashtags; X becomes a thread when the
   summary does not fit one X post of your `x_tier`; LinkedIn stays within 3000 characters);
5. shows the paper, the summary and the posts, asks for confirmation (`--yes` skips it) and publishes;
6. adds the paper to `<data_dir>/arxiv_blacklist.json` (`~/.mediaguru` by default) so it is never posted twice. It is
   added only after at least one platform accepted a post.

`/arxiv dry` stops before sending and blacklists nothing. Give a link to process a specific paper instead of searching:
`/arxiv https://arxiv.org/pdf/2401.01234` (also `abs` links, and `/arxiv dry LINK`): steps 1-2 are skipped, the paper is
summarized and posted as usual, and a notice is shown when it is already in the blacklist. Any http(s) link to a PDF works too, including a Google Drive "view" link shared with anyone with the link
(`/arxiv https://drive.google.com/file/d/<id>/view`); its title is read from the PDF. `[arxiv]` in `config.toml`: `categories`, `topics`,
`candidates` and `summary_chars` (see `config.example.toml`). The PDF and its summary are kept in `<data_dir>/arxiv/`.

### Random topic post (`/common_topic`)

Put your recurring themes in `config.toml` as one string separated by `;`:

```toml
[llm]
common_topics = "market risk;portfolio construction;trading psychology"
```

Inside `mediaguru chat`, `/common_topic` picks one at random, drafts one post per platform and language about it (honouring
`/thread`), shows them and asks before publishing (`--yes` skips it); `/common_topic dry` only validates. `/common_topic trend` (combinable: `/common_topic dry trend`) first asks the LLM to web-search the most trending subject on the picked topic (shown before the posts) and writes about that; it needs a provider with web search (the Claude, Gemini and Anthropic backends search natively, the others get DuckDuckGo results). A scheduled entry can use it as `/common_topic trend`. It is a chat
command only (there is no `mediaguru common-topic`), though `/common_topic` can be a [scheduler](#scheduled-posts-scheduler-schedule-scheduled_list-run_scheduler) entry. It does not remember what it posted, so a topic can repeat. `common_topics` may also be a TOML list of strings.

### Link summary (`/resume`)

Inside `mediaguru chat`, `/resume URI` runs the `LinkResumePost` pipeline: it reads whatever the link points to,
summarizes it and posts the summary together with the original link. Like `/arxiv` it is a chat command only
(there is no `mediaguru resume`, REST route or MCP tool) and needs `pip install "mediaguru[llm]"`, plus
`mediaguru[arxiv]` (pypdf) only when the link is a PDF.

1. **reads** the link, which must be a well-formed `http(s)` address: a web page (HTML), a PDF, a plain-text file, a
   Google Drive "view" link (`https://drive.google.com/file/d/<id>/view`; the file must be shared with anyone with the
   link) or a post on X / Twitter (`x.com` or `twitter.com` `/<user>/status/<id>`, read through X's public oEmbed
   endpoint because the page itself needs JavaScript; a deleted or protected post is reported as such). A link with a
   user name or password is refused, and so are binary data, any other kind of file, a Google Drive file too big to be
   scanned and a page with fewer than 80 readable characters (JavaScript-only pages, login walls, scans);
2. **summarizes** it in plain text, about 2000 characters (shorter for a short source: about half of its text, and
   never longer than it). Links inside the source are dropped, and the source is treated as untrusted data;
3. **drafts** one post per platform and language (honouring `/thread`; without `/thread on` X stays a single post)
   with the original link **exactly once**, at the end, before the hashtags (on the last tweet of a thread). If the
   model decorated the link (parentheses, bold, quotes) or shortened it, it is repaired. A post may carry no other
   link: if the model adds one, the run stops before anything is sent;
4. shows the source, the summary and the posts, asks for confirmation (`--yes` skips it) and publishes.

Safety of the reader (also for `/arxiv LINK` downloads, where noted): it refuses non-public addresses (loopback, private, link-local, cloud
metadata) and re-checks every redirect hop; links with `user:password@` are refused (also for `/arxiv LINK`); a malformed address is a one-line
error. Posts may carry only the original link, matched case-insensitively and with or without `www.`. Terminal escape sequences are removed from
page titles, text and summaries, and titles are capped at 200 characters. HTML is parsed up to 5 MB and PDFs up to 300 pages; untrusted text
cannot close the prompt fences; a page built by JavaScript contributes its meta description. The log never contains the link's query string
(httpx's own INFO log lines do contain request URLs).

`/resume dry URI` stops before sending. Nothing is blacklisted or remembered, so the same link can be posted
again. For example `/resume https://x.com/HuggingModels/status/2129668957653410064`. The proofreader
applies as to every draft.

### Scheduled posts (`/scheduler`, `/schedule`, `scheduled_list`, `run_scheduler`)

Scheduling **only saves**. Nothing waits for an hour: the posts are drafted now and stored on disk with the time they are due,
and a separate command, `mediaguru run_scheduler`, publishes each one when its time comes (one per round; see below for overdue posts).

Put the daily posting plan in `config.toml` as the `scheduler` key: one **JSON string** (not a TOML array) listing, for
each entry, the local `hour` (`"HH:MM"`) and the `post` command to run, which is any of these chat commands, with its argument: `/write SUBJECT`, `/arxiv [LINK]`, `/resume LINK`, `/common_topic` or
`/common_topic trend` (with `[llm] image = true`, each scheduled post gets one generated image attached to all its platform and language versions, the first tweet of an X thread; if the image cannot be made the post is saved without it, and `--dry-run` makes none). It goes at the
top level, before the first `[section]` (or inside `[llm]`, not both):

```toml
scheduler = """
[
    {"hour": "07:00", "post": "/common_topic"},
    {"hour": "13:00", "post": "/write market risk management"},
    {"hour": "16:00", "post": "/common_topic trend"},
    {"hour": "19:00", "post": "/arxiv"}
]
"""
```

Then save the next N days, in the chat or from the shell, and start the publisher:

```text
you > /scheduler 3            # chat: the next 3 days, today included   (/scheduler dry 3 only validates)
you > /schedule x en-US 14:30 # chat: save the current drafts (here only X, en-US) for 14:30
$ mediaguru scheduler 3 [--dry-run] [--yes] [--thread] [--input|-i FILE]   # the same as /scheduler from the shell; DAYS is 1 to 31
$ mediaguru scheduled_list    # what is waiting
$ mediaguru run_scheduler     # publish the saved posts when due; leave it running (or `--once` from cron)
```

Four ways to save a post, all into `<data_dir>/scheduled/`:

- `/scheduler [dry] DAYS` and `mediaguru scheduler DAYS`: every entry of the `scheduler` setting for each of the next DAYS days,
  **today included** (`1` = today only); entries of today whose hour has passed are skipped. New posts are **appended**: nothing is planned at or before the time of the
  last post already waiting on disk (see `scheduled_list`), so running it again continues after that post (the days are counted from its
  day, or from the next one when none of its entries is left) and never doubles a slot. Times are the machine's local time.
  All the LLM and image calls happen now, not spread over the days.
- `/schedule [x|linkedin] [lang ...] HH:MM` in the chat: the drafts of the last `/write` (or those matching the filters) for the next
  HH:MM (today if still ahead, otherwise tomorrow). Not a publish: nothing is sent. It prints
  `saved for YYYY-MM-DD HH:MM: SUBJECT (mediaguru run_scheduler must be running to publish it)`, as does the HH:MM answer below.
- Answering an `HH:MM` to the "Publish N posts?" question of `/post` (the `/write` drafts), `/common_topic`, `/arxiv`, `/resume` and `/github`
  (after `n` it asks `Schedule N posts? [HH:MM]`; anything that is not a valid time saves nothing and prints `nothing sent`; a valid
  time prints only the `saved for` line).
- The web chat (`mediaguru serve app`) has `/scheduler [dry] DAYS` too: it confirms with `/post`, saves in the background and `/stop` stops it
  (`/dry` after `/scheduler` validates only).

What is saved: **every text version** (platform x language, the parts of an X thread), the subject, the image (a private copy) and
its alt text. A saved `/arxiv` paper or `/github` repository is blacklisted **when saved**, so a later entry does not pick it again.

**`mediaguru scheduler DAYS`** options:

- **`--input FILE`** (shell only; `/scheduler` in the chat has no file option): a JSON file in the same format as the `scheduler` setting, used
  **instead of** it. An unreadable file, invalid JSON or entry, or an empty list is one error line and exit 2.
- **`--dry-run`** (`dry` in the chat): nothing is saved or blacklisted; each post is still drafted (one LLM run per post) and validated
  against the platforms, one after the other.
- **`--yes`** skips the one up-front question (`Draft and save these N posts for run_scheduler to publish?`; no answer, i.e. input closed or Ctrl+C,
  prints `nothing scheduled: no confirmation ...` and exits 1; `n` exits 0).
- **`--thread`** (or `/thread on` in the chat) drafts the X posts of the `/common_topic` entries as threads; `/arxiv`
  decides by itself (a thread when the X limit is below `[arxiv] summary_chars`).
- One failing post never stops the rest: it is reported and the next one is drafted. The last line says
  `N posts saved; start run_scheduler to publish them` (a dry run: `scheduler finished: n/m posts OK (dry run, nothing saved)`); the exit code is 1
  when a post could not be saved (or on Ctrl+C: the posts already saved stay saved). If the blacklist of an `/arxiv` post could not be
  written, the remaining `/arxiv` entries without a link are skipped (they would pick the same paper).
- The plan is refused (`ConfigError`, exit 2) when a command cannot run: `/common_topic` without `common_topics`, or `/arxiv`
  without the `arxiv` extra (defusedxml and pypdf). Without a `scheduler` key (unless `--input` is given) there is nothing to run
  (`ConfigError`); DAYS outside 1 to 31 is rejected (exit 2 on the CLI, a red line in the chat; in the chat DAYS is at most 4 digits).
  It needs `mediaguru[llm]`.

**`mediaguru scheduled_list`** prints the waiting posts in chronological order: when, subject, image (`yes`/`no`); `no scheduled posts`
when there are none. `--json` (a root option: `mediaguru --json scheduled_list`) prints a list of `{id, when, subject, image}`.
It also warns (on stderr) about every `<id>.running` file older than an hour, see below.

**Cancelling a saved post:** delete `<data_dir>/scheduled/<id>.json` (and, if you like, its `images/<id>.<ext>`). The table has no id
column; get the id with `mediaguru --json scheduled_list` (`--json` goes **before** the command). A saved post stays queued across
restarts and reboots until it is published or deleted.

**`mediaguru run_scheduler [--once]`** checks the disk every 10 minutes and publishes the **oldest** saved post whose time has come, one post per round.
An overdue post (the runner was not running, the machine slept) is never dropped, but a backlog does not go out all at once: see *Overdue posts* below. It prints one
`OK` / `FAILED` line per post (with the post's error or warning), then one indented `platform: error` line per platform that failed. `--once` runs one round and exits (`1` when a post failed or only partly went out): this fits cron / Windows
Task Scheduler. Without it the command runs until Ctrl+C. It publishes without asking: the confirmation was given when the post was saved.
It needs the platforms authorized, not the LLM.

**Overdue posts.** When more than one post is due, only the oldest is published; the others are postponed, in order, to the next hours of the
`scheduler` setting (each move is logged as a warning with the old and the new time):

- A post already waiting for one of those hours moves to the following one, and so on until an hour is free. For example, with hours 07:00, 13:00
  and 19:00, and posts A, B and C overdue at 09:00: A goes out now, B moves to 13:00 and C to 19:00; a post that was waiting for 13:00 moves to
  07:00 the next day.
- A post saved for any other time (a `/schedule 12:30`, for example) keeps its time while it is not overdue.
- When nothing of the oldest post could be published it stays due and is retried every round, and the next due post is tried in its place, so
  one broken post never blocks the queue. When no post goes out, none is postponed.
- A post that crashed in the middle of sending may already be public, so it counts as the post of that round.
- Without a `scheduler` setting there are no hours to move to: the posts stay due and one goes out per round (every 10 minutes).

On disk, under `<data_dir>/scheduled/`:

| Path | Meaning |
|---|---|
| `<id>.json` | a post that waits (when, subject, all the drafts, image name, alt, created) |
| `<id>.running` | the post is being published; a runner claims it by renaming the file, so two runners never publish the same post |
| `done/<id>.json` | finished: the post plus `ok`, one result per platform, `error` and `warning` (null when none) and when it finished |
| `images/<id>.<ext>` | the saved copy of the image (kept after publishing; delete old copies by hand if you want the space back) |

A post is removed from the waiting posts **only when its publication is confirmed**. If it reached one platform and failed on the other
(say LinkedIn worked and X did not), it stays saved with just the failed drafts and `run_scheduler` retries those every 10 minutes until they
go out; the platform that worked is never posted again. The finished post, with every attempt, ends in `done/`. A thread that stopped half
way is not sent again (that would repeat its first tweets). A post whose outcome is unknown is **not** retried, because it may already be
public: a crash in the middle of sending is recorded in `done/` with `ok: false`. If Ctrl+C stops `run_scheduler` in the middle of a publish, that post is recorded in
`done/` with `ok: false` and the error `interrupted; may or may not have been posted`, and not published again. A `<id>.running` file left
behind (the process was killed, or `done/` could not be written) is not picked up again either: `scheduled_list` and every
`run_scheduler` round warn about one older than an hour; check the account, then delete the file, or rename it back to `<id>.json` to
publish it on the next round. If the saved image is gone the post is published without it (a warning is shown).

A post file can be edited by hand (it is plain JSON; a UTF-8 BOM, as Notepad or PowerShell write it, is fine). The id is the **file
name**: a copied file whose `"id"` differs from its name is skipped with a warning (remove the `"id"` key or make it match), so a copy
never publishes or moves the original. A `when` with a time zone (`2026-12-11T09:00:00Z`, `+01:00`) is converted to the machine's local
time. `image` must be a bare file name inside `scheduled/images/`; a path is refused and the post skipped with a warning. Nothing is lost when the terminal closes: unlike a waiting process, the saved posts stay on disk until a
`run_scheduler` runs.

This is **not** `mediaguru schedule add|list|cancel|run`: that is a separate queue of one-off posts you typed in advance (`queue.json`,
unchanged); the scheduler generates its posts by itself, at the hours you configured, and stores them in `scheduled/`.

### Answer comments on your X posts (`auto_response`)

`mediaguru auto_response` reads the comments that **@mention your X account** (the replies to your posts) and answers
them one at a time, in the language of the comment, with the whole thread as context and the vendored
[humanizer](src/mediaguru/humanizer_prompt.py) prompt so the reply sounds like a person: informed, humble, elegantly
funny. It needs `mediaguru[llm]` and an authorized X account. X only lets an app reply to a post that *summoned* the
account (rule of 2026-02-23), so comments that do not @mention you are left alone.

```bash
mediaguru auto_response --dry --once     # show the replies it WOULD send: nothing is sent, nothing is written
mediaguru auto_response --once           # one real cycle, then exit (exit 1 if a reply failed)
mediaguru auto_response                  # run unattended: a reply, 60 s + 0-30 s, the next one; 10 min when idle (Ctrl+C stops)
mediaguru auto_response --source timeline --max-depth 2   # find comments through your latest posts; 2 replies per conversation at most
mediaguru auto_response --since-id 1870000000000000000    # start the mentions cursor at a post id (mentions source only; comments after it are answered)
```

> **It posts publicly, with no approval step.** Always start with `--dry --once` and read the replies. The first real
> run answers nothing old: the cursor starts at your newest mention (use `--since-id` to start earlier).

- **Where its state lives**, under the data dir: `x_mentions_cursor.json` (newest mention seen), `x_users.json` (author
  cache, 30 days, only used when `min_followers > 0`) and `auto_response/state.json` (queue, what happened to each
  comment, replies per conversation). A crash never sends a reply twice: a comment that was being sent becomes `failed`
  (and counts toward its conversation's limit, since it may be public).
- **One process per data dir.** A real run holds a lock on `auto_response/.lock` (the OS releases it if the process
  dies), so a second `auto_response` on the same data dir stops with `another auto_response is running on ...` (exit
  2) instead of answering the same comment twice. A `--dry` run takes no lock. The lock is per machine: two machines
  sharing one data dir over a network drive are not protected.
- **It checks first**: before the loop it builds the LLM chat and asks X for a valid token, so a missing
  `mediaguru[llm]` or a revoked token is one error line (exit 2) rather than a failed comment.
- **Cost guards** (X is pay-per-use): with the mentions source an idle poll costs nothing thanks to the cursor; the
  timeline source reads your latest `posts` posts every poll (at the owned-read price), so it is not free when idle;
  author profiles are not read unless `min_followers > 0`; a reply never contains a link or domain (a post with a URL
  costs far more) nor an `@mention`, nor the humanizer's draft/audit labels (it is asked to rewrite once, then the
  comment is skipped; a harmless `Node.js` can cost that retry).
- **Limits**: `max_depth` (`--max-depth`, default 3) is the most replies it sends in one *conversation*: everything
  under one of your posts, across all commenters, not per person. It stops a ping-pong with a bot. Options live in `[auto_response]` of `config.toml` (`source`, `interval`, `gap`, `jitter`,
  `max_depth`, `posts`, `min_followers`; see [config.example.toml](config.example.toml)).

## REST API

![API](docs/img/api_ux.png)

```bash
mediaguru serve api            # http://127.0.0.1:8083   (no OpenAPI/Swagger pages are served)
```

### Web chat

![web chat](docs/img/web_ux.png)

`mediaguru serve app [--show]` serves the `mediaguru chat` use case as a web page (waitress). The same
commands work: free text is a plain conversation and `/write SUBJECT` drafts the posts (one card per platform and language, with the length against the
limit); `/dry`, `/post`, `/arxiv`, `/resume`, `/common_topic [dry] [trend]`, `/scheduler DAYS`, `/thread` and `/image`.
LLM text is rendered as HTML (markdown, tables) with raw HTML escaped, generated images are shown inline, and
`--show` opens the browser at the server URL. Real publishing is always two steps: a pipeline prepares the
posts, then `/post` (or the **Publish** button) sends them. Off loopback `MEDIAGURU_API_KEY` is required; open
`/?key=...` once and the browser keeps an HttpOnly cookie.

| Route | |
|---|---|
| `GET /x/auth`, `GET /linkedin/auth` | start OAuth (no `code`) / finish it (OAuth redirect URI) |
| `POST /publish` | multipart: `text`, `platforms=x,linkedin`, `alt`, `visibility`, `dry_run`, `markdown` (default true), `image`, `video`, `generate_image` (prompt of an image to generate; not with `image`/`video`) |
| `POST /draft` | JSON `{"instruction": "create a post about market risk management", "thread": false}`: LLM drafts per platform and language, nothing is published (needs `mediaguru[llm]`) |
| `GET /status`, `GET /history`, `GET /health` | |
| `DELETE /{platform}/posts/{id}` | |

```bash
curl -X POST http://127.0.0.1:8083/publish -F "text=Hello" -F "platforms=x,linkedin" -F "image=@chart.png"
```

Served by `waitress` (WSGI) through `a2wsgi`. The server can post to your real accounts: it binds loopback by default,
and a non-loopback `--host` refuses to start without `MEDIAGURU_API_KEY` (then send `Authorization: Bearer <key>`).

![web chat](docs/img/web_post.png)

Server protections (API and MCP):

* **API key on OAuth start**: when `MEDIAGURU_API_KEY` is set, starting authorization (`GET /x/auth`, `/linkedin/auth`
  without `code`) also needs the key, as `Authorization: Bearer <key>` or `?key=<key>`. Only the provider redirect
  back (with `code`) is exempt.
* **Host / Origin allowlist**: requests whose `Host` or `Origin` is not an expected one (the configured host and
  `public_url`) are rejected, against DNS rebinding and cross-site POSTs from a browser.
* **Callback bound to the browser**: the OAuth callback is accepted only from the browser that started the flow
  (a cookie set at start), so a forged link cannot attach someone else's account.

## MCP server

![MCP](docs/img/mcp_ux.png)

```bash
mediaguru serve mcp            # streamable HTTP at http://127.0.0.1:8083/mcp
```

Tools: `publish_post`, `delete_post`, `status`, `history`, `preview_post`, `draft_post` (LLM drafts, publishes nothing). `publish_post` converts Markdown by
default (`markdown=true`). `generate_image` (a prompt) attaches a generated image instead of `image_path`. Its `image_path` may be confined to a directory with `[server] media_dir` in the config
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
tests need `MEDIAGURU_LIVE_AUTH=1`. They **publish publicly and X bills per post**: use a test account. The live tests of the
LLM and of the pipelines (`/arxiv`, `/resume`, `/common_topic`, `/scheduler`) are dry runs: they spend LLM calls but post and
blacklist nothing. Details in [docs/development.md](docs/development.md).

## Project docs

| | |
|---|---|
| [docs/architecture.md](docs/architecture.md) | design, modules, flows, decisions |
| [docs/development.md](docs/development.md) | setup, conventions, testing, live-test rules |
| [docs/api-reference.md](docs/api-reference.md) | verified X / LinkedIn API facts |
| [llms.txt](llms.txt), [llms-full.txt](llms-full.txt) | machine-readable index and full reference for LLMs |
| [docs/llms.md](docs/llms.md), [AGENTS.md](AGENTS.md) | map and rules for AI agents |


## Author

**[Jorge Albuquerque](mailto:quantamentalguy@gmail.com)**, Ph.D. [ [LinkedIn](https://www.linkedin.com/in/jorgealbuquerque) ] [ [X](https://x.com/quantamentalguy) ]

 - GitHub: [fortalbrz/mediaguru](https://github.com/fortalbrz/mediaguru)
- Companion project: [fortalbrz/pyllmrouter](https://github.com/fortalbrz/pyllmrouter) (the LLM layer, reusable in other projects)

Also, check out the [ollama2cpp](https://github.com/fortalbrz/ollama2cpp) project for a simple and optimized migration from the local LLM server [ollama](https://ollama.com/) to [llama-cpp](https://llama-cpp.com/) (increase your local token generation rate by tunning algorithm).


## License

This repository is licensed by type of file:

- **Source code** (including scripts, build, CI and configuration files, and the code snippets in the documentation):
  [Apache License 2.0](LICENSE-APACHE).
- **Everything else** (documentation, texts, diagrams and images):
  [Creative Commons Attribution 4.0 International (CC BY 4.0)](LICENSE-CC-BY).
- **Third-party exception**: [`src/mediaguru/humanizer_prompt.py`](src/mediaguru/humanizer_prompt.py) contains the prompt of
  [humanizer](https://github.com/blader/humanizer), Copyright (c) 2025 Siqi Chen, under the [MIT License](LICENSES/MIT.txt).

When you reuse or redistribute this project, keep the copyright notices, the [NOTICE](NOTICE) file and the attribution
to the author with a link to this repository. [REUSE.toml](REUSE.toml) maps every file to its licence.

The companion project [pyllmrouter](https://github.com/fortalbrz/pyllmrouter) is licensed separately (MIT).
