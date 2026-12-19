"""The transient rerun (transient.py), against a fake repository's Actions."""

from __future__ import annotations

import pytest

from task_manager_cog import transient
from task_manager_cog.github import (
    GitHubError,
    Job,
    OpenPullRequest,
    PullRequestHead,
    WorkflowRun,
)

DEV = "d" * 40
PR_HEAD = "p" * 40


def run(
    run_id: int, head: str, *, conclusion: str = "failure", attempt: int = 1
) -> WorkflowRun:
    return WorkflowRun(
        id=run_id,
        name=f"ci-{run_id}",
        status="completed",
        conclusion=conclusion,
        html_url=f"https://github.com/x/runs/{run_id}",
        head_sha=head,
        run_attempt=attempt,
    )


class FakeActions:
    def __init__(self, *, dev, pulls=(), pr_runs=(), jobs=None, logs=None) -> None:
        self.repo = "watcher-cog"
        self.dev = list(dev)
        self.pulls = list(pulls)
        self.pr_runs = list(pr_runs)
        self.jobs = jobs or {}
        self.logs = logs or {}
        self.rerun: list[int] = []

    def runs(self, query: str) -> list[WorkflowRun]:
        return self.dev if query.startswith("branch=dev") else self.pr_runs

    def open_pulls(self, base: str) -> list[OpenPullRequest]:
        assert base == "dev"
        return self.pulls

    def failed_jobs(self, run_id: int) -> list[Job]:
        return self.jobs.get(run_id, [])

    def job_log(self, job_id: int) -> str:
        return self.logs[job_id]

    def rerun_failed(self, run_id: int) -> None:
        self.rerun.append(run_id)


def job(job_id: int, name: str = "test") -> Job:
    return Job(id=job_id, name=name, conclusion="failure")


@pytest.mark.parametrize(
    ("text", "cause"),
    [
        ("fatal: unable to access: Could not resolve host: github.com", "network"),
        (
            "curl: (7) Failed to connect to github.com port 443 after 300048 ms",
            "network",
        ),
        ("The runner has received a shutdown signal.", "runner"),
        ("OSError: [Errno 28] No space left on device", "runner"),
        ("API rate limit exceeded for installation", "rate-limit"),
        ("error: HTTP 503 from registry", "service"),
        (
            "Because there is no version of miniapppolis-common-utils==9.30.0 and you require it",
            "not-yet-published",
        ),
    ],
)
def test_each_transient_cause_is_recognised(text: str, cause: str) -> None:
    assert transient.cause_of("... lots of output ...\n" + text) == cause


def test_a_test_failure_is_not_transient() -> None:
    assert (
        transient.cause_of("FAILED tests/unit/test_x.py::test_y - AssertionError")
        is None
    )


def test_every_failed_job_must_be_transient() -> None:
    logs = {1: "Could not resolve host: pypi.org", 2: "AssertionError: 3 != 4"}
    assert transient.classify([job(1), job(2)], logs.__getitem__) is None
    assert transient.classify([job(1)], logs.__getitem__) == "network"


def test_dependency_audit_is_never_rerun() -> None:
    logs = {1: "Could not resolve host: osv.dev"}
    assert (
        transient.classify([job(1, "test / dependency-audit")], logs.__getitem__)
        is None
    )


def test_a_transient_failure_on_dev_is_rerun_once() -> None:
    actions = FakeActions(
        dev=[run(10, DEV), run(9, DEV, conclusion="success"), run(8, "old")],
        jobs={10: [job(1)], 8: [job(2)]},
        logs={1: "Could not connect to server", 2: "Could not connect to server"},
    )
    result = transient.rerun_transient(["watcher-cog"], lambda _r: actions)
    assert actions.rerun == [10]
    assert [(repo, r.id, cause) for repo, r, cause in result.rerun] == [
        ("watcher-cog", 10, "network")
    ]


def test_a_run_already_rerun_is_left_alone() -> None:
    actions = FakeActions(
        dev=[run(10, DEV, attempt=2)],
        jobs={10: [job(1)]},
        logs={1: "Could not connect to server"},
    )
    assert transient.rerun_transient(["watcher-cog"], lambda _r: actions).rerun == []
    assert actions.rerun == []


def test_a_real_failure_is_counted_and_left() -> None:
    actions = FakeActions(
        dev=[run(10, DEV)], jobs={10: [job(1)]}, logs={1: "AssertionError"}
    )
    result = transient.rerun_transient(["watcher-cog"], lambda _r: actions)
    assert actions.rerun == [] and result.left == 1


def test_an_agent_pull_requests_transient_failure_is_rerun() -> None:
    actions = FakeActions(
        dev=[],
        pulls=[
            OpenPullRequest(
                number=3, head=PullRequestHead(ref="agent/OPS-1", sha=PR_HEAD)
            ),
            OpenPullRequest(
                number=4, head=PullRequestHead(ref="feature", sha="f" * 40)
            ),
        ],
        pr_runs=[run(20, PR_HEAD)],
        jobs={20: [job(5)]},
        logs={5: "secondary rate limit"},
    )
    transient.rerun_transient(["watcher-cog"], lambda _r: actions)
    assert actions.rerun == [20]


def test_a_dry_pass_reruns_nothing_and_a_github_error_is_named() -> None:
    actions = FakeActions(
        dev=[run(10, DEV)], jobs={10: [job(1)]}, logs={1: "ETIMEDOUT"}
    )
    result = transient.rerun_transient(["watcher-cog"], lambda _r: actions, write=False)
    assert actions.rerun == [] and len(result.rerun) == 1

    def broken(_repo: str):
        raise GitHubError("workflow runs in infra: 500")

    result = transient.rerun_transient(["infra"], broken)
    assert result.errors == [("infra", "workflow runs in infra: 500")]


def test_a_repository_without_the_app_is_skipped() -> None:
    result = transient.rerun_transient(["infra"], lambda _r: None)
    assert result.rerun == [] and result.errors == []


def test_it_is_on_unless_switched_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRANSIENT_RERUN", raising=False)
    assert transient.enabled()
    monkeypatch.setenv("TRANSIENT_RERUN", "false")
    assert not transient.enabled()
