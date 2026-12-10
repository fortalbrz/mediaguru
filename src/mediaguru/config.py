"""Configuration: general settings from a TOML file, secrets from environment variables only.

Secrets (never read from the file, never logged): ``X_CLIENT_ID``, ``X_CLIENT_SECRET``,
``LINKEDIN_CLIENT_ID``, ``LINKEDIN_CLIENT_SECRET``.

``<X|LINKEDIN>_AUTHORIZED_REDIRECT_URL`` forces the redirect URL registered in the developer console (the OAuth
redirect is then served by the FastAPI server at that URL: see ``mediaguru.oauth``).

Variables may also come from a ``./.env`` file (real environment variables win).

Lookup order for the file: explicit ``path`` argument, ``$MEDIAGURU_CONFIG``, ``./mediaguru.toml``,
``<data_dir>/config.toml`` (default data dir ``~/.mediaguru``). A missing file means defaults.
"""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from mediaguru.errors import ConfigError

PLATFORMS = ("x", "linkedin")
DEFAULT_DATA_DIR = "~/.mediaguru"
DEFAULT_X_SCOPES = ("tweet.read", "tweet.write", "users.read", "media", "offline.access")
DEFAULT_LINKEDIN_SCOPES = ("openid", "profile", "w_member_social")
DEFAULT_LINKEDIN_VERSION = "202611"  # YYYYMM; LinkedIn sunsets versions after ~12 months.
LINKEDIN_LIMIT = 3000  # characters of a LinkedIn post (always enforced, also when drafting)
X_LIMITS = {
    "free": 280,
    "pro": 4000,
    "premium": 25000,
}  # weighted characters per X account tier (pro/premium: see api-reference.md)
_LANGUAGE_RE = re.compile(r"^[a-z]{2,3}(-[A-Z]{2})?$")  # BCP-47 subset: "pt", "pt-BR"


EXAMPLE_TOML = """\
# NO secrets here: X_CLIENT_ID/_SECRET and LINKEDIN_CLIENT_ID/_SECRET are environment variables.
data_dir = "~/.mediaguru"          # tokens.json, queue.json, history.jsonl
platforms = ["x", "linkedin"]      # default targets of `mediaguru post`

[server]
host = "127.0.0.1"
port = 8083
public_url = "http://127.0.0.1:8083"   # redirect URIs become <public_url>/x/auth and <public_url>/linkedin/auth
# media_dir = "~/media"                # MCP image_path must live inside this directory (unset: no confinement)

[http]
timeout = 30
max_retries = 2

[x]
scopes = ["tweet.read", "tweet.write", "users.read", "media", "offline.access"]

[linkedin]
version = "202611"                 # Linkedin-Version header (YYYYMM)
scopes = ["openid", "profile", "w_member_social"]

[llm]                              # `mediaguru chat`, POST /draft, MCP draft_post (pip install "mediaguru[llm]")
# provider = "claude-agent-login"  # pyllmrouter provider; unset: auto-detect
# model = ""                       # unset: the provider's default
languages = ["pt-BR", "en-US"]     # one post per language and platform; the first is the primary language
# linkedin_prompt = "..."          # style instructions (the 3000-character limit is always enforced)
# x_prompt = "..."                 # style instructions for a regular X post
# x_thread_prompt = "..."          # style instructions for an X thread (`/thread` in chat, "thread": true in REST/MCP)
x_tier = "free"                    # "free" (280 characters), "pro" (4000 characters) or "premium" (25000)
image = false                      # true: the LLM also writes an image prompt; `mediaguru chat` generates it
# image_provider = "gemini"        # pyllmrouter image provider: gemini, openai, antigravity, claude, codex, diffusers
# image_model = ""                 # unset: the provider's default
# Unset provider/model/image_* keys are left to pyllmrouter's own variables (LLMROUTER_PROVIDER, CLAUDE_MODEL,
# GEMINI_MODEL, LLMROUTER_IMAGE_PROVIDER, GEMINI_IMAGE_MODEL, OPENAI_IMAGE_MODEL ...), see .env.example.
"""  # noqa: E501


