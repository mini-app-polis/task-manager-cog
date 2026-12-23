"""Applying a refiner's proposal to the board.

task-refiner-cog reads a task and the code it names, and proposes what the
task should say. The proposal comes back through the API onto this cog's
queue:

    {"type": "task.refine-proposal", "version": 1, "payload": <RefiningProposal>}

and is applied here, in line with every other write to the board.

**Only to the content it was made for.** A proposal carries the fingerprint
of the task as it was sent. If the task has changed since, the proposal is
not applied: the next sweep sees the change and sends the task again.

**What changes.** The name becomes ``<id> · <title>``; a task without an id
takes the next id in the category of the Where it now has (categories.py),
and the API is told it (minted.py). One whose Where is still blank stays
without an id, until a refining settles it: an id never changes, so it is not
guessed. The template block is filled from the
proposal, keeping the task's own value for any part the proposal left out,
and its PR line. The proposal's body follows, and then the task's original
text under :data:`ORIGINAL_MARKER`, added the first time only, so a task
refined twice keeps what its author first wrote. The ``review`` tag comes
off: refining is the review. A proposed executor goes on as its tag, unless
the task already has one: the tag a task carries is never replaced.

**A split.** A proposal with children divides its task: split.py creates
them and rewrites the task as their compound task, behind a dry run and a
cap. A proposal with children and questions is not split: its questions are
posted as below, with the children listed under them so the owner sees what
the answers decide, and the task is left as it reads. Answering sends it to
be refined again, and that refining may split it.

**Where it goes.** The task is linted again as it now reads.

- The proposal has questions: they are posted as one comment starting
  ``Refining questions:`` and the task moves to Refining. Answering in a
  comment sends it to be refined again. Blocked is for a task waiting on
  another task or an event, which refining does not decide.
- It passes and ``REFINE_AUTO_READY`` is on: it moves to Ready, unless
  questions posted on it, by anyone, have nothing after them. That is the
  sweep's own check (sweep.py), so the next sweep agrees with where the
  task went.
- Otherwise it moves to Refining. If it still has problems, they are
  posted as one comment starting ``Refining left this task not ready:``,
  one ``- `` line each, so the owner sees what is left to fix.

The task is read again after the move, and the run report names the column
it is in: a move that did not happen is an issue, and the task is not
recorded as moved to Ready.

Its refining record is written with the new content as both what was judged
and what was refined, so a refined task is not sent again until someone
changes it.

  REFINING_SECTION  default Refining
"""

from __future__ import annotations

import datetime as dt
import os
from collections.abc import Callable, Collection, Sequence

from mini_app_polis import logger as logger_mod
from mini_app_polis.api.contract import (
    RefiningOutcome,
    RefiningProposal,
    RefiningRecordWrite,
)
from mini_app_polis.asana import AsanaTaskRecord, escape_rich_text, rich_text_body
from mini_app_polis.environment import Effect, effect_enabled
from mini_app_polis.pipeline_status import run_report

from ._version import __version__
from .board import Board
from .categories import category_of_where
from .compose import REVIEW_TAG, SOURCE_LABEL, TEMPLATE_FIELDS
from .executor import AGENT, EXECUTORS, line_value, tagged_executor
from .executor import LABEL as EXECUTOR_LABEL
from .ids import next_id, task_name
from .lint import (
    ORIGINAL_MARKER,
    executor_of,
    lint,
    looks_like_label,
    parse,
    task_id_of,
)
from .minted import report_minted
from .records import (
    NOT_READY_PREFIX,
    QUESTIONS_PREFIX,
    answers,
    fingerprint,
    unanswered,
)
from .registry import load_repos
from .sweep import (
    OPEN_QUESTIONS,
    Records,
    _api,
    _section_named,
    auto_ready,
    ready_section,
    task_shapes,
)

log = logger_mod.get_logger()

REPO = "task-manager-cog"
FLOW_NAME = "apply-refining"

DEFAULT_REFINING_SECTION = "Refining"

_FIELDS_FROM_PROPOSAL = {
    "Done when": "done_when",
    "Where": "where",
    "Constraints": "constraints",
    "Effort": "effort",
    "Blocked by": "blocked_by",
}


