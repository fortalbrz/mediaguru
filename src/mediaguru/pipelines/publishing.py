"""Publishing step shared by the pipelines: send drafted posts, one per platform and language."""

from __future__ import annotations

import logging
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from mediaguru import images
from mediaguru.client import MediaGuru
from mediaguru.config import Settings
from mediaguru.drafting import Draft, default_chat, place_links, trim_url
from mediaguru.errors import MediaGuruError, ValidationError
from mediaguru.fitting import fit_drafts
from mediaguru.models import Post, PostResult

logger = logging.getLogger(__name__)

IMAGE_TEXT_CHARS = 600  # how much of the post the image prompt quotes


@dataclass(frozen=True, slots=True)
class PostImage:
    """An image attached to every post of a run.

    Attributes:
        path: The image file.
        alt: Its alt text.
    """

    path: Path
    alt: str


async def craft_image_prompt(settings: Settings, text: str) -> str:
    """The image generator prompt for a post: the LLM describes a meaningful scene, never the post's words.

    Args:
        settings: Settings (the LLM of the drafting).
        text: The post, without links.

    Returns:
        The model's prompt; when the LLM is unavailable or answers nothing, a fixed prompt that applies the same rules.
    """
    try:
        chat = default_chat(settings)
        chat.set_system_message(
            "You write prompts for an AI image generator. Reply with the prompt only, in English, at most 80 words. "
            + images.IMAGE_RULES
        )
        reply = " ".join((await chat.achat(f"The post:\n{text}")).split())
    except Exception as exc:  # noqa: BLE001  (no LLM must never stop the image)
        logger.warning("image prompt not crafted, using the generic one: %s", exc)
        reply = ""
    if reply:
        return reply
    return f"{images.IMAGE_RULES} The post is about: {text}"


async def make_image(settings: Settings, drafts: Sequence[Draft]) -> PostImage:
    """Generate one image that fits the posts (``[llm] image_provider`` / ``image_model``).

    Args:
        settings: Settings.
        drafts: The posts; the first one (the primary language) says what the picture is about.

    Returns:
        The image, to attach to every draft.

    Raises:
        ConfigError: No image backend is available or it failed.
        ValidationError: No drafts to illustrate.
    """  # ruff: ignore[docstring-extraneous-exception]
    if not drafts:
        raise ValidationError("no posts to make an image for")  # noqa: TRY003
    first = drafts[0]
    text = " ".join(_ANY_URL.sub("", first.parts[0] if first.thread else first.text).split())[:IMAGE_TEXT_CHARS]
    prompt = await craft_image_prompt(settings, text)
    got = await images.agenerate_image(settings, prompt)
    logger.info("generated image %s (%s/%s)", got.path, got.provider, got.model)
    return PostImage(got.path, images.alt_for(text))


async def try_make_image(settings: Settings, drafts: Sequence[Draft]) -> PostImage | None:
    """:func:`make_image` when ``[llm] image`` is on; None (the posts go out without an image) when it is off or fails.

    Args:
        settings: Settings.
        drafts: The posts.

    Returns:
        The image, or None. A failure, whatever its cause, is logged as a warning and never raised.
    """
    if not settings.create_image:
        return None
    try:
        return await make_image(settings, drafts)
    except Exception as exc:  # noqa: BLE001  (an image that cannot be made must never stop the post)
        logger.warning("no image, posting without it: %s", exc)
        return None


async def _send(mg: MediaGuru, d: Draft, *, dry_run: bool, image: PostImage | None = None) -> list[PostResult]:
    """Send (or validate) one draft; thread drafts go out as a reply chain on X (the image on its first tweet)."""
    extra: dict[str, Any] = {"media": [image.path], "alt": image.alt} if image else {}
    if d.thread:
        reports = await mg.apost_thread(d.parts, dry_run=dry_run, **extra)
        answers = [r for rep in reports for r in rep.results]
        if len(reports) < len(d.parts):  # the chain stops at the first failure, which is already in ``answers``
            answers.append(PostResult("x", ok=False, error=f"{len(d.parts) - len(reports)} tweet(s) not sent"))
        return answers
    if image:
        return list((await mg.apost(d.text, [image.path], to=[d.platform], alt=image.alt, dry_run=dry_run)).results)
    return list((await mg.apost(d.text, to=[d.platform], dry_run=dry_run)).results)