@dataclass(frozen=True, slots=True)
class Credentials:
    """OAuth application credentials of one platform. ``repr`` hides the secret."""

    client_id: str
    client_secret: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class Settings:
    """Immutable settings. Build with :meth:`load`; tests construct directly.

    Attributes:
        host: Bind address of the API/MCP servers and the CLI OAuth callback server (loopback by default).
        port: Port of the same servers.
        public_url: Base URL registered as OAuth redirect (``<public_url>/<platform>/auth``).
        timeout: HTTP timeout in seconds.
        data_dir: Where tokens, queue and history live (outside the repo).
        media_dir: When set, the MCP ``publish_post`` tool only accepts files inside this directory
            (default None: any local file).
        platforms: Default targets of ``post``.
        x_scopes: OAuth scopes requested for X.
        linkedin_scopes: OAuth scopes requested for LinkedIn.
        linkedin_version: Value of the ``Linkedin-Version`` header (YYYYMM).
        max_retries: Retries for transient failures (429/5xx/network).
        languages: Post languages (``[llm] languages``); the first is the primary one, the others are localized
            from it. Empty: one post per platform in the language of the instruction.
        llm_provider: ``pyllmrouter`` provider (None: auto-detect).
        llm_model: Model of that provider (None: its default).
        linkedin_prompt: Style prompt for LinkedIn drafts (None: built-in default).
        x_prompt: Style prompt for X drafts (None: built-in default).
        x_thread_prompt: Style prompt for X thread drafts (None: built-in default).
        x_tier: ``"free"`` (280), ``"pro"`` (4000) or ``"premium"`` (25000) X characters.
        create_image: Whether drafting also asks for an image prompt (chat then generates the picture).
        image_provider: ``pyllmrouter`` image provider (None: its own environment/auto-detection).
        image_model: Model of that image provider (None: its default / ``*_IMAGE_MODEL``).
        env: Environment used for secrets and token overrides (injectable in tests).
    """

    host: str = "127.0.0.1"
    port: int = 8083
    public_url: str = "http://127.0.0.1:8083"
    timeout: float = 30.0
    data_dir: Path = field(default_factory=lambda: Path(DEFAULT_DATA_DIR).expanduser())
    platforms: tuple[str, ...] = PLATFORMS
    x_scopes: tuple[str, ...] = DEFAULT_X_SCOPES
    linkedin_scopes: tuple[str, ...] = DEFAULT_LINKEDIN_SCOPES
    linkedin_version: str = DEFAULT_LINKEDIN_VERSION
    max_retries: int = 2
    media_dir: Path | None = None
    languages: tuple[str, ...] = ()
    llm_provider: str | None = None
    llm_model: str | None = None
    linkedin_prompt: str | None = None
    x_prompt: str | None = None
    x_thread_prompt: str | None = None
    x_tier: str = "free"
    create_image: bool = False
    image_provider: str | None = None
    image_model: str | None = None
    env: Mapping[str, str] = field(default_factory=lambda: os.environ, repr=False, compare=False)

    @property
    def x_limit(self) -> int:
        """Maximum weighted characters of an X post for ``x_tier``."""
        return X_LIMITS[self.x_tier]

    def redirect_override(self, platform: str) -> str | None:
        """The redirect URL forced by ``X_AUTHORIZED_REDIRECT_URL`` / ``LINKEDIN_AUTHORIZED_REDIRECT_URL``.

        Args:
            platform: ``"x"`` or ``"linkedin"``.

        Returns:
            The URL, or None when the variable is unset.

        Raises:
            ConfigError: The value is not an absolute http(s) URL with a host.
        """
        prefix = {"x": "X", "linkedin": "LINKEDIN"}.get(platform)
        value = self.env.get(f"{prefix}_AUTHORIZED_REDIRECT_URL", "").strip() if prefix else ""
        if not value:
            return None
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.query or parts.fragment:
            raise ConfigError(
                f"{prefix}_AUTHORIZED_REDIRECT_URL must be an absolute http(s) URL without query: {value!r}"
            )
        return value

    def redirect_uri(self, platform: str) -> str:
        """OAuth redirect URI to register in the developer console (character for character).

        Args:
            platform: ``"x"`` or ``"linkedin"``.

        Returns:
            ``<PLATFORM>_AUTHORIZED_REDIRECT_URL`` when set, otherwise ``<public_url>/<platform>/auth``.
        """
        return self.redirect_override(platform) or f"{self.public_url.rstrip('/')}/{platform}/auth"

    def credentials(self, platform: str) -> Credentials:
        """Read the OAuth app credentials of ``platform`` from the environment.

        Args:
            platform: ``"x"`` or ``"linkedin"``.

        Returns:
            The credentials.

        Raises:
            ConfigError: A variable is unset or empty (the message names it, never its value).
        """
        prefix = {"x": "X", "linkedin": "LINKEDIN"}.get(platform)
        if prefix is None:
            raise ConfigError(f"unknown platform {platform!r}; expected one of {PLATFORMS}")
        cid, secret = (self.env.get(f"{prefix}_CLIENT_{k}", "").strip() for k in ("ID", "SECRET"))
        missing = [f"{prefix}_CLIENT_{k}" for k, v in (("ID", cid), ("SECRET", secret)) if not v]
        if missing:
            raise ConfigError(f"set environment variable(s): {', '.join(missing)}")
        return Credentials(cid, secret)

    @classmethod
    def load(cls, path: str | Path | None = None, env: Mapping[str, str] | None = None) -> Settings:
        """Load settings from TOML plus environment.

        Args:
            path: Explicit config file. Takes precedence over every other location.
            env: Environment mapping (default ``os.environ``).

        Returns:
            The settings (defaults when no file exists).

        Raises:
            ConfigError: The file exists but is not valid TOML or has invalid values.
        """
        env = {**read_dotenv(), **os.environ} if env is None else env
        data_dir = Path(env.get("MEDIAGURU_HOME", DEFAULT_DATA_DIR)).expanduser()
        file = _find_file(path, env, data_dir)
        raw: dict[str, Any] = {}
        if file is not None:
            try:
                raw = tomllib.loads(file.read_text(encoding="utf-8"))
            except (OSError, tomllib.TOMLDecodeError) as exc:
                raise ConfigError(f"cannot read config {file}: {exc}") from exc
        try:
            return _build(raw, env, data_dir)
        except (TypeError, ValueError, AttributeError) as exc:
            raise ConfigError(f"invalid value in config {file or 'defaults'}: {exc}") from exc


