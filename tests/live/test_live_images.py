"""Live checks of posting with a *generated* image (``pyllmrouter`` image provider + real X / LinkedIn accounts).

Plain file-image posts are covered in ``test_live_x.py`` / ``test_live_linkedin.py``; this module covers the
``mediaguru post --generate-image`` flow: the picture is generated, saved, then published with alt text taken from the
prompt. Each test spends one image generation plus one post per platform (posts are deleted afterwards). Tests
**skip** when ``pyllmrouter`` is missing, no image provider is usable, or the platform is not authorized.

Run: ``uv run pytest -m live --no-cov -s tests/live/test_live_images.py``.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from mediaguru import MediaGuru, Settings
from mediaguru.errors import ConfigError
from mediaguru.images import GeneratedFile, alt_for, generate_image
from tests.live.conftest import Cleanup

pytestmark = pytest.mark.live

PROMPT = "a small blue square on a white background, flat minimal icon"


@pytest.fixture(scope="module")
def generated(live_settings: Settings, tmp_path_factory: pytest.TempPathFactory) -> GeneratedFile:
    """One generated image shared by the module; skips when no image provider works."""
    pytest.importorskip("pyllmrouter", reason='pip install "mediaguru[llm]"')
    settings = dataclasses.replace(live_settings, media_dir=None)
    try:
        return generate_image(settings, PROMPT, directory=tmp_path_factory.mktemp("live-images"))
    except ConfigError as exc:
        pytest.skip(f"no usable image provider: {exc}")


def test_generated_file_is_a_real_image(generated: GeneratedFile) -> None:
    assert generated.path.is_file()
    assert generated.path.stat().st_size > 0
    assert generated.path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif"}


@pytest.mark.parametrize("platform", ["x", "linkedin"])
def test_post_generated_image(
    platform: str, request: pytest.FixtureRequest, cleanup: Cleanup, unique_text: str, generated: GeneratedFile
) -> None:
    """The generated picture is uploaded with the prompt as alt text, posted, and deleted."""
    mg: MediaGuru = request.getfixturevalue(f"{platform}_mg")
    path: Path = generated.path
    result = mg.post(unique_text, path, to=[platform], alt=alt_for(PROMPT))[platform]
    cleanup.track(result)
    assert result.ok, result.error
    assert result.id
    assert cleanup.delete(result).ok
