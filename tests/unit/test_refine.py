from __future__ import annotations

import dataclasses
import datetime as dt

import pytest
from mini_app_polis.api.contract import RefiningProposal, RefiningRecord

from task_manager_cog.lint import parse
from task_manager_cog.records import (
    QUESTIONS_PREFIX,
    SPLIT_REPORT_PREFIX,
    answers,
    fingerprint,
)
from task_manager_cog.refine import (
    NOT_READY_PREFIX,
    ORIGINAL_MARKER,
    apply_proposal,
    refined_text,
)

from .test_sweep import REPOS, FakeBoard, FakeRecords, _task

VAGUE = _task("7", "Look into the runners", notes="ubuntu-latest is moving")


def _proposal(task=VAGUE, **overrides) -> RefiningProposal:
    base = {
        "task_gid": task.gid,
        "fingerprint": fingerprint(task),
        "title": "Pin runners to ubuntu-24.04",
        "done_when": "No workflow uses ubuntu-latest.\nNote: CI is green.",
        "where": "infra (.github/workflows)",
        "constraints": "None",
        "effort": "S",
        "blocked_by": "None",
        "body": "GitHub is moving ubuntu-latest to Ubuntu 26.",
        "questions": [],
        "model": "claude-sonnet-5-5",
        "cost_usd": 0.09,
    }
    base.update(overrides)
    return RefiningProposal(**base)


@pytest.fixture
def production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("ASANA_ENABLED", raising=False)


def _apply(proposal, board, store, _reports=None) -> None:
    apply_proposal(
        proposal,
        run_id="r",
        board_factory=lambda: board,
        records_factory=lambda: store,
        repos_loader=lambda: REPOS,
    )


def test_the_text_fills_the_template_and_keeps_the_original_below() -> None:
    block, body = refined_text(VAGUE, _proposal())
    fields = parse(f"{block}\n\n{body}").fields
    assert (
        fields["Done when"] == "No workflow uses ubuntu-latest.\n- Note: CI is green."
    )
    assert fields["Effort"] == "S"
    assert fields["PR"] == ""
    assert body == (
        "GitHub is moving ubuntu-latest to Ubuntu 26.\n\n"
        f"{ORIGINAL_MARKER}\nubuntu-latest is moving"
    )


def test_a_second_refining_keeps_the_first_original() -> None:
    block, body = refined_text(VAGUE, _proposal())
    once = _task("7", "TASK-9 · Pin", notes=f"{block}\n\n{body}")
    _, again = refined_text(once, _proposal(once, body="Second reading."))
    assert again == f"Second reading.\n\n{ORIGINAL_MARKER}\nubuntu-latest is moving"


def test_what_the_proposal_leaves_out_keeps_the_tasks_own_value() -> None:
    task = _task("7", "TASK-9 · Pin")  # the ready template, from test_sweep
    block, body = refined_text(
        task, _proposal(task, where=None, effort=None, body=None)
    )
    fields = parse(f"{block}\n\n{body}").fields
    assert fields["Where"] == "infra"
    assert body == parse(task.notes).body


def test_a_ready_proposal_lands_in_ready_with_an_id(
    production, monkeypatch: pytest.MonkeyPatch, _no_outbound_reports
) -> None:
    monkeypatch.setenv("REFINE_AUTO_READY", "true")
    board = FakeBoard([VAGUE, _task("1", "INFRA-00041 · Other")])
    store = FakeRecords()
    _apply(_proposal(), board, store)

    task = board.get("7")
    assert task is not None
    # No id yet: one in the category of what it names (infra).
    assert task.name == "INFRA-00042 · Pin runners to ubuntu-24.04"
    assert task.section_name == "Ready"
    record = store.stored["7"]
    assert record.outcome == "ready"
    assert record.moved_to_ready_at is not None
    assert record.fingerprint == record.refined_fingerprint == fingerprint(task)


def test_the_api_is_told_the_id_a_refining_gives(
    production, _no_outbound_reports
) -> None:
    filed = dataclasses.replace(VAGUE, external_id="discord.9001")
    board, store = FakeBoard([filed]), FakeRecords()
    _apply(_proposal(filed, where="deejaytools-com"), board, store)
    assert store.minted == [
        {"external_id": "discord.9001", "task_id": "DTP-00001", "task_gid": "7"}
    ]

    # A later refining changes neither the id nor what the API holds.
    again = board.get("7")
    assert again is not None and again.name.startswith("DTP-00001 · ")
    _apply(_proposal(again, where="infra"), board, store)
    after = board.get("7")
    assert after is not None and after.name.startswith("DTP-00001 · ")
    assert len(store.minted) == 1


def test_a_task_no_request_asked_for_has_nothing_to_tell(
    production, _no_outbound_reports
) -> None:
    board, store = FakeBoard([VAGUE]), FakeRecords()
    _apply(_proposal(), board, store)
    assert store.minted == []