def read_dotenv(path: str | Path = ".env") -> dict[str, str]:
    """Parse a ``KEY=value`` file (comments, blank lines, optional quotes and ``export``). Missing file means empty.

    Real environment variables always win over the file (``Settings.load`` merges them that way).

    Args:
        path: The dotenv file (default ``./.env``).

    Returns:
        The parsed variables; values are never logged.
    """
    try:
        lines = Path(path).read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return {}
    out: dict[str, str] = {}
    for raw in lines:
        line = raw.strip().removeprefix("export ").strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if value[:1] in {'"', "'"} and value[-1:] == value[:1] and len(value) > 1:
            value = value[1:-1]
        elif value.startswith("#"):  # empty value followed by a comment
            value = ""
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        if key.strip():
            out[key.strip()] = value
    return out


def find_config(path: str | Path | None = None, env: Mapping[str, str] | None = None) -> Path | None:
    """The config file :meth:`Settings.load` would read.

    Args:
        path: Explicit file (must exist).
        env: Environment (default ``os.environ`` plus ``./.env``).

    Returns:
        The file, or None when none exists (defaults apply).

    Raises:
        ConfigError: ``path`` was given but does not exist.
    """  # ruff: ignore[docstring-extraneous-exception]
    env = {**read_dotenv(), **os.environ} if env is None else env
    return _find_file(path, env, Path(env.get("MEDIAGURU_HOME", DEFAULT_DATA_DIR)).expanduser())


