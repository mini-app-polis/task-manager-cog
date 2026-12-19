"""Rerun a failed run once when its failure is transient. No model calls.

Each sweep looks, in every repository of the fleet, at the latest failed
runs on ``dev``'s head and on the head of each open agent pull request into
``dev``. A run whose every failed job's log matches a transient cause in
``transient.yaml`` beside this module (a network or DNS failure, a runner
lost or out of disk, a rate limit, a service's 5xx, a fleet package not yet
published) has its failed jobs rerun, once: a run already on its second
attempt is left alone, as is one with any failure that is not transient, or
a failed job ``never_jobs`` names (dependency-fix owns vulnerable
dependencies). The causes are configuration, not code.

``TRANSIENT_RERUN`` switches it: on unless set to false.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from functools import cache
from importlib import resources
from typing import Any, Protocol

import yaml
from mini_app_polis import logger as logger_mod

from .github import GitHubError, Job, OpenPullRequest, WorkflowRun

log = logger_mod.get_logger()

FILE = "transient.yaml"
#: The head branch prefix of the agent's pull requests.
AGENT_BRANCH = "agent/"
#: How much of a log's end is searched: where a failure says why.
TAIL_CHARS = 20000


class Actions(Protocol):
    """One repository's Actions, as github.RepoActions gives them."""

    repo: str

    def runs(self, query: str) -> list[WorkflowRun]:
        """The repository's workflow runs that ``query`` selects, newest first."""
        ...

    def open_pulls(self, base: str) -> list[OpenPullRequest]:
        """The open pull requests into ``base``."""
        ...

    def failed_jobs(self, run_id: int) -> list[Job]:
        """The jobs that failed in a run's latest attempt."""
        ...

    def job_log(self, job_id: int) -> str:
        """A job's whole log."""
        ...

    def rerun_failed(self, run_id: int) -> None:
        """Rerun a run's failed jobs."""
        ...


@dataclass(frozen=True)
class Causes:
    """The transient causes and the jobs never rerun."""

    patterns: dict[str, list[re.Pattern[str]]]
    never_jobs: tuple[str, ...]


@cache
def causes() -> Causes:
    """The causes in ``transient.yaml``."""
    data: dict[str, Any] = yaml.safe_load(
        resources.files(__package__).joinpath(FILE).read_text(encoding="utf-8")
    )
    return Causes(
        patterns={
            name: [re.compile(p, re.IGNORECASE) for p in patterns]
            for name, patterns in (data.get("causes") or {}).items()
        },
        never_jobs=tuple(data.get("never_jobs") or ()),
    )


def enabled() -> bool:
    """``TRANSIENT_RERUN``: on unless set to false."""
    raw = (os.environ.get("TRANSIENT_RERUN") or "").strip().lower()
    return raw not in {"false", "0", "no", "off"}


def cause_of(log_text: str, known: Causes | None = None) -> str | None:
    """The transient cause a failed job's log shows, or None."""
    known = known or causes()
    tail = log_text[-TAIL_CHARS:]
    for name, patterns in known.patterns.items():
        if any(p.search(tail) for p in patterns):
            return name
    return None


def classify(
    jobs: list[Job], log_of: Callable[[int], str], known: Causes | None = None
) -> str | None:
    """The cause shared by every failed job, when each one's is transient;
    None when any is not, when one is a job never rerun, or with none."""
    known = known or causes()
    if not jobs:
        return None
    found: list[str] = []
    for job in jobs:
        if any(n in job.name.lower() for n in known.never_jobs):
            return None
        cause = cause_of(log_of(job.id), known)
        if cause is None:
            return None
        found.append(cause)
    return ", ".join(sorted(set(found)))


@dataclass
class Result:
    """What one pass did."""

    rerun: list[tuple[str, WorkflowRun, str]] = field(default_factory=list)
    left: int = 0
    errors: list[tuple[str, str]] = field(default_factory=list)


def _first_attempt_failures(runs: list[WorkflowRun], head: str) -> list[WorkflowRun]:
    return [
        r
        for r in runs
        if r.head_sha == head
        and r.status == "completed"
        and r.conclusion == "failure"
        and r.run_attempt == 1
    ]


def candidates(actions: Actions) -> list[WorkflowRun]:
    """The failed first attempts on dev's head and on each open agent pull
    request's head."""
    out: list[WorkflowRun] = []
    dev = actions.runs("branch=dev&event=push")
    if dev and dev[0].head_sha:
        out += _first_attempt_failures(dev, dev[0].head_sha)
    for pull in actions.open_pulls("dev"):
        if pull.head.ref.startswith(AGENT_BRANCH):
            runs = actions.runs(f"head_sha={pull.head.sha}&event=pull_request")
            out += _first_attempt_failures(runs, pull.head.sha)
    return out


def rerun_transient(
    repos: Collection[str],
    actions_of: Callable[[str], Actions | None],
    *,
    write: bool = True,
) -> Result:
    """Rerun, once, each candidate run whose failure is transient."""
    result = Result()
    for repo in sorted(repos):
        try:
            actions = actions_of(repo)
            if actions is None:
                continue
            for run in candidates(actions):
                cause = classify(actions.failed_jobs(run.id), actions.job_log)
                if cause is None:
                    result.left += 1
                    continue
                if write:
                    actions.rerun_failed(run.id)
                result.rerun.append((repo, run, cause))
        except GitHubError as exc:
            log.warning("transient: %s not checked: %s", repo, exc)
            result.errors.append((repo, str(exc)))
    return result
