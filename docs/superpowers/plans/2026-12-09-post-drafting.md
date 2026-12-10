# Post Drafting (LLM chat, languages, REST/MCP one-shot) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `mediaguru chat` drafts LinkedIn + X posts (per configured language) with `pyllmrouter`, lets the user refine and publish them; the same one-shot drafting is exposed as `POST /draft` (REST) and `draft_post` (MCP).

**Architecture:** One new module `mediaguru/drafting.py` owns prompts, the reply parser, limit validation and the one-shot retry; CLI, REST and MCP are thin callers. `pyllmrouter` is imported lazily (extra `llm`). Publishing reuses `MediaGuru.post`, one call per (platform, language) post.

**Tech Stack:** Python 3.12, typer/rich, FastAPI, FastMCP, `pyllmrouter` (`create_chat`, `BaseChat.achat`, `set_system_message`), pytest.

**Spec:** Design approved in the conversation of 2026-12-09 (no separate doc); its decisions are the "Global Constraints" below.

## Global Constraints

- Config lives in `[llm]` of `mediaguru.toml`: `provider`, `model` (optional, default auto-detect), `languages = ["pt-BR", "en-US"]` (BCP-47 `xx` or `xx-YY`, duplicates dropped, first = primary language), `linkedin_prompt`, `x_prompt` (optional style prompts, built-in defaults), `x_tier = "free" | "pro" | "premium"` (default `free`), `image = false` (stored only, not used yet).
- Limits: LinkedIn **3000 always** (appended by code to the system prompt, never removable by a custom prompt); X **280** (`free`) or **25000** (`premium`), measured with `x_weighted_length` (emoji = 2). Verify the 25000 figure in `docs/api-reference.md`; add it there.
- Never truncate model text. Over-limit drafts get **one** "shorten" retry, then are flagged (`Draft.problems`); REST/MCP raise `ValidationError`, CLI refuses to publish flagged drafts.
- Posts are LinkedIn: professional, X: informal; both emoji-heavy. Non-primary languages are *localized for a native of the target country* (natural, colloquial, local idioms/formats), not translated word for word. One LLM call produces all languages and platforms, reply markers `===LINKEDIN:pt-BR===` / `===X:en-US===` (no `:lang` part when no languages are configured).
- Result unit: `Draft(platform, language | None, text, length, limit, problems)`; 2 languages x 2 platforms = 4 posts, each published by its own `MediaGuru.post(text, to=[platform])`.
- AGENTS.md: raise `ConfigError`/`ValidationError` before I/O; errors from publishing come back as `PostResult`; core imports must not need `pyllmrouter`/`fastapi`/`fastmcp`; tests offline (inject a fake chat), coverage >= 90 %; commit only when the user asks; CI order `uv run ruff format .` -> `uv run ruff check . --fix` -> `uv run pyrefly check` -> `uv run pytest -x`.

## Review Focus

- Model reply missing a marker / extra text before the first marker / duplicated marker: clear `ValidationError`, never a partial result.
- `languages = []` or unset: single post per platform, marker without language.
- Invalid tag (`"pt_BR"`, `"portuguese"`) or `x_tier = "gold"`: `ConfigError` at load.
- Custom `linkedin_prompt` that says "write 10000 characters": the 3000 limit text is still in the system prompt and validation still flags.
- X premium tier: publishing a 1000-char post must pass `XPlatform.validate` (otherwise drafting would allow what publishing rejects).
- `/post` with filter matching nothing (`/post es-ES`): message, nothing sent. One platform failing does not stop the others.
- `pyllmrouter` not installed: `ConfigError` mentioning `pip install "mediaguru[llm]"`.

---

### Task 1: Settings (`[llm]`) and X tier limit

**Files:**
- Modify: `src/mediaguru/config.py` (`Settings`, `_build`), `src/mediaguru/platforms/x.py` (`XPlatform.validate`), `src/mediaguru/cli.py` (`EXAMPLE_TOML`, `LIMITS` use), `mediaguru.example.toml`, `docs/api-reference.md`
- Test: `tests/test_config.py`, `tests/platforms/test_x.py`

**Interfaces:**
- Produces on `Settings` (frozen dataclass fields, all defaulted): `languages: tuple[str, ...] = ()`, `llm_provider: str | None = None`, `llm_model: str | None = None`, `linkedin_prompt: str | None = None`, `x_prompt: str | None = None`, `x_tier: str = "free"`, `create_image: bool = False`; property `x_limit -> int` (280 / 4000 / 25000); constants `X_LIMITS = {"free": 280, "pro": 4000, "premium": 25000}`, `LINKEDIN_LIMIT = 3000` in `config.py`.

