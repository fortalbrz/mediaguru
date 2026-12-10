"""Checks behind ``mediaguru doctor``: configuration, credentials, authorization, servers and the optional LLM.

Read-only and offline except for the LLM probe (``pyllmrouter`` checks which providers are usable on this machine,
which may ping a local Ollama / llama.cpp server). Findings never contain a secret: only variable *names*.
"""  # noqa: E501

from __future__ import annotations

import logging
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from mediaguru import files
from mediaguru.config import EXAMPLE_TOML, PLATFORMS, Settings, find_config, read_dotenv
from mediaguru.errors import ConfigError, MediaGuruError
from mediaguru.tokens import TokenStore

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

logger = logging.getLogger(__name__)

Level = Literal["ok", "info", "warn", "error"]
LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
TITLES = {"x": "X", "linkedin": "LinkedIn"}


class ProbeError(MediaGuruError):
    """The LLM availability probe itself failed (reported as a warning, never raised to the user)."""


@dataclass(frozen=True, slots=True)
class Status:
    """Whether one ``pyllmrouter`` provider (chat or image) is usable here."""

    name: str
    available: bool
    detail: str


@dataclass(frozen=True, slots=True)
class LlmProbe:
    """What ``pyllmrouter`` reports.

    Attributes:
        version: Installed ``pyllmrouter`` version.
        chat: Chat providers in auto-detection order.
        images: Image providers in auto order.
        normalize: ``(kind, name) -> canonical name`` (``kind`` is ``"chat"`` or ``"image"``); None when unknown.
    """  # noqa: E501

    version: str
    chat: tuple[Status, ...]
    images: tuple[Status, ...]
    normalize: Callable[[str, str], str | None] = lambda _kind, name: name.strip().lower().replace("_", "-")  # noqa: E501


@dataclass(frozen=True, slots=True)
class Fix:
    """An automatic repair.

    Attributes:
        label: What it does, in one sentence.
        run: Performs it; returns the backup it made, if any.
    """  # noqa: E501

    label: str
    run: Callable[[], Path | None]


@dataclass(frozen=True, slots=True)
class Finding:
    """One diagnosis result.

    Attributes:
        level: ``ok`` / ``info`` / ``warn`` / ``error``.
        title: What was checked.
        detail: What was found.
        hint: What to do about it when there is no automatic fix.
        fix: The automatic repair, if any.
    """  # noqa: E501

    level: Level
    title: str
    detail: str = ""
    hint: str = ""
    fix: Fix | None = None


def has_errors(findings: Sequence[Finding]) -> bool:
    """True when any finding is an error (``doctor`` then exits 1)."""
    return any(f.level == "error" for f in findings)


def probe_llm() -> LlmProbe | None:
    """Ask ``pyllmrouter`` which providers work on this machine.

    Returns:
        The probe, or None when ``pyllmrouter`` is not installed.

    Raises:
        ProbeError: It is installed but probing failed.
    """  # noqa: E501
    try:
        import pyllmrouter  # noqa: PLC0415
        from pyllmrouter.images import get_image_class  # noqa: PLC0415
    except ImportError:
        return None
    try:
        chat = tuple(Status(s.provider.value, s.available, s.detail) for s in pyllmrouter.probe_providers())
        images = tuple(Status(s.name, s.available, s.detail) for s in pyllmrouter.probe_image_providers())
    except pyllmrouter.LLMError as exc:
        raise ProbeError(f"probing pyllmrouter failed: {exc}") from exc  # noqa: TRY003

    def normalize(kind: str, name: str) -> str | None:
        try:
            if kind == "image":
                return get_image_class(name).name
            return pyllmrouter.normalize_provider(name).value
        except pyllmrouter.LLMError:
            return None

    return LlmProbe(pyllmrouter.__version__, chat, images, normalize)


def _first_env(env: Mapping[str, str], names: Sequence[str]) -> str:
    """The first non-blank variable of ``names``."""
    return next((v for n in names if (v := env.get(n, "").strip())), "")


def _chat_choice(settings: Settings) -> tuple[str, str]:
    """``(provider, model)`` pyllmrouter would use for chat. Raises ``pyllmrouter.LLMError`` when none works."""
    import pyllmrouter  # noqa: PLC0415

    wanted = settings.llm_provider or settings.env.get("LLMROUTER_PROVIDER", "")
    if wanted and wanted.lower() != "auto":
        name, note = pyllmrouter.normalize_provider(wanted).value, ""
    else:
        name, note = pyllmrouter.detect_provider().value, " (auto)"
    cls = pyllmrouter.get_chat_class(name)
    model = settings.llm_model or _first_env(settings.env, cls.model_env) or cls.default_model or "(provider default)"
    return name + note, model


