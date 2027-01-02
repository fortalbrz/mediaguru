# Development guide

## Setup

```bash
uv sync                      # core + dev group (includes the api and mcp extras)
uv sync --all-extras         # also llm (pyllmrouter) and arxiv (pypdf, defusedxml): drafting, the pipelines
cp .env.example .env         # fill in credentials; .env is git-ignored
uv run mediaguru --help
```

`uv` only (never bare `pip`); commit `uv.lock`. Python ≥ 3.12.

## The loop

`make help` lists shortcuts (`make check` = the CI order below, `make live`, `make api`, `make mcp`, `make graph`).

```bash
uv run ruff format . && uv run ruff check . --fix && uv run pyrefly check && uv run pytest -x
```

This is also the CI failure fix order. Tool-enforced style lives in [`ruff.toml`](../ruff.toml) and
[`pyproject.toml`](../pyproject.toml); do not restate it in prose. Highlights that bite: absolute imports only,
Google docstrings on public API, lazy `%` logging, no `print` (use `typer.echo`/`rich` in `cli.py`), no boolean
positional parameters (use keyword-only `*`).

## Conventions

* **Errors**: raise `ConfigError` / `AuthError` / `ValidationError` *before* any network I/O; once I/O started,
  return `PostResult(ok=False, error=...)` (see [architecture.md](architecture.md) section 1). Error text must never
  contain a token, a secret or a full request header; `http.send` truncates bodies.
* **Concurrency**: platforms are stateless; do not add module-level mutable state. Share one `httpx.AsyncClient`
  per operation, pass it down.
* **Logging**: one `logger = logging.getLogger(__name__)` per module; `logging.basicConfig` only in `__main__`.
* **New platform**: subclass `platforms.base.Platform`, register in `platforms.registry.build`, add it to
  `config.PLATFORMS`, add its credential prefix to `Settings.credentials` and `TokenStore`, write a
  `tests/platforms/test_<name>.py` with `MockTransport`, and a live test.
* **Read [api-reference.md](api-reference.md) before changing request shapes.** If you learn something new from a
  live run, update it (and mark what you verified).

## Tests

| Kind | Where | Runs | Rules |
|---|---|---|---|
| Unit | `tests/` (pipelines in `tests/pipelines/`) | default `uv run pytest` | offline; inject `httpx.MockTransport`; `tmp_path` for the data dir; coverage ≥ 90 % |
| Live | `tests/live/`, `@pytest.mark.live` | `uv run pytest -m live --no-cov -s tests/live` | real accounts, opt-in |

LLM drafting tests inject a fake chat (`DraftSession(settings, chat_factory=...)` or monkeypatch `mediaguru.drafting.default_chat`); no test calls a real LLM. The pipeline tests (`tests/pipelines/`) also use `httpx.MockTransport` for arXiv, the pages and X's oEmbed, and never sleep: `SchedulerPost` takes injectable `now`, `store` (a `ScheduledStore` on `tmp_path`) and `runners` (fake pipelines) and only saves; `run_due` / `run_forever` (`pipelines/scheduled_runner.py`) take `now` and `sleep` (a fake clock that the fake sleep advances) and `rounds`.

Tests clear every `pyllmrouter`/credential variable per test (`ISOLATED_PREFIXES` in `conftest.py`): importing `pyllmrouter` loads `./.env` into `os.environ`, which would otherwise leak into later tests.

TDD: failing test first; every bug fix gets a regression test. Run a single module with `--no-cov` while iterating
(the 90 % gate only makes sense on the full suite).

### Live testing

Live tests exercise authorization, `whoami`, text/image/video posting and deletion against the real services.
They are **never** part of the default run and **skip themselves** (never fail) when prerequisites are missing.

Prerequisites per platform: the two client env vars **and** an authorized token (`uv run mediaguru auth x`,
`uv run mediaguru auth linkedin`, done once, interactive) or `*_ACCESS_TOKEN` / `*_REFRESH_TOKEN` env seeds (X: with a refresh token the 2-hour access token renews itself).

