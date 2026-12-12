from __future__ import annotations

import dataclasses
import datetime as dt
import html
from dataclasses import dataclass, field

import pytest
from mini_app_polis.api.contract import AgentRun, RefiningRecord, RefiningRecordWrite
from mini_app_polis.asana import AsanaSection, AsanaTaskRecord

from task_manager_cog.lint import parse
from task_manager_cog.records import answers, fingerprint, needs_refining, next_record
from task_manager_cog.results import apply_result
from task_manager_cog.review import answers as review_answers
from task_manager_cog.sweep import OPEN_QUESTIONS

RUN_ID = "0b6f7f5e-3c1a-4c8e-9a51-6f0c2f3d4e5a"
PR = "https://github.com/mini-app-polis/watcher-cog/pull/7"
RUN_URL = "https://github.com/mini-app-polis/watcher-cog/actions/runs/1"

NOTES = (
    "Done when: it works\nWhere: watcher-cog\nConstraints: None\nEffort: S\n"
    "PR:\nBlocked by: None\n\nBecause the watcher drifted."
)

SECTIONS = [
    AsanaSection("s-ready", "Ready"),
    AsanaSection("s-progress", "In progress"),
    AsanaSection("s-review", "Review"),
    AsanaSection("s-refining", "Refining"),
]


def _run(status: str = "succeeded", **changes) -> AgentRun:
    data = {
        "id": RUN_ID,
        "task_gid": "1",
        "task_id": "TASK-1",
        "repository": "watcher-cog",
        "model": "claude-sonnet-5-5",
        "status": status,
        "cost_usd": 0.84,
        "pr_url": PR if status == "succeeded" else None,
        "actions_run_url": RUN_URL,
        "reason": None if status == "succeeded" else "tests failed",
        "dispatched_at": dt.datetime(2026, 10, 23, 2, 0, tzinfo=dt.UTC),
        "finished_at": dt.datetime(2026, 10, 23, 2, 20, tzinfo=dt.UTC),
    }
    data.update(changes)
    return AgentRun.model_validate(data)


@dataclass
class FakeBoard:
    task: AsanaTaskRecord | None
    moves: list[str] = field(default_factory=list)
    updates: int = 0
    comments_: list[str] = field(default_factory=list)

    def get(self, gid: str) -> AsanaTaskRecord | None:
        return self.task

    def sections(self) -> list[AsanaSection]:
        return SECTIONS

    def move(self, gid: str, section_gid: str) -> None:
        self.moves.append(section_gid)
        assert self.task is not None
        self.task = dataclasses.replace(self.task, section_gid=section_gid)

    def update(self, gid: str, *, name: str, html_notes: str) -> None:
        self.updates += 1
        assert self.task is not None
        text = html_notes.removeprefix("<body>").removesuffix("</body>")
        self.task = dataclasses.replace(self.task, name=name, notes=html.unescape(text))

    def comment(self, gid: str, text: str) -> None:
        self.comments_.append(text)

    def comments(self, gid: str) -> list[str]:
        return list(self.comments_)

    def url(self, gid: str) -> str:
        return f"https://board/{gid}"


def _board(section: str = "s-progress", *, completed: bool = False) -> FakeBoard:
    return FakeBoard(
        AsanaTaskRecord(
            gid="1",
            name="TASK-1 · Fix the watcher",
            notes=NOTES,
            completed=completed,
            section_gid=section,
            section_name="",
        )
    )


@pytest.fixture
def production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("ASANA_ENABLED", raising=False)


def _apply(run: AgentRun, board: FakeBoard) -> None:
    apply_result(run, run_id="m-1", board_factory=lambda: board)


def test_a_success_fills_the_pr_line_and_moves_to_review(
    production, _no_outbound_reports
) -> None:
    board = _board()
    _apply(_run(), board)

    assert board.moves == ["s-review"]
    assert board.task is not None
    parsed = parse(board.task.notes)
    assert parsed.fields["PR"] == PR
    assert parsed.fields["Where"] == "watcher-cog"
    assert parsed.body == "Because the watcher drifted."
    (comment,) = board.comments_
    assert comment.startswith(
        f"Handed off: Agent run {RUN_ID} opened a draft pull request into dev in "
        f"watcher-cog: {PR}"
    )
    assert "not merged yet" in comment
    assert "$0.84" in comment and '"Landed:"' in comment
    assert board.task.completed is False
    ((_, kwargs),) = _no_outbound_reports
    assert kwargs["cost_usd"] == "0.8400"