def _image_choice(settings: Settings) -> tuple[str, str]:
    """``(provider, model)`` pyllmrouter would use for images. Raises ``pyllmrouter.LLMError`` when none works."""
    import pyllmrouter  # noqa: PLC0415
    from pyllmrouter.images import get_image_class, image_provider_order  # noqa: PLC0415

    wanted = settings.image_provider or settings.env.get("LLMROUTER_IMAGE_PROVIDER", "")
    if wanted and wanted.lower() != "auto":
        cls, note = get_image_class(wanted), ""
    else:
        usable = {s.name for s in pyllmrouter.probe_image_providers() if s.available}
        first = next((n for n in image_provider_order() if n in usable), None)
        if first is None:
            raise pyllmrouter.LLMError("no usable image provider")  # noqa: TRY003
        cls, note = get_image_class(first), " (auto)"
    model = settings.image_model or _first_env(settings.env, cls.model_env) or cls.default_model or "(backend default)"
    return cls.name + note, model


def llm_info(settings: Settings) -> dict[str, str | None]:
    """What ``pyllmrouter`` would use right now (for ``mediaguru status``).

    Resolution mirrors pyllmrouter: ``[llm]`` value, then its own environment variable, then auto-detection / the
    backend default. Never raises.

    Args:
        settings: Loaded settings.

    Returns:
        ``pyllmrouter`` (version, None when not installed), ``provider``, ``model``, ``image_provider``,
        ``image_model``; values marked ``(auto)`` were detected, ``(unavailable: ...)`` could not be resolved.
    """  # noqa: E501
    try:
        import pyllmrouter  # noqa: PLC0415
    except ImportError:
        return {"pyllmrouter": None}
    info: dict[str, str | None] = {"pyllmrouter": pyllmrouter.__version__}
    for prefix, choose in (("", _chat_choice), ("image_", _image_choice)):
        try:
            provider, model = choose(settings)
        except pyllmrouter.LLMError as exc:
            provider, model = f"(unavailable: {exc})", "-"
        info[f"{prefix}provider"], info[f"{prefix}model"] = provider, model
    return info


# ------------------------------------------------------------------------------------------------ checks