async def publish_drafts(
    mg: MediaGuru, drafts: Sequence[Draft], *, dry_run: bool = False, image: PostImage | None = None
) -> list[tuple[Draft, list[PostResult]]]:
    """Publish every draft; a failing draft never stops the others.

    First, every over-limit draft is shortened with the LLM (:func:`mediaguru.fitting.fit_drafts`; nothing is created
    when none is over), so what is sent and returned may be a shortened copy of the draft given. A draft that cannot be
    fitted goes on unchanged and fails as before. Then, before the first real send, every draft is validated with a dry
    run (limits, credentials, authorization), so a problem that would make a later draft raise is found while nothing
    has been sent yet.

    Args:
        mg: The client.
        drafts: Posts to send.
        dry_run: Validate against the platforms and send nothing.
        image: Attached to every draft (every platform and language; the first tweet of a thread).

    Returns:
        ``(draft, results)`` per draft, the draft being the one sent (the shortened copy when it was fitted). Once
        sending has started, an error becomes a failed ``PostResult`` for that draft instead of aborting the rest.

    Raises:
        MediaGuruError: The pre-flight validation failed (nothing was sent).
    """  # ruff: ignore[docstring-extraneous-exception]
    drafts = (await fit_drafts(mg.settings, drafts)).drafts
    if not dry_run:
        for d in drafts:
            await _send(mg, d, dry_run=True, image=image)
    results: list[tuple[Draft, list[PostResult]]] = []
    for d in drafts:
        try:
            answers = await _send(mg, d, dry_run=dry_run, image=image)
        except MediaGuruError as exc:
            logger.warning("%s post failed: %s", d.platform, exc)
            answers = [PostResult(d.platform, ok=False, error=str(exc), dry_run=dry_run)]
        results.append((d, answers))
    return results


_ANY_URL = re.compile(r"https?://\S+", re.IGNORECASE)


def strip_links(text: str, urls: Collection[str]) -> str:
    """``text`` without the given links (matched whole, so a link that is the start of another is not touched).

    Args:
        text: A post or a tweet.
        urls: The links to remove.

    Returns:
        The text with those links gone and the gap they leave tidied up.
    """
    drop = set(urls)
    if not drop:
        return text
    out = _ANY_URL.sub(
        lambda m: m.group()[len(trim_url(m.group())) :] if trim_url(m.group()) in drop else m.group(), text
    )
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"[ \t]+([.,;:!?])", r"\1", out)
    return "\n".join(line.rstrip() for line in out.split("\n")).strip()


def ensure_link(draft: Draft, url: str, *, settings: object, drop: Collection[str] = ()) -> Draft:
    """The draft with ``url`` exactly once (before the hashtags; on the last tweet of a thread), re-validated.

    Args:
        draft: A drafted post.
        url: The link every post must carry.
        settings: The :class:`~mediaguru.config.Settings` used to re-measure and re-validate the post.
        drop: Other links to remove first (e.g. the model's shortened copy of ``url``).

    Returns:
        ``draft`` itself when it already is right; otherwise a new draft.
    """
    from mediaguru.platforms import build  # noqa: PLC0415
    from mediaguru.platforms.x import x_weighted_length  # noqa: PLC0415

    parts = draft.parts if draft.thread else (draft.text,)
    kept = tuple(strip_links(p, {url, *drop} if i < len(parts) - 1 else drop) for i, p in enumerate(parts))
    if len(kept) > 1:  # a tweet that was only the link (or its "2/" number) is gone, not left empty
        kept = (*(p for p in kept[:-1] if re.sub(r"^\s*\d+\s*/\s*\d*\s*$", "", p).strip()), kept[-1])
    on_last = any(trim_url(m.group()) == url for m in _ANY_URL.finditer(kept[-1]))
    if kept == parts and on_last and sum(p.count(url) for p in parts) == 1:
        return draft
    fixed = (*kept[:-1], place_links(kept[-1] if on_last else f"{kept[-1]}\n{url}"))
    platform = build(draft.platform, settings)  # type: ignore[arg-type]
    if draft.thread:
        old = tuple(p for p in draft.problems if not p.startswith("tweet "))  # e.g. "needs at least 2 tweets"
        problems = old + tuple(
            f"tweet {i}: {msg}" for i, tweet in enumerate(fixed, 1) for msg in platform.validate(Post(text=tweet))
        )
        length = max(x_weighted_length(t) for t in fixed)
        return replace(draft, text="\n---\n".join(fixed), parts=fixed, length=length, problems=problems)
    text = fixed[0]
    length = x_weighted_length(text) if draft.platform == "x" else len(text)
    return replace(draft, text=text, length=length, problems=tuple(platform.validate(Post(text=text))))
