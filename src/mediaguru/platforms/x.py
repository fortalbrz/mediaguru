"""X (Twitter) platform: OAuth 2.0 PKCE, chunked v2 media upload, ``POST /2/tweets``.

Endpoints and limits follow ``docs/api-reference.md``. Everything marked UNVERIFIED there is isolated in
small helpers (``_token_from_response``, ``_friendly``, ``_processing_delay``) so a live test can adjust it.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import logging
import re
import unicodedata
from collections.abc import Sequence
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from mediaguru.errors import AuthError, PlatformError
from mediaguru.http import send
from mediaguru.models import Media, Post, PostResult
from mediaguru.oauth import new_state, pkce_pair
from mediaguru.platforms.base import AuthRequest, Platform
from mediaguru.platforms.x_read import (
    FIELDS_PARAM,
    MAX_IDS,
    MENTIONS_RANGE,
    POST_FIELDS,
    SEARCH_RANGE,
    USER_FIELDS,
    XPage,
    XPost,
    XUser,
    clamp,
    parse_page,
    parse_posts,
    parse_user,
)
from mediaguru.tokens import Token

logger = logging.getLogger(__name__)

AUTHORIZE_URL = "https://x.com/i/oauth2/authorize"
API = "https://api.x.com"
TOKEN_URL = f"{API}/2/oauth2/token"
ME_URL = f"{API}/2/users/me"
TWEETS_URL = f"{API}/2/tweets"
UPLOAD_URL = f"{API}/2/media/upload"
METADATA_URL = f"{API}/2/media/metadata"

URL_WEIGHT = 23
# The API allows 20 photos; X clients and this package keep the classic limit of 4.
MAX_IMAGES = 4
MAX_ALT_LENGTH = 1000
MB = 1024 * 1024
MAX_IMAGE_BYTES = 5 * MB
MAX_GIF_BYTES = 15 * MB
# Video caps depend on the posting account (512 MB default, 16 GB Premium): only reject what the API cannot take.
MAX_VIDEO_BYTES = 16 * 1024 * MB
CHUNK_BYTES = 4 * MB
MAX_PROCESSING_WAIT = 300.0
MIN_POLL, MAX_POLL = 1.0, 30.0
DEFAULT_EXPIRES_IN = 7200  # docs: access tokens last two hours; used only when ``expires_in`` is absent.

# twitter-text also links scheme-less domains (``example.com/path``) when the TLD is a known one. We mirror that
# conservatively with a short list of generic TLDs and unambiguous country codes. Codes that are also common
# words or file extensions (it, is, in, to, no, us, me, py, sh, js, md, rs...) are left out on purpose, so
# "Done.It was" or "script.py" are not mistaken for links. A domain right after a word character, ``@``, ``.``,
# ``/``, ``:`` or ``-`` (e-mail addresses, parts of other URLs) never matches.
_TLDS = (
    "com|org|net|edu|gov|mil|int|info|biz|name|pro|io|co|ly|ai|app|dev|xyz|online|site|tech|store|blog|news|cloud|"
    "uk|de|fr|nl|eu|ca|au|jp|br|ch|se|dk|fi|pl|tv|fm|gg"
)
_URL_RE = re.compile(
    r"https?://[^\s<>]+"
    r"|(?<![\w@./:-])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+(?:" + _TLDS + r")(?![\w-])(?::\d+)?(?:/[^\s<>]*)?",
    re.IGNORECASE,
)
_URL_TRAIL = ".,;:!?)]}'\""
_ID_RE = re.compile(r"^[0-9]{1,19}$")
_ZWJ = 0x200D
_ZERO_WIDTH = frozenset({_ZWJ, 0xFE0F, *range(0x1F3FB, 0x1F400)})  # ZWJ, variation selector, skin tones
_LIGHT_RANGES = ((0, 4351), (8192, 8205), (8208, 8223), (8242, 8247))  # twitter-text weight 1; others 2
_REGIONAL = range(0x1F1E6, 0x1F200)  # a pair of regional indicators is one flag
_KEYCAP_BASE = frozenset("0123456789#*")
_KEYCAP = 0x20E3
_VS16 = 0xFE0F
# Approximation of Unicode Extended_Pictographic (the stdlib has no such property).
_PICTOGRAPHIC = (
    (0x00A9, 0x00AE), (0x203C, 0x2049), (0x2122, 0x2139), (0x2190, 0x21FF), (0x2300, 0x23FF),
    (0x24C2, 0x24C2), (0x25A0, 0x25FF), (0x2600, 0x27BF), (0x2900, 0x297F), (0x2B00, 0x2BFF),
    (0x3030, 0x303D), (0x3297, 0x3299), (0x1F000, 0x1FAFF),
)  # fmt: skip


def _char_weight(cp: int) -> int:
    """Weight of one code point (twitter-text default config)."""
    return 1 if any(lo <= cp <= hi for lo, hi in _LIGHT_RANGES) else 2


def _is_pictographic(cp: int) -> bool:
    """Whether ``cp`` is (approximately) an emoji-like pictograph."""
    return any(lo <= cp <= hi for lo, hi in _PICTOGRAPHIC)


def _cluster(text: str, i: int) -> int:
    """Length of a flag pair or keycap sequence starting at ``i`` (0 when there is none)."""
    cp = ord(text[i])
    if cp in _REGIONAL and i + 1 < len(text) and ord(text[i + 1]) in _REGIONAL:
        return 2
    if text[i] in _KEYCAP_BASE:
        j = i + 1 + (i + 1 < len(text) and ord(text[i + 1]) == _VS16)
        if j < len(text) and ord(text[j]) == _KEYCAP:
            return j + 1 - i
    return 0


def _plain_weight(text: str) -> int:
    """Weight of URL-free text; flags, keycaps and pictographic ZWJ sequences count as one emoji."""
    total, glue, pict, i = 0, False, False, 0
    while i < len(text):
        cp = ord(text[i])
        if size := _cluster(text, i):
            total, glue, pict, i = total + 2, False, False, i + size
            continue
        i += 1
        if cp == _ZWJ and pict and i < len(text) and _is_pictographic(ord(text[i])):
            glue = True  # joins two pictographs: free, and so is the next one
            continue
        if cp in _ZERO_WIDTH and cp != _ZWJ:
            continue  # variation selector / skin tone modify the previous emoji
        total += 0 if glue else _char_weight(cp)
        glue, pict = False, _is_pictographic(cp) or (glue and pict)
    return total


def x_weighted_length(text: str) -> int:
    """Length of ``text`` as X counts it (twitter-text weighting).

    URLs (with or without scheme, see ``_TLDS``) count 23, emoji and CJK count 2, everything else 1, after NFC
    normalization.

    Args:
        text: Candidate post text.

    Returns:
        The weighted length; a post is valid when it is at most 280.
    """
    text = unicodedata.normalize("NFC", text)
    total, pos = 0, 0
    for m in _URL_RE.finditer(text):
        url = m.group().rstrip(_URL_TRAIL)
        end = m.start() + len(url)
        total += _plain_weight(text[pos : m.start()]) + URL_WEIGHT
        pos = end
    return total + _plain_weight(text[pos:])


def x_links(text: str) -> set[str]:
    """The links of ``text`` as X sees them: with a scheme or bare (``example.com/p``, see ``_TLDS``).

    Args:
        text: Candidate post text.

    Returns:
        The links, without the punctuation glued to their end.
    """
    return {m.group().rstrip(_URL_TRAIL) for m in _URL_RE.finditer(unicodedata.normalize("NFC", text))}


def _data(resp: httpx.Response) -> dict[str, Any]:
    """Return the ``data`` object of a JSON response or raise a secret-free ``PlatformError``."""
    try:
        data = resp.json()["data"]
    except (ValueError, KeyError, TypeError) as exc:
        raise PlatformError("X returned an unexpected response (no 'data' object)") from exc
    if not isinstance(data, dict):
        raise PlatformError("X returned an unexpected response ('data' is not an object)")
    return data


def _body(resp: httpx.Response) -> dict[str, Any]:
    """The JSON object of a response, or a secret-free ``PlatformError``."""
    try:
        body = resp.json()
    except ValueError as exc:
        raise PlatformError("X returned a response that is not JSON") from exc
    if not isinstance(body, dict):
        raise PlatformError("X returned an unexpected response (not a JSON object)")
    return body


def _valid_id(value: str) -> str:
    """``value`` when it is a numeric X id, else a ``PlatformError`` (before any request is built)."""
    if not _ID_RE.match(value):
        raise PlatformError(f"invalid X id {value!r}")
    return value


def _friendly(exc: PlatformError) -> PlatformError:
    """Add a hint for the documented 402/403 cases; duplicates are detected by text (UNVERIFIED by the docs)."""
    msg = str(exc).lower()
    if exc.status == 402:
        return PlatformError("X API credits are depleted (HTTP 402); top up the developer account", status=402)
    if exc.status == 403 and "duplicate" in msg:
        return PlatformError("X rejected the post as a duplicate (HTTP 403)", status=403)
    return exc


def _processing_delay(info: dict[str, Any]) -> float:
    """Seconds to wait before the next status poll, from ``check_after_secs`` (clamped; default 1)."""
    try:
        value = float(info.get("check_after_secs", MIN_POLL))
    except (TypeError, ValueError):
        value = MIN_POLL
    return min(max(value, MIN_POLL), MAX_POLL)


async def _sleep(seconds: float) -> None:
    """Sleep (a seam so tests do not wait)."""
    await asyncio.sleep(seconds)


def _category(media: Media) -> str:
    """``media_category`` for a regular post."""
    if media.is_video:
        return "tweet_video"
    return "tweet_gif" if media.is_gif else "tweet_image"


def _media_problems(media: tuple[Media, ...]) -> list[str]:
    """Mix, count and size rules for attachments."""
    problems: list[str] = []
    videos = [m for m in media if m.is_video]
    gifs = [m for m in media if m.is_gif]
    images = [m for m in media if not m.is_video and not m.is_gif]
    if len(videos) > 1:
        problems.append("X allows only one video per post")
    if len(gifs) > 1:
        problems.append("X allows only one GIF per post")
    if len(images) > MAX_IMAGES:
        problems.append(f"X allows at most {MAX_IMAGES} images per post (got {len(images)})")
    if sum(map(bool, (videos, gifs, images))) > 1:
        problems.append("X cannot mix images, a GIF and a video in one post")
    for m in media:
        problems.extend(_one_media_problems(m))
    return problems


def _one_media_problems(m: Media) -> list[str]:
    """Size and alt-text sanity of a single attachment."""
    limit = MAX_VIDEO_BYTES if m.is_video else MAX_GIF_BYTES if m.is_gif else MAX_IMAGE_BYTES
    try:
        size = m.size
    except OSError:
        return [f"cannot read media file {m.path.name}"]
    out = []
    if size == 0:
        out.append(f"{m.path.name} is empty")
    elif size > limit:
        out.append(f"{m.path.name} is {size / MB:.1f} MB; X allows at most {limit // MB} MB for this type")
    if m.alt and len(m.alt) > MAX_ALT_LENGTH:
        out.append(f"alt text of {m.path.name} exceeds {MAX_ALT_LENGTH} characters")
    return out


def _tweet_body(post: Post, media_ids: list[str]) -> dict[str, Any]:
    """JSON body of ``POST /2/tweets`` (unknown fields are rejected by X, so only documented ones)."""
    body: dict[str, Any] = {}
    if post.text:
        body["text"] = unicodedata.normalize("NFC", post.text)
    if post.reply_to:
        body["reply"] = {"in_reply_to_tweet_id": post.reply_to}
    if media_ids:
        body["media"] = {"media_ids": media_ids}
    return body


def _token_from_response(resp: httpx.Response, *, requested_scope: str, old: Token | None = None) -> Token:
    """Parse a token-endpoint response defensively (field names are UNVERIFIED in the docs)."""
    try:
        data = dict(resp.json())
        data["access_token"]
        data.setdefault("expires_in", DEFAULT_EXPIRES_IN)
        token = Token.from_response(data, extra=dict(old.extra) if old else None)
    except (ValueError, KeyError, TypeError) as exc:
        raise AuthError("X returned an unexpected token response") from exc
    updates: dict[str, Any] = {}
    if not token.scope:
        updates["scope"] = old.scope if old and old.scope else requested_scope
    if token.refresh_token is None and old is not None:
        updates["refresh_token"] = old.refresh_token  # keep it when X does not rotate it
    return dataclasses.replace(token, **updates) if updates else token


class XPlatform(Platform):
    """Publishes to X through the v2 API."""

    name = "x"
    title = "X"

    def validate(self, post: Post) -> list[str]:
        """Check a post against X's limits without any network call.

        Args:
            post: Candidate post.

        Returns:
            Problems found; empty when publishable.
        """
        problems: list[str] = []
        if not post.text.strip() and not post.media:
            problems.append("post has no text and no media")
        length = x_weighted_length(post.text)
        limit = self.settings.x_limit
        if length > limit:
            problems.append(f"text is {length} characters weighted; X allows {limit}")
        if post.reply_to and not _ID_RE.match(post.reply_to):
            problems.append("reply_to must be a numeric tweet id")
        problems.extend(_media_problems(post.media))
        return problems

    def authorize(self) -> AuthRequest:
        """Build the PKCE authorization URL.

        Returns:
            URL, state and code verifier.

        """
        creds = self.settings.credentials("x")
        verifier, challenge = pkce_pair()
        state = new_state()
        query = urlencode(
            {
                "response_type": "code",
                "client_id": creds.client_id,
                "redirect_uri": self.settings.redirect_uri("x"),
                "scope": " ".join(self.settings.x_scopes),
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
            quote_via=quote,
        )
        return AuthRequest(url=f"{AUTHORIZE_URL}?{query}", state=state, verifier=verifier)

    async def exchange(self, http: httpx.AsyncClient, code: str, verifier: str) -> Token:
        """Trade the authorization code for a token (the code lives only 30 s: no retries).

        Args:
            http: Shared async client.
            code: Authorization code from the redirect.
            verifier: PKCE verifier from :meth:`authorize`.

        Returns:
            The new token.

        """
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.settings.redirect_uri("x"),
            "code_verifier": verifier,
        }
        resp = await self._token_call(http, form, "authorization code")
        return _token_from_response(resp, requested_scope=" ".join(self.settings.x_scopes))

    async def refresh(self, http: httpx.AsyncClient, token: Token) -> Token:
        """Get a new access token; persist the returned token, the refresh token may rotate.

        Args:
            http: Shared async client.
            token: Expired token holding a refresh token.

        Returns:
            The replacement token.

        Raises:
            AuthError: No refresh token or X rejected it.
        """
        if not token.refresh_token:
            raise AuthError("X token has no refresh token; run `mediaguru auth x` again")
        form = {"grant_type": "refresh_token", "refresh_token": token.refresh_token}
        resp = await self._token_call(http, form, "refresh token")
        return _token_from_response(resp, requested_scope=token.scope, old=token)

    async def whoami(self, http: httpx.AsyncClient, token: Token) -> dict[str, str]:
        """Return the authorized account.

        Args:
            http: Shared async client.
            token: Valid token.

        Returns:
            ``{"id", "name", "username"}``.

        """
        resp = await self._send(http, "GET", ME_URL, token)
        data = _data(resp)
        return {k: str(data.get(k, "")) for k in ("id", "name", "username")}

    async def publish(self, http: httpx.AsyncClient, token: Token, post: Post) -> PostResult:
        """Upload media (if any) then create the tweet.

        Args:
            http: Shared async client.
            token: Valid token.
            post: Validated post.

        Returns:
            Successful result with the tweet id and ``https://x.com/i/status/<id>``.

        Raises:
            PlatformError: Upload, processing or creation failed.
        """
        media_ids = [await self._upload(http, token, m) for m in post.media]
        try:
            resp = await self._send(
                http, "POST", TWEETS_URL, token, idempotent=False, json=_tweet_body(post, media_ids)
            )
        except PlatformError as exc:
            raise _friendly(exc) from exc
        tweet_id = str(_data(resp).get("id") or "")
        if not tweet_id:
            raise PlatformError("X created the post but returned no id")
        logger.info("published tweet %s", tweet_id)
        return PostResult(platform="x", ok=True, id=tweet_id, url=f"https://x.com/i/status/{tweet_id}")

    async def delete(self, http: httpx.AsyncClient, token: Token, post_id: str) -> None:
        """Delete one of the account's tweets.

        Args:
            http: Shared async client.
            token: Valid token.
            post_id: Tweet id.

        Raises:
            PlatformError: Invalid id, the API refused, or X did not confirm the deletion.
        """
        if not _ID_RE.match(post_id):
            raise PlatformError(f"invalid tweet id {post_id!r}")
        resp = await self._send(http, "DELETE", f"{TWEETS_URL}/{post_id}", token)
        if _data(resp).get("deleted") is not True:
            raise PlatformError("X did not confirm the deletion")

    # -- reads (parsing lives in ``x_read``; ``tweet.fields`` only, never ``expansions``: each expansion is billed)

    async def mentions(
        self, http: httpx.AsyncClient, token: Token, user_id: str, *,
        since_id: str | None = None, max_results: int = 100, pagination_token: str | None = None,
    ) -> XPage:  # fmt: skip
        """One page of the posts that mention ``user_id``, newest first.

        Args:
            http: Shared async client.
            token: Valid token.
            user_id: Numeric id of the mentioned account.
            since_id: Only posts newer than this id.
            max_results: Page size, clamped to 5-100.
            pagination_token: ``next_token`` of the previous page.

        Returns:
            The page.
        """
        params: dict[str, Any] = {FIELDS_PARAM: POST_FIELDS, "max_results": clamp(max_results, MENTIONS_RANGE)}
        if since_id:
            params["since_id"] = _valid_id(since_id)
        if pagination_token:
            params["pagination_token"] = pagination_token
        return await self._page(http, token, f"/users/{_valid_id(user_id)}/mentions", params)

    async def user_posts(self, http: httpx.AsyncClient, token: Token, user_id: str, *, max_results: int = 50) -> XPage:
        """The latest original posts of ``user_id`` (no retweets, no replies).

        Args:
            http: Shared async client.
            token: Valid token.
            user_id: Numeric account id.
            max_results: Page size, clamped to 5-100.

        Returns:
            The page.
        """
        params = {
            FIELDS_PARAM: POST_FIELDS,
            "max_results": clamp(max_results, MENTIONS_RANGE),
            "exclude": "retweets,replies",
        }
        return await self._page(http, token, f"/users/{_valid_id(user_id)}/tweets", params)

    async def search_conversation(
        self, http: httpx.AsyncClient, token: Token, conversation_id: str, *, max_results: int = 100
    ) -> XPage:
        """Posts of one conversation from the last 7 days (search recent).

        Args:
            http: Shared async client.
            token: Valid token.
            conversation_id: Id of the root post.
            max_results: Page size, clamped to 10-100.

        Returns:
            The page.
        """
        params = {
            "query": f"conversation_id:{_valid_id(conversation_id)}",
            FIELDS_PARAM: POST_FIELDS,
            "max_results": clamp(max_results, SEARCH_RANGE),
        }
        return await self._page(http, token, "/tweets/search/recent", params)

    async def get_posts(self, http: httpx.AsyncClient, token: Token, ids: Sequence[str]) -> tuple[XPost, ...]:
        """Look posts up by id (deleted or hidden ones are simply missing from the result).

        Args:
            http: Shared async client.
            token: Valid token.
            ids: Numeric post ids; no request is made for an empty sequence.

        Returns:
            The posts X returned.

        Raises:
            ValueError: More than 100 ids.
        """
        if len(ids) > MAX_IDS:
            raise ValueError(f"at most {MAX_IDS} ids per lookup (got {len(ids)})")  # noqa: TRY003
        if not ids:
            return ()
        params = {"ids": ",".join(_valid_id(i) for i in ids), FIELDS_PARAM: POST_FIELDS}
        resp = await self._send(http, "GET", f"{API}/2/tweets", token, params=params)
        return parse_posts(_body(resp))

    async def user_by_id(self, http: httpx.AsyncClient, token: Token, user_id: str) -> XUser:
        """Read one profile (id, username, follower count).

        Args:
            http: Shared async client.
            token: Valid token.
            user_id: Numeric account id.

        Returns:
            The user.
        """
        params = {"user.fields": USER_FIELDS}
        resp = await self._send(http, "GET", f"{API}/2/users/{_valid_id(user_id)}", token, params=params)
        return parse_user(_body(resp))

    async def _page(self, http: httpx.AsyncClient, token: Token, path: str, params: dict[str, Any]) -> XPage:
        """GET ``path`` and parse a page of posts."""
        resp = await self._send(http, "GET", f"{API}/2{path}", token, params=params)
        return parse_page(_body(resp))

    # -- internals ---------------------------------------------------------------------------------------------

    async def _send(
        self, http: httpx.AsyncClient, method: str, url: str, token: Token, **kwargs: Any
    ) -> httpx.Response:
        """``http.send`` with the Bearer header and the configured retries; 402/duplicate get a friendly message.

        Every API call goes through here, so the "credits depleted" mapping holds for media upload and metadata
        calls too, not only for ``POST /2/tweets``.
        """
        headers = {"Authorization": f"Bearer {token.access_token}"}
        try:
            return await send(http, method, url, headers=headers, retries=self.settings.max_retries, **kwargs)
        except PlatformError as exc:
            raise _friendly(exc) from exc

    async def _token_call(self, http: httpx.AsyncClient, form: dict[str, str], what: str) -> httpx.Response:
        """POST to the token endpoint with HTTP Basic client authentication."""
        creds = self.settings.credentials("x")
        basic = base64.b64encode(f"{creds.client_id}:{creds.client_secret}".encode()).decode("ascii")
        try:
            return await send(
                http, "POST", TOKEN_URL, idempotent=False, retries=0, data=form,
                headers={"Authorization": f"Basic {basic}"},
            )  # fmt: skip
        except PlatformError as exc:
            raise AuthError(f"X rejected the {what} (HTTP {exc.status or 'network error'})") from exc

    async def _upload(self, http: httpx.AsyncClient, token: Token, media: Media) -> str:
        """Chunked upload: initialize, append, finalize, wait for processing, set alt text."""
        init = await self._send(
            http, "POST", f"{UPLOAD_URL}/initialize", token,
            json={"media_type": media.mime, "total_bytes": media.size, "media_category": _category(media)},
        )  # fmt: skip
        media_id = str(_data(init).get("id") or "")
        if not media_id:
            raise PlatformError("X media initialize returned no id")
        await self._append_all(http, token, media_id, media)
        fin = await self._send(http, "POST", f"{UPLOAD_URL}/{media_id}/finalize", token, idempotent=False)
        await self._wait_processed(http, token, media_id, _data(fin).get("processing_info"))
        if media.alt and not media.is_video:
            await self._send(
                http, "POST", METADATA_URL, token,
                json={"id": media_id, "metadata": {"alt_text": {"text": media.alt}}},
            )  # fmt: skip
        return media_id

    async def _append_all(self, http: httpx.AsyncClient, token: Token, media_id: str, media: Media) -> None:
        """Send the file in sequential 4 MiB segments (multipart)."""
        with media.path.open("rb") as fh:
            index = 0
            while chunk := fh.read(CHUNK_BYTES):
                await self._send(
                    http, "POST", f"{UPLOAD_URL}/{media_id}/append", token,
                    data={"segment_index": str(index)},
                    files={"media": ("chunk", chunk, "application/octet-stream")},
                )  # fmt: skip
                index += 1

    async def _wait_processed(self, http: httpx.AsyncClient, token: Token, media_id: str, info: object) -> None:
        """Poll ``processing_info`` until it succeeds; bounded by ``MAX_PROCESSING_WAIT`` seconds."""
        waited = 0.0
        while isinstance(info, dict) and info.get("state") in {"pending", "in_progress"}:
            delay = _processing_delay(info)
            if waited + delay > MAX_PROCESSING_WAIT:
                raise PlatformError(f"X media processing did not finish within {MAX_PROCESSING_WAIT:.0f}s")
            await _sleep(delay)
            waited += delay
            resp = await self._send(http, "GET", UPLOAD_URL, token, params={"command": "STATUS", "media_id": media_id})
            info = _data(resp).get("processing_info")
        if isinstance(info, dict) and info.get("state") == "failed":
            raise PlatformError("X media processing failed (unsupported or corrupt file)")