def _config_findings(path: Path | None, env: Mapping[str, str]) -> tuple[list[Finding], Settings]:
    """Check the config file; returns the findings and the settings to use for the other checks."""
    fallback = Settings(env=env, data_dir=Path(env.get("MEDIAGURU_HOME", "~/.mediaguru")).expanduser())  # noqa: E501
    try:
        file = find_config(path, env)
    except ConfigError as exc:
        return [Finding("error", "Config file", str(exc), "check --config")], fallback
    if file is None:
        return [
            Finding(
                "info",
                "Config file",
                "none found: defaults are used",
                "mediaguru init (or config init) writes one",
            )
        ], Settings.load(None, env)
    try:
        tomllib.loads(file.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return [
            Finding(
                "error",
                "Config file",
                f"{file} cannot be read: {exc}",
                fix=Fix("keep a backup and write a fresh starter file", lambda: _regenerate(file)),
            )
        ], fallback
    try:
        return [Finding("ok", "Config file", f"{file} is valid")], Settings.load(file, env)
    except ConfigError as exc:
        return [Finding("error", "Config file", str(exc), f"fix the value in {file}")], fallback


def _regenerate(file: Path) -> Path | None:
    """Back ``file`` up and write the starter config."""
    saved = files.backup(file)
    files.write_private(file, EXAMPLE_TOML)
    return saved


def _data_dir_finding(settings: Settings) -> Finding:
    """The data directory exists or can be created."""
    path = settings.data_dir
    probe = next((p for p in (path, *path.parents) if p.exists()), None)
    if probe is not None and probe.is_dir() and os.access(probe, os.W_OK):
        return Finding("ok", "Data dir", f"{path}{'' if path.exists() else ' (created on first use)'}")  # noqa: E501
    return Finding("error", "Data dir", f"{path} is not writable", "fix permissions or set MEDIAGURU_HOME")  # noqa: E501


def _platform_findings(settings: Settings) -> list[Finding]:
    """Credentials and authorization of every configured platform."""
    out: list[Finding] = []
    store = TokenStore(settings.data_dir, settings.env)
    for name in settings.platforms:
        title = TITLES[name]
        try:
            settings.credentials(name)
            out.append(Finding("ok", f"{title} credentials", "client id and secret are set"))
        except ConfigError as exc:
            out.append(Finding("warn", f"{title} credentials", str(exc), "mediaguru init stores them in .env"))  # noqa: E501
        token = store.get(name)
        if token is None:
            out.append(Finding("warn", f"{title} authorization", "not authorized yet", f"mediaguru auth {name}"))  # noqa: E501
        elif token.expired() and not token.refresh_token:
            out.append(
                Finding(
                    "warn",
                    f"{title} authorization",
                    "token expired and cannot be refreshed",
                    f"mediaguru auth {name}",
                )
            )
        else:
            out.append(Finding("ok", f"{title} authorization", "token present"))
    return out


def _redirect_finding(settings: Settings) -> Finding:
    """The OAuth redirect URIs are valid; they must be registered character for character."""
    try:
        uris = {p: settings.redirect_uri(p) for p in PLATFORMS}
    except ConfigError as exc:
        return Finding("error", "Redirect URI", str(exc), "fix or unset the variable")
    return Finding("ok", "Redirect URI", "; ".join(f"{p}: {u}" for p, u in uris.items()), "register exactly these")  # noqa: E501


def _server_finding(settings: Settings) -> Finding:
    """A non-loopback host needs an API key (``mediaguru serve`` refuses to start without one)."""
    if settings.host in LOOPBACK:
        return Finding("ok", "Server", f"binds {settings.host}:{settings.port} (loopback)")
    if settings.env.get("MEDIAGURU_API_KEY"):
        return Finding("ok", "Server", f"binds {settings.host}:{settings.port} with an API key")
    return Finding("error", "Server", f"binds {settings.host} without MEDIAGURU_API_KEY", "set MEDIAGURU_API_KEY")  # noqa: E501


def _dotenv_finding(env_file: Path) -> Finding | None:
    """A ``.env`` holding secrets must not be committed."""
    values = read_dotenv(env_file)
    if not any(v and k.endswith(("_SECRET", "_KEY", "_TOKEN")) for k, v in values.items()):
        return None
    ignored = files.env_file_ignored_by_git(env_file)
    if ignored is None:
        return Finding("info", env_file.name, "holds secrets; not inside a git work tree", "keep it private")  # noqa: E501
    if ignored:
        return Finding("ok", env_file.name, "holds secrets and is ignored by git")
    return Finding(
        "warn",
        env_file.name,
        "holds secrets but is not in .gitignore: it could be committed",
        fix=Fix(f"add {env_file.name} to .gitignore", lambda: files.add_to_gitignore(env_file)),
    )


def _provider_finding(
    title: str, kind: str, statuses: Sequence[Status], probe: LlmProbe, configured: str, source: str, *, needed: bool
) -> Finding | None:
    """Check one provider selection (chat or image) against what the probe found."""
    if configured and configured.lower() != "auto":
        name = probe.normalize(kind, configured)
        status = next((s for s in statuses if s.name == name), None)
        if name is None or status is None:
            return Finding(
                "error",
                title,
                f"{configured!r} ({source}) is an unknown {kind} provider",
                "fix or unset it",
            )
        if not status.available:
            return Finding(
                "error",
                title,
                f"{name} ({source}) is not usable: {status.detail}",
                "fix it or choose another",
            )
        return Finding("ok", title, f"{name} ({source}) is usable")
    first = next((s for s in statuses if s.available), None)
    if first:
        return Finding("ok", title, f"auto-detect will use {first.name}")
    if not needed:
        return None
    return Finding("warn", title, f"no usable {kind} provider found", "pyllmrouter init / pyllmrouter providers")  # noqa: E501


def _llm_findings(settings: Settings, probe_fn: Callable[[], LlmProbe | None]) -> list[Finding]:
    """Optional drafting and image generation (``pyllmrouter``)."""
    title = "LLM drafting"
    try:
        probe = probe_fn()
    except ProbeError as exc:
        return [Finding("warn", title, str(exc))]
    if probe is None:
        return [Finding("info", title, "pyllmrouter is not installed (optional)", 'pip install "mediaguru[llm]"')]  # noqa: E501
    out = [Finding("ok", title, f"pyllmrouter {probe.version}")]
    env = settings.env
    chat, chat_src = (
        (settings.llm_provider, "[llm] provider")
        if settings.llm_provider
        else (
            env.get("LLMROUTER_PROVIDER", ""),
            "LLMROUTER_PROVIDER",
        )
    )
    found = _provider_finding("Chat provider", "chat", probe.chat, probe, chat, chat_src, needed=True)
    img, img_src = (
        (settings.image_provider, "[llm] image_provider")
        if settings.image_provider
        else (
            env.get("LLMROUTER_IMAGE_PROVIDER", ""),
            "LLMROUTER_IMAGE_PROVIDER",
        )
    )
    needs_image = settings.create_image or bool(img and img.lower() != "auto")
    image = _provider_finding("Image provider", "image", probe.images, probe, img, img_src, needed=needs_image)
    out.extend(f for f in (found, image) if f and (f.title == "Chat provider" or needs_image))
    return out


def diagnose(
    path: Path | None = None,
    env: Mapping[str, str] | None = None,
    env_file: Path | None = None,
    probe: Callable[[], LlmProbe | None] = probe_llm,
) -> list[Finding]:
    """Inspect the configuration and the environment.

    Args:
        path: Explicit config file (default: the usual lookup).
        env: Environment (default ``os.environ`` plus the ``.env``).
        env_file: ``.env`` to cross-check (default ``./.env``).
        probe: Returns what ``pyllmrouter`` can do (injectable for tests).

    Returns:
        Findings in the order they should be shown.
    """  # noqa: E501
    env_file = env_file or Path(".env")
    env = {**read_dotenv(env_file), **os.environ} if env is None else env
    findings, settings = _config_findings(path, env)
    findings.append(_data_dir_finding(settings))
    findings.extend(_platform_findings(settings))
    findings.extend([_redirect_finding(settings), _server_finding(settings)])
    if dotenv := _dotenv_finding(env_file):
        findings.append(dotenv)
    findings.extend(_llm_findings(settings, probe))
    return findings
