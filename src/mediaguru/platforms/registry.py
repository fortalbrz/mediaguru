"""Platform registry."""

from __future__ import annotations

from mediaguru.config import PLATFORMS, Settings
from mediaguru.errors import ConfigError
from mediaguru.platforms.base import Platform


def build(name: str, settings: Settings) -> Platform:
    """Instantiate the platform called ``name``.

    Args:
        name: ``"x"`` or ``"linkedin"``.
        settings: Loaded settings.

    Returns:
        The platform object.

    Raises:
        ConfigError: Unknown platform name.
    """
    if name == "x":
        from mediaguru.platforms.x import XPlatform

        return XPlatform(settings)
    if name == "linkedin":
        from mediaguru.platforms.linkedin import LinkedInPlatform

        return LinkedInPlatform(settings)
    raise ConfigError(f"unknown platform {name!r}; expected one of {PLATFORMS}")
