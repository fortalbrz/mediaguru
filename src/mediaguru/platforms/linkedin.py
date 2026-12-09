"""LinkedIn: OAuth 2.0 authorization-code flow and the versioned ``/rest/posts`` API.

Facts and UNVERIFIED markers come from ``docs/api-reference.md`` (LinkedIn sections). The guesses are kept
behind small helpers (:func:`_person_urn_from_sub`, :func:`feed_url`) so a live test can correct them in
one place.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from mediaguru.errors import AuthError, PlatformError
from mediaguru.http import send
from mediaguru.models import Media, Post, PostResult, Visibility
from mediaguru.oauth import new_state
from mediaguru.platforms.base import AuthRequest, Platform
from mediaguru.tokens import Token

logger = logging.getLogger(__name__)

AUTH_URL = "https://www.linkedin.com/oauth/v2/authorization"
TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"
API = "https://api.linkedin.com"
USERINFO_URL = f"{API}/v2/userinfo"

MAX_COMMENTARY = 3000  # UNVERIFIED soft limit (legacy UGC figure); the server error is surfaced anyway.
MAX_IMAGES = 20
MIN_MULTI_IMAGES = 2
MAX_ALT = 4086
MAX_VIDEO_BYTES = 500 * 1024 * 1024  # conservative: docs also mention 5 GB for fileSizeBytes.
IMAGE_MIMES = frozenset({"image/jpeg", "image/png", "image/gif"})
VIDEO_MIMES = frozenset({"video/mp4"})
POLL_INTERVAL = 3.0
POLL_TIMEOUT = 300.0  # No timeout is documented; bounded wait of our own.
HTTP_FORBIDDEN = 403

#: Reserved characters of the little text format (docs section 11).
RESERVED = frozenset("|{}@[]()<>#\\*_~")
_HASHTAG = re.compile(r"(?<![\w\\])#(?=\w)")


def escape_commentary(text: str) -> str:
    r"""Escape raw ``text`` for LinkedIn's little text format.

    Every reserved character (``| { } @ [ ] ( ) < > # \ * _ ~``) gets a backslash, a literal backslash
    included, so callers must pass raw (unescaped) text and the function is **not** idempotent. Exceptions:

    * ``#word`` that starts a word stays a plain hashtag (the docs say a plain ``#tag`` becomes a hashtag
      element; the unescaped form on write is UNVERIFIED, live-test it). A bare ``#``, ``C#`` or a ``#``
      right after a backslash is escaped;
    * ``@`` is always escaped: mentions need a URN and are not supported, so ``@name`` stays literal text.

    Args:
        text: Raw commentary (``markup.format_text`` output is raw: it does not escape).

    Returns:
        Text safe to send as ``commentary``. Newlines are untouched.
    """
    out: list[str] = []
    for i, ch in enumerate(text):
        keep_hashtag = ch == "#" and _HASHTAG.match(text, i)
        out.append(ch if keep_hashtag or ch not in RESERVED else "\\" + ch)
    return "".join(out)


def feed_url(urn: str) -> str:
    """Permalink of a post (documented for ugcPost; UNVERIFIED for share URNs).

    Args:
        urn: Post URN from the ``x-restli-id`` header.

    Returns:
        The feed URL.
    """
    return f"https://www.linkedin.com/feed/update/{urn}/"


def _person_urn_from_sub(sub: str) -> str:
    """Build the author URN from the OIDC ``sub`` (UNVERIFIED that sub equals the member id)."""
    return f"urn:li:person:{sub}"


def _enc(urn: str) -> str:
    """URL-encode a URN for a path segment."""
    return quote(urn, safe="")


def _is_video(media: Media) -> bool:
    return media.mime in VIDEO_MIMES or media.is_video


class LinkedInPlatform(Platform):
    """Publishes member posts through the versioned Posts API."""

    name = "linkedin"
    title = "LinkedIn"

    # -- validation -------------------------------------------------------------------------------------

    def validate(self, post: Post) -> list[str]:
        """Check commentary length and media rules.

        Args:
            post: Candidate post.

        Returns:
            Problems found; empty when publishable.
        """
        problems: list[str] = []
        if not post.text.strip():
            problems.append("LinkedIn commentary must not be empty")
        if len(post.text) > MAX_COMMENTARY:
            problems.append(f"LinkedIn commentary is {len(post.text)} characters; the limit is {MAX_COMMENTARY}")
        if post.reply_to:
            problems.append("LinkedIn does not support reply_to")
        problems.extend(self._validate_media(post.media))
        return problems

    @staticmethod
    def _validate_media(media: tuple[Media, ...]) -> list[str]:
        """Media rules: one video alone, or 1..20 images; supported formats; alt length."""
        if not media:
            return []
        videos = [m for m in media if _is_video(m)]
        problems: list[str] = []
        if videos and (len(media) > 1):
            return ["LinkedIn accepts one video alone: do not mix it with other media"]
        if videos:
            problems += _video_problems(videos[0])
        else:
            if len(media) > MAX_IMAGES:
                problems.append(f"LinkedIn accepts at most {MAX_IMAGES} images, got {len(media)}")
            for m in media:
                if m.mime not in IMAGE_MIMES:
                    problems.append(f"{m.path.name}: LinkedIn images must be JPEG, PNG or GIF")
                if m.alt and len(m.alt) > MAX_ALT:
                    problems.append(f"{m.path.name}: alt text is longer than {MAX_ALT} characters")
        return problems

    # -- OAuth ------------------------------------------------------------------------------------------

    def authorize(self) -> AuthRequest:
        """Build the authorization URL (no PKCE; ``state`` is sent for CSRF protection).

        Returns:
            The request to redirect the user to.
        """
        creds = self.settings.credentials(self.name)
        state = new_state()
        query = urlencode(
            {
                "response_type": "code",
                "client_id": creds.client_id,
                "redirect_uri": self.settings.redirect_uri(self.name),
                "state": state,
                "scope": " ".join(self.settings.linkedin_scopes),
            },
            quote_via=quote,
        )
        return AuthRequest(url=f"{AUTH_URL}?{query}", state=state)

    async def exchange(self, http: httpx.AsyncClient, code: str, verifier: str) -> Token:  # ruff: ignore[unused-method-argument]
        """Trade ``code`` for a token and remember the person URN from ``/v2/userinfo``.

        Args:
            http: Shared async client.
            code: Authorization code.
            verifier: Unused (LinkedIn flow has no PKCE).

        Returns:
            The token with ``extra["person_urn"]``.

        Raises:
            AuthError: Code rejected, or the identity could not be read.
        """
        creds = self.settings.credentials(self.name)
        data = await self._token_request(
            http,
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": creds.client_id,
                "client_secret": creds.client_secret,
                "redirect_uri": self.settings.redirect_uri(self.name),
            },
        )
        token = Token.from_response(data)
        try:
            info = await self._userinfo(http, token)
        except PlatformError as exc:
            raise AuthError(f"LinkedIn identity lookup failed: {exc}") from exc
        sub = str(info.get("sub") or "")
        if not sub:
            raise AuthError("LinkedIn userinfo has no 'sub'; was the 'openid' scope granted?")
        return Token.from_response(data, extra={"person_urn": _person_urn_from_sub(sub)})

    async def refresh(self, http: httpx.AsyncClient, token: Token) -> Token:
        """Refresh the access token (only partner apps get refresh tokens).

        Args:
            http: Shared async client.
            token: Token to renew.

        Returns:
            The replacement token (person URN preserved).

        Raises:
            AuthError: No refresh token, or LinkedIn rejected it.
        """
        if not token.refresh_token:
            raise AuthError("LinkedIn token expired and has no refresh token: run `mediaguru auth linkedin` again")
        creds = self.settings.credentials(self.name)
        data = await self._token_request(
            http,
            {
                "grant_type": "refresh_token",
                "refresh_token": token.refresh_token,
                "client_id": creds.client_id,
                "client_secret": creds.client_secret,
            },
        )
        new = Token.from_response(data, extra=token.extra)
        if new.refresh_token is None:
            new = Token(new.access_token, token.refresh_token, new.expires_at, new.scope, new.extra)
        return new

    async def _token_request(self, http: httpx.AsyncClient, form: dict[str, str]) -> dict[str, Any]:
        """POST the token endpoint (secret in the body) and parse the JSON, mapping failures to AuthError."""
        try:
            resp = await send(http, "POST", TOKEN_URL, data=form, retries=self.settings.max_retries)
            data = resp.json()
        except PlatformError as exc:
            raise AuthError(f"LinkedIn token request failed: {exc}") from exc
        except ValueError as exc:
            raise AuthError("LinkedIn token endpoint returned invalid JSON") from exc
        if not isinstance(data, dict) or not data.get("access_token"):
            raise AuthError("LinkedIn token endpoint returned no access_token")
        return data

    async def _userinfo(self, http: httpx.AsyncClient, token: Token) -> dict[str, Any]:
        """GET the OIDC userinfo document (no versioned headers documented for it)."""
        resp = await send(
            http,
            "GET",
            USERINFO_URL,
            headers={"Authorization": f"Bearer {token.access_token}"},
            retries=self.settings.max_retries,
        )
        try:
            data = resp.json()
        except ValueError as exc:
            raise PlatformError("LinkedIn userinfo returned invalid JSON") from exc
        return data if isinstance(data, dict) else {}

    async def whoami(self, http: httpx.AsyncClient, token: Token) -> dict[str, str]:
        """Identify the member through ``/v2/userinfo``.

        Args:
            http: Shared async client.
            token: Valid token.

        Returns:
            ``{"id": sub, "name": ...}``. Failures propagate as ``PlatformError``.
        """
        info = await self._userinfo(http, token)
        return {"id": str(info.get("sub", "")), "name": str(info.get("name", ""))}

    # -- publishing -------------------------------------------------------------------------------------

    def _headers(self, token: Token, *, method: str | None = None) -> dict[str, str]:
        """Headers required on every ``/rest`` call."""
        headers = {
            "Authorization": f"Bearer {token.access_token}",
            "Linkedin-Version": self.settings.linkedin_version,
            "X-Restli-Protocol-Version": "2.0.0",
            "Content-Type": "application/json",
        }
        if method:
            headers["X-RestLi-Method"] = method
        return headers

    @staticmethod
    def _author(token: Token) -> str:
        """Person URN stored with the token."""
        urn = token.extra.get("person_urn")
        if not urn:
            raise AuthError(
                "LinkedIn person URN unknown: run `mediaguru auth linkedin` again (or set LINKEDIN_PERSON_URN)"
            )
        return urn

    async def publish(self, http: httpx.AsyncClient, token: Token, post: Post) -> PostResult:
        """Upload media (if any) then create the post.

        Args:
            http: Shared async client.
            token: Valid token carrying ``person_urn``.
            post: Validated post.

        Returns:
            A successful result with the post URN as id and the feed URL.

        Raises:
            PlatformError: An API call failed or no id came back (``AuthError`` if no person URN).
        """
        author = self._author(token)
        content = await self._upload_content(http, token, author, post.media)
        body: dict[str, Any] = {
            "author": author,
            "commentary": escape_commentary(post.text),
            "visibility": "CONNECTIONS" if post.visibility is Visibility.CONNECTIONS else "PUBLIC",
            "distribution": {
                "feedDistribution": "MAIN_FEED",
                "targetEntities": [],
                "thirdPartyDistributionChannels": [],
            },
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": False,
        }
        if content:
            body["content"] = content
        resp = await send(
            http,
            "POST",
            f"{API}/rest/posts",
            headers=self._headers(token),
            json=body,
            idempotent=False,
            retries=self.settings.max_retries,
        )
        urn = resp.headers.get("x-restli-id")
        if not urn:
            raise PlatformError("LinkedIn created the post but returned no x-restli-id header")
        return PostResult(platform=self.name, ok=True, id=urn, url=feed_url(urn))

    async def delete(self, http: httpx.AsyncClient, token: Token, post_id: str) -> None:
        """Delete one of the member's posts.

        Args:
            http: Shared async client.
            token: Valid token.
            post_id: Post URN returned by :meth:`publish`. Failures propagate as ``PlatformError``.
        """
        await send(
            http,
            "DELETE",
            f"{API}/rest/posts/{_enc(post_id)}",
            headers=self._headers(token, method="DELETE"),
            retries=self.settings.max_retries,
        )

    # -- media ------------------------------------------------------------------------------------------

    async def _upload_content(
        self, http: httpx.AsyncClient, token: Token, author: str, media: tuple[Media, ...]
    ) -> dict[str, Any] | None:
        """Upload attachments and return the ``content`` object of the post (None for text only)."""
        if not media:
            return None
        if _is_video(media[0]):
            urn = await self._upload_video(http, token, author, media[0])
            return {"media": {"id": urn, "title": media[0].path.stem}}
        urns = [await self._upload_image(http, token, author, m) for m in media]
        if len(media) == 1:
            image: dict[str, str] = {"id": urns[0]}
            if media[0].alt:
                image["altText"] = media[0].alt
            return {"media": image}
        images = [{"id": u, **({"altText": m.alt} if m.alt else {})} for u, m in zip(urns, media, strict=True)]
        return {"multiImage": {"images": images}}

    async def _initialize(
        self, http: httpx.AsyncClient, token: Token, kind: str, request: dict[str, Any]
    ) -> dict[str, Any]:
        """POST ``/rest/<kind>?action=initializeUpload`` and return ``value``."""
        resp = await send(
            http,
            "POST",
            f"{API}/rest/{kind}?action=initializeUpload",
            headers=self._headers(token),
            json={"initializeUploadRequest": request},
            retries=self.settings.max_retries,
        )
        value = _json(resp).get("value")
        if not isinstance(value, dict):
            raise PlatformError(f"LinkedIn {kind} initializeUpload returned no 'value'")
        return value

    async def _upload_image(self, http: httpx.AsyncClient, token: Token, owner: str, media: Media) -> str:
        """InitializeUpload then PUT the bytes (the image PUT does carry Authorization)."""
        value = await self._initialize(http, token, "images", {"owner": owner})
        url, urn = value.get("uploadUrl"), value.get("image")
        if not url or not urn:
            raise PlatformError("LinkedIn image initializeUpload returned no uploadUrl/image")
        await send(
            http,
            "PUT",
            str(url),
            headers={"Authorization": f"Bearer {token.access_token}"},
            content=media.path.read_bytes(),
            retries=self.settings.max_retries,
        )
        return str(urn)

    async def _upload_video(self, http: httpx.AsyncClient, token: Token, owner: str, media: Media) -> str:
        """Initialize, PUT each part without Authorization, finalize with the ETags, wait for AVAILABLE."""
        value = await self._initialize(
            http,
            token,
            "videos",
            {"owner": owner, "fileSizeBytes": media.size, "uploadCaptions": False, "uploadThumbnail": False},
        )
        urn, instructions = value.get("video"), value.get("uploadInstructions")
        if not urn or not instructions:
            raise PlatformError("LinkedIn video initializeUpload returned no video/uploadInstructions")
        etags = await self._put_parts(http, media.path, instructions)
        await send(
            http,
            "POST",
            f"{API}/rest/videos?action=finalizeUpload",
            headers=self._headers(token),
            json={
                "finalizeUploadRequest": {
                    "video": urn,
                    "uploadToken": value.get("uploadToken", ""),
                    "uploadedPartIds": etags,
                }
            },
            retries=self.settings.max_retries,
        )
        await self._wait_available(http, token, str(urn))
        return str(urn)

    async def _put_parts(self, http: httpx.AsyncClient, path: Path, instructions: list[dict[str, Any]]) -> list[str]:
        """PUT every byte range (inclusive) and collect the ETags in order."""
        etags: list[str] = []
        with path.open("rb") as fh:
            for part in instructions:
                first, last = int(part["firstByte"]), int(part["lastByte"])
                fh.seek(first)
                chunk = fh.read(last - first + 1)
                resp = await send(
                    http,
                    "PUT",
                    str(part["uploadUrl"]),
                    headers={"Content-Type": "application/octet-stream"},  # NO Authorization (docs: VERIFIED)
                    content=chunk,
                    retries=self.settings.max_retries,
                )
                etag = resp.headers.get("etag", "").strip().strip('"')
                if not etag:
                    raise PlatformError("LinkedIn video part upload returned no ETag")
                etags.append(etag)
        return etags

    async def _wait_available(self, http: httpx.AsyncClient, token: Token, urn: str) -> None:
        """Poll the video until AVAILABLE (bounded). A 403 means we may not read it: proceed optimistically."""
        waited = 0.0
        while True:
            try:
                resp = await send(
                    http,
                    "GET",
                    f"{API}/rest/videos/{_enc(urn)}",
                    headers=self._headers(token),
                    retries=self.settings.max_retries,
                )
            except PlatformError as exc:
                if exc.status != HTTP_FORBIDDEN:
                    raise
                logger.warning("cannot read video status (403); posting without waiting")
                return
            info = _json(resp)
            status = info.get("status")
            if status == "AVAILABLE":
                return
            if status == "PROCESSING_FAILED":
                raise PlatformError(
                    f"LinkedIn video processing failed: {info.get('processingFailureReason', 'unknown')}"
                )
            if waited >= POLL_TIMEOUT:
                raise PlatformError(f"LinkedIn video still {status or 'unknown'} after {POLL_TIMEOUT:.0f}s")
            await asyncio.sleep(POLL_INTERVAL)
            waited += POLL_INTERVAL


def _video_problems(video: Media) -> list[str]:
    """Rules for a single video."""
    problems: list[str] = []
    if video.mime not in VIDEO_MIMES:
        problems.append(f"{video.path.name}: LinkedIn video must be MP4")
    if video.size > MAX_VIDEO_BYTES:
        problems.append(f"{video.path.name}: video is larger than {MAX_VIDEO_BYTES // (1024 * 1024)} MiB")
    return problems


def _json(resp: httpx.Response) -> Mapping[str, Any]:
    """Parse a JSON object body or raise PlatformError."""
    try:
        data = resp.json()
    except ValueError as exc:
        raise PlatformError("LinkedIn returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise PlatformError("LinkedIn returned an unexpected JSON body")
    return data
