from __future__ import annotations

import dataclasses

import pytest
from mini_app_polis.api.contract import RefiningChild, RefiningProposal

from task_manager_cog.lint import parse
from task_manager_cog.records import QUESTIONS_PREFIX, fingerprint
from task_manager_cog.split import DRY_RUN_MARKER, external_id, unblocked_waits

from .test_refine import VAGUE, _proposal
from .test_sweep import SECTIONS, FakeBoard, FakeRecords, _sweep_sending, _task

CHILDREN = [
    RefiningChild(
        title="common-python-utils: the shared contract",
        done_when="It is released.",
        where="common-python-utils",
        constraints="None",
        effort="S",
        body="The shared shape comes first.",
    ),
    RefiningChild(
        title="infra: apply it",
        done_when="The plan is clean.",
        where="infra (the cog definitions)",
        constraints="None",
        effort="M",
        executor="cowork",
        blocked_by_siblings=[0],
        blocked_by="2026-11-02",
        body="Needs the release.",
    ),
]

REPOS_WITH_LIB = frozenset({"infra", "common-python-utils"})


def _split(**overrides) -> RefiningProposal:
    return _proposal(
        **{
            "title": "Ship the contract and apply it",
            "done_when": None,
            "where": None,
            "constraints": None,
            "effort": None,
            "blocked_by": None,
            "body": "Two repositories, so two tasks.",
            "children": CHILDREN,
            **overrides,
        }
    )


@pytest.fixture
def production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("ASANA_ENABLED", raising=False)


