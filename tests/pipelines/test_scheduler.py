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
from mediaguru.errors import ConfigError, ValidationError
from mediaguru.models import PostResult
from mediaguru.pipelines.scheduler import MAX_DAYS, ScheduledPost, ScheduledResult, SchedulerPost, SchedulerRun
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


class Clock:
    """A clock that only moves when the service sleeps."""

    def __init__(self, now: datetime = NOW) -> None:
        self.current = now
        self.sleeps: list[float] = []

    def now(self) -> datetime:
        return self.current

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.current = datetime.fromtimestamp(self.current.timestamp() + seconds)


def ok_run(*, dry_run: bool = False) -> Any:
    """What a pipeline returns when its single post went out."""
    return SimpleNamespace(results=[(None, [PostResult("x", ok=True, dry_run=dry_run)])])


def failed_run() -> Any:
    return SimpleNamespace(results=[(None, [PostResult("x", ok=False, error="boom")])])


def make(
    tmp_path: Path, schedule: tuple[ScheduleEntry, ...] = DEFAULT, *, now: datetime = NOW, runners: Any = None
) -> tuple[SchedulerPost, Clock, list[tuple[str, bool, bool]]]:
    clock = Clock(now)
    calls: list[tuple[str, bool, bool]] = []

    def runner(name: str) -> Any:
        async def run(dry_run: bool, thread: bool) -> Any:  # noqa: FBT001  # ruff: ignore[unused-async]
            calls.append((name, dry_run, thread))
            return ok_run(dry_run=dry_run)

        return run

    mg = StubMG(Settings(env={}, data_dir=tmp_path, scheduler=schedule))  # type: ignore[arg-type]
    svc = SchedulerPost(
        mg,  # type: ignore[arg-type]
        runners=runners or {"/common_topic": runner("/common_topic"), "/arxiv": runner("/arxiv")},
        now=clock.now,
        sleep=clock.sleep,
    )
    return svc, clock, calls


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


# -- run --------------------------------------------------------------------------------------------------------


async def test_each_post_waits_for_its_time_and_runs_in_order(tmp_path: Path) -> None:
    svc, clock, calls = make(tmp_path)
    waits: list[ScheduledPost] = []
    done: list[ScheduledResult] = []
    started: list[ScheduledPost] = []
    run = await svc.arun(1, on_wait=waits.append, on_result=done.append, on_start=started.append)
    assert [c[0] for c in calls] == ["/common_topic", "/arxiv"]
    assert waits == run.plan
    assert started == run.plan
    assert [r.item for r in done] == run.plan
    assert run.ok
    assert clock.current >= datetime(2026, 12, 10, 19, 0)  # it really waited until the last time
    assert max(clock.sleeps) <= 30.0  # in short steps
    assert [c[1:] for c in calls] == [(False, False), (False, False)]


async def test_a_dry_run_does_not_wait_and_validates_only(tmp_path: Path) -> None:
    svc, clock, calls = make(tmp_path)
    run = await svc.arun(2, dry_run=True, thread=True)
    assert len(calls) == len(run.plan) == 2 + 3
    assert all(c[1:] == (True, True) for c in calls)
    assert clock.sleeps == []
    assert run.ok


async def test_a_post_a_little_late_still_runs_at_once(tmp_path: Path) -> None:
    svc, clock, calls = make(tmp_path, entries(("13:00", "/arxiv"), ("13:05", "/common_topic")))

    async def run_long(dry_run: bool, thread: bool) -> Any:  # noqa: FBT001  # ruff: ignore[unused-async]
        calls.append(("/arxiv", dry_run, thread))
        clock.current = datetime(2026, 12, 10, 13, 20)  # the first post took 20 minutes
        return ok_run()

    svc._runners = {"/arxiv": run_long, "/common_topic": svc._runners["/common_topic"]}  # type: ignore[index]
    run = await svc.arun(1)
    assert [c[0] for c in calls] == ["/arxiv", "/common_topic"]
    assert run.ok
    assert clock.current == datetime(2026, 12, 10, 13, 20)  # no waiting for a post that is already due


async def test_a_post_hours_late_is_skipped_and_reported(tmp_path: Path) -> None:
    svc, clock, calls = make(tmp_path, entries(("13:00", "/arxiv"), ("13:05", "/common_topic"), ("20:00", "/arxiv")))

    async def run_long(dry_run: bool, thread: bool) -> Any:  # noqa: FBT001  # ruff: ignore[unused-async]
        calls.append(("/arxiv", dry_run, thread))
        clock.current = datetime(2026, 12, 10, 18, 0)  # the machine slept for hours
        return ok_run()

    svc._runners = {"/arxiv": run_long, "/common_topic": svc._runners["/common_topic"]}  # type: ignore[index]
    run = await svc.arun(1)
    assert [c[0] for c in calls] == ["/arxiv", "/arxiv"]  # 13:05 was not posted stale
    assert run.results[1].error is not None
    assert run.results[1].error.startswith("missed")
    assert not run.ok