ANSWERS = [
    "The watcher works: test_watcher_reads_the_folder in tests/unit/test_watch.py.",
    "README's Settings section, in the pull request's commit.",
]


def test_a_success_lists_the_done_when_answers_numbered_after_the_cost(
    production, _no_outbound_reports
) -> None:
    board = _board()
    _apply(_run(done_when_answers=ANSWERS), board)

    (comment,) = board.comments_
    assert comment.startswith("Handed off: ")
    lines = comment.splitlines()
    first = lines.index(f"1. {ANSWERS[0]}")
    assert lines[first + 1] == f"2. {ANSWERS[1]}"
    assert lines[first - 1] == "Done when, item by item:"
    cost = next(i for i, line in enumerate(lines) if line.startswith("Cost: $0.84"))
    assert PR in lines[0]
    assert 0 < cost < first
    assert review_answers(comment) == ANSWERS


def test_an_answer_over_several_lines_stays_one_list_item(
    production, _no_outbound_reports
) -> None:
    board = _board()
    _apply(_run(done_when_answers=["Done:\n- tests pass", "Docs."]), board)

    (comment,) = board.comments_
    assert review_answers(comment) == ["Done: - tests pass", "Docs."]


def test_a_success_with_no_done_when_answers_keeps_its_comment(
    production, _no_outbound_reports
) -> None:
    board = _board()
    _apply(_run(), board)

    (comment,) = board.comments_
    assert comment == (
        f"Handed off: Agent run {RUN_ID} opened a draft pull request into dev in "
        f"watcher-cog: {PR}\n"
        "The files and commit message are in the pull request; it is not "
        f"merged yet.\nCost: $0.84.\nRun: {RUN_URL}\n"
        "Review and merge it. Whoever confirms green CI on dev posts a "
        'comment starting "Landed:" with the repo, branch, commit and CI '
        "result, and the sweep marks this task done."
    )
    assert review_answers(comment) == []


def test_a_success_links_its_report_line_to_the_draft_pr(
    production, _no_outbound_reports
) -> None:
    _apply(_run(), _board())

    ((_, kwargs),) = _no_outbound_reports
    assert f"[TASK-1 · Fix the watcher]({PR})" in kwargs["text"]
    assert "https://board/1" not in kwargs["text"]


@pytest.mark.parametrize(
    ("status", "words"), [("failed", "failed"), ("capped", "budget limit")]
)
def test_a_run_that_did_not_succeed_leaves_the_task_in_progress(
    production, status: str, words: str
) -> None:
    board = _board()
    _apply(_run(status, cost_usd=2.01 if status == "capped" else 0.3), board)
    assert board.moves == [] and board.updates == 0
    (comment,) = board.comments_
    assert words in comment
    assert "tests failed" in comment
    assert "not dispatched again" in comment


def test_an_unknown_cost_says_so(production) -> None:
    board = _board()
    _apply(_run("failed", cost_usd=None), board)
    assert "Cost: unknown" in board.comments_[0]


def test_a_task_moved_away_is_left_where_it_is(production) -> None:
    board = _board("s-refining")
    _apply(_run(), board)
    assert board.moves == [] and board.updates == 0
    (comment,) = board.comments_
    assert PR in comment and "left where it is" in comment


def test_a_redelivered_result_changes_nothing(production) -> None:
    board = _board()
    _apply(_run(), board)
    _apply(_run(), board)
    assert board.moves == ["s-review"]
    assert board.updates == 1
    assert len(board.comments_) == 1

    failed = _board()
    _apply(_run("failed"), failed)
    _apply(_run("failed"), failed)
    assert len(failed.comments_) == 1


def test_a_done_or_deleted_task_is_not_touched(production) -> None:
    board = _board(completed=True)
    _apply(_run(), board)
    assert board.moves == [] and board.comments_ == []
    gone = FakeBoard(None)
    _apply(_run(), gone)
    assert gone.comments_ == []


