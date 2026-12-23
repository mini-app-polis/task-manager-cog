"""The Lambda entrypoint: one queue message in, at most one task out, or a sweep.

task-manager-cog runs on Lambda behind its own FIFO queue, declared in
mini-app-polis/infra, with one message group, so jobs run one at a
time. That is what makes minting safe: two jobs can never both read the
board's highest id and take the same next one.

The API is the only producer. A source asks it for a task through
``POST /v1/tasks``, and it enqueues one message:

    {"type": "task.create", "version": 1,
     "payload": <TaskCreateRequest>}

The payload is the request as the API validated it, so it is validated here
against the same model from the shared contract.

The one other producer is this cog's own schedule, which puts a sweep on the
same queue every half hour (sweep.py):

    {"type": "task.sweep", "version": 1}

The API sends the same message when a sweep is asked for on demand
(``POST /v1/tasks/sweeps``), with a payload when it was asked to refine or
dispatch agents whatever the time of day:

    {"type": "task.sweep", "version": 1,
     "payload": {"refine": true, "agents": false}}

On the queue rather than invoking the function directly, so a sweep never
runs beside a job that is creating a task.

A refiner's proposal for a task comes back through the API onto the same
queue, and is applied in line with everything else (refine.py):

    {"type": "task.refine-proposal", "version": 1, "payload": <RefiningProposal>}

So does an agent run's result, which is applied by results.py:

    {"type": "task.agent-result", "version": 1, "payload": <AgentRun>}

And so does a change to a task a source already asked for, found by its
``external_id``: a comment, and the column to move it to (update.py):

    {"type": "task.update", "version": 1, "payload": <TaskUpdateRequest>}

**A duplicate request makes no second task.** The source's ``external_id`` is stored on
the task, and looked up before anything is composed or minted. A job that
created its task and then failed (a timeout on the response, a lost report)
finds that task when it comes back, and stops. When the direct lookup by
external id misses, the board's task list is scanned for it (board.py,
``find_or_scan``), as an update does.

**A task that names no repository gets its id later.** What the owner types
with ``/task``, and a voice note that names none, says too little to tell
which category it belongs to, and an id never changes once minted. Such a task
is created with its title alone, and a sweep with refining on follows it at
once, so refining, which settles what it is for, gives it its id (refine.py).

**Nothing is deleted until the work is done.** The event source mapping
deletes every record the handler does not name in ``batchItemFailures``, so
every failure below appends to that list.

**An unrecognised message is a producer bug.** The queue is this cog's
alone, so a message it cannot read was enqueued wrongly. It is reported
once, exhausts its receives and lands in the dead-letter queue where
someone can see it, rather than being guessed at or dropped.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from mini_app_polis import load_secrets, timing
from mini_app_polis import logger as logger_mod
from mini_app_polis.api import KaianoApiClient
from mini_app_polis.api.contract import (
    AgentRun,
    RefiningProposal,
    TaskAgentResultMessage,
    TaskCreateMessage,
    TaskCreateRequest,
    TaskRefineProposalMessage,
    TaskSweepMessage,
    TaskUpdateMessage,
    TaskUpdateRequest,
)
from mini_app_polis.environment import Effect, effect_enabled, log_settings
from mini_app_polis.lambda_worker import (
    UnprocessableMessage,
    all_failed,
    deadline,
    process_records,
)
from mini_app_polis.lambda_worker import parse_message as parse_queue_message
from mini_app_polis.pipeline_status import post_run_finding, run_report
from mini_app_polis.sentry import init_sentry

from . import dispatch, github, landed, review, split, sweep
from ._version import __version__
from .board import Board, find_or_scan
from .categories import category_of_where, names_repository
from .compose import compose
from .ids import child_id, next_id, task_name
from .lint import task_id_of
from .minted import MintedRecorder, report_minted
from .refine import apply_proposal
from .registry import DEFAULT_URL as DEFAULT_ECOSYSTEM_YAML_URL
from .results import apply_result
from .sources import SOURCES
from .sweep import MACHINE_NAME, run_sweep
from .update import apply_update

log = logger_mod.get_logger()

REPO = "task-manager-cog"
FLOW_NAME = "create-task"

#: How long before the function's timeout a run is stopped, leaving room for
#: the run report and the handler's return.
DEADLINE_MARGIN_SECONDS = 20

# At import, not per invocation: a Lambda container is reused across
# invocations, so this runs once per cold start.
init_sentry(REPO)

#: Names this cog reads whose value no accessor here resolves: the shared
#: library reads them itself, or they are read as given when used.
_PLAIN_SETTINGS: tuple[str, ...] = (
    "ASANA_ACCESS_TOKEN",
    "ASANA_WORKSPACE_ID",
    "ASANA_INBOX_PROJECT_ID",
    "ASANA_INBOX_SECTION_ID",
    "AGENT_APP_CLIENT_ID",
    "AGENT_APP_PRIVATE_KEY",
    "TASK_MANAGER_COG_API_KEY",
    "KAIANO_API_BASE_URL",
    "LOGGING_LEVEL",
    "SENTRY_DSN_COGS",
)


def _resolved(name: str, read: Callable[[], Any]) -> Any:
    """``read()``, or the raw value when it cannot be parsed.

    A bad value fails where it is used, as before; reporting it must not
    stop the cold start.
    """
    try:
        return read()
    except (ValueError, KeyError):
        return os.environ.get(name) or ""


def _number(name: str, default: int) -> int:
    """A whole-number setting as the sweep reads it: at least 0, or ``default``."""
    raw = (os.environ.get(name) or "").strip()
    return max(0, int(raw)) if raw else default


def effective_settings() -> dict[str, Any]:
    """Every name this cog reads, mapped to the value in effect, defaults applied.

    Each value comes from the accessor the code uses, so it is the value a
    job would see now.
    """
    accessors: dict[str, Callable[[], Any]] = {
        "AGENT_DISPATCH": dispatch.enabled,
        "AGENT_DRY_RUN": dispatch.dry_run,
        "AGENT_MODEL": dispatch.model,
        "AGENT_EFFORTS": lambda: ",".join(sorted(dispatch.efforts())),
        "AGENT_TASK_CAP_USD": dispatch.task_cap,
        "AGENT_MONTHLY_CAP_USD": dispatch.monthly_cap,
        "AGENT_RUN_TIMEOUT_MINUTES": lambda: (
            dispatch.run_timeout().total_seconds() / 60
        ),
        "AGENT_TIMES": lambda: sweep.times_of_day("AGENT_TIMES"),
        "IN_PROGRESS_SECTION": dispatch.in_progress_section,
        "AGENT_WORKFLOW": github.workflow,
        "GITHUB_ORG": github.org,
        "REFINE_AUTO_READY": sweep.auto_ready,
        "REFINE_TASK_SHAPES": sweep.task_shapes,
        "REFINE_DISPATCH": lambda: (
            (os.environ.get("REFINE_DISPATCH") or "").strip().lower() == "true"
        ),
        "REFINE_DISPATCH_LIMIT": lambda: _number(
            "REFINE_DISPATCH_LIMIT", sweep.DEFAULT_DISPATCH_LIMIT
        ),
        "REFINE_TIMES": lambda: sweep.times_of_day("REFINE_TIMES"),
        "REFINE_SECTIONS": lambda: ",".join(sweep.refine_sections()),
        "SWEEP_TIMEZONE": lambda: str(sweep.sweep_timezone()),
        "READY_SECTION": sweep.ready_section,
        "REFINING_SECTION": sweep.refining_section,
        "BLOCKED_SECTION": sweep.blocked_section,
        "REVIEW_SECTION": review.review_section,
        "COMPLETE_SECTION": review.complete_section,
        "COMPLETE_CHECK_SINCE": lambda: review.complete_check_since().isoformat(),
        "REVIEW_UNVERIFIED_HOURS": lambda: (
            review.unverified_after().total_seconds() / 3600
        ),
        "REFINE_SPLIT_DRY_RUN": split.dry_run,
        "REFINE_SPLIT_MAX_CHILDREN": split.max_children,
        "LANDED_CI_WORKFLOW": landed.ci_workflow,
        "ECOSYSTEM_YAML_URL": lambda: (
            (os.environ.get("ECOSYSTEM_YAML_URL") or "").strip()
            or DEFAULT_ECOSYSTEM_YAML_URL
        ),
    }
    values = {name: _resolved(name, read) for name, read in accessors.items()}
    for name in _PLAIN_SETTINGS:
        values[name] = (os.environ.get(name) or "").strip()
    return values


def log_effective_settings() -> None:
    """Log the effective settings, values only for names in SETTINGS_ALLOWLIST."""
    log_settings(effective_settings())


# Once per cold start, beside Sentry's init: the package's import has already
# loaded the settings from SSM, and a warm container keeps the process.
log_effective_settings()


@dataclass(frozen=True)
class SweepJob:
    """A sweep of the board.

    A scheduled sweep carries no flags. One asked for on demand through the
    API may set ``refine``, to count as the sweep for ``REFINE_TIMES``, and
    ``agents``, to count as the one for ``AGENT_TIMES`` (sweep.py).
    """

    refine: bool = False
    agents: bool = False


def _sweep_job(message: TaskSweepMessage) -> SweepJob:
    """The sweep a ``task.sweep`` message asks for.

    A message with no payload parses to one with both flags false: the
    scheduled sweep.
    """
    return SweepJob(refine=message.payload.refine, agents=message.payload.agents)


def parse_message(
    body: str,
) -> TaskCreateRequest | SweepJob | RefiningProposal | AgentRun | TaskUpdateRequest:
    """The job a message carries. Raises UnprocessableMessage otherwise."""
    message = parse_queue_message(
        body,
        TaskCreateMessage,
        TaskSweepMessage,
        TaskRefineProposalMessage,
        TaskAgentResultMessage,
        TaskUpdateMessage,
    )
    if isinstance(message, TaskSweepMessage):
        return _sweep_job(message)
    if isinstance(message, TaskCreateMessage):
        if message.payload.source not in SOURCES:
            raise UnprocessableMessage(
                f"no handling for source {message.payload.source!r}"
            )
    return message.payload


def _api() -> MintedRecorder:
    return KaianoApiClient.from_env(MACHINE_NAME)


def _mint(
    request: TaskCreateRequest,
    board: Board,
    report: Any,
) -> tuple[str | None, str | None]:
    """The new task's id, and the gid of the task to file it under, if any.

    No id for a task whose source leaves it to refining and which names no
    repository. A task asked for under a compound task is numbered under it
    (``DTP-00012-01``); a parent not on the board is reported, and the task
    is filed at the top level in its own category instead.
    """
    source = SOURCES[request.source]
    if source.brings_id:
        # The contract requires an id for every source that brings one.
        return request.id or "", None
    names = board.names()
    if request.parent_id:
        parent = next(
            (t for t in board.tasks() if task_id_of(t.name) == request.parent_id),
            None,
        )
        if parent is not None:
            return child_id(request.parent_id, names), parent.gid
        log.warning(
            "worker: parent %s of %s is not on the board; filed at the top level",
            request.parent_id,
            request.external_id,
        )
        report.note(
            f"parent {request.parent_id} not on the board; filed at the top level",
            request.external_id,
        )
    if source.id_at_refining and not names_repository(request.draft.where):
        return None, None
    prefix = source.prefix or category_of_where(request.draft.where)
    return next_id(prefix, names), None


def create_task(
    request: TaskCreateRequest,
    *,
    run_id: str,
    board_factory: Callable[[], Board] | None = None,
    api_factory: Callable[[], MintedRecorder] | None = None,
) -> bool:
    """Put the requested task on the board, once. Raises to be redelivered.

    Whether the task has no id yet, and so waits to be refined.
    """
    api_factory = api_factory or _api
    with run_report(FLOW_NAME, repo=REPO, run_id=run_id, version=__version__) as report:
        task = compose(request.draft, request.source)

        if not effect_enabled(Effect.ASANA):
            # One board, and no development copy of it.
            log.info(
                "worker: board writes are off here; would create a %s task %r for %s",
                request.source,
                task.title,
                request.external_id,
            )
            report.note("board writes off outside production", request.external_id)
            return False

        board = (board_factory or Board.from_env)()
        # The scan catches a task the direct lookup misses, so a redelivered
        # create for a task already on the board makes no second one.
        existing = find_or_scan(board, request.external_id)
        if existing is not None:
            log.info("worker: %s is already task %s", request.external_id, existing)
            report.note("already on the board", request.external_id)
            # The first try may have failed before telling the API.
            try:
                found = board.get(existing)
            except Exception as exc:  # noqa: BLE001 — the task is there; the note is not the job
                log.warning("worker: could not read %s back: %s", existing, exc)
                found = None
            if found is None:
                log.warning("worker: task %s could not be read back", existing)
                report.note(
                    "task could not be read back; not reported", request.external_id
                )
                return False
            task_id = task_id_of(found.name)
            report_minted(
                request.external_id, task_id, existing, api_factory=api_factory
            )
            # The first try may have ended before its sweep, too.
            return task_id is None and not found.completed

        task_id, parent_gid = _mint(request, board, report)
        name = task_name(task_id, task.title) if task_id else task.title

        gid = board.create(name, task, external_id=request.external_id)
        if parent_gid is not None:
            board.set_parent(gid, parent_gid)
        log.info("worker: created %s as task %s", name, gid)
        report.created("asana task", name, link=board.url(gid))
        report_minted(request.external_id, task_id, gid, api_factory=api_factory)
        return task_id is None


def process_message(
    body: str,
    *,
    run_id: str,
    board_factory: Callable[[], Board] | None = None,
) -> None:
    """Handle one message. Raises if it must be redelivered."""
    request = parse_message(body)
    if isinstance(request, SweepJob):
        log.info(
            "worker: run %s sweep (refine=%s, agents=%s)",
            run_id,
            request.refine,
            request.agents,
        )
        run_sweep(
            run_id=run_id,
            board_factory=board_factory,
            refine=request.refine,
            agents=request.agents,
        )
        return
    if isinstance(request, RefiningProposal):
        log.info("worker: run %s applies refining of %s", run_id, request.task_gid)
        apply_proposal(request, run_id=run_id, board_factory=board_factory)
        return
    if isinstance(request, AgentRun):
        log.info("worker: run %s applies agent run %s", run_id, request.id)
        apply_result(request, run_id=run_id, board_factory=board_factory)
        return
    if isinstance(request, TaskUpdateRequest):
        log.info("worker: run %s updates %s", run_id, request.external_id)
        apply_update(request, run_id=run_id, board_factory=board_factory)
        return
    log.info(
        "worker: run %s source=%s external_id=%s",
        run_id,
        request.source,
        request.external_id,
    )
    unrefined = create_task(request, run_id=run_id, board_factory=board_factory)
    if unrefined:
        _refine_now(run_id=run_id, board_factory=board_factory)


def _refine_now(*, run_id: str, board_factory: Callable[[], Board] | None) -> None:
    """The sweep that follows a task with no id: one with refining on, as if
    asked for on demand, under the same switch, limit and caps.

    The task is on the board already, so a sweep that fails does not send the
    message back: it is reported by its own run report, and the task waits for
    the next sweep that refines. A failure before that report starts is only
    logged here.
    """
    log.info("worker: run %s sweeps to refine its new task", run_id)
    try:
        run_sweep(run_id=run_id, board_factory=board_factory, refine=True)
    except Exception:  # noqa: BLE001 — see above
        log.exception("worker: the sweep after run %s's task failed", run_id)


def _report_unprocessable(exc: BaseException, run_id: str) -> None:
    """Say a message could not be read. Only this case: no run reported it."""
    try:
        post_run_finding(
            FLOW_NAME,
            "ERROR",
            f"an unprocessable message failed: {type(exc).__name__}: {exc}",
            repo=REPO,
            source="queue_consumer",
            run_id=run_id,
            version=__version__,
        )
    except Exception:  # noqa: BLE001 — the notification is not the job
        log.exception("worker: could not report the unprocessable message")


def _source_label(body: str) -> str:
    """The message's source, for the timing line. Never raises."""
    try:
        job = parse_message(body)
        if isinstance(job, SweepJob):
            return "sweep"
        if isinstance(job, RefiningProposal):
            return "refining"
        if isinstance(job, AgentRun):
            return "agent-result"
        if isinstance(job, TaskUpdateRequest):
            return "update"
        return job.source
    except Exception:  # noqa: BLE001 — a label must not fail the run
        return "unreadable"


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Run each record's job, and name the records that must come back.

    Never raises: an exception escaping here fails the whole batch, and
    reporting per record is correct at every batch size.
    """
    # Settings first, so a credential rotated in Doppler applies now rather
    # than at the next cold start. Without them nothing can run.
    try:
        load_secrets(refresh=True)
    except Exception:  # noqa: BLE001 — nothing can run without its settings
        log.exception("worker: could not refresh settings from SSM")
        return all_failed(event)

    def handle(record: dict[str, Any]) -> None:
        message_id = str(record.get("messageId") or "")
        body = record.get("body") or ""
        with timing.invocation(
            cog="task-manager", source=_source_label(body), attempt=_attempt(record)
        ) as timed:
            try:
                with deadline(context, margin_seconds=DEADLINE_MARGIN_SECONDS):
                    process_message(body, run_id=message_id)
            except UnprocessableMessage:
                timed.label(outcome="unprocessable")
                raise
            except BaseException:
                # Already reported by the run report on its way out.
                timed.label(outcome="failed")
                raise
            timed.label(outcome="ok")

    def on_unprocessable(exc: UnprocessableMessage, record: dict[str, Any]) -> None:
        # Once, on the first receive; the dead-letter queue has an alarm of
        # its own for where it ends up.
        if _attempt(record) in ("1", "?"):
            _report_unprocessable(exc, str(record.get("messageId") or ""))

    return process_records(event, handle, on_unprocessable=on_unprocessable)


def _attempt(record: dict[str, Any]) -> str:
    """Which receive of this message this is, or "?" when unknown."""
    return str((record.get("attributes") or {}).get("ApproximateReceiveCount", "?"))