async def test_a_dry_run_ignores_lateness(tmp_path: Path) -> None:
    svc, _, calls = make(tmp_path, entries(("13:00", "/arxiv")), now=datetime(2026, 12, 10, 12, 0))
    svc._now = lambda: datetime(2026, 12, 10, 23, 0)
    svc._schedule = entries(("23:30", "/arxiv"))
    run = await svc.arun(1, dry_run=True)
    assert len(calls) == 1
    assert run.ok


async def test_after_a_blacklist_warning_the_other_arxiv_posts_are_skipped(tmp_path: Path) -> None:
    async def warned(dry_run: bool, thread: bool) -> Any:  # noqa: FBT001, ARG001  # ruff: ignore[unused-async]
        run = ok_run()
        run.warning = "cannot write the blacklist"
        return run

    svc, _, _ = make(
        tmp_path,
        entries(("13:00", "/arxiv"), ("14:00", "/common_topic"), ("15:00", "/arxiv")),
        runners={"/arxiv": warned, "/common_topic": _fine},
    )
    run = await svc.arun(1, dry_run=True)
    assert [r.item.post for r in run.results] == ["/arxiv", "/common_topic", "/arxiv"]
    assert run.results[0].warning == "cannot write the blacklist"
    assert not run.results[0].ok
    assert run.results[1].ok
    assert "blacklist" in (run.results[2].error or "")
    assert not run.ok


async def _fine(dry_run: bool, thread: bool) -> Any:  # noqa: FBT001, ARG001  # ruff: ignore[unused-async]
    return ok_run()


async def test_the_confirmed_plan_is_the_plan_that_runs(tmp_path: Path) -> None:
    svc, clock, calls = make(tmp_path, entries(("12:35", "/arxiv"), ("19:00", "/common_topic")))
    shown = svc.plan(1)
    clock.current = datetime(2026, 12, 10, 12, 36)  # the user took a while to answer
    run = await svc.arun(1, plan=shown)
    assert run.plan == shown
    assert [c[0] for c in calls] == ["/arxiv", "/common_topic"]  # the 12:35 post was shown, so it runs (within grace)


async def test_a_display_callback_that_raises_does_not_end_the_schedule(tmp_path: Path) -> None:
    svc, _, calls = make(tmp_path)

    def boom(_item: object) -> None:
        raise RuntimeError("terminal gone")

    run = await svc.arun(1, dry_run=True, on_wait=boom, on_result=boom)
    assert len(calls) == len(run.plan) == 2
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


async def test_a_failing_post_does_not_stop_the_schedule(tmp_path: Path) -> None:
    async def boom(dry_run: bool, thread: bool) -> Any:  # noqa: FBT001, ARG001  # ruff: ignore[unused-async]
        raise ConfigError("no LLM")

    async def crash(dry_run: bool, thread: bool) -> Any:  # noqa: FBT001, ARG001  # ruff: ignore[unused-async]
        raise RuntimeError("bug")

    async def fine(dry_run: bool, thread: bool) -> Any:  # noqa: FBT001, ARG001  # ruff: ignore[unused-async]
        return ok_run()

    svc, _, _ = make(tmp_path, runners={"/common_topic": boom, "/arxiv": fine})
    run = await svc.arun(2, dry_run=True)
    assert [r.error for r in run.results] == ["no LLM", None, "no LLM", "no LLM", None]
    assert not run.ok
    assert len(run.results) == len(run.plan)
    svc, _, _ = make(tmp_path, runners={"/common_topic": crash, "/arxiv": fine})
    run = await svc.arun(1, dry_run=True)
    assert run.results[0].error == "RuntimeError: bug"
    assert run.results[1].ok


async def test_a_platform_failure_makes_the_result_not_ok(tmp_path: Path) -> None:
    async def bad(dry_run: bool, thread: bool) -> Any:  # noqa: FBT001, ARG001  # ruff: ignore[unused-async]
        return failed_run()

    svc, _, _ = make(tmp_path, entries(("18:00", "/arxiv")), runners={"/arxiv": bad})
    run = await svc.arun(1, dry_run=True)
    assert run.results[0].error is None
    assert not run.results[0].ok
    assert not run.ok


