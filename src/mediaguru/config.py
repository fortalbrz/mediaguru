"""Configuration: general settings from a TOML file, secrets from environment variables only.

Secrets (never read from the file, never logged): ``X_CLIENT_ID``, ``X_CLIENT_SECRET``,
``LINKEDIN_CLIENT_ID``, ``LINKEDIN_CLIENT_SECRET``.

``<X|LINKEDIN>_AUTHORIZED_REDIRECT_URL`` forces the redirect URL registered in the developer console (the OAuth
redirect is then served by the FastAPI server at that URL: see ``mediaguru.oauth``).

Variables may also come from a ``./.env`` file (real environment variables win).

Lookup order for the file: explicit ``path`` argument, ``$MEDIAGURU_CONFIG``, ``./config.toml``,
``<data_dir>/config.toml`` (default data dir ``~/.mediaguru``). A missing file means defaults.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import time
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
ARXIV_CATEGORIES = (
    "q-fin.CP",
    "q-fin.EC",
    "q-fin.GN",
    "q-fin.MF",
    "q-fin.PM",
    "q-fin.PR",
    "q-fin.RM",
    "q-fin.ST",
    "q-fin.TR",
)  # every q-fin archive subject (https://arxiv.org/archive/q-fin)
ARXIV_TOPICS = ("trading", "derivatives strategies", "artificial intelligence and machine learning")
AUTO_RESPONSE_SOURCES = ("mentions", "timeline")  # `[auto_response] source`
AUTO_RESPONSE_POSTS = (5, 100)  # `[auto_response] posts`: the X timeline endpoint's page size
X_LIMITS = {
    "free": 280,
    "pro": 4000,
    "premium": 25000,
}  # weighted characters per X account tier (pro/premium: see api-reference.md)
_ARXIV_CATEGORY_RE = re.compile(r"^q-fin\.[A-Z]{2}$")
_LANGUAGE_RE = re.compile(r"^[a-z]{2,3}(-[A-Z]{2})?$")  # BCP-47 subset: "pt", "pt-BR"
_HOUR_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")  # "7:05", "07:05", "19:00"
SCHEDULER_COMMANDS = (
    "/write",
    "/arxiv",
    "/resume",
    "/common_topic",
    "/github",
)  # the chat commands a ``scheduler`` entry can run


def split_post(post: str) -> tuple[str, str]:
    """A ``post`` line split into its chat command and the rest.

    Args:
        post: For example ``"/write market risk"`` or ``"/common_topic trend"``.

    Returns:
        ``("/write", "market risk")``; the argument is ``""`` when there is none.
    """
    command, _, argument = post.strip().partition(" ")
    return command, argument.strip()


def _post_problem(post: str) -> str | None:  # noqa: PLR0911
    """Why ``post`` is not a runnable chat command line (None when it is)."""
    command, argument = split_post(post)
    if command not in SCHEDULER_COMMANDS:
        return f"must start with one of {SCHEDULER_COMMANDS}, got {post!r}"
    if command == "/write" and not argument:
        return '"/write" needs a subject: "/write market risk"'
    if command == "/resume" and (not argument or " " in argument):
        return '"/resume" needs one link: "/resume https://example.com/page"'
    if command == "/github" and not (argument.lower().startswith("trend") or (argument and " " not in argument)):
        return '"/github" needs one repository link or "trend [SUBJECT;SUBJECT]": "/github trend quant finance"'
    if command == "/arxiv" and " " in argument:
        return '"/arxiv" takes at most one arXiv link: "/arxiv https://arxiv.org/abs/2401.00001"'
    if command == "/common_topic" and argument not in {"", "trend"}:
        return '"/common_topic" takes only "trend": "/common_topic trend"'
    return None


@dataclass(frozen=True, slots=True)
class ScheduleEntry:
    """One line of the ``scheduler`` setting: post something every day at a given local time.

    Attributes:
        hour: Local time of day.
        post: The chat command to run, with its argument: ``/write SUBJECT``, ``/arxiv [LINK]``, ``/resume LINK``,
            ``/common_topic`` or ``/common_topic trend`` (see :data:`SCHEDULER_COMMANDS`).
    """

    hour: time
    post: str


def parse_schedule(raw: object) -> tuple[ScheduleEntry, ...]:
    """A schedule (JSON: a list of ``{"hour": "HH:MM", "post": "/command"}``; the ``scheduler`` setting or a file).

    Args:
        raw: The JSON text (None or blank: no schedule).

    Returns:
        The entries, validated and sorted by time of day.

    Raises:
        ConfigError: Not JSON, not a list of ``{"hour", "post"}`` objects, a bad hour or a post that is not a
            valid chat command.
    """  # ruff: ignore[docstring-extraneous-exception]
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return ()
    if not isinstance(raw, str):
        raise ConfigError('scheduler must be a JSON string: [{"hour": "07:00", "post": "/common_topic"}, ...]')  # noqa: TRY003
    try:
        items = json.loads(raw)
    except ValueError as exc:
        raise ConfigError(f"scheduler is not valid JSON: {exc}") from exc  # noqa: TRY003
    if not isinstance(items, list):
        raise ConfigError("scheduler must be a JSON list of objects")  # noqa: TRY003
    entries = []
    for n, item in enumerate(items, 1):
        if not isinstance(item, dict) or set(item) != {"hour", "post"}:
            raise ConfigError(f'scheduler entry {n} must be an object with "hour" and "post": {item!r}')  # noqa: TRY003
        match = _HOUR_RE.match(str(item["hour"]).strip())
        if not match:
            raise ConfigError(f'scheduler entry {n}: "hour" must be HH:MM (00:00-23:59), got {item["hour"]!r}')  # noqa: TRY003
        post = " ".join(str(item["post"]).split())
        if problem := _post_problem(post):
            raise ConfigError(f'scheduler entry {n}: "post" {problem}')  # noqa: TRY003
        entries.append(ScheduleEntry(time(int(match.group(1)), int(match.group(2))), post))
    return tuple(sorted(entries, key=lambda e: e.hour))


EXAMPLE_TOML = """\
# NO secrets here: X_CLIENT_ID/_SECRET and LINKEDIN_CLIENT_ID/_SECRET are environment variables.
data_dir = "~/.mediaguru"          # tokens.json, queue.json, history.jsonl
platforms = ["x", "linkedin"]      # default targets of `mediaguru post`
# `scheduler`: what `/scheduler DAYS` (chat) and `mediaguru scheduler DAYS` draft and save for every day, at local times; `mediaguru run_scheduler` publishes them.
# A JSON list; "post" is a chat command: "/write SUBJECT", "/arxiv [LINK]", "/resume LINK", "/common_topic [trend]", "/github URI|trend [SUBJECTS]".
# Uncomment all three lines:
# scheduler = \"\"\"
# [{"hour": "07:00", "post": "/common_topic"}, {"hour": "19:00", "post": "/arxiv"}]
# \"\"\"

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
# common_topics = "market risk;portfolio construction"   # topics for `/common_topic` in chat, separated by ";"
proofreader = false                # true: an adversarial reviewer critiques the first drafts, then the drafts are revised
# proofreader_prompt = "..."       # the reviewer's persona (default: quantitative-journal editor + cynical risk manager)
translator = false                 # true: with 2+ languages, a translation editor critiques each localized post, then the drafts are revised
# translator_prompt = "..."        # the translation editor's persona (default: native-fluency, localization and terminology editor)
x_tier = "free"                    # "free" (280 characters), "pro" (4000 characters) or "premium" (25000)
image = false                      # true: the LLM also writes an image prompt; `mediaguru chat` generates it
# image_provider = "gemini"        # pyllmrouter image provider: gemini, openai, antigravity, claude, codex, diffusers
# image_model = ""                 # unset: the provider's default
# Unset provider/model/image_* keys are left to pyllmrouter's own variables (LLMROUTER_PROVIDER, CLAUDE_MODEL,
# GEMINI_MODEL, LLMROUTER_IMAGE_PROVIDER, GEMINI_IMAGE_MODEL, OPENAI_IMAGE_MODEL ...), see .env.example.