def _find_file(path: str | Path | None, env: Mapping[str, str], data_dir: Path) -> Path | None:
    """Pick the config file to read, or None."""
    if path is not None:
        p = Path(path).expanduser()
        if not p.is_file():
            raise ConfigError(f"config file not found: {p}")
        return p
    candidates = [env.get("MEDIAGURU_CONFIG"), "mediaguru.toml", str(data_dir / "config.toml")]
    for c in candidates:
        if c and Path(c).expanduser().is_file():
            return Path(c).expanduser()
    return None


def _build(raw: dict[str, Any], env: Mapping[str, str], default_dir: Path) -> Settings:
    """Map the parsed TOML onto ``Settings``, validating types."""
    server, http = raw.get("server", {}), raw.get("http", {})
    x, li = raw.get("x", {}), raw.get("linkedin", {})
    llm = raw.get("llm", {})
    languages = tuple(dict.fromkeys(llm.get("languages", ())))
    if bad_lang := [lang for lang in languages if not (isinstance(lang, str) and _LANGUAGE_RE.match(lang))]:
        raise ConfigError(f"invalid language tag(s) in [llm] languages: {bad_lang} (expected e.g. 'pt-BR')")
    x_tier = str(llm.get("x_tier", "free"))
    if x_tier not in X_LIMITS:
        raise ConfigError(f"[llm] x_tier must be one of {tuple(X_LIMITS)}, got {x_tier!r}")
    image = llm.get("image", False)
    if not isinstance(image, bool):
        raise ConfigError("[llm] image must be true or false")
    host = str(server.get("host", "127.0.0.1"))
    port = int(server.get("port", 8083))
    platforms = tuple(dict.fromkeys(raw.get("platforms", PLATFORMS)))
    if not platforms:
        raise ConfigError("config 'platforms' must not be empty")
    bad = [p for p in platforms if p not in PLATFORMS]
    if bad:
        raise ConfigError(f"unknown platform(s) in config: {bad}")
    return Settings(
        host=host,
        port=port,
        public_url=str(server.get("public_url", f"http://{host}:{port}")),
        timeout=float(http.get("timeout", 30.0)),
        data_dir=Path(raw.get("data_dir", default_dir)).expanduser(),
        platforms=platforms,
        x_scopes=tuple(x.get("scopes", DEFAULT_X_SCOPES)),
        linkedin_scopes=tuple(li.get("scopes", DEFAULT_LINKEDIN_SCOPES)),
        linkedin_version=str(li.get("version", DEFAULT_LINKEDIN_VERSION)),
        max_retries=int(http.get("max_retries", 2)),
        media_dir=Path(server["media_dir"]).expanduser() if server.get("media_dir") else None,
        languages=languages,
        llm_provider=str(llm["provider"]) if llm.get("provider") else None,
        llm_model=str(llm["model"]) if llm.get("model") else None,
        linkedin_prompt=str(llm["linkedin_prompt"]) if llm.get("linkedin_prompt") else None,
        x_prompt=str(llm["x_prompt"]) if llm.get("x_prompt") else None,
        x_thread_prompt=str(llm["x_thread_prompt"]) if llm.get("x_thread_prompt") else None,
        x_tier=x_tier,
        create_image=image,
        image_provider=str(llm["image_provider"]) if llm.get("image_provider") else None,
        image_model=str(llm["image_model"]) if llm.get("image_model") else None,
        env=env,
    )
