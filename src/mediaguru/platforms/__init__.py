"""Platform implementations and the registry."""

from __future__ import annotations

from mediaguru.platforms.base import AuthRequest, Platform
from mediaguru.platforms.registry import build

__all__ = ["AuthRequest", "Platform", "build"]
