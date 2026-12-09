"""Live checks of the OAuth flows of X and LinkedIn.

* ``test_begin_auth_url_*`` are non-interactive and need only the client credentials: they build the authorization
  URL and check the registered redirect URI, scopes, ``state`` and (X) PKCE parameters. Nothing is requested.
* ``test_interactive_auth_*`` open a browser and need you to log in; enabled only by ``MEDIAGURU_LIVE_AUTH=1``.
  They **replace the stored token** of the platform with a fresh one (and then check ``whoami``).

Cost: none (no post is created). Run: ``MEDIAGURU_LIVE_AUTH=1 uv run pytest -m live --no-cov -s
tests/live/test_live_auth.py``.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
from urllib.parse import parse_qs, urlsplit

import pytest

from mediaguru import MediaGuru
from mediaguru.oauth import run_local_auth
from tests.live.conftest import LIVE_AUTH_ENV, require_credentials

pytestmark = pytest.mark.live

AUTHORIZE_HOSTS = {"x": ("x.com", "/i/oauth2/authorize"), "linkedin": ("www.linkedin.com", "/oauth/v2/authorization")}


def _scopes(platform: str, mg: MediaGuru) -> set[str]:
    """Scopes the settings ask for."""
    s = mg.settings
    return set(s.x_scopes if platform == "x" else s.linkedin_scopes)


@pytest.mark.parametrize("platform", ["x", "linkedin"])
def test_begin_auth_url(live_mg: MediaGuru, platform: str) -> None:
    """The authorization URL carries the exact registered redirect URI, scopes, state and PKCE challenge."""
    require_credentials(live_mg, platform)
    request = live_mg.begin_auth(platform)
    parts = urlsplit(request.url)
    query = {k: v[0] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
    host, path = AUTHORIZE_HOSTS[platform]

    assert (parts.scheme, parts.netloc, parts.path) == ("https", host, path)
    assert query["response_type"] == "code"
    assert query["client_id"] == live_mg.settings.credentials(platform).client_id
    assert query["redirect_uri"] == live_mg.settings.redirect_uri(platform)
    assert set(query["scope"].split()) == _scopes(platform, live_mg)
    assert query["state"] == request.state
    assert len(request.state) >= 16
    if platform == "x":
        assert query["code_challenge_method"] == "S256"
        digest = hashlib.sha256(request.verifier.encode("ascii")).digest()
        assert query["code_challenge"] == base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
        assert request.verifier not in request.url


@pytest.mark.parametrize("platform", ["x", "linkedin"])
def test_interactive_auth(live_mg: MediaGuru, platform: str) -> None:
    """Full browser authorization through the loopback callback server, then ``whoami``."""
    if os.environ.get(LIVE_AUTH_ENV) != "1":
        pytest.skip(f"interactive: set {LIVE_AUTH_ENV}=1 to open a browser and re-authorize {platform}")
    require_credentials(live_mg, platform)
    token = asyncio.run(run_local_auth(live_mg, platform, open_browser=True, timeout=300.0))
    assert token.access_token
    info = live_mg.status()[platform]
    assert info["authorized"] is True
    assert info["error"] is None, info["error"]
    assert isinstance(info["account"], dict)
