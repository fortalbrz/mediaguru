"""Tests for the on-disk store of scheduled posts."""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from mediaguru import scheduled_posts
from mediaguru.drafting import Draft
from mediaguru.errors import ValidationError
from mediaguru.scheduled_posts import ScheduledStore

WHEN = datetime(2026, 12, 11, 8, 0)  # noqa: DTZ001
DRAFTS = (
    Draft("linkedin", "pt-BR", "Olá 🚀 mundo ção", 15, 3000, ()),
    Draft("x", "en", "one\n---\ntwo", 11, 280, ("too long",), ("one", "two")),
)


def test_add_then_pending_round_trips_every_draft(tmp_path: Path) -> None:
    ScheduledStore(tmp_path).add(WHEN, "Subject ✓", DRAFTS)
    [post] = ScheduledStore(tmp_path).pending()
    assert post.drafts == DRAFTS
    assert post.subject == "Subject ✓"
    assert post.when == WHEN
    assert not post.has_image


def test_add_copies_the_image(tmp_path: Path) -> None:
    src = tmp_path / "src.png"
    src.write_bytes(b"png")
    post = ScheduledStore(tmp_path / "data").add(WHEN, "s", DRAFTS, image=src, alt="an alt")
    src.unlink()
    assert post.image is not None
    assert post.image.exists()
    assert post.has_image
    [again] = ScheduledStore(tmp_path / "data").pending()
    assert again.alt == "an alt"
    assert again.image == post.image


