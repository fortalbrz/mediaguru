"""Tests for ``SchedulerPost`` and the ``scheduler`` setting (fake clock, fake runners; no sleeping, no network)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mediaguru.config import ScheduleEntry, Settings, parse_schedule
from mediaguru.drafting import Draft
from mediaguru.errors import ConfigError, ValidationError
from mediaguru.pipelines.publishing import PostImage
from mediaguru.pipelines.scheduler import (
    MAX_DAYS,
    Prepared,
    ScheduledPost,
    ScheduledResult,
    SchedulerPost,
    SchedulerRun,
)
from mediaguru.scheduled_posts import ScheduledStore
from tests.pipelines.test_arxiv import StubMG

SCHEDULE = [
    {"hour": "07:00", "post": "/common_topic"},
    {"hour": "16:00", "post": "/common_topic"},
    {"hour": "19:00", "post": "/arxiv"},
]
NOW = datetime(2026, 12, 10, 12, 30)


def entries(*items: tuple[str, str]) -> tuple[ScheduleEntry, ...]:
    return tuple(ScheduleEntry(time.fromisoformat(h), p) for h, p in items)


DEFAULT = entries(("07:00", "/common_topic"), ("16:00", "/common_topic"), ("19:00", "/arxiv"))

TREND = entries(("07:00", "/common_topic"), ("16:00", "/common_topic trend"), ("19:00", "/arxiv"))


def drafts_about(subject: str) -> list[Draft]:
    """One LinkedIn and one X draft about ``subject``."""
    return [
        Draft("linkedin", "en-US", f"li {subject}", len(f"li {subject}"), 3000),
        Draft("x", "en-US", f"x {subject}", len(f"x {subject}"), 280),
    ]


def make(
    tmp_path: Path,
    schedule: tuple[ScheduleEntry, ...] = DEFAULT,
    *,
    now: datetime = NOW,
    runners: Any = None,
    **settings: Any,
) -> tuple[SchedulerPost, ScheduledStore, list[tuple[str, bool]]]:
    """A service with fake runners (``(command, thread)`` recorded in ``calls``), a fixed clock and a real store."""
    calls: list[tuple[str, bool]] = []

    def runner(name: str) -> Any:
        async def run(thread: bool) -> Prepared:  # noqa: FBT001  # ruff: ignore[unused-async]
            calls.append((name, thread))
            return Prepared(f"subject of {name}", drafts_about(name))

        return run

    mg = StubMG(Settings(env={}, data_dir=tmp_path, scheduler=schedule, **settings))  # type: ignore[arg-type]
    store = ScheduledStore(tmp_path)
    svc = SchedulerPost(
        mg,  # type: ignore[arg-type]
        runners=runners or {"/common_topic": runner("/common_topic"), "/arxiv": runner("/arxiv")},
        now=lambda: now,
        store=store,
    )
    return svc, store, calls


# -- configuration ----------------------------------------------------------------------------------------------


def load(tmp_path: Path, text: str) -> Settings:
    cfg = tmp_path / "c.toml"
    cfg.write_text(text, encoding="utf-8")
    return Settings.load(cfg, env={})


def test_scheduler_is_read_from_a_json_string_and_sorted_by_time(tmp_path: Path) -> None:
    body = json.dumps(list(reversed(SCHEDULE)), indent=4)
    s = load(tmp_path, f'scheduler = """\n{body}\n"""\n')
    assert s.scheduler == DEFAULT


def test_scheduler_in_the_llm_table_and_loose_hours(tmp_path: Path) -> None:
    s = load(tmp_path, '[llm]\nscheduler = \'[{"hour": "7:05", "post": "  /arxiv "}]\'\n')
    assert s.scheduler == entries(("07:05", "/arxiv"))


def test_scheduler_defaults_to_nothing_and_blank_is_nothing(tmp_path: Path) -> None:
    assert Settings.load(None, env={}).scheduler == ()
    assert load(tmp_path, 'scheduler = "  "\n').scheduler == ()


def test_scheduler_set_twice_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="both"):
        load(tmp_path, 'scheduler = "[]"\n[llm]\nscheduler = "[]"\n')


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("5", "JSON string"),
        ("[1]", "JSON string"),
        ("'not json'", "not valid JSON"),
        ('\'{"hour": "07:00"}\'', "list"),
        ("'[1]'", "entry 1"),
        ('\'[{"hour": "07:00"}]\'', "entry 1"),
        ('\'[{"hour": "07:00", "post": "/arxiv", "x": 1}]\'', "entry 1"),
        ('\'[{"hour": "24:00", "post": "/arxiv"}]\'', "HH:MM"),
        ('\'[{"hour": "7", "post": "/arxiv"}]\'', "HH:MM"),
        ('\'[{"hour": "07:60", "post": "/arxiv"}]\'', "HH:MM"),
        ('\'[{"hour": "07:00", "post": "/post"}]\'', "must start with one of"),
        ('\'[{"hour": "07:00", "post": "/arxiv A B"}]\'', "at most one"),
        ('\'[{"hour": "07:00", "post": "/write"}]\'', "needs a subject"),
        ('\'[{"hour": "07:00", "post": "/resume"}]\'', "needs one link"),
        ('\'[{"hour": "07:00", "post": "/common_topic now"}]\'', "only"),
        ('\'[{"hour": "07:00", "post": "/arxiv"}, 3]\'', "entry 2"),
    ],
)
def test_scheduler_rejects_bad_values(tmp_path: Path, value: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        load(tmp_path, f"scheduler = {value}\n")


# -- plan -------------------------------------------------------------------------------------------------------


def test_plan_skips_todays_hours_that_have_passed(tmp_path: Path) -> None:
    svc, _, _ = make(tmp_path)
    assert svc.plan(1) == [
        ScheduledPost(datetime(2026, 12, 10, 16, 0), "/common_topic"),
        ScheduledPost(datetime(2026, 12, 10, 19, 0), "/arxiv"),
    ]


def test_plan_covers_the_days_including_today_in_time_order(tmp_path: Path) -> None:
    svc, _, _ = make(tmp_path)
    plan = svc.plan(3)
    assert len(plan) == 2 + 3 + 3
    assert [p.when for p in plan] == sorted(p.when for p in plan)
    assert plan[2] == ScheduledPost(datetime(2026, 12, 11, 7, 0), "/common_topic")
    assert plan[-1] == ScheduledPost(datetime(2026, 12, 12, 19, 0), "/arxiv")


def test_plan_crosses_a_month_and_year_boundary(tmp_path: Path) -> None:
    svc, _, _ = make(tmp_path, entries(("07:00", "/arxiv")), now=datetime(2026, 12, 30, 8, 0))
    assert [p.when.date().isoformat() for p in svc.plan(4)] == ["2026-12-31", "2027-01-01", "2027-01-02"]


def test_an_hour_equal_to_now_has_already_passed(tmp_path: Path) -> None:
    svc, _, _ = make(tmp_path, entries(("12:30", "/arxiv")))
    assert [p.when.day for p in svc.plan(2)] == [11]


def test_plan_is_empty_when_everything_today_has_passed(tmp_path: Path) -> None:
    svc, _, _ = make(tmp_path, now=datetime(2026, 12, 10, 23, 59))
    assert svc.plan(1) == []


def test_two_entries_at_the_same_time_are_both_kept(tmp_path: Path) -> None:
    svc, _, _ = make(tmp_path, entries(("18:00", "/arxiv"), ("18:00", "/common_topic")))
    assert [p.post for p in svc.plan(1)] == ["/arxiv", "/common_topic"]


def test_plan_appends_after_the_last_waiting_post(tmp_path: Path) -> None:
    svc, store, _ = make(tmp_path)
    store.add(datetime(2026, 12, 11, 7, 0), "waiting", drafts_about("w"))
    store.add(datetime(2026, 12, 10, 19, 0), "earlier", drafts_about("e"))
    assert svc.plan(1) == [
        ScheduledPost(datetime(2026, 12, 11, 16, 0), "/common_topic"),
        ScheduledPost(datetime(2026, 12, 11, 19, 0), "/arxiv"),
    ]  # day 1 is the day of the last waiting post; its 07:00 slot is taken, today is not planned again


def test_plan_starts_on_the_next_day_when_the_last_waiting_post_used_up_its_day(tmp_path: Path) -> None:
    svc, store, _ = make(tmp_path)
    store.add(datetime(2026, 12, 11, 19, 0), "waiting", drafts_about("w"))
    plan = svc.plan(2)
    assert [p.when for p in plan][:3] == [
        datetime(2026, 12, 12, 7, 0),
        datetime(2026, 12, 12, 16, 0),
        datetime(2026, 12, 12, 19, 0),
    ]
    assert len(plan) == 6


def test_running_the_scheduler_twice_never_doubles_a_slot(tmp_path: Path) -> None:
    svc, store, _ = make(tmp_path)
    for _ in range(2):
        for item in svc.plan(2):
            store.add(item.when, item.post, drafts_about(item.post))
    times = [p.when for p in store.pending()]
    assert len(times) == len(set(times)) == 2 + 3 + 3 + 3  # 10 Dec (2) + 11 Dec (3) + 12 Dec (3) + 13 Dec (3)
    assert times == sorted(times)


def test_overdue_waiting_posts_do_not_move_the_plan(tmp_path: Path) -> None:
    svc, store, _ = make(tmp_path)
    store.add(datetime(2026, 12, 9, 7, 0), "overdue", drafts_about("o"))
    assert [p.when for p in svc.plan(1)] == [datetime(2026, 12, 10, 16, 0), datetime(2026, 12, 10, 19, 0)]


@pytest.mark.parametrize("days", [0, -1, MAX_DAYS + 1, True, 1.5, "2"])
def test_plan_rejects_a_bad_number_of_days(tmp_path: Path, days: Any) -> None:
    svc, _, _ = make(tmp_path)
    with pytest.raises(ValidationError, match="days"):
        svc.plan(days)


def test_plan_accepts_the_largest_number_of_days(tmp_path: Path) -> None:
    svc, _, _ = make(tmp_path)
    assert len(svc.plan(MAX_DAYS)) == 2 + 3 * (MAX_DAYS - 1)


def test_plan_without_a_schedule_explains_the_setting(tmp_path: Path) -> None:
    svc, _, _ = make(tmp_path, ())
    with pytest.raises(ConfigError, match="scheduler"):
        svc.plan(1)


# -- run: draft and save now, never wait, never publish ----------------------------------------------------------


def stub(svc: SchedulerPost) -> Any:
    """The fake client of a service (records every ``apost`` / ``apost_thread``)."""
    return svc.mg


async def test_arun_saves_one_post_per_plan_item_and_publishes_nothing(tmp_path: Path) -> None:
    svc, store, calls = make(tmp_path)
    started: list[ScheduledPost] = []
    done: list[ScheduledResult] = []
    run = await svc.arun(2, thread=True, on_start=started.append, on_result=done.append)
    expected = ["/common_topic", "/arxiv", "/common_topic", "/common_topic", "/arxiv"]
    assert [c[0] for c in calls] == [p.command for p in run.plan] == expected
    assert all(thread for _, thread in calls)
    assert stub(svc).posts == []
    assert stub(svc).threads == []
    saved = store.pending()
    assert [(s.when, s.subject) for s in saved] == [(p.when, f"subject of {p.command}") for p in run.plan]
    assert [list(s.drafts) for s in saved] == [drafts_about(p.command) for p in run.plan]
    assert [r.saved.id for r in run.results if r.saved] == [s.id for s in saved]
    assert all(not s.has_image for s in saved)
    assert all(r.results == [] and r.error is None and r.warning is None for r in run.results)
    assert started == run.plan
    assert [r.item for r in done] == run.plan
    assert run.ok


async def test_arun_does_not_wait(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(seconds: float) -> None:  # ruff: ignore[unused-async]
        raise AssertionError(f"the scheduler must not wait ({seconds} s)")

    monkeypatch.setattr(asyncio, "sleep", never)
    svc, store, calls = make(tmp_path)  # the clock never advances: the posts are days away
    run = await svc.arun(3)
    assert len(calls) == len(run.plan) == 2 + 3 + 3
    assert len(store.pending()) == 8
    assert max(p.when for p in run.plan) > NOW
    assert run.ok


@pytest.mark.parametrize("made", [True, False])
async def test_image_is_saved_when_enabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, made: bool) -> None:
    picture = tmp_path / "made.png"
    picture.write_bytes(b"\x89PNG fake")
    asked: list[list[Draft]] = []

    async def fake_image(settings: object, drafts: list[Draft]) -> PostImage | None:  # noqa: ARG001  # ruff: ignore[unused-async]
        asked.append(list(drafts))
        return PostImage(picture, "a chart") if made else None  # None: it could not be made (try_make_image logs it)

    monkeypatch.setattr("mediaguru.pipelines.publishing.try_make_image", fake_image)
    svc, store, _ = make(tmp_path, entries(("18:00", "/arxiv")), create_image=True)
    run = await svc.arun(1)
    (saved,) = store.pending()
    assert asked == [drafts_about("/arxiv")]
    assert saved.has_image is made
    assert saved.alt == ("a chart" if made else None)
    if made:
        assert saved.image is not None
        assert saved.image.read_bytes() == b"\x89PNG fake"
    assert run.ok  # no image is not a failure


async def test_no_image_is_made_when_the_setting_is_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(*_: object) -> None:  # ruff: ignore[unused-async]
        raise AssertionError("no image was asked for")

    monkeypatch.setattr("mediaguru.pipelines.publishing.try_make_image", never)
    svc, store, _ = make(tmp_path, entries(("18:00", "/arxiv")))
    assert (await svc.arun(1)).ok
    assert not store.pending()[0].has_image


async def test_dry_run_saves_nothing_and_validates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(*_: object) -> None:  # ruff: ignore[unused-async]
        raise AssertionError("a dry run makes no image")

    monkeypatch.setattr("mediaguru.pipelines.publishing.try_make_image", never)
    blacklisted: list[str] = []

    async def arxiv(thread: bool) -> Prepared:  # noqa: FBT001, ARG001  # ruff: ignore[unused-async]
        return Prepared("paper", drafts_about("paper"), lambda: blacklisted.append("paper"))

    svc, store, _ = make(tmp_path, entries(("18:00", "/arxiv")), runners={"/arxiv": arxiv}, create_image=True)
    run = await svc.arun(2, dry_run=True)
    assert store.pending() == []
    assert not (tmp_path / "scheduled").exists()
    assert blacklisted == []  # nothing saved, so nothing blacklisted
    assert [r.saved for r in run.results] == [None, None]
    for result in run.results:
        assert [d for d, _ in result.results] == drafts_about("paper")
        assert all(r.ok and r.dry_run for _, answers in result.results for r in answers)
    assert stub(svc).posts
    assert all(dry for _, _, dry in stub(svc).posts)
    assert run.ok


async def test_a_dry_run_a_platform_refuses_is_not_ok(tmp_path: Path) -> None:
    svc, store, _ = make(tmp_path, entries(("18:00", "/arxiv")))
    stub(svc).fail = {"x"}
    run = await svc.arun(1, dry_run=True)
    assert run.results[0].error is None
    assert not run.results[0].ok
    assert not run.ok
    assert store.pending() == []


async def test_failing_runner_is_reported_and_the_rest_saved(tmp_path: Path) -> None:
    async def bad(thread: bool) -> Prepared:  # noqa: FBT001, ARG001  # ruff: ignore[unused-async]
        raise ValidationError("x/en-US: too long")

    async def crash(thread: bool) -> Prepared:  # noqa: FBT001, ARG001  # ruff: ignore[unused-async]
        raise RuntimeError("bug")

    async def fine(thread: bool) -> Prepared:  # noqa: FBT001, ARG001  # ruff: ignore[unused-async]
        return Prepared("fine", drafts_about("fine"))

    svc, store, _ = make(
        tmp_path,
        entries(("13:00", "/arxiv"), ("14:00", "/common_topic")),
        runners={"/arxiv": bad, "/common_topic": fine},
    )
    run = await svc.arun(1)
    assert [r.error for r in run.results] == ["x/en-US: too long", None]
    assert run.results[0].saved is None
    assert not run.results[0].ok
    assert run.results[1].ok
    assert [s.subject for s in store.pending()] == ["fine"]
    assert not run.ok
    svc, _, _ = make(tmp_path, entries(("13:00", "/arxiv")), runners={"/arxiv": crash})
    assert (await svc.arun(1)).results[0].error == "RuntimeError: bug"


async def test_a_store_that_cannot_write_is_an_error_and_the_rest_go_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, store, _ = make(tmp_path)
    real = store.add
    tries: list[str] = []

    def fails_once(*args: Any, **kw: Any) -> Any:
        tries.append("add")
        if len(tries) == 1:
            raise OSError("disk full")
        return real(*args, **kw)

    monkeypatch.setattr(store, "add", fails_once)
    run = await svc.arun(1)
    assert run.results[0].error == "OSError: disk full"
    assert run.results[1].saved is not None
    assert [s.when for s in store.pending()] == [run.plan[1].when]
    assert not run.ok


async def test_after_save_failure_is_a_warning(tmp_path: Path) -> None:
    saves: list[str] = []

    async def arxiv(thread: bool) -> Prepared:  # noqa: FBT001, ARG001  # ruff: ignore[unused-async]
        def blacklist() -> None:
            saves.append("blacklist")
            raise ConfigError("cannot write the arXiv blacklist")

        return Prepared("paper", drafts_about("paper"), blacklist)

    async def topic(thread: bool) -> Prepared:  # noqa: FBT001, ARG001  # ruff: ignore[unused-async]
        return Prepared("topic", drafts_about("topic"), lambda: saves.append("topic"))

    svc, store, _ = make(
        tmp_path,
        entries(
            ("13:00", "/arxiv"),
            ("14:00", "/common_topic"),
            ("15:00", "/arxiv"),
            ("16:00", "/arxiv https://arxiv.org/abs/2401.00001"),
        ),
        runners={"/arxiv": arxiv, "/common_topic": topic},
    )
    run = await svc.arun(1)
    first, second, third, fourth = run.results
    assert first.saved is not None
    assert first.warning == "cannot write the arXiv blacklist"
    assert not first.ok
    assert second.ok
    assert third.saved is None
    assert "blacklist" in (third.error or "")  # it would pick the same paper again
    assert fourth.saved is not None  # an explicit link is not a pick: it still runs
    assert saves == ["blacklist", "topic", "blacklist"]
    assert [s.subject for s in store.pending()] == ["paper", "topic", "paper"]
    assert not run.ok


def test_an_empty_result_is_not_ok() -> None:
    item = ScheduledPost(NOW, "/arxiv")
    assert not ScheduledResult(item).ok
    assert not ScheduledResult(item, results=[]).ok


async def test_the_confirmed_plan_is_the_plan_that_runs(tmp_path: Path) -> None:
    svc, store, calls = make(tmp_path, entries(("12:35", "/arxiv"), ("19:00", "/common_topic")))
    shown = svc.plan(1)
    svc._now = lambda: datetime(2026, 12, 10, 12, 36)  # the user took a while to answer
    run = await svc.arun(1, plan=shown)
    assert run.plan == shown
    assert [c[0] for c in calls] == ["/arxiv", "/common_topic"]
    assert [s.when for s in store.pending()] == [p.when for p in shown]


async def test_a_display_callback_that_raises_does_not_end_the_schedule(tmp_path: Path) -> None:
    svc, store, calls = make(tmp_path)

    def boom(_item: object) -> None:
        raise RuntimeError("terminal gone")

    run = await svc.arun(1, on_start=boom, on_result=boom)
    assert len(calls) == len(run.plan) == 2
    assert len(store.pending()) == 2
    assert run.ok


def test_an_unsorted_schedule_is_run_in_time_order(tmp_path: Path) -> None:
    mine = entries(("19:00", "/arxiv"), ("07:00", "/common_topic"))
    svc, _, _ = make(tmp_path, mine, now=datetime(2026, 12, 10, 6, 0))
    assert [(p.when.day, p.when.hour) for p in svc.plan(2)] == [(10, 7), (10, 19), (11, 7), (11, 19)]


def test_prerequisites_are_checked_before_anything_is_scheduled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg = StubMG(Settings(env={}, data_dir=tmp_path, scheduler=entries(("23:00", "/common_topic"))))  # type: ignore[arg-type]
    with pytest.raises(ConfigError, match="common_topics"):
        SchedulerPost(mg, now=lambda: NOW).plan(1)  # type: ignore[arg-type]
    mg = StubMG(Settings(env={}, data_dir=tmp_path, scheduler=entries(("23:00", "/arxiv"))))  # type: ignore[arg-type]
    monkeypatch.setattr("importlib.util.find_spec", lambda name: None if name == "defusedxml" else object())
    with pytest.raises(ConfigError, match=r"mediaguru\[arxiv\]"):
        SchedulerPost(mg, now=lambda: NOW).plan(1)  # type: ignore[arg-type]
    mg = StubMG(
        Settings(env={}, data_dir=tmp_path, scheduler=entries(("23:00", "/arxiv")), common_topics=("a",))  # type: ignore[arg-type]
    )
    monkeypatch.undo()
    assert SchedulerPost(mg, now=lambda: NOW).plan(1)  # type: ignore[arg-type]


def test_the_default_store_is_under_the_data_dir(tmp_path: Path) -> None:
    mg = StubMG(Settings(env={}, data_dir=tmp_path, scheduler=DEFAULT))  # type: ignore[arg-type]
    svc = SchedulerPost(mg)  # type: ignore[arg-type]
    svc.store.add(NOW, "s", drafts_about("s"))
    assert len(list((tmp_path / "scheduled").glob("*.json"))) == 1


async def test_an_empty_plan_is_a_successful_run(tmp_path: Path) -> None:
    svc, store, calls = make(tmp_path, now=datetime(2026, 12, 10, 23, 59))
    run = await svc.arun(1)
    assert run == SchedulerRun([], [])
    assert run.ok
    assert calls == []
    assert store.pending() == []


async def test_cancelling_stops_the_schedule_and_keeps_what_was_saved(tmp_path: Path) -> None:
    async def fine(thread: bool) -> Prepared:  # noqa: FBT001, ARG001  # ruff: ignore[unused-async]
        return Prepared("topic", drafts_about("topic"))

    async def cancelled(thread: bool) -> Prepared:  # noqa: FBT001, ARG001  # ruff: ignore[unused-async]
        raise asyncio.CancelledError

    svc, store, _ = make(tmp_path, runners={"/common_topic": fine, "/arxiv": cancelled})
    done: list[ScheduledResult] = []
    with pytest.raises(asyncio.CancelledError):
        await svc.arun(1, on_result=done.append)
    assert [d.item.post for d in done] == ["/common_topic"]
    assert [s.subject for s in store.pending()] == ["topic"]


def test_every_chat_command_is_a_valid_post() -> None:
    posts = [
        "/write market risk",
        "/arxiv",
        "/arxiv https://arxiv.org/abs/2401.00001",
        "/resume https://e.com/a",
        "/common_topic",
        "/common_topic  trend",
    ]
    raw = json.dumps([{"hour": f"0{i}:00", "post": p} for i, p in enumerate(posts, 1)])
    assert [e.post for e in parse_schedule(raw)] == [" ".join(p.split()) for p in posts]


# -- the default runners ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("dry_run", [True, False])
async def test_the_default_runners_prepare_with_the_real_pipelines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, dry_run: bool
) -> None:
    seen: list[tuple[Any, ...]] = []
    blacklisted: list[str] = []

    class Blacklist:
        def add(self, item: Any) -> None:
            blacklisted.append(item.name)

    class FakeTopic:
        def __init__(self, mg: object) -> None:
            pass

        async def prepare(self, *, thread: bool, trend: bool) -> Any:  # ruff: ignore[unused-async]
            seen.append(("topic", thread, trend))
            return SimpleNamespace(topic="risk", drafts=drafts_about("risk"))

    class FakeArxiv:
        def __init__(self, mg: object) -> None:
            self.blacklist = Blacklist()

        async def prepare(self, link: str | None = None) -> Any:  # ruff: ignore[unused-async]
            seen.append(("arxiv", link))
            name = link or "picked"
            return SimpleNamespace(article=SimpleNamespace(title=f"Paper {name}", name=name), drafts=drafts_about(name))

    class FakeResume:
        def __init__(self, mg: object) -> None:
            pass

        async def prepare(self, link: str, *, thread: bool) -> Any:  # ruff: ignore[unused-async]
            seen.append(("resume", link, thread))
            title = "" if link.endswith("/a") else "A page"
            return SimpleNamespace(document=SimpleNamespace(title=title, link=link), drafts=drafts_about(link))

    class FakeGithub:
        def __init__(self, mg: object) -> None:
            self.blacklist = Blacklist()

        async def prepare(self, target: str, *, trend: bool, thread: bool) -> Any:  # ruff: ignore[unused-async]
            seen.append(("github", target, trend, thread))
            repo = SimpleNamespace(full_name="o/r" if not trend else "t/rend", name=f"repo {target}")
            return SimpleNamespace(repo=repo, drafts=drafts_about(target))

    class FakeSession:
        def __init__(self, settings: object) -> None:
            pass

        async def adraft(self, subject: str, *, thread: bool) -> list[Draft]:  # ruff: ignore[unused-async]
            seen.append(("write", subject, thread))
            return drafts_about(subject)

    monkeypatch.setattr("mediaguru.pipelines.common_topic.CommonTopicPost", FakeTopic)
    monkeypatch.setattr("mediaguru.pipelines.arxiv.ArxivResumePost", FakeArxiv)
    monkeypatch.setattr("mediaguru.pipelines.link_resume.LinkResumePost", FakeResume)
    monkeypatch.setattr("mediaguru.pipelines.github.GithubPost", FakeGithub)
    monkeypatch.setattr("mediaguru.drafting.DraftSession", FakeSession)
    schedule = entries(
        ("13:00", "/common_topic trend"),
        ("14:00", "/arxiv"),
        ("15:00", "/arxiv https://arxiv.org/abs/2401.00001"),
        ("16:00", "/resume https://e.com/a"),
        ("16:30", "/resume https://e.com/b"),
        ("17:00", "/write market risk"),
        ("18:00", "/github https://github.com/o/r"),
        ("19:00", "/github trend ai"),
    )
    mg = StubMG(Settings(env={}, data_dir=tmp_path, scheduler=schedule, common_topics=("risk",)))  # type: ignore[arg-type]
    svc = SchedulerPost(mg, now=lambda: NOW)  # type: ignore[arg-type]
    run = await svc.arun(1, dry_run=dry_run, thread=True)
    assert seen == [
        ("topic", True, True),
        ("arxiv", None),
        ("arxiv", "https://arxiv.org/abs/2401.00001"),
        ("resume", "https://e.com/a", True),
        ("resume", "https://e.com/b", True),
        ("write", "market risk", True),
        ("github", "https://github.com/o/r", False, True),
        ("github", "ai", True, True),
    ]
    assert [r.error for r in run.results] == [None] * 8
    assert run.ok
    assert not mg.sent
    assert not mg.sent_threads
    if dry_run:
        assert svc.store.pending() == []
        assert blacklisted == []
        return
    assert [p.subject for p in svc.store.pending()] == [
        "risk",
        "Paper picked",
        "Paper https://arxiv.org/abs/2401.00001",
        "https://e.com/a",  # no title: the link
        "A page",
        "market risk",
        "o/r",
        "t/rend",
    ]
    assert blacklisted == ["picked", "https://arxiv.org/abs/2401.00001", "repo https://github.com/o/r", "repo ai"]
