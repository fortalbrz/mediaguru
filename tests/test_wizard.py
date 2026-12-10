"""Tests for ``mediaguru.wizard`` (pure helpers behind ``mediaguru init``)."""

from __future__ import annotations

from pathlib import Path

import pytest

from mediaguru import wizard
from mediaguru.errors import ValidationError


def test_read_document_missing_valid_and_invalid(tmp_path: Path) -> None:
    assert wizard.read_document(tmp_path / "none.toml") == ({}, "")
    ok = tmp_path / "ok.toml"
    ok.write_text('platforms = ["x"]\n[llm]\nimage = true\n', encoding="utf-8")
    assert wizard.read_document(ok) == ({"platforms": ["x"], "llm": {"image": True}}, "")
    bad = tmp_path / "bad.toml"
    bad.write_text("= =", encoding="utf-8")
    doc, note = wizard.read_document(bad)
    assert doc == {}
    assert "replaced" in note


def test_set_key_creates_updates_and_removes() -> None:
    doc: dict = {}
    wizard.set_key(doc, "llm.provider", "ollama")
    wizard.set_key(doc, "llm.image", True)
    assert doc == {"llm": {"provider": "ollama", "image": True}}
    wizard.set_key(doc, "llm.provider", None)
    assert doc == {"llm": {"image": True}}
    wizard.set_key(doc, "llm.image", None)
    assert doc == {}  # an emptied table disappears
    wizard.set_key(doc, "platforms", ["x"])
    assert doc == {"platforms": ["x"]}


def test_change_rows_lists_only_differences() -> None:
    old = {"platforms": ["x", "linkedin"], "llm": {"image": False, "x_tier": "free"}}
    new = {"platforms": ["x"], "llm": {"image": False, "x_tier": "premium", "provider": "ollama"}}
    assert wizard.change_rows(old, new) == [
        ("platforms", '["x", "linkedin"]', '["x"]'),
        ("llm.x_tier", '"free"', '"premium"'),
        ("llm.provider", "-", '"ollama"'),
    ]
    assert wizard.change_rows(new, new) == []


def test_parse_languages() -> None:
    assert wizard.parse_languages("pt-BR, en-US ,pt-BR") == ("pt-BR", "en-US")
    assert wizard.parse_languages("") == ()
    assert wizard.parse_languages("none") == ()
    with pytest.raises(ValidationError, match="pt_BR"):
        wizard.parse_languages("pt_BR")


def test_credential_questions_mark_secrets() -> None:
    q = {c.name: c for cs in wizard.CREDENTIALS.values() for c in cs}
    assert q["X_CLIENT_SECRET"].secret
    assert q["LINKEDIN_CLIENT_SECRET"].secret
    assert not q["X_CLIENT_ID"].secret