def test_nothing_is_written_outside_production(monkeypatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.delenv("ASANA_ENABLED", raising=False)
    board = _board()
    _apply(_run(), board)
    assert board.moves == [] and board.comments_ == []


# ── A run that needs refining ─────────────────────────────────────────────

QUESTIONS = ["Which env var replaces FOLDER_ID?", "Should infra change too?"]


@dataclass
class FakeRecords:
    stored: dict[str, RefiningRecord] = field(default_factory=dict)
    written: list[RefiningRecordWrite] = field(default_factory=list)

    def list_refinings(self) -> list[RefiningRecord]:
        return list(self.stored.values())

    def record_refining(self, payload: RefiningRecordWrite) -> RefiningRecord:
        self.written.append(payload)
        record = RefiningRecord(
            **payload.model_dump(), updated_at=dt.datetime.now(dt.UTC)
        )
        self.stored[payload.task_gid] = record
        return record


MOVED_TO_READY = dt.datetime(2026, 10, 23, 1, 0, tzinfo=dt.UTC)


def _records(task: AsanaTaskRecord | None) -> FakeRecords:
    """A record as the sweep left it when it moved the task to Ready."""
    assert task is not None
    store = FakeRecords()
    store.record_refining(
        RefiningRecordWrite(
            task_gid=task.gid,
            task_id="TASK-1",
            fingerprint=fingerprint(task),
            outcome="ready",
            moved_to_ready_at=MOVED_TO_READY,
            returned_count=1,
        )
    )
    store.written.clear()
    return store


def _apply_refining(board: FakeBoard, store: FakeRecords) -> None:
    run = _run("needs_refining", reason=None, cost_usd=0.31, questions=QUESTIONS)
    apply_result(
        run, run_id="m-1", board_factory=lambda: board, records_factory=lambda: store
    )


def test_a_run_that_needs_refining_sends_the_task_back_to_refining(
    production,
) -> None:
    board = _board()
    store = _records(board.task)
    _apply_refining(board, store)

    assert board.moves == ["s-refining"]
    assert board.updates == 0
    (comment,) = board.comments_
    assert comment.startswith("Refining questions:\n1. Which env var")
    assert "2. Should infra change too?" in comment
    assert f"Agent run {RUN_ID}" in comment and "$0.31" in comment
    (record,) = store.written
    assert record.outcome == "questions"
    assert record.problems == [OPEN_QUESTIONS]
    assert board.task is not None
    assert record.refined_fingerprint == fingerprint(board.task)
    # Kept, so the next sweep counts the task as sent back from Ready.
    assert record.moved_to_ready_at == MOVED_TO_READY
    assert record.returned_count == 1


def test_a_task_sent_back_waits_for_answers_and_counts_as_returned(
    production,
) -> None:
    board = _board()
    store = _records(board.task)
    _apply_refining(board, store)
    task = board.task
    assert task is not None
    stored = store.stored[task.gid]

    # Not sent again for refining until the owner answers.
    assert answers(board.comments_) == []
    assert not needs_refining(task, stored, answers(board.comments_))
    replies = answers([*board.comments_, "LIVE_HISTORY_FOLDER_ID; infra too."])
    assert needs_refining(task, stored, replies)

    swept = next_record(task, (OPEN_QUESTIONS,), stored, moved_at=None)
    assert swept is not None
    assert swept.returned_count == 2
    assert swept.outcome == "questions"


def test_a_redelivered_refining_result_changes_nothing(production) -> None:
    board = _board()
    store = _records(board.task)
    _apply_refining(board, store)
    _apply_refining(board, store)
    assert board.moves == ["s-refining"]
    assert len(board.comments_) == 1
    assert len(store.written) == 1


def test_a_task_moved_away_meanwhile_still_gets_its_questions(production) -> None:
    board = _board("s-review")
    store = _records(board.task)
    _apply_refining(board, store)
    assert board.moves == []
    (comment,) = board.comments_
    assert comment.startswith("Refining questions:")
    assert "left where it is" in comment
    assert store.written[0].outcome == "questions"


def test_filling_the_pr_line_keeps_the_source_line() -> None:
    from task_manager_cog.results import with_pr

    task = AsanaTaskRecord(
        gid="1",
        name="OPS-00001 · Tidy",
        notes="Done when: x\nWhere: infra\nConstraints: None\nEffort: S\nPR:\n"
        "Blocked by: None\nExecutor: agent\nSource: discord\n\nWhy.",
        completed=False,
        section_gid="s",
        section_name="In progress",
    )
    block, _ = with_pr(task, "https://github.test/pr/1")
    assert "PR: https://github.test/pr/1" in block
    assert block.endswith("Executor: agent\nSource: discord")