def _section_setting(name: str, default: str) -> str:
    return (os.environ.get(name) or "").strip() or default


def _field_lines(value: str) -> list[str]:
    """A field's value as block lines that read back as that field.

    A blank line would end the block, and a line that reads as a label
    would start the body, so blank lines are dropped and such a line is
    marked as a list item.
    """
    lines = [line.rstrip() for line in value.strip().splitlines() if line.strip()]
    return (
        [
            lines[0],
            *(
                f"- {line.strip()}" if looks_like_label(line) else line
                for line in lines[1:]
            ),
        ]
        if lines
        else [""]
    )


def refined_text(task: AsanaTaskRecord, proposal: RefiningProposal) -> tuple[str, str]:
    """The task's new template block and body, as plain text."""
    current = parse(task.notes)
    block: list[str] = []
    for label in TEMPLATE_FIELDS:
        attr = _FIELDS_FROM_PROPOSAL.get(label)
        proposed = getattr(proposal, attr) if attr else None
        value = proposed if proposed else current.fields.get(label, "")
        if label == SOURCE_LABEL and not value:
            continue  # Never a refining's to write; older tasks have none.
        if label == EXECUTOR_LABEL:
            # The task's own executor wins over a proposal's (as its tag
            # did); a task with neither is the agent's.
            value = (
                line
                if (line := line_value(task.notes)) in EXECUTORS
                else tagged_executor(task.tag_names) or proposal.executor or AGENT
            )
        first, *rest = _field_lines(value) if value else [""]
        block.append(f"{label}: {first}".rstrip())
        block.extend(rest)

    if not proposal.body:
        return "\n".join(block), current.body
    original = current.body
    if ORIGINAL_MARKER in original:
        original = original.split(ORIGINAL_MARKER, 1)[1].strip()
    body = proposal.body.strip()
    if original:
        body = f"{body}\n\n{ORIGINAL_MARKER}\n{original}"
    return "\n".join(block), body


def refined_html(block: str, body: str) -> str:
    """The task's new body: the template block, then the body, escaped."""
    return rich_text_body(escape_rich_text(block), escape_rich_text(body))


def questions_comment(questions: list[str], split: Sequence[str] = ()) -> str:
    """The comment that asks the owner a refining's questions, numbered.

    ``split`` is the split the refining proposed, one child a line, listed
    under the questions: what the answers decide. Nothing in it is created.
    """
    numbered = "\n".join(f"{i}. {q}" for i, q in enumerate(questions, start=1))
    proposed = (
        "The split these answers decide (nothing is created yet):\n"
        + "\n".join(split)
        + "\n\n"
        if split
        else ""
    )
    return (
        f"{QUESTIONS_PREFIX}\n{numbered}\n\n{proposed}"
        "Answer in a comment below; the task is refined again with your answers."
    )


def not_ready_comment(problems: Collection[str]) -> str:
    """The one comment on a refined task that is still not ready: its problems."""
    lines = "\n".join(f"- {p}" for p in problems)
    return f"{NOT_READY_PREFIX}\n{lines}"