- [ ] **Step 1: Write failing tests**: `test_llm_section_defaults`, `test_llm_section_parsed` (all keys from a TOML file, `languages` de-duplicated, order kept), `test_bad_language_tag_raises_config_error` (`"pt_BR"`, `"portuguese"`), `test_bad_x_tier_raises`, `test_x_limit_by_tier` (280 / 25000); in `test_x.py`: `test_validate_premium_allows_long_post` (1000-char text valid with `x_tier="premium"` and `x_tier="pro"`, invalid with free).
- [ ] **Step 2: Run** `uv run pytest tests/test_config.py tests/platforms/test_x.py -x --no-cov`; expect FAIL.
- [ ] **Step 3: Implement** the fields/property in `Settings`, parse `raw.get("llm", {})` in `_build` (language regex `^[a-z]{2,3}(-[A-Z]{2})?$`, tier in `X_LIMITS`, `image` must be bool), make `XPlatform.validate` compare to `self.settings.x_limit`, and make `cli.py` `LIMITS`/`_length` use settings (X value from `settings.x_limit`). Add `[llm]` block (commented examples) to `mediaguru.example.toml` and the same text to `EXAMPLE_TOML`; add the premium limit to `docs/api-reference.md` (mark verification status honestly).
- [ ] **Step 4: Run** the same command plus `uv run pytest tests/test_cli.py -x --no-cov`; expect PASS.

### Task 2: `drafting.py` (core)

**Files:**
- Create: `src/mediaguru/drafting.py`
- Test: `tests/test_drafting.py`

**Interfaces:**
- Consumes: `Settings` from Task 1; `mediaguru.platforms.build(name, settings)` and `Platform.validate`; `x_weighted_length`.
- Produces:
  - `@dataclass(frozen=True, slots=True) class Draft: platform: str; language: str | None; text: str; length: int; limit: int; problems: tuple[str, ...] = ()` with `ok` property and `to_dict()`.
  - `class ChatLike(Protocol)`: `def set_system_message(self, text: str) -> None`, `async def achat(self, prompt: str) -> str`.
  - `def default_chat(settings: Settings) -> ChatLike` (lazy `from pyllmrouter import create_chat`; `ImportError` -> `ConfigError('... pip install "mediaguru[llm]"')`; `LLMError` -> `ConfigError`; passes `settings.llm_provider`, `settings.llm_model`).
  - `def build_system(settings: Settings) -> str`: base rules + per-platform prompt (config or built-in default) + the limits + localization rules + marker format.
  - `def parse_reply(reply: str, platforms: Sequence[str], languages: Sequence[str]) -> list[tuple[str, str | None, str]]` (raises `ValidationError` on missing/duplicate markers).
  - `class DraftSession(settings: Settings, chat_factory: Callable[[Settings], ChatLike] | None = None)` with `async adraft(self, instruction: str) -> list[Draft]` (keeps chat history across calls; one shorten retry) and `def ensure_valid(drafts: list[Draft]) -> list[Draft]` (module function; raises `ValidationError` listing every problem).
  - `def draft(settings, instruction, chat_factory=None) -> list[Draft]` sync one-shot using `asyncio.run`.

- [ ] **Step 1: Write failing tests** with a `FakeChat` (scripted replies list, records prompts and system message): `test_system_prompt_contains_limits_even_with_custom_prompt`, `test_default_prompts_used_when_unset`, `test_parse_reply_languages_and_platforms`, `test_parse_reply_without_languages`, `test_parse_reply_missing_marker_raises`, `test_parse_reply_duplicate_marker_raises`, `test_draft_computes_length_and_limit` (X length via weighted emoji = 2, limit from tier), `test_over_limit_triggers_one_retry_and_recovers`, `test_still_over_limit_after_retry_is_flagged_not_truncated`, `test_ensure_valid_raises_listing_platform_and_language`, `test_session_keeps_history_between_calls` (same FakeChat reused), `test_localization_instruction_names_each_target_language`, `test_default_chat_without_pyllmrouter_raises_config_error` (monkeypatch `sys.modules["pyllmrouter"] = None`).
- [ ] **Step 2: Run** `uv run pytest tests/test_drafting.py -x --no-cov`; expect FAIL (module missing).
- [ ] **Step 3: Implement** `drafting.py` to the interfaces above. Retry prompt: list each over-limit `platform/lang: length/limit` and ask to resend ALL posts in the same marker format, shortened only where needed. Primary language = `languages[0]`; the user turn is `instruction` plus (when languages) "Write the original in <primary>; localize for <others> as a native would...". Platforms come from `settings.platforms`. Use `logging` lazily; never log secrets (none involved).
- [ ] **Step 4: Run** `uv run pytest tests/test_drafting.py -x --no-cov`; expect PASS.

### Task 3: `mediaguru chat` CLI

**Files:**
- Modify: `src/mediaguru/cli.py` (new command `chat`)
- Test: `tests/test_cli.py` (or new `tests/test_cli_chat.py` if the file is unwieldy)