@pytest.fixture
def live(production, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REFINE_SPLIT_DRY_RUN", "false")


def _board() -> FakeBoard:
    return FakeBoard([VAGUE], sections_=[*SECTIONS])


def _apply_split(proposal, board, store) -> None:
    from task_manager_cog import refine

    refine.apply_proposal(
        proposal,
        run_id="r",
        board_factory=lambda: board,
        records_factory=lambda: store,
        repos_loader=lambda: REPOS_WITH_LIB,
    )


def test_a_split_creates_its_children_and_rewrites_the_task(
    live, _no_outbound_reports
) -> None:
    board, store = _board(), FakeRecords()
    board.records = [
        dataclasses.replace(t, external_id="discord.9001") for t in board.records
    ]
    _apply_split(_split(), board, store)
    assert store.minted == [
        {"external_id": "discord.9001", "task_id": "UNK-00001", "task_gid": "7"}
    ]

    # The task had no id: its children span categories, so it takes the first
    # catch-all id, and they are numbered under it.
    assert [name for name, _ in board.created] == [
        "UNK-00001-01 · common-python-utils: the shared contract",
        "UNK-00001-02 · infra: apply it",
    ]
    first, second = (board.get(f"9{i}") for i in (1, 2))
    assert first is not None and second is not None
    assert parse(first.notes).fields["Blocked by"] == "None"
    assert parse(second.notes).fields["Blocked by"] == "UNK-00001-01, 2026-11-02"
    assert parse(second.notes).fields["Effort"] == "M"
    assert second.tag_names == ("cowork",)
    assert "Part of UNK-00001 · Ship the contract and apply it." in second.notes

    parent = board.get("7")
    assert parent is not None
    assert parent.name == "UNK-00001 · Ship the contract and apply it"
    fields = parse(parent.notes).fields
    assert fields["Done when"] == "UNK-00001-01 and UNK-00001-02 are done."
    assert fields["Blocked by"] == "UNK-00001-01, UNK-00001-02"
    assert fields["Where"] == "common-python-utils, infra"
    assert fields["Constraints"] == "A compound task: no work of its own."
    assert fields["Effort"] == "M"
    assert parent.section_name == "Blocked"

    # Children are recorded as refined, so the sweep does not send them again.
    for gid in ("91", "92"):
        record = store.stored[gid]
        task = board.get(gid)
        assert task is not None
        assert record.refined_fingerprint == fingerprint(task)
    assert store.stored["7"].refined_fingerprint == fingerprint(parent)


def test_with_task_shapes_on_the_split_passes_as_leaves_and_a_compound(
    live, monkeypatch: pytest.MonkeyPatch, _no_outbound_reports
) -> None:
    monkeypatch.setenv("REFINE_TASK_SHAPES", "true")
    board, store = _board(), FakeRecords()
    _apply_split(_split(), board, store)
    assert store.stored["91"].problems == []
    assert store.stored["7"].problems == [
        "Blocked by UNK-00001-01, which is not done",
        "Blocked by UNK-00001-02, which is not done",
    ]


def test_a_dry_run_reports_the_split_and_creates_nothing(
    production, monkeypatch: pytest.MonkeyPatch, _no_outbound_reports
) -> None:
    monkeypatch.delenv("REFINE_SPLIT_DRY_RUN", raising=False)
    board, store = _board(), FakeRecords()
    proposal = _split()
    _apply_split(proposal, board, store)
    _apply_split(proposal, board, store)  # redelivered

    assert board.created == []
    assert board.get("7") == VAGUE
    (comment,) = board.comments_["7"]
    assert comment.startswith(DRY_RUN_MARKER)
    assert "0. common-python-utils: the shared contract" in comment
    assert "executor cowork; waits on children 0; blocked by 2026-11-02" in comment
    # Held until it changes: not sent to be refined (and paid for) again.
    assert store.stored["7"].refined_fingerprint == fingerprint(VAGUE)


def test_a_dry_run_split_posts_a_run_report(
    production, monkeypatch: pytest.MonkeyPatch, _no_outbound_reports
) -> None:
    monkeypatch.delenv("REFINE_SPLIT_DRY_RUN", raising=False)
    named = _task("7", "TASK-140 · Look into the runners", notes=VAGUE.notes)
    board = FakeBoard([named], sections_=[*SECTIONS])
    _apply_split(_split(fingerprint=fingerprint(named)), board, FakeRecords())

    ((args, kwargs),) = _no_outbound_reports
    assert args[:2] == ("apply-refining", "SUCCESS")
    assert kwargs["notable"] is True
    assert "split proposed (dry run)\n  ~ [TASK-140 children=2]" in kwargs["text"]
    assert kwargs["cost_usd"] == "0.0900"
    assert kwargs["children_proposed"] == 2


def test_a_dry_run_split_is_not_sent_for_refining_again_until_it_changes(
    production, monkeypatch: pytest.MonkeyPatch, _no_outbound_reports
) -> None:
    monkeypatch.delenv("REFINE_SPLIT_DRY_RUN", raising=False)
    board, store = _board(), FakeRecords()

    _sweep_sending(store, board, monkeypatch, "5")
    (job,) = store.jobs
    _apply_split(_split(fingerprint=job.task.fingerprint), board, store)
    assert board.created == []
    _sweep_sending(store, board, monkeypatch, "5")
    assert len(store.jobs) == 1

    # Edited after the proposal: sent again.
    board._replace("7", notes="ubuntu-latest is moving, and soon")
    _sweep_sending(store, board, monkeypatch, "5")
    assert len(store.jobs) == 2


def test_a_split_over_the_cap_is_not_applied(
    live, monkeypatch: pytest.MonkeyPatch, _no_outbound_reports
) -> None:
    monkeypatch.setenv("REFINE_SPLIT_MAX_CHILDREN", "1")
    board, store = _board(), FakeRecords()
    _apply_split(_split(), board, store)
    assert board.created == []
    (comment,) = board.comments_["7"]
    assert "2 children is over REFINE_SPLIT_MAX_CHILDREN (1)" in comment
    assert store.stored["7"].refined_fingerprint == fingerprint(VAGUE)


def test_a_redelivered_split_creates_no_second_set(live, _no_outbound_reports) -> None:
    board, store = _board(), FakeRecords()
    proposal = _split()
    _apply_split(proposal, board, store)
    _apply_split(proposal, board, store)
    assert len(board.created) == 2


def test_a_split_cut_short_finishes_without_duplicates(
    live, _no_outbound_reports
) -> None:
    # The first child was created before a failure; the redelivery finds it.
    board, store = _board(), FakeRecords()
    proposal = _split()
    earlier = _task("90", "UNK-00001-01 · common-python-utils: the shared contract")
    board.records.append(earlier)
    board.by_external_id[external_id("7", proposal.fingerprint, 0)] = "90"

    _apply_split(proposal, board, store)
    assert [name for name, _ in board.created] == ["UNK-00001-02 · infra: apply it"]
    second = board.get("91")
    assert second is not None
    assert parse(second.notes).fields["Blocked by"].startswith("UNK-00001-01, ")
    parent = board.get("7")
    assert parent is not None
    assert (
        parse(parent.notes).fields["Done when"]
        == "UNK-00001-01 and UNK-00001-02 are done."
    )


def test_a_reported_split_waits_on_its_owner_and_an_answer_sends_it_again(
    production, monkeypatch: pytest.MonkeyPatch, _no_outbound_reports
) -> None:
    monkeypatch.delenv("REFINE_SPLIT_DRY_RUN", raising=False)
    board, store = _board(), FakeRecords()

    _sweep_sending(store, board, monkeypatch, "5")
    (job,) = store.jobs
    _apply_split(_split(fingerprint=job.task.fingerprint), board, store)
    assert store.stored["7"].outcome == "questions"

    # Unanswered: held, and not paid for again.
    _sweep_sending(store, board, monkeypatch, "5")
    assert len(store.jobs) == 1

    # An answer is read like an answer to refining questions.
    board.comment("7", "Approved as written: create it.")
    _sweep_sending(store, board, monkeypatch, "5")
    assert len(store.jobs) == 2
    assert store.jobs[1].task.comments == ["Approved as written: create it."]

    # With dry run off, the answered split is created, and is then done with.
    monkeypatch.setenv("REFINE_SPLIT_DRY_RUN", "false")
    _apply_split(_split(fingerprint=store.jobs[1].task.fingerprint), board, store)
    assert [name for name, _ in board.created] == [
        "UNK-00001-01 · common-python-utils: the shared contract",
        "UNK-00001-02 · infra: apply it",
    ]
    assert store.stored["7"].outcome != "questions"
    _sweep_sending(store, board, monkeypatch, "5")
    assert len(store.jobs) == 2


def test_a_split_over_the_cap_waits_on_its_owner_too(
    live, monkeypatch: pytest.MonkeyPatch, _no_outbound_reports
) -> None:
    monkeypatch.setenv("REFINE_SPLIT_MAX_CHILDREN", "1")
    board, store = _board(), FakeRecords()
    _apply_split(_split(), board, store)
    assert store.stored["7"].outcome == "questions"


# ── a child that says it waits names its blocker ─────────────────────────


WAITS_UNSAID = RefiningChild(
    title="docs: describe it",
    done_when="The README says it.",
    where="infra",
    constraints="None",
    effort="S",
    body="Waits on the standard.",
)


def test_a_child_that_says_it_waits_but_names_no_blocker_refuses_the_split(
    live, _no_outbound_reports
) -> None:
    board, store = _board(), FakeRecords()
    _apply_split(_split(children=[*CHILDREN, WAITS_UNSAID]), board, store)

    assert board.created == []
    assert board.get("7") == VAGUE
    (comment,) = board.comments_["7"]
    assert comment.startswith(DRY_RUN_MARKER)
    assert 'child 2 (docs: describe it) says "Waits on" in its body' in comment
    # Only the child that says it waits is named.
    assert "child 1 (infra: apply it)" not in comment
    assert store.stored["7"].outcome == "questions"
    ((_, kwargs),) = _no_outbound_reports
    assert "not applied" in kwargs["text"]


def test_a_child_that_says_it_waits_and_names_the_sibling_is_applied(
    live, _no_outbound_reports
) -> None:
    waits = WAITS_UNSAID.model_copy(update={"blocked_by_siblings": [0]})
    board, store = _board(), FakeRecords()
    _apply_split(_split(children=[*CHILDREN, waits]), board, store)
    assert len(board.created) == 3
    third = board.get("93")
    assert third is not None
    assert parse(third.notes).fields["Blocked by"] == "UNK-00001-01"


@pytest.mark.parametrize(
    ("said", "phrase"),
    [
        (
            "It can start after the shared contract child.",
            "after the shared contract child",
        ),
        ("We WAIT ON infra.", "WAIT ON"),
    ],
)
def test_other_ways_of_saying_it_waits_are_caught(said: str, phrase: str) -> None:
    child = WAITS_UNSAID.model_copy(update={"body": "Plain.", "done_when": said})
    assert unblocked_waits(_split(children=[child])) == [
        f'child 0 (docs: describe it) says "{phrase}" in its Done when '
        "but names no blocker"
    ]


@pytest.mark.parametrize(
    ("said", "phrase"),
    [
        ("Waits on the helper child.", "Waits on"),
        ("This child waits on the infra child landing.", "waits on"),
        ("It runs after the infra child.", "after the infra child"),
        ("This child can start after the shared contract child.", "after the"),
        ("Waits on this week's release of the standard.", "Waits on"),
        (
            "The service children wait on this; this child waits on the standard.",
            "waits on",
        ),
        ("Once the other children ship, it waits on infra.", "waits on"),
    ],
)
def test_a_child_that_says_it_waits_itself_is_caught(said: str, phrase: str) -> None:
    child = WAITS_UNSAID.model_copy(update={"body": said})
    (found,) = unblocked_waits(_split(children=[child]))
    assert f'says "{phrase}' in found


@pytest.mark.parametrize(
    "said",
    [
        "The service children wait on this.",
        "Every later child waits on it.",
        "Children 2 to 12 all wait on this child landing.",
        "The others wait on this to pass each service its SETTINGS_ALLOWLIST.",
        "Creates the GitHub Apps; the deploy children wait on them being installed"
        " and the rest wait on this task.",
        "The rest start after the infra child.",
        "Each other child waits on this one, so it goes first.",
    ],
)
def test_a_child_that_others_wait_on_is_not_a_wait(said: str) -> None:
    prerequisite = WAITS_UNSAID.model_copy(
        update={
            "title": "infra: pass each service SETTINGS_ALLOWLIST",
            "done_when": "Each service gets its allowlist.",
            "body": said,
        }
    )
    assert unblocked_waits(_split(children=[prerequisite])) == []


def test_a_prerequisite_others_wait_on_is_applied(live, _no_outbound_reports) -> None:
    first = CHILDREN[0].model_copy(
        update={
            "body": "Every later child waits on it; the service children wait on this."
        }
    )
    board, store = _board(), FakeRecords()
    _apply_split(_split(children=[first, CHILDREN[1]]), board, store)
    assert len(board.created) == 2


def test_a_blocked_by_of_none_is_no_blocker() -> None:
    child = WAITS_UNSAID.model_copy(update={"blocked_by": "None"})
    assert unblocked_waits(_split(children=[child]))
    named = WAITS_UNSAID.model_copy(update={"blocked_by": "TASK-4"})
    assert unblocked_waits(_split(children=[named])) == []


def test_a_split_without_wait_language_is_applied(live, _no_outbound_reports) -> None:
    plain = WAITS_UNSAID.model_copy(update={"body": "Says what changed."})
    board, store = _board(), FakeRecords()
    _apply_split(_split(children=[CHILDREN[0], plain]), board, store)
    assert len(board.created) == 2


# ── a split that also asks questions ─────────────────────────────────────


def test_a_split_with_questions_asks_them_and_creates_nothing(
    live, _no_outbound_reports
) -> None:
    board, store = _board(), FakeRecords()
    proposal = _split(questions=["One release, or one per repository?"])
    _apply_split(proposal, board, store)
    _apply_split(proposal, board, store)  # redelivered

    assert board.created == []
    task = board.get("7")
    assert task is not None
    assert (task.name, task.notes) == (VAGUE.name, VAGUE.notes)
    assert task.section_name == "Refining"
    (comment,) = board.comments_["7"]
    assert comment.startswith(QUESTIONS_PREFIX)
    questions, children = comment.split("The split these answers decide")
    assert "1. One release, or one per repository?" in questions
    assert "0. common-python-utils: the shared contract" in children
    assert "1. infra: apply it" in children
    assert store.stored["7"].outcome == "questions"
    assert store.stored["7"].refined_fingerprint == fingerprint(VAGUE)


def test_a_split_with_questions_names_a_child_that_waits_on_nothing(
    live, _no_outbound_reports
) -> None:
    # The questions come first; the comment says what the split lacks too.
    board, store = _board(), FakeRecords()
    _apply_split(
        _split(children=[*CHILDREN, WAITS_UNSAID], questions=["Which standard?"]),
        board,
        store,
    )
    assert board.created == []
    (comment,) = board.comments_["7"]
    assert comment.startswith(QUESTIONS_PREFIX)
    assert '- child 2 (docs: describe it) says "Waits on"' in comment


def test_an_answer_to_a_split_with_questions_refines_it_again_and_may_split_it(
    live, monkeypatch: pytest.MonkeyPatch, _no_outbound_reports
) -> None:
    board, store = _board(), FakeRecords()
    _sweep_sending(store, board, monkeypatch, "5")
    (job,) = store.jobs
    asked = _split(fingerprint=job.task.fingerprint, questions=["One release?"])
    _apply_split(asked, board, store)
    assert board.created == []

    # Unanswered: held, and not paid for again.
    _sweep_sending(store, board, monkeypatch, "5")
    assert len(store.jobs) == 1

    board.comment("7", "One release.")
    _sweep_sending(store, board, monkeypatch, "5")
    assert len(store.jobs) == 2
    assert store.jobs[1].task.comments == ["One release."]

    _apply_split(_split(fingerprint=store.jobs[1].task.fingerprint), board, store)
    assert len(board.created) == 2


def test_children_of_a_task_with_an_old_id_are_numbered_under_it(
    live, _no_outbound_reports
) -> None:
    named = _task("7", "VN-3 · Look into the runners", notes=VAGUE.notes)
    board, store = FakeBoard([named], sections_=[*SECTIONS]), FakeRecords()
    _apply_split(_split(fingerprint=fingerprint(named)), board, store)
    assert [name for name, _ in board.created] == [
        "VN-3-01 · common-python-utils: the shared contract",
        "VN-3-02 · infra: apply it",
    ]
    parent = board.get("7")
    assert parent is not None and parent.name.startswith("VN-3 · ")