def apply_proposal(
    proposal: RefiningProposal,
    *,
    run_id: str,
    board_factory: Callable[[], Board] | None = None,
    records_factory: Callable[[], Records] = _api,
    repos_loader: Callable[[], Collection[str]] = load_repos,
) -> None:
    """Apply one proposal to the board, once. Raises to be redelivered."""
    with run_report(FLOW_NAME, repo=REPO, run_id=run_id, version=__version__) as report:
        if not effect_enabled(Effect.ASANA):
            log.info("refine: board writes are off here; not applied")
            report.note("board writes off outside production")
            return

        board = (board_factory or Board.from_env)()
        task = board.get(proposal.task_gid)
        if task is None or task.completed:
            report.note("task gone or done", proposal.task_gid)
            return

        store = records_factory()
        previous = {r.task_gid: r for r in store.list_refinings()}.get(task.gid)
        asked = previous is not None and previous.outcome == "questions"
        replies = answers(board.comments(task.gid)) if asked else []
        if fingerprint(task, replies) != proposal.fingerprint:
            # Changed since it was sent: the next sweep sends it again.
            log.info("refine: %s changed since it was sent; not applied", task.name)
            report.note("task changed since it was sent", task.name)
            return

        if proposal.children and proposal.questions:
            # Asked before it is split: no child is created either way.
            from .split import ask_before_splitting

            ask_before_splitting(
                proposal,
                task,
                board=board,
                store=store,
                previous=previous,
                report=report,
            )
            return

        if proposal.children:
            # Imported here: split.py builds on this module's helpers.
            from .split import apply_split

            apply_split(
                proposal,
                task,
                board=board,
                store=store,
                previous=previous,
                repos=repos_loader(),
                report=report,
            )
            return

        task_id = task_id_of(task.name)
        where = (proposal.where or parse(task.notes).fields.get("Where", "")).strip()
        minted = task_id is None and bool(where)
        if minted:
            # Its first id, in the category of what it is for.
            task_id = next_id(category_of_where(where), board.names())
        name = task_name(task_id, proposal.title) if task_id else proposal.title
        block, body = refined_text(task, proposal)
        board.update(task.gid, name=name, html_notes=refined_html(block, body))
        if minted:
            report_minted(
                task.external_id, task_id, task.gid, api_factory=lambda: store
            )
        if REVIEW_TAG in {t.lower() for t in task.tag_names}:
            board.untag(task.gid, REVIEW_TAG)
        if proposal.executor and executor_of(task.tag_names) is None:
            board.tag(task.gid, proposal.executor)

        refined = board.get(task.gid) or task
        tasks = board.tasks()
        completed_by_id = {
            tid: t.completed for t in tasks if (tid := task_id_of(t.name)) is not None
        }
        problems = lint(
            name=refined.name,
            notes=refined.notes,
            tags=refined.tag_names,
            repos=repos_loader(),
            completed_by_id=completed_by_id,
            shapes=task_shapes(),
        )

        # Held the way a sweep holds it (sweep.assess): questions on the
        # task, from anyone, with nothing after them keep it out of Ready.
        awaiting_owner = (
            not proposal.questions
            and not problems
            and unanswered(board.comments(task.gid))
        )
        sections = board.sections()
        outcome: RefiningOutcome
        moved_at: dt.datetime | None = None
        if proposal.questions:
            board.comment(task.gid, questions_comment(proposal.questions))
            column = _section_named(
                sections, _section_setting("REFINING_SECTION", DEFAULT_REFINING_SECTION)
            )
            outcome = "questions"
        elif not problems and not awaiting_owner and auto_ready():
            column = _section_named(sections, ready_section())
            moved_at = dt.datetime.now(dt.UTC)
            outcome = "ready"
        else:
            column = _section_named(
                sections, _section_setting("REFINING_SECTION", DEFAULT_REFINING_SECTION)
            )
            outcome = "ready" if not problems and not awaiting_owner else "not_ready"
            if problems:
                board.comment(task.gid, not_ready_comment(problems))
        at, landed = column.name, True
        if refined.section_gid != column.gid:
            board.move(task.gid, column.gid)
            # Where it is, not where it was sent: a move can fail to happen.
            after = board.get(task.gid)
            if after is None or after.section_gid != column.gid:
                moved_at, landed = None, False
                at = (after.section_name if after else None) or "an unknown column"

        recorded = [OPEN_QUESTIONS] if awaiting_owner else problems
        current = fingerprint(refined)
        store.record_refining(
            RefiningRecordWrite(
                task_gid=task.gid,
                task_id=task_id,
                fingerprint=current,
                outcome=outcome,
                problems=recorded,
                moved_to_ready_at=moved_at,
                returned_count=previous.returned_count if previous else 0,
                refined_fingerprint=current,
            )
        )
        log.info("refine: %s refined, now in %s", name, at)
        if not landed:
            report.issue(f"refined task not moved to {column.name}", f"{name}: in {at}")
        report.count("questions", len(proposal.questions))
        report.count("cost_usd", f"{proposal.cost_usd:.4f}")
        report.updated(
            f"task refined into {at}",
            f"{name} (not ready: {'; '.join(recorded)})"
            if outcome == "not_ready"
            else name,
            link=board.url(task.gid),
        )