**Interfaces:**
- Consumes: `DraftSession`, `Draft` (Task 2), existing `_mg`, `_guard`, `_show_report`, `MediaGuru.post`.
- Produces: command `chat` (option `--yes/-y` skips the y/N confirm for tests/automation); pure helper `_select(drafts: list[Draft], tokens: list[str]) -> list[Draft]` (tokens: platform names and/or language tags, case-insensitive; no tokens = all).

- [ ] **Step 1: Write failing tests** (CliRunner with `input=`, `DraftSession` replaced by a fake via monkeypatching `cli.DraftSession`, `MediaGuru` fake as already done in this file): `test_chat_shows_drafts_with_counts`, `test_chat_post_publishes_every_draft_per_platform` (4 calls, `to=[platform]`, confirm `y`), `test_chat_post_declined_sends_nothing`, `test_chat_post_filter_platform_and_language` (`/post x pt-BR`), `test_chat_post_filter_matching_nothing_sends_nothing`, `test_chat_dry_validates_only` (`dry_run=True`), `test_chat_refuses_flagged_drafts`, `test_chat_one_failure_does_not_stop_others`, `test_chat_quit_and_eof_exit_zero`, `test_select_helper`.
- [ ] **Step 2: Run** `uv run pytest tests/test_cli.py -k chat -x --no-cov`; expect FAIL.
- [ ] **Step 3: Implement** `chat`: loop on `typer.prompt`; lines starting with `/` are commands (`/post`, `/dry`, `/quit`, `/help`), anything else goes to `session.adraft` and the drafts are rendered (rich panel per draft: `platform - language - length/limit`, problems in red). `/post` asks "Publish N posts (a LinkedIn, b X)? [y/N]" unless `--yes`, then publishes each draft sequentially, printing one result line each; exit code 1 if any failed (as `post`). Errors from the session are shown as one red line and the loop continues.
- [ ] **Step 4: Run** `uv run pytest tests/test_cli.py -x --no-cov`; expect PASS.

### Task 4: REST `POST /draft` and MCP `draft_post`

**Files:**
- Modify: `src/mediaguru/server/routes.py` (`async def draft`), `src/mediaguru/server/api.py`, `src/mediaguru/server/mcp.py` (tool + instructions text), module docstrings
- Test: `tests/server/test_api.py`, `tests/server/test_mcp.py`

**Interfaces:**
- Consumes: `drafting.DraftSession`, `drafting.ensure_valid`.
- Produces: `async def draft(mg: MediaGuru, instruction: str) -> dict[str, object]` returning `{"ok": True, "posts": [Draft.to_dict(), ...]}`; raises `ValidationError` for empty instruction / flagged drafts, `ConfigError` for LLM setup problems. REST: JSON body `{"instruction": str}` -> 200, errors map to the existing 400/422 handlers. MCP: `draft_post(instruction: str) -> dict`, errors as `{"ok": False, "error": ...}`. Neither publishes anything.

- [ ] **Step 1: Write failing tests** (monkeypatch `mediaguru.drafting.default_chat` to a fake): `test_api_draft_returns_posts`, `test_api_draft_requires_api_key_when_set`, `test_api_draft_over_limit_is_422`, `test_api_draft_missing_instruction_is_422`, `test_api_draft_publishes_nothing` (FakePlatform.published empty), `test_mcp_lists_draft_post_tool` (update the existing tool-count test), `test_mcp_draft_post_ok`, `test_mcp_draft_post_error_is_dict`.
- [ ] **Step 2: Run** `uv run pytest tests/server -k draft -x --no-cov`; expect FAIL.
- [ ] **Step 3: Implement** `routes.draft`, the FastAPI route (inherits the API-key middleware; check the body is a JSON object with a string `instruction`), and the MCP tool wrapped by `_guard`.
- [ ] **Step 4: Run** `uv run pytest tests/server -x --no-cov`; expect PASS.

### Task 5: Docs, README, install, full CI

**Files:**
- Modify: `README.md`, `docs/llms.md` (map table, public API, invariants), `docs/architecture.md`, `docs/development.md`, `pyproject.toml` (only if the `llm` extra needs a `[tool.uv.sources]` entry for local dev)

- [ ] **Step 1:** Document: `[llm]` keys table, languages behaviour, `mediaguru chat` session example and slash commands, `POST /draft` + `draft_post` examples, the "drafts are not auto-published" note, the multi-post-per-account note, install `pip install "mediaguru[llm]"`. Add `drafting.py` to the "Where to change what" table of `docs/llms.md`.
- [ ] **Step 2:** Make `pyllmrouter` importable for dev (`uv sync --all-extras`; if the package is not on the index use `uv pip install -e D:/dev/git/llmrouter`, without committing a machine-specific path).
- [ ] **Step 3: Run** the CI order: `uv run ruff format .`, `uv run ruff check . --fix`, `uv run pyrefly check`, `uv run pytest -x`; expect all green and coverage >= 90 %.
- [ ] **Step 4:** `graphify update src` (never `.`).