```bash
uv run pytest -m live --no-cov -s tests/live                 # everything that is ready
uv run pytest -m live --no-cov -s tests/live -k linkedin     # one platform
MEDIAGURU_LIVE_AUTH=1 uv run pytest -m live --no-cov -s tests/live/test_live_auth.py   # opens the browser
MEDIAGURU_LIVE_VIDEO=/path/to/small.mp4 uv run pytest -m live --no-cov -s tests/live   # also run video tests
```

LLM drafting has its own live file, `tests/live/test_live_llm.py`: it only calls the LLM that `pyllmrouter` finds
(or `[llm] provider`/`LLMROUTER_PROVIDER`), publishes nothing, needs no X/LinkedIn credentials and skips without
`mediaguru[llm]` or a usable provider. It spends a few short completions per run, plus one real image generation (skips without a usable image backend: `pyllmrouter providers --images`). The values in `./.env` (e.g. `LLMROUTER_PROVIDER`, `LLMROUTER_IMAGE_PROVIDER`) steer which backends the live run uses.

```bash
uv run pytest -m live --no-cov -s tests/live/test_live_llm.py
```

The pipelines have `tests/live/test_live_pipelines.py`: `/arxiv`, `/common_topic`, `/resume` (a Drive file, an X post, a web page) and `/scheduler`, all with the proofreader on and as **dry runs**
(real arXiv, Drive, X oEmbed, LLM and the platforms' own validation, so X/LinkedIn credentials and tokens are needed; nothing is posted or blacklisted). It needs `mediaguru[arxiv]`
and spends several LLM calls per test; a prerequisite that is missing, or a link that cannot be read from this machine, skips.

```bash
uv run pytest -m live --no-cov -s tests/live/test_live_pipelines.py
```

`tests/live/test_x_read_live.py` covers the read endpoints behind `mediaguru auto_response`: `whoami`, then five mentions and five timeline posts of the real account (reads only, it posts nothing, about a cent of owned reads; skips without an authorized X token). Run it on purpose and record what it prints for the UNVERIFIED items of `docs/api-reference.md` section 9.

```bash
uv run pytest -m live --no-cov -s tests/live/test_x_read_live.py
```

Video live tests are opt-in: without `MEDIAGURU_LIVE_VIDEO=<path to a small .mp4>` they skip (a valid MP4 cannot be
built portably in code).

Safety rules for live tests: unique text (`mediaguru live test <uuid>`), **no URLs** (X bills URL posts 13x more),
always delete what was created in `finally`, keep media tiny (generated 1x1 PNG; a short MP4 you supply via `MEDIAGURU_LIVE_VIDEO`), never print tokens. X is pay-per-use: a full live run costs a few cents; set a spending limit in the
console. Live runs publish to the real, public account.

## Servers during development

```bash
uv run mediaguru serve api    # http://127.0.0.1:8083  (no OpenAPI/Swagger pages)
uv run mediaguru serve mcp    # http://127.0.0.1:8083/mcp
uv run mediaguru serve app --show   # web chat at http://127.0.0.1:8083/ (opens the browser)
# authorize in a browser:      http://127.0.0.1:8083/linkedin/auth  and  /x/auth
```

Register `http://127.0.0.1:8083/x/auth` and `http://127.0.0.1:8083/linkedin/auth` as redirect URIs.

## Git

Branch `feat/…`, `fix/…`, `chore/…`; conventional commits; never commit to `main`; commit only when asked.
`notes/` is private scratch space: never read, copy from, or reference it in code or docs.

## Licensing

Code is Apache-2.0, everything else CC-BY-4.0 (README, section License; background in [licenses.md](licenses.md)).
`REUSE.toml` maps every file to its licence: a new file outside its patterns fails the `reuse` workflow. Third-party
code keeps its own licence: add an SPDX header to the file, its text to `LICENSES/`, an entry to `NOTICE`, the
identifier to `license` in `pyproject.toml` and the file name to `ALLOWED_LICENSES` in `scripts/check_licenses.py`.

```bash
uvx --from "reuse[charset-normalizer]" reuse lint   # every file has a licence and a copyright
uv run python scripts/check_licenses.py
uvx pre-commit install                # optional: runs both before each commit
```

## Release checklist

1. CI order green, coverage ≥ 90 %.
2. Live suite run by a human against sandbox accounts.
3. Bump `version` in `pyproject.toml` and `mediaguru/__init__.py` together.
4. `uv build`, then publish.