def test_pending_is_chronological(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    for hour in (9, 7, 8):
        store.add(WHEN.replace(hour=hour), str(hour), DRAFTS)
    assert [p.when.hour for p in store.pending()] == [7, 8, 9]


def test_due_includes_equal_and_earlier_only(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    now = WHEN
    for delta in (-timedelta(days=1), timedelta(0), timedelta(seconds=1)):
        store.add(now + delta, "s", DRAFTS)
    assert [p.when for p in store.due(now)] == [now - timedelta(days=1), now]


def test_claim_succeeds_once(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)
    assert store.claim(post) is True
    assert store.claim(post) is False
    assert store.pending() == []


def test_finish_writes_done_and_removes_running(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)
    assert store.claim(post)
    store.finish(post, ok=True, results=[{"platform": "x", "url": "u"}])
    folder = tmp_path / "scheduled"
    assert not (folder / f"{post.id}.running").exists()
    done = json.loads((folder / "done" / f"{post.id}.json").read_text(encoding="utf-8"))
    assert done["ok"] is True
    assert done["results"] == [{"platform": "x", "url": "u"}]


def test_finish_records_the_sent_drafts_and_keeps_the_saved_ones_as_fitted_from(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)
    assert store.claim(post)
    sent = tuple(dataclasses.replace(d, text="shortened") for d in DRAFTS)
    store.finish(post, ok=True, results=[], drafts=sent)
    done = json.loads((tmp_path / "scheduled" / "done" / f"{post.id}.json").read_text(encoding="utf-8"))
    assert [d["text"] for d in done["drafts"]] == ["shortened"] * len(DRAFTS)
    assert done["fitted_from"] == json.loads(json.dumps([dataclasses.asdict(d) for d in DRAFTS]))


def test_finish_with_unchanged_drafts_has_no_fitted_from(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)
    assert store.claim(post)
    store.finish(post, ok=True, results=[], drafts=post.drafts)
    done = json.loads((tmp_path / "scheduled" / "done" / f"{post.id}.json").read_text(encoding="utf-8"))
    assert "fitted_from" not in done
    assert done["drafts"] == json.loads(json.dumps([dataclasses.asdict(d) for d in DRAFTS]))


def test_corrupt_file_is_skipped_with_warning(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    store = ScheduledStore(tmp_path)
    good = store.add(WHEN, "s", DRAFTS)
    (tmp_path / "scheduled" / "bad.json").write_text("{garbage", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        assert [p.id for p in store.pending()] == [good.id]
    assert "skipping unreadable scheduled post" in caplog.text


def test_empty_drafts_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        ScheduledStore(tmp_path).add(WHEN, "s", [])


def _edit(path: Path, **changes: object) -> dict[str, object]:
    """Hand-edit a saved post file (as a user would) and return its new content."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw.update(changes)
    path.write_text(json.dumps(raw), encoding="utf-8")
    return raw


@pytest.mark.parametrize("suffix", ["Z", "+00:00", "+05:30"])
def test_aware_timestamps_are_read_as_local_time(tmp_path: Path, suffix: str) -> None:
    store = ScheduledStore(tmp_path)
    good = store.add(WHEN, "good", DRAFTS)
    edited = store.add(WHEN, "edited", DRAFTS)
    instant = datetime.fromisoformat(f"2026-12-11T06:30:00{suffix}")
    _edit(
        tmp_path / "scheduled" / f"{edited.id}.json",
        when=f"2026-12-11T06:30:00{suffix}",
        created=f"2026-12-10T06:30:00{suffix}",
    )
    local = instant.astimezone().replace(tzinfo=None)
    posts = store.pending()
    assert {p.id for p in posts} == {good.id, edited.id}
    [loaded] = [p for p in posts if p.id == edited.id]
    assert loaded.when == local
    assert loaded.when.tzinfo is None
    assert loaded.created.tzinfo is None
    assert [p.id for p in store.due(max(local, WHEN))] == [p.id for p in posts]


def test_a_copied_file_is_skipped_and_never_touches_the_original(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = ScheduledStore(tmp_path)
    original = store.add(WHEN, "original", DRAFTS)
    folder = tmp_path / "scheduled"
    copy = folder / "copy.json"
    copy.write_text((folder / f"{original.id}.json").read_text(encoding="utf-8"), encoding="utf-8")
    _edit(copy, when=(WHEN - timedelta(hours=3)).isoformat(), subject="copy")
    with caplog.at_level(logging.WARNING):
        posts = store.pending()
    assert [p.id for p in posts] == [original.id]
    assert "copy.json" in caplog.text
    for post in store.due(WHEN):
        assert store.claim(post)
        store.finish(post, ok=True, results=[])
    assert copy.exists()  # the copy was never claimed
    assert sorted(p.name for p in (folder / "done").iterdir()) == [f"{original.id}.json"]


def test_a_file_without_an_id_takes_its_file_name(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)
    folder = tmp_path / "scheduled"
    raw = json.loads((folder / f"{post.id}.json").read_text(encoding="utf-8"))
    del raw["id"]
    (folder / f"{post.id}.json").unlink()
    (folder / "mine.json").write_text(json.dumps(raw), encoding="utf-8")
    [loaded] = store.pending()
    assert loaded.id == "mine"
    assert store.claim(loaded)
    assert (folder / "mine.running").exists()


def test_an_id_outside_the_folder_is_skipped_and_nothing_outside_is_touched(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    victim = tmp_path / "tokens.json"
    victim.write_text('{"token": "x"}', encoding="utf-8")
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)
    _edit(tmp_path / "scheduled" / f"{post.id}.json", id="../tokens")
    with caplog.at_level(logging.WARNING):
        assert store.due(WHEN) == []
    assert "skipping unreadable scheduled post" in caplog.text
    assert victim.read_text(encoding="utf-8") == '{"token": "x"}'
    assert not (tmp_path / "tokens.running").exists()
    assert not (tmp_path / "done").exists()


def test_claim_and_finish_refuse_an_id_that_leaves_the_folder(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)
    evil = dataclasses.replace(post, id="../tokens")
    with pytest.raises(ValidationError):
        store.claim(evil)
    with pytest.raises(ValidationError):
        store.finish(evil, ok=True, results=[])


@pytest.mark.parametrize("image", ["SECRET", "../outside.png", "..", "sub/pic.png", "sub\\pic.png", "C:pic.png"])
def test_an_image_that_is_not_a_bare_file_name_skips_the_post(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, image: str
) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)
    _edit(tmp_path / "scheduled" / f"{post.id}.json", image=str(secret) if image == "SECRET" else image)
    with caplog.at_level(logging.WARNING):
        assert store.pending() == []
    assert "image" in caplog.text


def test_a_bare_image_name_resolves_inside_images(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)
    _edit(tmp_path / "scheduled" / f"{post.id}.json", image="pic.png")
    [loaded] = store.pending()
    assert loaded.image == tmp_path / "scheduled" / "images" / "pic.png"


def test_a_utf8_bom_is_accepted(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)
    path = tmp_path / "scheduled" / f"{post.id}.json"
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
    assert [p.id for p in store.pending()] == [post.id]


def test_finish_records_the_error_and_the_warning(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)
    assert store.claim(post)
    store.finish(post, ok=False, results=[], error="no token", warning="image gone")
    done = json.loads((tmp_path / "scheduled" / "done" / f"{post.id}.json").read_text(encoding="utf-8"))
    assert (done["ok"], done["error"], done["warning"]) == (False, "no token", "image gone")


def test_finish_without_error_writes_nulls(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)
    assert store.claim(post)
    store.finish(post, ok=True, results=[])
    done = json.loads((tmp_path / "scheduled" / "done" / f"{post.id}.json").read_text(encoding="utf-8"))
    assert done["error"] is None
    assert done["warning"] is None


def test_stale_running_lists_only_old_claims(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    assert store.stale_running() == []  # no folder yet
    old = store.add(WHEN, "old", DRAFTS)
    fresh = store.add(WHEN, "fresh", DRAFTS)
    folder = tmp_path / "scheduled"
    ago = time.time() - 2 * 3600
    for post in (old, fresh):
        os.utime(folder / f"{post.id}.json", (ago, ago))  # saved two hours ago
    assert store.claim(old)
    assert store.claim(fresh)
    os.utime(folder / f"{old.id}.running", (ago, ago))  # claimed two hours ago and never finished
    assert store.stale_running() == [folder / f"{old.id}.running"]  # fresh: claimed just now, saved long ago
    assert store.stale_running(timedelta(0)) == sorted(folder.glob("*.running"))


NEW_DRAFTS = (Draft("linkedin", "pt-BR", "Texto revisado", 14, 3000, ()),)


def test_replace_drafts_rewrites_and_backs_up(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "Subject", DRAFTS, alt="an alt")
    assert store.replace_drafts(post, NEW_DRAFTS) is True
    [again] = store.pending()
    assert again.drafts == NEW_DRAFTS
    assert (again.when, again.subject, again.image, again.alt, again.created) == (
        post.when,
        post.subject,
        post.image,
        post.alt,
        post.created,
    )
    folder = tmp_path / "scheduled"
    [bak] = folder.glob(f"{post.id}.bak*")
    assert re.fullmatch(rf"{post.id}\.bak-\d{{8}}T\d{{6}}", bak.name)
    backup = json.loads(bak.read_text(encoding="utf-8"))
    assert [d["text"] for d in backup["drafts"]] == [d.text for d in DRAFTS]
    assert not list(folder.glob("*.running"))


class FrozenNow(datetime):
    """``datetime`` whose ``now()`` is always the same second (backup names collide)."""

    @classmethod
    def now(cls, tz: object = None) -> FrozenNow:  # noqa: ARG003
        return cls(2026, 12, 13, 10, 0, 0)


def test_replace_drafts_never_overwrites_a_backup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mediaguru.scheduled_posts.datetime", FrozenNow)
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)
    for text in ("first", "second", "third"):
        [current] = store.pending()
        assert store.replace_drafts(current, (Draft("linkedin", "pt-BR", text, len(text), 3000, ()),)) is True
    folder = tmp_path / "scheduled"
    stem = f"{post.id}.bak-20261213T100000"
    names = sorted(p.name for p in folder.glob(f"{post.id}.bak*"))
    assert names == [stem, f"{stem}-2", f"{stem}-3"]
    old = [json.loads((folder / n).read_text(encoding="utf-8"))["drafts"][0]["text"] for n in names]
    assert old == [DRAFTS[0].text, "first", "second"]


def test_replace_drafts_false_when_claimed(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)
    assert store.claim(post)
    assert store.replace_drafts(post, NEW_DRAFTS) is False
    folder = tmp_path / "scheduled"
    assert not list(folder.glob("*.bak*"))
    assert (folder / f"{post.id}.running").exists()  # the other claim is intact
    assert not (folder / f"{post.id}.json").exists()


def test_replace_drafts_false_when_file_changed_since_read(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)
    assert store.claim(post)  # the runner publishes part of it ...
    store.release(post, DRAFTS[1:], [{"ok": True}])  # ... and puts the rest back
    assert store.replace_drafts(post, NEW_DRAFTS) is False  # our copy is stale: would republish DRAFTS[0]
    folder = tmp_path / "scheduled"
    [again] = store.pending()
    assert again.drafts == DRAFTS[1:]
    assert not list(folder.glob("*.running"))
    assert not list(folder.glob("*.bak*"))


def test_replace_drafts_false_and_unclaimed_when_the_file_is_unreadable(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)
    path = tmp_path / "scheduled" / f"{post.id}.json"
    path.write_text("{ not json", encoding="utf-8")
    assert store.replace_drafts(post, NEW_DRAFTS) is False
    assert path.read_text(encoding="utf-8") == "{ not json"
    assert not list(path.parent.glob("*.running"))


def test_replace_drafts_empty_raises(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)
    with pytest.raises(ValidationError):
        store.replace_drafts(post, [])
    assert [p.drafts for p in store.pending()] == [DRAFTS]  # not even claimed


def test_replace_drafts_refuses_an_id_that_leaves_the_folder(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = dataclasses.replace(store.add(WHEN, "s", DRAFTS), id="../evil")
    with pytest.raises(ValidationError):
        store.replace_drafts(post, NEW_DRAFTS)


def test_replace_drafts_unclaims_the_post_when_the_backup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)

    def boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(store, "_backup", boom)
    with pytest.raises(OSError, match="disk full"):
        store.replace_drafts(post, NEW_DRAFTS)
    [again] = store.pending()
    assert again.drafts == DRAFTS
    assert not list((tmp_path / "scheduled").glob("*.running"))


def test_release_writes_over_the_claim_and_never_unlinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)
    assert store.claim(post)

    def no_unlink(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("release must not unlink")  # noqa: EM101, TRY003

    monkeypatch.setattr(Path, "unlink", no_unlink)
    store.release(post, DRAFTS[1:], [{"ok": True}], "linkedin: 500")
    folder = tmp_path / "scheduled"
    assert not list(folder.glob("*.running"))
    [again] = store.pending()
    assert again.drafts == DRAFTS[1:]
    assert again.sent == ({"ok": True},)
    assert json.loads((folder / f"{post.id}.json").read_text(encoding="utf-8"))["last_error"] == "linkedin: 500"


def test_release_never_deletes_a_claim_taken_meanwhile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)
    assert store.claim(post)
    folder = tmp_path / "scheduled"
    real_write = scheduled_posts._write_json

    def write_then_someone_claims(path: Path, payload: dict[str, object]) -> None:
        real_write(path, payload)
        pending = folder / f"{post.id}.json"
        if pending.exists():  # another runner claims the file the moment it appears
            pending.replace(folder / f"{post.id}.running")

    monkeypatch.setattr(scheduled_posts, "_write_json", write_then_someone_claims)
    store.release(post, DRAFTS[1:], [])
    [left] = [p for p in folder.iterdir() if p.name.startswith(post.id)]  # the post did not vanish
    assert json.loads(left.read_text(encoding="utf-8"))["drafts"][0]["text"] == DRAFTS[1].text


def test_replace_drafts_leaves_the_post_pending_when_release_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)

    def disk_full(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(scheduled_posts, "_write_json", disk_full)
    with pytest.raises(OSError, match="disk full"):
        store.replace_drafts(post, NEW_DRAFTS)
    folder = tmp_path / "scheduled"
    assert not list(folder.glob("*.running"))  # never stranded ...
    [again] = store.pending()  # ... never deleted: claimable as .json with its drafts
    assert again.drafts == DRAFTS


@pytest.mark.parametrize("stop", [KeyboardInterrupt, TypeError])
def test_replace_drafts_restores_the_claim_on_any_interruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: type[BaseException]
) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)

    def interrupted(*_args: object, **_kwargs: object) -> None:
        raise stop

    monkeypatch.setattr(store, "release", interrupted)
    with pytest.raises(stop):
        store.replace_drafts(post, NEW_DRAFTS)
    assert not list((tmp_path / "scheduled").glob("*.running"))
    [again] = store.pending()
    assert again.drafts == DRAFTS


def test_replace_drafts_keeps_what_changed_on_disk_since_the_read(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    stale = store.add(WHEN, "s", DRAFTS)
    assert store.claim(stale)  # a runner round that fails and keeps every draft ...
    store.release(stale, stale.drafts, [{"ok": False}], "x: 429")
    path = tmp_path / "scheduled" / f"{stale.id}.json"
    edited = json.loads(path.read_text(encoding="utf-8"))
    new_when = WHEN.replace(hour=9)
    edited["when"] = new_when.isoformat()  # ... and the user moves the post meanwhile
    path.write_text(json.dumps(edited), encoding="utf-8")
    assert store.replace_drafts(stale, NEW_DRAFTS) is True
    [again] = store.pending()
    assert again.drafts == NEW_DRAFTS
    assert again.when == new_when
    assert again.sent == ({"ok": False},)
    assert json.loads(path.read_text(encoding="utf-8"))["last_error"] == "x: 429"


LATER = WHEN + timedelta(hours=6)


def test_reschedule_changes_only_the_time(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS, alt="an alt")
    assert store.claim(post)
    store.release(post, DRAFTS[1:], [{"ok": True}], "linkedin: 500")
    path = tmp_path / "scheduled" / f"{post.id}.json"
    before = json.loads(path.read_text(encoding="utf-8"))
    [current] = store.pending()
    assert store.reschedule(current, LATER) is True
    assert json.loads(path.read_text(encoding="utf-8")) == {**before, "when": LATER.isoformat()}
    assert not list(path.parent.glob("*.running"))


def test_reschedule_false_when_claimed(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)
    assert store.claim(post)
    assert store.reschedule(post, LATER) is False
    folder = tmp_path / "scheduled"
    assert (folder / f"{post.id}.running").exists()  # the other claim is intact
    assert not (folder / f"{post.id}.json").exists()


def test_reschedule_false_when_the_time_was_edited_since_read(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)
    edited = WHEN + timedelta(days=3)
    assert store.reschedule(post, edited)
    assert store.reschedule(post, LATER) is False  # ``post`` still has the old time
    assert [p.when for p in store.pending()] == [edited]
    assert not list((tmp_path / "scheduled").glob("*.running"))


def test_reschedule_leaves_the_post_pending_when_the_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)

    def disk_full(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(scheduled_posts, "_write_json", disk_full)
    with pytest.raises(OSError, match="disk full"):
        store.reschedule(post, LATER)
    assert [p.when for p in store.pending()] == [WHEN]
    assert not list((tmp_path / "scheduled").glob("*.running"))


def test_reschedule_leaves_an_unreadable_file_as_it_was(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)
    path = tmp_path / "scheduled" / f"{post.id}.json"
    path.write_text("{ not json", encoding="utf-8")
    assert store.reschedule(post, LATER) is False
    assert path.read_text(encoding="utf-8") == "{ not json"
    assert not list(path.parent.glob("*.running"))
