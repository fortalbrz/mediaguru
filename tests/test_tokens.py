"""Tests for ``mediaguru.tokens``."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from mediaguru import tokens as tk
from mediaguru.errors import AuthError
from mediaguru.tokens import Token, TokenStore


def test_expired_logic() -> None:
    assert not Token("a").expired()
    assert Token("a", expires_at=1000).expired(now=1000 - tk.EXPIRY_SKEW)
    assert not Token("a", expires_at=1000).expired(now=1000 - tk.EXPIRY_SKEW - 1)
    assert Token("a", expires_at=1).expired()  # real clock


def test_repr_hides_secrets() -> None:
    t = Token("SECRET-A", refresh_token="SECRET-R")
    assert "SECRET" not in repr(t)


def test_from_response() -> None:
    t = Token.from_response(
        {"access_token": "a", "refresh_token": "r", "expires_in": 100, "scope": "s"}, extra={"k": "v"}
    )
    assert (t.access_token, t.refresh_token, t.scope, t.extra) == ("a", "r", "s", {"k": "v"})
    assert t.expires_at is not None
    bare = Token.from_response({"access_token": "a"})
    assert bare.refresh_token is None
    assert bare.expires_at is None


def test_from_response_without_access_token_is_auth_error() -> None:
    with pytest.raises(AuthError):
        Token.from_response({"error": "x"})


def test_put_get_roundtrip_and_no_leftovers(tmp_path: Path) -> None:
    s = TokenStore(tmp_path / "new", {})
    s.put("x", Token("a", "r", 5.0, "sc", {"k": "v"}))
    assert s.get("x") == Token("a", "r", 5.0, "sc", {"k": "v"})
    assert s.get("linkedin") is None
    assert [p.name for p in (tmp_path / "new").iterdir()] == ["tokens.json"]


def test_put_keeps_other_platforms(tmp_path: Path) -> None:
    s = TokenStore(tmp_path, {})
    s.put("x", Token("a"))
    s.put("linkedin", Token("b"))
    assert s.get("x")
    assert s.get("linkedin")


def test_env_override_wins(tmp_path: Path) -> None:
    s = TokenStore(tmp_path, {"X_ACCESS_TOKEN": "env", "LINKEDIN_ACCESS_TOKEN": "li", "LINKEDIN_PERSON_URN": "urn:p"})
    s.put("x", Token("file"))
    x = s.get("x")
    assert x
    assert x.access_token == "env"
    assert x.refresh_token is None
    assert x.extra == {}
    li = s.get("linkedin")
    assert li
    assert li.extra == {"person_urn": "urn:p"}


def test_unknown_platform_env_prefix(tmp_path: Path) -> None:
    s = TokenStore(tmp_path, {"MASTO_ACCESS_TOKEN": "m"})
    assert s.get("masto") == Token("m")


@pytest.mark.parametrize("content", ["{not json", "[1, 2]", '"str"', '{"x": "notadict"}', ""])
def test_corrupt_file_is_empty_store(tmp_path: Path, content: str) -> None:
    (tmp_path / "tokens.json").write_text(content, encoding="utf-8")
    s = TokenStore(tmp_path, {})
    assert s.get("x") is None
    s.put("x", Token("a"))  # recovers by overwriting
    assert s.get("x") == Token("a")


def test_malformed_entry_is_ignored(tmp_path: Path) -> None:
    (tmp_path / "tokens.json").write_text(json.dumps({"x": {"bogus": 1}}), encoding="utf-8")
    assert TokenStore(tmp_path, {}).get("x") is None


def test_delete(tmp_path: Path) -> None:
    s = TokenStore(tmp_path, {})
    s.put("x", Token("a"))
    s.put("linkedin", Token("b"))
    assert s.delete("x")
    assert s.get("x") is None
    assert s.get("linkedin") is not None
    assert not s.delete("x")
    assert not TokenStore(tmp_path / "none", {}).delete("x")


def test_failed_write_leaves_original_and_no_temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = TokenStore(tmp_path, {})
    s.put("x", Token("old"))

    def boom(*_a: object, **_k: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(Path, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        s.put("x", Token("new"))
    monkeypatch.undo()
    assert s.get("x") == Token("old")
    assert [p.name for p in tmp_path.iterdir()] == ["tokens.json"]


def test_replace_retries_on_permission_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tk.time, "sleep", lambda _s: None)
    real = Path.replace
    calls = {"n": 0}

    def flaky(self: Path, target: Path) -> Path:
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError("in use")
        return real(self, target)

    monkeypatch.setattr(Path, "replace", flaky)
    TokenStore(tmp_path, {}).put("x", Token("a"))
    assert calls["n"] == 3
    monkeypatch.undo()
    assert TokenStore(tmp_path, {}).get("x") == Token("a")


def test_replace_gives_up_after_attempts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tk.time, "sleep", lambda _s: None)

    def always(self: Path, target: Path) -> Path:
        raise PermissionError("locked")

    monkeypatch.setattr(Path, "replace", always)
    with pytest.raises(PermissionError):
        TokenStore(tmp_path, {}).put("x", Token("a"))


def test_concurrent_puts_do_not_lose_updates(tmp_path: Path) -> None:
    s = TokenStore(tmp_path, {})
    names = [f"p{i}" for i in range(12)]
    threads = [threading.Thread(target=s.put, args=(n, Token(n))) for n in names]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(s.get(n) == Token(n) for n in names)


def test_file_permissions_on_posix(tmp_path: Path) -> None:
    import os

    if os.name != "posix":
        pytest.skip("POSIX permissions only")
    s = TokenStore(tmp_path, {})
    s.put("x", Token("a"))
    assert (s.path.stat().st_mode & 0o777) == 0o600


ENV_REFRESH = {"X_REFRESH_TOKEN": "r1"}


def test_env_refresh_only_forces_a_refresh_on_first_use(tmp_path: Path) -> None:
    tok = TokenStore(tmp_path, ENV_REFRESH).get("x")
    assert tok is not None
    assert tok.refresh_token == "r1"
    assert not tok.access_token
    assert tok.expired()


def test_env_access_and_refresh_is_usable_and_refreshable(tmp_path: Path) -> None:
    tok = TokenStore(tmp_path, {**ENV_REFRESH, "X_ACCESS_TOKEN": "a1"}).get("x")
    assert tok is not None
    assert (tok.access_token, tok.refresh_token) == ("a1", "r1")
    assert not tok.expired()  # age unknown: a 401 triggers the refresh (see client tests)


def test_env_access_only_is_not_refreshable(tmp_path: Path) -> None:
    tok = TokenStore(tmp_path, {"X_ACCESS_TOKEN": "a1"}).get("x")
    assert tok is not None
    assert tok.refresh_token is None


def test_rotated_token_wins_over_env_seed_until_env_changes(tmp_path: Path) -> None:
    store = TokenStore(tmp_path, {**ENV_REFRESH, "X_ACCESS_TOKEN": "a1"})
    store.put("x", Token(access_token="a2", refresh_token="r2", expires_at=9e12))
    got = store.get("x")
    assert got is not None
    assert (got.access_token, got.refresh_token) == ("a2", "r2")  # rotated descendant wins
    assert "r1" not in store.path.read_text(encoding="utf-8")  # the env secret is stored only as a fingerprint
    changed = TokenStore(tmp_path, {"X_REFRESH_TOKEN": "r-new", "X_ACCESS_TOKEN": "a9"}).get("x")
    assert changed is not None
    assert changed.refresh_token == "r-new"  # new env value wins again


def test_linkedin_env_refresh_uses_its_own_prefix(tmp_path: Path) -> None:
    tok = TokenStore(tmp_path, {"LINKEDIN_REFRESH_TOKEN": "lr", "LINKEDIN_PERSON_URN": "urn:li:person:1"}).get(
        "linkedin"
    )
    assert tok is not None
    assert tok.refresh_token == "lr"
    assert tok.extra["person_urn"] == "urn:li:person:1"