def test_a_task_with_no_where_waits_without_an_id_until_one_is_settled(
    production, _no_outbound_reports
) -> None:
    filed = dataclasses.replace(VAGUE, external_id="discord.9001")
    board, store = FakeBoard([filed]), FakeRecords()
    _apply(
        _proposal(filed, where=None, questions=["The site, or the API?"]), board, store
    )
    task = board.get("7")
    assert task is not None and task.name == "Pin runners to ubuntu-24.04"
    assert store.minted == []
    assert store.stored["7"].task_id is None

    # The owner answers, and the next refining knows where it goes.
    board.comment("7", "The API.")
    replies = answers(board.comments("7"))
    _apply(
        _proposal(
            task, where="api-deejaytools", fingerprint=fingerprint(task, replies)
        ),
        board,
        store,
    )
    task = board.get("7")
    assert task is not None and task.name.startswith("DTP-00001 · ")
    assert [m["task_id"] for m in store.minted] == ["DTP-00001"]


@pytest.mark.parametrize("where", ["infra, api-deejaytools", "None", "some-new-repo"])
def test_a_where_that_fits_no_one_category_is_the_catch_all(
    production, _no_outbound_reports, where
) -> None:
    board = FakeBoard([VAGUE])
    _apply(_proposal(where=where), board, FakeRecords())
    task = board.get("7")
    assert task is not None and task.name.startswith("UNK-00001 · ")


def test_questions_go_up_as_a_comment_and_the_task_waits_in_refining(
    production, _no_outbound_reports
) -> None:
    board = FakeBoard([VAGUE])
    store = FakeRecords()
    _apply(_proposal(questions=["Now, or only after a failure?"]), board, store)

    task = board.get("7")
    assert task is not None and task.section_name == "Refining"
    (comment,) = board.comments("7")
    assert comment.startswith(QUESTIONS_PREFIX)
    assert "1. Now, or only after a failure?" in comment
    assert store.stored["7"].outcome == "questions"


def test_not_yet_ready_goes_to_refining_and_loses_its_review_tag(
    production, _no_outbound_reports
) -> None:
    tagged = _task("7", "Look into the runners", notes="ubuntu-latest is moving")
    tagged = type(tagged)(**{**tagged.__dict__, "tag_names": ("review",)})
    board = FakeBoard([tagged])
    store = FakeRecords()
    _apply(_proposal(tagged, where="somewhere-else"), board, store)

    task = board.get("7")
    assert task is not None and task.section_name == "Refining"
    assert board.untagged == [("7", "review")]
    assert store.stored["7"].outcome == "not_ready"
    assert (
        "Where names no repository called somewhere-else" in store.stored["7"].problems
    )


def test_a_not_ready_refining_comments_its_problems_once(
    production, _no_outbound_reports
) -> None:
    board = FakeBoard([VAGUE])
    store = FakeRecords()
    _apply(_proposal(where="somewhere-else"), board, store)

    problems = store.stored["7"].problems
    assert "Where names no repository called somewhere-else" in problems
    (comment,) = board.comments("7")
    assert comment.startswith(NOT_READY_PREFIX)
    assert not comment.startswith((QUESTIONS_PREFIX, SPLIT_REPORT_PREFIX))
    assert comment.splitlines()[1:] == [f"- {p}" for p in problems]
    # Neither a question nor an answer to one.
    assert answers([comment]) == []
    record = store.stored["7"]
    assert record.outcome == "not_ready"
    assert record.refined_fingerprint == fingerprint(board.get("7"))
    ((_, kwargs),) = _no_outbound_reports
    assert "Where names no repository called somewhere-else" in kwargs["text"]


@pytest.mark.parametrize("auto_ready", ["true", "false"])
def test_a_passing_refining_posts_no_comment(
    production, monkeypatch: pytest.MonkeyPatch, _no_outbound_reports, auto_ready
) -> None:
    monkeypatch.setenv("REFINE_AUTO_READY", auto_ready)
    board = FakeBoard([VAGUE])
    store = FakeRecords()
    _apply(_proposal(), board, store)
    assert store.stored["7"].outcome == "ready"
    assert board.comments("7") == []


def test_a_not_ready_refining_with_questions_posts_only_its_questions(
    production, _no_outbound_reports
) -> None:
    board = FakeBoard([VAGUE])
    store = FakeRecords()
    _apply(_proposal(where="somewhere-else", questions=["Which repo?"]), board, store)
    (comment,) = board.comments("7")
    assert comment.startswith(QUESTIONS_PREFIX)
    assert store.stored["7"].outcome == "questions"


