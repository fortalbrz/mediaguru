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

mg = MediaGuru()                                        # Settings.load(): mediaguru.toml + env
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
| scheduling | `scheduler.py` |
| image generation (`--generate-image`, `/image`, `generate_image`) | `images.py` |
| LLM drafting (prompts, languages, limits, `chat` backend) | `drafting.py` (`[llm]` keys in `config.py`) |
| CLI commands | `cli.py` |
| REST / MCP endpoints, serving | `server/` |
| settings keys | `config.py` + `mediaguru.example.toml` |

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
* LinkedIn 3000 / X (tier) limits are always part of the drafting system prompt and re-checked with `Platform.validate`; text is never truncated.
* Default tests are offline; live tests are `@pytest.mark.live`.
* `notes/` is private: never read it.
