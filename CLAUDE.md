# CLAUDE.md

All collaboration guidelines for this project live in **[AGENTS.md](AGENTS.md)**, including the required skills
(superpowers and graphify). The map of files, public APIs, invariants and where to change what is
**[docs/llms.md](docs/llms.md)**.

The configs own the tool-enforced conventions. Defer to them and do not restate their rules in prose:

- [`ruff.toml`](ruff.toml) owns formatting, lint, import order, naming, Google-style docstrings, lazy `%`-logging
  and the security rules.
- [`pyproject.toml`](pyproject.toml) owns pytest discovery, the `live` marker, the coverage gate
  (`--cov-fail-under=90`) and pyrefly.

## CI failure fix order

`uv run ruff format .` → `uv run ruff check . --fix` → `uv run pyrefly check` → `uv run pytest -x`.