def test_a_split_is_applied_without_a_not_ready_comment(
    production, monkeypatch: pytest.MonkeyPatch, _no_outbound_reports
) -> None:
    from .test_split import _apply_split, _board, _split

    monkeypatch.setenv("REFINE_SPLIT_DRY_RUN", "false")
    board = _board()
    _apply_split(_split(), board, FakeRecords())
    assert len(board.created) == 2
    assert not any(c.startswith(NOT_READY_PREFIX) for c in board.comments("7"))


def test_a_proposal_for_changed_content_is_not_applied(
    production, _no_outbound_reports
) -> None:
    edited = _task("7", "Look into the runners", notes="edited since")
    board = FakeBoard([edited])
    store = FakeRecords()
    _apply(_proposal(), board, store)
    assert board.get("7") == edited
    assert store.written == []


def test_answers_are_part_of_the_content_a_proposal_was_made_for(
    production, _no_outbound_reports
) -> None:
    board = FakeBoard(
        [VAGUE], comments_={"7": [f"{QUESTIONS_PREFIX}\n1. Why?", "Because."]}
    )
    store = FakeRecords()
    store.stored["7"] = RefiningRecord(
        task_gid="7",
        fingerprint="0" * 64,
        outcome="questions",
        updated_at=dt.datetime.now(dt.UTC),
    )
    _apply(_proposal(fingerprint=fingerprint(VAGUE, ["Because."])), board, store)
    # Applied: ready, and left in Refining while REFINE_AUTO_READY is off.
    assert store.stored["7"].outcome == "ready"
    task = board.get("7")
    assert task is not None and task.section_name == "Refining"


def test_a_task_that_is_gone_is_left_alone(production, _no_outbound_reports) -> None:
    store = FakeRecords()
    _apply(_proposal(), FakeBoard([]), store)
    assert store.written == []


def test_outside_production_nothing_is_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.delenv("ASANA_ENABLED", raising=False)

    def no_board():
        raise AssertionError("the board must not be read")

    apply_proposal(_proposal(), run_id="r", board_factory=no_board)


@pytest.mark.parametrize("executor", ["cowork", "person"])
def test_a_proposed_executor_goes_on_as_a_tag(
    production, _no_outbound_reports, executor: str
) -> None:
    board = FakeBoard([VAGUE])
    store = FakeRecords()
    _apply(_proposal(executor=executor), board, store)

    assert board.tagged == [("7", executor)]
    task = board.get("7")
    assert task is not None and executor in task.tag_names
    # The record is of the task as tagged, so the tag is not a later change.
    assert store.stored["7"].fingerprint == fingerprint(task)


@pytest.mark.parametrize("executor", ["cowork", "person"])
def test_a_task_for_another_executor_may_name_a_place_that_is_no_repository(
    production, monkeypatch: pytest.MonkeyPatch, _no_outbound_reports, executor: str
) -> None:
    monkeypatch.setenv("REFINE_AUTO_READY", "true")
    board = FakeBoard([VAGUE])
    store = FakeRecords()
    proposal = _proposal(executor=executor, where="Doppler, Google Drive")
    _apply(proposal, board, store)

    assert store.stored["7"].problems == []
    assert store.stored["7"].outcome == "ready"
    task = board.get("7")
    assert task is not None and task.section_name == "Ready"


def test_an_agent_task_naming_a_place_that_is_no_repository_is_not_ready(
    production, monkeypatch: pytest.MonkeyPatch, _no_outbound_reports
) -> None:
    monkeypatch.setenv("REFINE_AUTO_READY", "true")
    board = FakeBoard([VAGUE])
    store = FakeRecords()
    _apply(_proposal(where="Doppler, Google Drive"), board, store)

    assert store.stored["7"].problems == [
        "Where names no repository called Doppler, Google"
    ]
    task = board.get("7")
    assert task is not None and task.section_name == "Refining"


def test_a_task_already_tagged_keeps_its_executor(
    production, _no_outbound_reports
) -> None:
    tagged = dataclasses.replace(VAGUE, tag_names=("cowork",))
    board = FakeBoard([tagged])
    _apply(_proposal(tagged, executor="person"), board, FakeRecords())
    assert board.tagged == []


def test_no_executor_means_no_tag(production, _no_outbound_reports) -> None:
    board = FakeBoard([VAGUE])
    _apply(_proposal(), board, FakeRecords())
    assert board.tagged == []


def test_refining_keeps_the_source_line_and_adds_none_where_there_was_none() -> None:
    sourced = _task(
        "7",
        "UNK-00001 · fix the thing",
        notes="Done when:\nWhere:\nConstraints:\nEffort:\nPR:\nBlocked by:\n"
        "Executor: agent\nSource: discord\n\nfix the thing in the queue",
    )
    block, _ = refined_text(sourced, _proposal(sourced))
    assert block.endswith("Executor: agent\nSource: discord")
    block, _ = refined_text(VAGUE, _proposal())
    assert "Source:" not in block