[arxiv]                                 # `/arxiv` in `mediaguru chat` (pip install "mediaguru[arxiv]")
# categories = ["q-fin.TR", "q-fin.PR"] # arXiv q-fin subjects to search; default: all nine
# topics = ["trading", "derivatives strategies", "artificial intelligence and machine learning"]  # preferred topics
# candidates = 30                       # recent papers ranked per search (5-100)
# summary_chars = 4000                  # target length of the paper summary (500-20000)

[auto_response]                         # `mediaguru auto_response`: answers the comments that @mention the account
# source = "mentions"                   # "mentions" (the account's mentions) or "timeline" (replies under its latest posts)
# interval = 600                        # seconds between two cycles, i.e. the wait when no comment is left (above 0)
# gap = 60                              # seconds between two replies of one cycle (0 or more)
# jitter = 30                           # up to this many random seconds added to gap (0 or more)
# max_depth = 3                         # most replies sent in one conversation; a thread at the limit is skipped (1 or more)
# posts = 50                            # latest posts the "timeline" source reads (5-100)
# min_followers = 0                     # answer only authors with this many followers (0: never read a profile)
"""  # noqa: E501


@dataclass(frozen=True, slots=True)
class Credentials:
    """OAuth application credentials of one platform. ``repr`` hides the secret."""

    client_id: str
    client_secret: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class AutoResponseConfig:
    """The ``[auto_response]`` table: how ``mediaguru auto_response`` finds and answers comments on the account's posts.

    Attributes:
        source: Where the comments come from: ``"mentions"`` (the account's mentions) or ``"timeline"`` (the replies
            under its latest posts).
        interval: Seconds between two cycles (the wait when no comment is left).
        gap: Seconds to wait between two replies sent in one cycle.
        jitter: Upper bound, in seconds, of the random time added to ``gap``.
        max_depth: Most replies sent in one conversation; a conversation at the limit is skipped.
        posts: Latest posts the ``"timeline"`` source reads (5-100).
        min_followers: Smallest follower count an author needs to be answered (0: never read the author's profile).
    """

    source: str = "mentions"
    interval: float = 600.0
    gap: float = 60.0
    jitter: float = 30.0
    max_depth: int = 3
    posts: int = 50
    min_followers: int = 0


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
        proofreader: Whether an adversarial reviewer critiques the first drafts and the drafting agent revises them
            (``[llm] proofreader``).
        proofreader_prompt: Persona/instructions of that reviewer (None: the built-in quantitative-journal editor).
        translator: Whether, with 2+ languages, a translation editor critiques each localized post against the primary
            one and the drafting agent revises them (``[llm] translator``).
        translator_prompt: Persona/instructions of that editor (None: the built-in translation editor).
        common_topics: Topics ``/common_topic`` picks from at random (``[llm] common_topics``, ``";"``-separated).
        scheduler: What ``/scheduler DAYS`` posts, and when each day (``scheduler``, a JSON list), in time order.
        x_tier: ``"free"`` (280), ``"pro"`` (4000) or ``"premium"`` (25000) X characters.
        create_image: Whether drafting also asks for an image prompt (chat then generates the picture).
        image_provider: ``pyllmrouter`` image provider (None: its own environment/auto-detection).
        image_model: Model of that image provider (None: its default / ``*_IMAGE_MODEL``).
        arxiv_categories: arXiv ``q-fin`` subjects the ``/arxiv`` pipeline searches (``[arxiv] categories``).
        arxiv_topics: Topics the pipeline prefers when choosing an article (``[arxiv] topics``).
        arxiv_candidates: Recent articles fetched and ranked per search (``[arxiv] candidates``).
        arxiv_summary_chars: Target length of the article summary (``[arxiv] summary_chars``).
        auto_response: The ``[auto_response]`` table (see :class:`AutoResponseConfig`).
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
    common_topics: tuple[str, ...] = ()
    scheduler: tuple[ScheduleEntry, ...] = ()
    proofreader: bool = False
    proofreader_prompt: str | None = None
    translator: bool = False
    translator_prompt: str | None = None
    x_tier: str = "free"
    create_image: bool = False
    image_provider: str | None = None
    image_model: str | None = None
    arxiv_categories: tuple[str, ...] = ARXIV_CATEGORIES
    arxiv_topics: tuple[str, ...] = ARXIV_TOPICS
    arxiv_candidates: int = 30
    arxiv_summary_chars: int = 4000
    auto_response: AutoResponseConfig = field(default_factory=AutoResponseConfig)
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
                raise ConfigError(f"cannot read config {file}: {exc}") from exc  # noqa: TRY003
        try:
            return _build(raw, env, data_dir)
        except (TypeError, ValueError, AttributeError) as exc:
            raise ConfigError(f"invalid value in config {file or 'defaults'}: {exc}") from exc  # noqa: TRY003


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
    candidates = [env.get("MEDIAGURU_CONFIG"), "config.toml", str(data_dir / "config.toml")]
    for c in candidates:
        if c and Path(c).expanduser().is_file():
            return Path(c).expanduser()
    return None


def _flag(table: dict[str, Any], key: str) -> bool:
    """A boolean ``[llm]`` option (default false)."""
    value = table.get(key, False)
    if not isinstance(value, bool):
        raise ConfigError(f"[llm] {key} must be true or false")  # noqa: TRY003
    return value


def _auto_response(raw: Any) -> AutoResponseConfig:
    """Validate the ``[auto_response]`` table (defaults for the missing keys)."""
    if not isinstance(raw, dict):
        raise ConfigError("[auto_response] must be a table")
    defaults = AutoResponseConfig()
    source = raw.get("source", defaults.source)
    if source not in AUTO_RESPONSE_SOURCES:
        raise ConfigError(f"[auto_response] source must be one of {AUTO_RESPONSE_SOURCES}, got {source!r}")

    def integer(key: str, low: int, high: int = sys.maxsize) -> int:
        value = raw.get(key, getattr(defaults, key))
        if not (isinstance(value, int) and not isinstance(value, bool) and low <= value <= high):
            span = f"from {low} to {high}" if high < sys.maxsize else f"of at least {low}"
            raise ConfigError(f"[auto_response] {key} must be an integer {span}")
        return value

    def seconds(key: str, *, positive: bool = False) -> float:
        value = raw.get(key, getattr(defaults, key))
        number = float(value) if isinstance(value, int | float) and not isinstance(value, bool) else math.nan
        if not (math.isfinite(number) and (number > 0 if positive else number >= 0)):
            raise ConfigError(
                f"[auto_response] {key} must be a number of seconds {'above' if positive else 'of at least'} 0"
            )
        return number

    return AutoResponseConfig(
        source=source,
        interval=seconds("interval", positive=True),
        gap=seconds("gap"),
        jitter=seconds("jitter"),
        max_depth=integer("max_depth", 1),
        posts=integer("posts", *AUTO_RESPONSE_POSTS),
        min_followers=integer("min_followers", 0),
    )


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
    raw_topics = llm.get("common_topics", "")
    if isinstance(raw_topics, str):
        raw_topics = raw_topics.split(";")
    if not isinstance(raw_topics, list | tuple) or not all(isinstance(t, str) for t in raw_topics):
        raise ConfigError('[llm] common_topics must be a string of topics separated by ";"')  # noqa: TRY003
    common_topics = tuple(dict.fromkeys(t.strip() for t in raw_topics if t.strip()))
    if "scheduler" in raw and "scheduler" in llm:
        raise ConfigError("scheduler is set both at the top level and in [llm]: keep one")  # noqa: TRY003
    scheduler = parse_schedule(raw.get("scheduler", llm.get("scheduler")))
    arxiv = raw.get("arxiv", {})
    if not isinstance(arxiv, dict):
        raise ConfigError("[arxiv] must be a table")  # noqa: TRY003
    categories = tuple(dict.fromkeys(arxiv.get("categories", ARXIV_CATEGORIES)))
    if not categories or not all(isinstance(c, str) and _ARXIV_CATEGORY_RE.match(c) for c in categories):
        raise ConfigError(f"[arxiv] categories must be q-fin subjects such as 'q-fin.TR', got {categories!r}")  # noqa: TRY003
    raw_topics_arxiv = arxiv.get("topics", ARXIV_TOPICS)
    if not isinstance(raw_topics_arxiv, list | tuple) or not all(isinstance(t, str) for t in raw_topics_arxiv):
        raise ConfigError("[arxiv] topics must be a list of strings")  # noqa: TRY003
    topics = tuple(t.strip() for t in raw_topics_arxiv if t.strip())
    candidates, summary_chars = arxiv.get("candidates", 30), arxiv.get("summary_chars", 4000)
    if not (isinstance(candidates, int) and not isinstance(candidates, bool) and 5 <= candidates <= 100):  # noqa: PLR2004
        raise ConfigError("[arxiv] candidates must be an integer from 5 to 100")  # noqa: TRY003
    if not (isinstance(summary_chars, int) and not isinstance(summary_chars, bool) and 500 <= summary_chars <= 20000):  # noqa: PLR2004
        raise ConfigError("[arxiv] summary_chars must be an integer from 500 to 20000")  # noqa: TRY003
    image, proofreader = _flag(llm, "image"), _flag(llm, "proofreader")
    translator = _flag(llm, "translator")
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
        common_topics=common_topics,
        scheduler=scheduler,
        proofreader=proofreader,
        proofreader_prompt=str(llm["proofreader_prompt"]) if llm.get("proofreader_prompt") else None,
        translator=translator,
        translator_prompt=str(llm["translator_prompt"]) if llm.get("translator_prompt") else None,
        x_tier=x_tier,
        create_image=image,
        image_provider=str(llm["image_provider"]) if llm.get("image_provider") else None,
        image_model=str(llm["image_model"]) if llm.get("image_model") else None,
        arxiv_categories=categories,
        arxiv_topics=topics,
        arxiv_candidates=candidates,
        arxiv_summary_chars=summary_chars,
        auto_response=_auto_response(raw.get("auto_response", {})),
        env=env,
    )
