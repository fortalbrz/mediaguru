# AGENTS.md

Guidelines for any agent, human or AI, working on `mediaguru` (a single lightweight Python package that publishes
to X/Twitter and LinkedIn).

> **Operating model.** Publishing is a **non-stop batch**. A failing platform, file or scheduled item must
> **never** abort the others. Problems found *before* work starts (configuration, missing authorization,
> invalid post) raise; everything that fails *during* publishing is logged and returned as a sentinel
> (`PostResult(ok=False, error=...)`).

The configs own the tool-enforced conventions; do not restate them here:

- [`ruff.toml`](ruff.toml): style, naming, Google docstrings, lazy `%`-logging, security rules.
- [`pyproject.toml`](pyproject.toml): dependencies and extras, pytest, the `live` marker, the 90 % coverage gate, pyrefly.

Map and public API: [docs/llms.md](docs/llms.md). Architecture: [docs/architecture.md](docs/architecture.md).
Workflow and testing: [docs/development.md](docs/development.md). Verified X/LinkedIn API facts:
[docs/api-reference.md](docs/api-reference.md).

## 1. Principles

| Principle | Meaning here |
|---|---|
| Simple interface | `MediaGuru().post("text", media="img.png")` must keep working; the CLI mirrors it. |
| Secrets in env | Client IDs/secrets only from environment variables. Never log or return tokens. |
| Live testing | Everything that talks to X or LinkedIn (authorization included) has a live test. Live tests are opt-in and clean up after themselves. |
| Resilience | Two error tiers (see operating model). |
| Simplicity | Few files; no framework the task does not need. |
| `notes/` is private | Never read, list, grep, copy from or reference `./notes`. |
| Suppression comments | **Never remove, rewrite or "clean up" an existing `# noqa` (or `# ruff: ignore[...]`) comment**, not by hand and not through `ruff --fix`; `ruff.toml` ignores `unused-noqa` and `noqa-comments` so the fixer leaves them alone. Add a new one only when a rule really fires. |

## 2. Stack

`httpx` (async, pooled) for every remote call; `typer` + `rich` for the CLI; optional `fastapi` / `fastmcp`
served by `waitress` through `a2wsgi` (extras `api`, `mcp`; imported lazily). No `tweepy`/`requests`.

## 3. Packages

`uv` only: `uv sync`, `uv add pkg`, `uv add --dev pkg`, `uv run tool`. Commit `uv.lock`. Never bare `pip`.

## 4. Errors and logging

- **Raise** (`ConfigError`, `AuthError`, `ValidationError`) before any network I/O.
- **Return a sentinel** once I/O has started; `MediaGuru` is the only layer that converts exceptions to results.
- Error text never contains tokens, secrets or request headers.
- One `logging.getLogger(__name__)` per module; `logging.basicConfig` only in `mediaguru.__main__`.

## 5. Concurrency

Everything is `async`; platforms are stateless and pure (client, token, post passed in). Concurrency is
`asyncio.gather` over platforms with one shared `httpx.AsyncClient` per operation.

## 6. Testing

- Test first (TDD). `uv run pytest`; coverage stays >= 90 %.
- Default tests never touch the network: inject `httpx.MockTransport` via `MediaGuru(http=...)`, use `tmp_path`.
- Live tests carry `pytest.mark.live`, are deselected by default, skip when prerequisites are missing, use unique
  URL-free text and delete what they create. Run on purpose: `uv run pytest -m live --no-cov -s tests/live`.
- Every bug fix needs a regression test.

## 7. Git workflow

- Never commit directly to `main`. Branch as `feat/`, `fix/` or `chore/`; conventional commits.
- Commit only when the user asks.
- CI failure fix order: `uv run ruff format .` -> `uv run ruff check . --fix` -> `uv run pyrefly check` -> `uv run pytest -x`.

## 8. Skills for AI agents

Agents that support skills use them; others follow the same workflow by hand.

| Skill | When |
|---|---|
| `superpowers:brainstorming` | Before any new feature, command or behaviour change. |
| `superpowers:writing-plans` | Multi-step task, before touching code. |
| `superpowers:test-driven-development` | Every feature and bug fix. |
| `superpowers:systematic-debugging` | Any bug or failing test, before proposing a fix. |
| `superpowers:verification-before-completion` | Before claiming done: run the CI order and show output. |
| `superpowers:requesting-code-review` | When a feature is complete. |
| `superpowers:finishing-a-development-branch` | When the branch is green. |

**graphify**: for "where is / what calls" questions query `graphify-out/` first when it exists
(`graphify query "<question>"`). After structural changes run `graphify update src` (never `.`: it would scan `notes/`) and update
[docs/llms.md](docs/llms.md). Never point graphify at `notes/`.
