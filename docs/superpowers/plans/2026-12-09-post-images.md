# Post images (pyllmrouter 0.4.5) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Posts can carry an image that is either a local file or generated with `pyllmrouter`; provider/model of the chat LLM and of the image generator are optionally configurable (toml, else pyllmrouter's own environment variables).

**Architecture:** New `mediaguru/images.py` wraps `pyllmrouter.agenerate_image` (lazy import, errors -> `ConfigError`, file saved under `media_dir` or `<data_dir>/images`). `post`, `chat`, REST `/publish` and MCP `publish_post` get a "generate image from this prompt" option next to the existing "attach this file" option. `[llm] image = true` makes drafting also produce an image prompt (`===IMAGE===` block) so chat can generate the picture automatically.

**Tech Stack:** pyllmrouter >= 0.4.5 (`agenerate_image`, `GeneratedImage.save/.suffix`), typer, FastAPI, FastMCP.

**Spec:** the user's request of 2026-12-09 (4 points); decisions below.

## Global Constraints

- Dependency: `llm = ["pyllmrouter>=0.4.5"]` (no `image` extra: that one pulls torch).
- Config in `[llm]`: existing `provider`, `model`, `image`; new `image_provider`, `image_model`. Unset = nothing is passed and pyllmrouter's own variables decide (`LLMROUTER_PROVIDER`, per-provider `*_MODEL`, `LLMROUTER_IMAGE_PROVIDER`, `GEMINI_IMAGE_MODEL`/`OPENAI_IMAGE_MODEL`/`DIFFUSERS_IMAGE_MODEL`). Set in toml = explicit argument, which pyllmrouter ranks above env.
- Image source is exclusive per post: a path (`--media`, `image`/`image_path`) OR a generation prompt (`--generate-image`, `generate_image`). Both -> `ValidationError`.
- Generation happens before any platform I/O; failure raises (`ConfigError`), nothing is published. Alt text defaults to the prompt (<= 300 chars).
- Generated files: `settings.media_dir` if set (so MCP confinement still holds) else `<data_dir>/images`, named `image-<8 hex>.<suffix>`.
- AGENTS.md rules (errors tiers, offline tests with a fake generator, coverage >= 90 %, CI order, commit only on request). `.env` is git-ignored: only variable *names* are ever shown in output.

## Tasks

### Task 1: dependency, settings, `.env`
- Modify `pyproject.toml` (`pyllmrouter>=0.4.5`), `uv.lock` (`uv lock --refresh`), `config.py` (`image_provider`, `image_model` from `[llm]`), `mediaguru.example.toml`, `cli.py` `EXAMPLE_TOML`, `.env.example` (names only).
- Append to the git-ignored `.env` the variables of `D:\dev\git\llmrouter\.env` that are missing (never overwrite, skip malformed names).
- Tests: `test_config.py` (new keys parsed, default None).

### Task 2: `images.py`
- `async def agenerate_image(settings: Settings, prompt: str, *, directory: Path | None = None) -> GeneratedFile`, `def generate_image(...)` sync, `@dataclass(frozen=True) GeneratedFile(path, provider, model, prompt)`, `def alt_for(prompt: str) -> str`.
- Tests: fake `pyllmrouter` module; saved under media_dir / data_dir/images; provider/model forwarded (None when unset); `LLMError` -> `ConfigError`; blank prompt -> `ValidationError`; missing package -> `ConfigError` naming `mediaguru[llm]`.

### Task 3: drafting returns an image prompt
- `drafting.py`: marker regex accepts `IMAGE`; system prompt + reminder include `===IMAGE===` only when `settings.create_image`; `DraftSession.image_prompt: str | None` set each turn; `routes.draft` returns `image_prompt` when present.
- Tests: parse with/without IMAGE (the IMAGE text never leaks into the last post), prompt only when enabled, REST/MCP include it.

### Task 4: `post` CLI option and chat `/image`
- `post --generate-image PROMPT` (exclusive with `--media`); chat: `/image PATH`, `/image gen [PROMPT]`, `/image off`, `/image` (status); `[llm] image = true` auto-generates after each draft turn (failure = warning, chat continues); `/post` and `/dry` attach the chosen image to every post.
- Tests with fake generator and `FakeMG` (media passed to `mg.post`).

### Task 5: REST and MCP publish
- `routes.publish(..., generate_image: str | None = None)`; REST form field `generate_image`; MCP `publish_post(generate_image=...)`; exclusive with upload / `image_path`.
- Tests: image generated and attached (FakePlatform sees `media`), exclusivity error, failure publishes nothing.

### Task 6: live + docs + CI
- Live: image generation test in `tests/live/test_live_llm.py` (skips without a usable image provider).
- Docs: README (install, `[llm]` table, chat `/image`, `post --generate-image`, REST/MCP), `docs/llms.md`, `docs/architecture.md`, `docs/development.md`.
- CI order; `graphify update src`.