def test_a_run_that_sent_nothing_is_not_ok() -> None:
    item = ScheduledPost(NOW, "/arxiv")
    assert not ScheduledResult(item, SimpleNamespace(results=[])).ok
    assert not ScheduledResult(item).ok


async def test_an_empty_plan_is_a_successful_run(tmp_path: Path) -> None:
    svc, _, calls = make(tmp_path, now=datetime(2026, 12, 10, 23, 59))
    run = await svc.arun(1)
    assert run == SchedulerRun([], [])
    assert run.ok
    assert calls == []


async def test_cancelling_stops_the_schedule_and_keeps_what_was_reported(tmp_path: Path) -> None:
    svc, clock, calls = make(tmp_path)
    done: list[ScheduledResult] = []

    async def cancelling_sleep(seconds: float) -> None:
        if calls:  # after the first post, the user presses Ctrl+C
            raise asyncio.CancelledError
        await clock.sleep(seconds)

    svc._sleep = cancelling_sleep
    with pytest.raises(asyncio.CancelledError):
        await svc.arun(1, on_result=done.append)
    assert [d.item.post for d in done] == ["/common_topic"]
    assert [c[0] for c in calls] == ["/common_topic"]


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


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("image", [False, True])
async def test_the_default_runners_call_the_real_pipelines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, image: bool, dry_run: bool
) -> None:
    seen: list[tuple[Any, ...]] = []

    class FakeTopic:
        def __init__(self, mg: object) -> None:
            pass

        async def arun(self, *, dry_run: bool, thread: bool, trend: bool = False, with_image: bool = False) -> Any:
            seen.append(("topic trend" if trend else "topic", dry_run, thread, with_image))
            return ok_run(dry_run=dry_run)

    class FakeArxiv:
        def __init__(self, mg: object) -> None:
            pass

        async def arun(self, *, dry_run: bool, link: str | None = None, with_image: bool = False) -> Any:
            seen.append(("arxiv", dry_run, link, with_image))
            return ok_run(dry_run=dry_run)

    class FakeResume:
        def __init__(self, mg: object) -> None:
            pass

        async def arun(self, link: str, *, dry_run: bool, thread: bool, with_image: bool = False) -> Any:
            seen.append(("resume", link, dry_run, thread, with_image))
            return ok_run(dry_run=dry_run)

    class FakeSession:
        def __init__(self, settings: object) -> None:
            pass

        async def adraft(self, subject: str, *, thread: bool) -> list[Any]:
            seen.append(("write", subject, thread))
            return []

    async def fake_publish(mg: object, drafts: list[Any], *, dry_run: bool, image: object = None) -> list[Any]:
        await asyncio.sleep(0)
        seen.append(("published", image))
        return ok_run(dry_run=dry_run).results

    async def fake_image(settings: object, drafts: list[Any]) -> str:
        await asyncio.sleep(0)
        return "IMAGE"

    monkeypatch.setattr("mediaguru.pipelines.common_topic.CommonTopicPost", FakeTopic)
    monkeypatch.setattr("mediaguru.pipelines.arxiv.ArxivResumePost", FakeArxiv)
    monkeypatch.setattr("mediaguru.pipelines.link_resume.LinkResumePost", FakeResume)
    monkeypatch.setattr("mediaguru.drafting.DraftSession", FakeSession)
    monkeypatch.setattr("mediaguru.pipelines.publishing.publish_drafts", fake_publish)
    monkeypatch.setattr("mediaguru.pipelines.publishing.try_make_image", fake_image)
    schedule = entries(
        ("13:00", "/common_topic trend"),
        ("14:00", "/arxiv"),
        ("15:00", "/arxiv https://arxiv.org/abs/2401.00001"),
        ("16:00", "/resume https://e.com/a"),
        ("17:00", "/write market risk"),
    )
    clock = Clock()
    mg = StubMG(Settings(env={}, data_dir=tmp_path, scheduler=schedule, common_topics=("risk",), create_image=image))  # type: ignore[arg-type]
    svc = SchedulerPost(mg, now=clock.now, sleep=clock.sleep)  # type: ignore[arg-type]
    run = await svc.arun(1, dry_run=dry_run, thread=True)
    assert seen == [
        ("topic trend", dry_run, True, image),
        ("arxiv", dry_run, None, image),
        ("arxiv", dry_run, "https://arxiv.org/abs/2401.00001", image),
        ("resume", "https://e.com/a", dry_run, True, image),
        ("write", "market risk", True),
        ("published", "IMAGE" if image and not dry_run else None),  # a dry run sends nothing, so it makes no image
    ]
    assert [r.error for r in run.results] == [None] * 5
