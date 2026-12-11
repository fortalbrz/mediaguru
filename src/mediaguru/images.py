"""Post images generated with ``pyllmrouter`` (extra ``llm``): prompt in, local file out.

The file lands in ``[server] media_dir`` when that is set (so the MCP confinement still holds), otherwise in
``<data_dir>/images``. Provider and model come from ``[llm] image_provider`` / ``image_model``; when unset nothing is
passed and ``pyllmrouter`` decides from its own environment (``LLMROUTER_IMAGE_PROVIDER``, ``GEMINI_IMAGE_MODEL``,
``OPENAI_IMAGE_MODEL`` ...) or picks the first usable backend.
"""  # noqa: E501

from __future__ import annotations

import asyncio
import logging
import uuid
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from mediaguru.errors import ConfigError, ValidationError

if TYPE_CHECKING:
    from mediaguru.config import Settings

logger = logging.getLogger(__name__)

IMAGE_RULES = (
    "Describe ONE concrete, meaningful scene that illustrates the idea of the post, never the post's words: a "
    "recognizable subject, setting, composition, lighting and style (for example a flat editorial illustration). "
    "When the topic is abstract (finance, risk, statistics, software, strategy...), depict relevant scenes or "
    "metaphors instead: a trading floor or a modern business office, analysts around a screen with charts, a "
    "whiteboard of equations, a probability distribution, geometric shapes, a stylized network, a scientist or a "
    "mathematician at work. No text, letters, numbers, logos or watermarks in the image."
)
MAX_ALT = 300  # alt text taken from the prompt (X allows 1000, LinkedIn less)


@dataclass(frozen=True, slots=True)
class GeneratedFile:
    """A generated image saved to disk.

    Attributes:
        path: The image file.
        provider: Backend that made it.
        model: Model that made it.
        prompt: The prompt that was used.
    """

    path: Path
    provider: str
    model: str
    prompt: str


def alt_for(prompt: str) -> str:
    """Alt text for a generated image: the prompt, trimmed to ``MAX_ALT`` characters.

    Args:
        prompt: The generation prompt.

    Returns:
        The prompt, ending in an ellipsis when it had to be cut.
    """
    text = " ".join(prompt.split())
    return text if len(text) <= MAX_ALT else text[: MAX_ALT - 1].rstrip() + "…"


async def agenerate_image(settings: Settings, prompt: str, *, directory: Path | None = None) -> GeneratedFile:
    """Generate an image for ``prompt`` and save it.

    Args:
        settings: Settings (``image_provider``, ``image_model``, ``media_dir``, ``data_dir``).
        prompt: What to draw.
        directory: Where to save (default ``media_dir`` or ``<data_dir>/images``).

    Returns:
        The saved file and what made it.

    Raises:
        ValidationError: Blank prompt.
        ConfigError: ``pyllmrouter`` is missing or no image backend works.
    """
    if not prompt.strip():
        raise ValidationError("the image prompt is empty")  # noqa: TRY003
    try:
        from pyllmrouter import LLMError, agenerate_image as router_generate  # noqa: PLC0415
    except ImportError as exc:
        raise ConfigError('image generation needs pyllmrouter: pip install "mediaguru[llm]"') from exc  # noqa: TRY003
    try:
        with warnings.catch_warnings():  # the image backends emit noisy FutureWarnings the user cannot act on
            warnings.simplefilter("ignore", FutureWarning)
            image = await router_generate(prompt.strip(), settings.image_provider, settings.image_model)
    except LLMError as exc:
        raise ConfigError(f"image generation failed: {exc}") from exc  # noqa: TRY003
    folder = directory or settings.media_dir or settings.data_dir / "images"
    path = image.save(folder.expanduser() / f"image-{uuid.uuid4().hex[:8]}{image.suffix}")
    logger.info("generated %s image with %s/%s", path.suffix, image.provider, image.model)
    return GeneratedFile(path, image.provider, image.model, prompt.strip())


def generate_image(settings: Settings, prompt: str, *, directory: Path | None = None) -> GeneratedFile:
    """Synchronous :func:`agenerate_image`.

    Args:
        settings: Settings.
        prompt: What to draw.
        directory: Where to save.

    Returns:
        The saved file.
    """
    return asyncio.run(agenerate_image(settings, prompt, directory=directory))
