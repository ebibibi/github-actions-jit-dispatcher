"""Tests for the scheduling decision: which repos get runner slots, and how many.

No container is started and no request is sent: the GitHub API is replaced by
in-memory runs and jobs, and spawning only records what would have started.
"""

from __future__ import annotations

import logging

import pytest

from test_dispatcher import load_dispatcher


def queued_job(job_id: int, status: str = "queued") -> dict:
    return {"id": job_id, "status": status, "labels": ["self-hosted", "linux", "x64"]}


class FakeGitHub:
    """Serves runs newest first, the way the REST API does."""

    def __init__(self, dispatcher, monkeypatch):
        self.runs: dict[str, list[dict]] = {}
        self.jobs: dict[int, list[dict]] = {}
        self.spawned: list[str] = []
        self.calls: list[str] = []
        monkeypatch.setattr(dispatcher, "github_api", self.api)
        monkeypatch.setattr(dispatcher, "spawn_runner", self.spawn)
        self.dispatcher = dispatcher

    def add_run(self, repo: str, run_id: int, jobs: list[dict], status: str = "queued") -> None:
        self.runs.setdefault(repo, []).insert(0, {"id": run_id, "status": status})
        self.jobs[run_id] = jobs

    def api(self, method, path, data=None, raw=False):
        self.calls.append(path)
        parts = path.split("?")[0].split("/")
        repo = parts[3]
        if path.endswith("generate-jitconfig"):
            return {"runner": {"name": data["name"]}, "encoded_jit_config": "cfg"}
        if parts[-1] == "runs":
            page = int(path.split("per_page=")[1].split("&")[0])
            return {"workflow_runs": self.runs.get(repo, [])[:page]}
        return {"jobs": self.jobs[int(parts[-2])]}

    def spawn(self, jit, repo):
        self.spawned.append(repo)
        self.dispatcher.active_runners[len(self.spawned)] = {
            "repo": repo,
            "name": jit["runner"]["name"],
            "process": type("P", (), {"poll": lambda self: None})(),
            "started": 0,
        }
        return True


@pytest.fixture
def make(monkeypatch):
    def build(**env: str):
        for key in ("MAX_CONCURRENT", "MAX_PER_REPO_PER_CYCLE", "BURST_RESERVE"):
            monkeypatch.delenv(key, raising=False)
        dispatcher = load_dispatcher(monkeypatch, **env)
        return dispatcher, FakeGitHub(dispatcher, monkeypatch)

    return build


def test_queued_job_is_found_behind_many_newer_runs(make) -> None:
    """Issue #14: a burst of newer runs pushed the waiting run off the page."""
    dispatcher, github = make()
    github.add_run("app", 1, [queued_job(100)], status="in_progress")
    for run_id in range(2, 32):
        github.add_run("app", run_id, [], status="completed")

    dispatcher.poll_cycle(["app"])

    assert github.spawned == ["app"]


def test_second_job_of_a_dispatched_run_gets_its_own_runner(make) -> None:
    dispatcher, github = make()
    github.add_run("app", 1, [queued_job(100)])
    dispatcher.poll_cycle(["app"])
    github.jobs[1] = [queued_job(100, "completed"), queued_job(101)]
    github.runs["app"][0]["status"] = "in_progress"

    dispatcher.poll_cycle(["app"])

    assert github.spawned == ["app", "app"]


def test_single_busy_repo_uses_the_idle_slots_in_one_cycle(make) -> None:
    """Issue #11: seven of eight slots stayed empty while jobs were waiting."""
    dispatcher, github = make(MAX_CONCURRENT="8", BURST_RESERVE="1")
    for i in range(10):
        github.add_run("busy", i + 1, [queued_job(100 + i)])

    dispatcher.poll_cycle(["busy", "quiet"])

    assert github.spawned == ["busy"] * 7


def test_every_waiting_repo_is_served_before_a_burst_takes_more(make) -> None:
    dispatcher, github = make(MAX_CONCURRENT="4", BURST_RESERVE="0")
    for i in range(10):
        github.add_run("burst", i + 1, [queued_job(100 + i)])
    github.add_run("small-a", 50, [queued_job(500)])
    github.add_run("small-b", 60, [queued_job(600)])

    dispatcher.poll_cycle(["burst", "small-a", "small-b"])

    assert sorted(github.spawned) == ["burst", "burst", "small-a", "small-b"]


def test_leftover_slots_are_shared_between_bursting_repos(make) -> None:
    dispatcher, github = make(MAX_CONCURRENT="6", BURST_RESERVE="0")
    for i in range(10):
        github.add_run("a", i + 1, [queued_job(100 + i)])
        github.add_run("b", i + 51, [queued_job(500 + i)])

    dispatcher.poll_cycle(["a", "b"])

    assert (github.spawned.count("a"), github.spawned.count("b")) == (3, 3)


def test_reserved_slot_is_left_for_a_repo_that_shows_up_later(make) -> None:
    dispatcher, github = make(MAX_CONCURRENT="3", BURST_RESERVE="1")
    for i in range(10):
        github.add_run("burst", i + 1, [queued_job(100 + i)])
    # "late" is scanned first in the second cycle because the offset rotates.
    dispatcher.poll_cycle(["burst", "late"])
    assert github.spawned == ["burst", "burst"]

    github.add_run("late", 50, [queued_job(500)])
    dispatcher.poll_cycle(["burst", "late"])

    assert github.spawned == ["burst", "burst", "late"]


def test_full_host_starts_nothing_and_asks_nothing(make) -> None:
    dispatcher, github = make(MAX_CONCURRENT="2", BURST_RESERVE="0")
    for i in range(5):
        github.add_run("busy", i + 1, [queued_job(100 + i)])
    dispatcher.poll_cycle(["busy"])
    github.calls.clear()

    dispatcher.poll_cycle(["busy"])

    assert github.spawned == ["busy", "busy"]
    assert github.calls == []


def test_scan_stops_reading_runs_once_the_free_slots_are_covered(make) -> None:
    dispatcher, github = make(MAX_CONCURRENT="3", BURST_RESERVE="0")
    for i in range(20):
        github.add_run("busy", i + 1, [queued_job(100 + i)])

    dispatcher.poll_cycle(["busy"])

    assert len([c for c in github.calls if "/jobs?" in c]) == 3


def test_runners_started_in_the_same_second_have_distinct_valid_names(make, monkeypatch) -> None:
    dispatcher, github = make(MAX_CONCURRENT="8", BURST_RESERVE="0")
    monkeypatch.setattr(dispatcher.time, "time", lambda: 1_800_000_000.0)
    repo = "r" * 90
    for i in range(8):
        github.add_run(repo, i + 1, [queued_job(100 + i)])

    dispatcher.poll_cycle([repo])

    names = [info["name"] for info in dispatcher.active_runners.values()]
    assert len(set(names)) == 8
    assert max(map(len, names)) <= 64


def test_poll_interval_is_logged_only_when_it_changes(make, caplog) -> None:
    dispatcher, _ = make()
    with caplog.at_level(logging.INFO, logger="jit-dispatcher"):
        first = dispatcher.update_poll_interval(21)
        dispatcher.update_poll_interval(21)
        dispatcher.update_poll_interval(150)

    lines = [r.getMessage() for r in caplog.records if "Poll interval" in r.getMessage()]
    assert first == dispatcher.calc_poll_interval(21)
    assert len(lines) == 2
    assert "21 repos" in lines[0] and "150 repos" in lines[1]
