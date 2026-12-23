from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

import pytest
from mini_app_polis.api.contract import TaskSweepMessage, TaskSweepPayload
from mini_app_polis.asana import AsanaTaskRecord

from task_manager_cog import worker
from task_manager_cog.compose import ComposedTask


@dataclass
class FakeBoard:
    """The board, in memory: names, external ids and what was created."""

    existing_names: list[str] = field(default_factory=list)
    by_external_id: dict[str, str] = field(default_factory=dict)
    created: list[tuple[str, ComposedTask, str]] = field(default_factory=list)
    fail_create: bool = False
    # Tasks the direct lookup misses but the board's task list carries.
    listed: list[AsanaTaskRecord] = field(default_factory=list)
    parents: dict[str, str] = field(default_factory=dict)

    def find(self, external_id: str) -> str | None:
        return self.by_external_id.get(external_id)

    def names(self) -> list[str]:
        return list(self.existing_names)

    def create(self, name: str, task: ComposedTask, *, external_id: str) -> str:
        if self.fail_create:
            raise RuntimeError("asana is down")
        gid = f"gid-{len(self.created) + 1}"
        self.created.append((name, task, external_id))
        self.existing_names.append(name)
        self.by_external_id[external_id] = gid
        return gid

    def url(self, gid: str) -> str:
        return f"https://board/{gid}"

    def tasks(self) -> list[AsanaTaskRecord]:
        return list(self.listed)

    def get(self, gid: str) -> AsanaTaskRecord | None:
        return next((t for t in self.listed if t.gid == gid), None)

    def set_parent(self, gid: str, parent_gid: str) -> None:
        self.parents[gid] = parent_gid


def _listed(external_id: str, *, completed: bool = False) -> AsanaTaskRecord:
    return AsanaTaskRecord(
        gid="gid-listed",
        name="VN-1 · Call the venue",
        notes="",
        completed=completed,
        section_gid="s-ideas",
        section_name="Inbox",
        external_id=external_id,
    )


def _body(**payload_overrides: Any) -> str:
    payload: dict[str, Any] = {
        "source": "voicenote",
        "external_id": "voicenote.file-1",
        "draft": {"title": "Call the venue", "labels": ["venue"]},
    }
    payload.update(payload_overrides)
    return json.dumps({"type": "task.create", "version": 1, "payload": payload})


@pytest.fixture
def production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("ASANA_ENABLED", raising=False)


def _run(body: str, board: FakeBoard) -> None:
    worker.process_message(body, run_id="m-1", board_factory=lambda: board)


# --- parsing -----------------------------------------------------------------


@pytest.mark.parametrize(
    "body, reason",
    [
        ("not json", "not JSON"),
        ("[1]", "not an object"),
        (json.dumps({"type": "task.create", "version": 2}), "version"),
        (json.dumps({"type": "task.delete", "version": 1}), "message type"),
        (
            json.dumps({"type": "task.create", "version": 1, "payload": {}}),
            "not a valid task.create",
        ),
    ],
)
def test_unreadable_messages_are_refused(body: str, reason: str) -> None:
    with pytest.raises(worker.UnprocessableMessage, match=reason):
        worker.parse_message(body)


def test_a_valid_message_parses_to_the_contract_model() -> None:
    request = worker.parse_message(_body())
    assert request.source == "voicenote"
    assert request.draft.title == "Call the venue"


def test_a_sweep_message_is_a_sweep() -> None:
    body = json.dumps({"type": "task.sweep", "version": 1})
    assert worker.parse_message(body) == worker.SweepJob()
    assert worker._source_label(body) == "sweep"


def test_a_proposal_message_is_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    applied: list[str] = []
    monkeypatch.setattr(
        worker,
        "apply_proposal",
        lambda proposal, *, run_id, board_factory: applied.append(proposal.task_gid),
    )
    body = json.dumps(
        {
            "type": "task.refine-proposal",
            "version": 1,
            "payload": {
                "task_gid": "7",
                "fingerprint": "a" * 64,
                "title": "Pin runners",
                "model": "claude-sonnet-5-5",
                "cost_usd": 0.1,
            },
        }
    )
    assert worker._source_label(body) == "refining"
    worker.process_message(body, run_id="m-3")
    assert applied == ["7"]


def test_a_malformed_proposal_is_refused() -> None:
    body = json.dumps({"type": "task.refine-proposal", "version": 1, "payload": {}})
    with pytest.raises(
        worker.UnprocessableMessage, match="not a valid task.refine-proposal"
    ):
        worker.parse_message(body)


def test_a_sweep_message_runs_the_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    runs: list[tuple[str, bool, bool]] = []
    monkeypatch.setattr(
        worker,
        "run_sweep",
        lambda *, run_id, board_factory, refine, agents: runs.append(
            (run_id, refine, agents)
        ),
    )
    worker.process_message(
        json.dumps({"type": "task.sweep", "version": 1}), run_id="m-9"
    )
    assert runs == [("m-9", False, False)]


def test_a_sweep_with_an_empty_payload_is_a_scheduled_sweep() -> None:
    body = json.dumps({"type": "task.sweep", "version": 1, "payload": {}})
    assert worker.parse_message(body) == worker.SweepJob()


@pytest.mark.parametrize(
    ("refine", "agents"), [(True, False), (False, True), (True, True)]
)
def test_a_flagged_sweep_carries_its_flags_to_the_sweep(
    monkeypatch: pytest.MonkeyPatch, refine: bool, agents: bool
) -> None:
    message = TaskSweepMessage(payload=TaskSweepPayload(refine=refine, agents=agents))
    job = worker._sweep_job(message)
    assert job == worker.SweepJob(refine=refine, agents=agents)

    runs: list[tuple[bool, bool]] = []
    monkeypatch.setattr(worker, "parse_message", lambda body: job)
    monkeypatch.setattr(
        worker,
        "run_sweep",
        lambda *, run_id, board_factory, refine, agents: runs.append((refine, agents)),
    )
    worker.process_message("{}", run_id="m-10")
    assert runs == [(refine, agents)]


def test_a_flagged_sweep_message_parses_to_its_flags() -> None:
    body = json.dumps({"type": "task.sweep", "version": 1, "payload": {"refine": True}})
    assert worker.parse_message(body) == worker.SweepJob(refine=True, agents=False)


# --- creating ----------------------------------------------------------------


def test_a_voice_note_naming_no_repo_is_created_with_its_title_alone(
    production: None,
) -> None:
    board = FakeBoard(existing_names=["VN-3 · old", "TASK-90 · manual"])
    _run(_body(), board)
    name, task, external_id = board.created[0]
    assert name == "Call the venue"
    assert "\nSource: voicenote" in task.html_notes
    assert task.tag_names == ("venue",)
    assert external_id == "voicenote.file-1"


def test_a_due_secret_rotation_gets_the_next_rot_id(production: None) -> None:
    board = FakeBoard(existing_names=["ROT-2 · old", "TASK-90 · manual"])
    _run(
        _body(
            source="secret-rotation",
            external_id="secret-rotation.prd.BREVO_API_KEY.2026-10",
            draft={"title": "Rotate BREVO_API_KEY in prd", "labels": ["person"]},
        ),
        board,
    )
    name, task, external_id = board.created[0]
    assert name == "ROT-00003 · Rotate BREVO_API_KEY in prd"
    assert task.tag_names == ("person",)
    assert external_id == "secret-rotation.prd.BREVO_API_KEY.2026-10"


def test_an_infra_apply_step_for_a_person_gets_the_next_infra_id(
    production: None,
) -> None:
    board = FakeBoard(existing_names=["INF-2 · old", "TASK-90 · manual"])
    _run(
        _body(
            source="infra-apply",
            external_id="infra-apply.prd.sns-subscription.2026-11",
            draft={
                "title": "Confirm the SNS subscription email",
                "where": "infra",
                "done_when": "the subscription is confirmed",
                "constraints": "None",
                "effort": "S",
                "body": "The apply sent a confirmation email.",
                "labels": ["person"],
            },
        ),
        board,
    )
    name, task, external_id = board.created[0]
    # INF ids stay as they are; the infra category's sequence is INFRA's own.
    assert name == "INFRA-00001 · Confirm the SNS subscription email"
    assert task.tag_names == ("person",)
    assert "\nExecutor: person\nSource: infra-apply" in task.html_notes
    assert external_id == "infra-apply.prd.sns-subscription.2026-11"


def test_a_task_filed_by_hand_gets_the_next_id_in_its_category(
    production: None,
) -> None:
    board = FakeBoard(existing_names=["DTP-489 · old", "VN-9 · voice"])
    body = _body(
        source="manual",
        external_id="manual.split-the-vault",
        draft={
            "title": "Split the vault",
            "where": "api-deejaytools",
            "done_when": "two projects exist",
            "constraints": "None",
            "effort": "M",
            "body": "Why it matters.",
            "labels": ["cowork"],
        },
    )
    _run(body, board)
    _run(body, board)  # filed again: nothing new

    assert len(board.created) == 1
    name, task, external_id = board.created[0]
    assert name == "DTP-00490 · Split the vault"
    assert external_id == "manual.split-the-vault"
    assert task.tag_names == ("cowork",)
    assert "Done when: two projects exist\nWhere: api-deejaytools" in task.html_notes
    assert "Effort: M" in task.html_notes
    assert "\nExecutor: cowork" in task.html_notes


def test_a_given_id_source_keeps_its_id_and_mints_nothing(production: None) -> None:
    board = FakeBoard(existing_names=["VN-3 · old"])
    _run(
        _body(
            source="github-issue",
            external_id="github-issue.mini-app-polis/infra#12",
            id="infra#12",
            draft={"title": "Plan fails"},
        ),
        board,
    )
    assert board.created[0][0] == "infra#12 · Plan fails"


def test_asking_twice_makes_one_task(production: None) -> None:
    board = FakeBoard()
    _run(_body(), board)
    _run(_body(), board)
    assert len(board.created) == 1


def test_ids_keep_counting_across_jobs(production: None) -> None:
    board = FakeBoard()
    _run(_manual("infra", key="1"), board)
    _run(_manual("infra", key="2"), board)
    assert [c[0] for c in board.created] == [
        "INFRA-00001 · Do it",
        "INFRA-00002 · Do it",
    ]


def test_a_found_task_is_reported_without_reading_the_board(
    production: None,
) -> None:
    class NoNames(FakeBoard):
        def names(self) -> list[str]:  # pragma: no cover — must not be reached
            raise AssertionError("minted for a task that already exists")

    board = NoNames(by_external_id={"voicenote.file-1": "gid-old"})
    _run(_body(), board)
    assert board.created == []


@pytest.mark.parametrize("completed", [False, True])
def test_a_redelivered_create_the_lookup_misses_is_found_on_the_board(
    production: None, completed: bool
) -> None:
    class NoNames(FakeBoard):
        def names(self) -> list[str]:  # pragma: no cover — must not be reached
            raise AssertionError("minted for a task that already exists")

    board = NoNames(listed=[_listed("voicenote.file-1", completed=completed)])
    _run(_body(), board)
    assert board.created == []


def test_the_scan_on_create_ignores_a_task_with_another_external_id(
    production: None,
) -> None:
    board = FakeBoard(listed=[_listed("voicenote.file-9")])
    _run(_body(), board)
    assert [c[2] for c in board.created] == ["voicenote.file-1"]


def test_outside_production_nothing_touches_the_board(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.delenv("ASANA_ENABLED", raising=False)

    def no_board() -> FakeBoard:  # pragma: no cover — must not be reached
        raise AssertionError("built a board outside production")

    worker.process_message(_body(), run_id="m-1", board_factory=no_board)


def test_a_failed_create_raises_for_redelivery(production: None) -> None:
    board = FakeBoard(fail_create=True)
    with pytest.raises(RuntimeError, match="asana is down"):
        _run(_body(), board)


def test_the_run_report_names_the_created_task(
    production: None, _no_outbound_reports: list[tuple]
) -> None:
    _run(_manual("infra"), FakeBoard())
    (args, kwargs) = _no_outbound_reports[-1]
    assert "INFRA-00001 · Do it" in kwargs["text"]
    assert kwargs["run_id"] == "m-1"


# --- the handler ---------------------------------------------------------------


@pytest.fixture
def no_ssm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker, "load_secrets", lambda refresh: [])


def _event(*bodies: str) -> dict:
    return {
        "Records": [
            {
                "messageId": f"m-{i}",
                "body": body,
                "attributes": {"ApproximateReceiveCount": "1"},
            }
            for i, body in enumerate(bodies, start=1)
        ]
    }


def test_handler_names_only_the_records_that_failed(
    monkeypatch: pytest.MonkeyPatch, no_ssm: None, production: None
) -> None:
    board = FakeBoard()
    monkeypatch.setattr(worker.Board, "from_env", classmethod(lambda cls: board))
    result = worker.lambda_handler(_event(_body(), "not json"), None)
    assert result == {"batchItemFailures": [{"itemIdentifier": "m-2"}]}
    assert len(board.created) == 1


def test_handler_reports_an_unreadable_message_once(
    no_ssm: None, _no_outbound_reports: list[tuple]
) -> None:
    worker.lambda_handler(_event("not json"), None)
    assert len(_no_outbound_reports) == 1
    (args, kwargs) = _no_outbound_reports[0]
    assert kwargs["source"] == "queue_consumer"


def test_handler_returns_everything_when_settings_cannot_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(refresh: bool) -> list[str]:
        raise RuntimeError("ssm down")

    monkeypatch.setattr(worker, "load_secrets", boom)
    result = worker.lambda_handler(_event(_body(), _body()), None)
    assert result == {
        "batchItemFailures": [{"itemIdentifier": "m-1"}, {"itemIdentifier": "m-2"}]
    }


def test_the_package_loads_its_secrets_before_any_module_reads_them() -> None:
    """Sentry starts at the worker's import, so SSM must already be loaded."""
    import inspect

    import task_manager_cog

    source = inspect.getsource(task_manager_cog)
    assert "load_secrets()" in source


# --- agent results -------------------------------------------------------------


def _agent_result(**changes: Any) -> str:
    payload: dict[str, Any] = {
        "id": "0b6f7f5e-3c1a-4c8e-9a51-6f0c2f3d4e5a",
        "task_gid": "1",
        "task_id": "TASK-1",
        "repository": "watcher-cog",
        "model": "claude-sonnet-5-5",
        "status": "failed",
        "dispatched_at": "2026-10-23T02:00:00Z",
    }
    payload.update(changes)
    return json.dumps({"type": "task.agent-result", "version": 1, "payload": payload})


def test_an_agent_result_is_read_as_an_agent_run() -> None:
    run = worker.parse_message(_agent_result())
    assert run.id == "0b6f7f5e-3c1a-4c8e-9a51-6f0c2f3d4e5a"
    assert worker._source_label(_agent_result()) == "agent-result"


def test_an_unreadable_agent_result_is_refused() -> None:
    with pytest.raises(
        worker.UnprocessableMessage, match="not a valid task.agent-result"
    ):
        worker.parse_message(_agent_result(status="maybe"))


def test_an_agent_result_is_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    applied: list[str] = []
    monkeypatch.setattr(
        worker, "apply_result", lambda run, **_: applied.append(run.task_gid)
    )
    worker.process_message(_agent_result(), run_id="m-1")
    assert applied == ["1"]


# --- updates -------------------------------------------------------------------


def _update(**changes: Any) -> str:
    payload: dict[str, Any] = {
        "external_id": "ci.watcher-cog.main",
        "comment": "CI is green again.",
        "section": "Review",
    }
    payload.update(changes)
    return json.dumps({"type": "task.update", "version": 1, "payload": payload})


def test_an_update_is_read_as_an_update_request() -> None:
    request = worker.parse_message(_update())
    assert isinstance(request, worker.TaskUpdateRequest)
    assert request.external_id == "ci.watcher-cog.main"
    assert request.section == "Review"
    assert worker._source_label(_update()) == "update"


def test_an_unreadable_update_is_refused() -> None:
    with pytest.raises(worker.UnprocessableMessage, match="not a valid task.update"):
        worker.parse_message(_update(comment=""))


def test_an_update_is_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    applied: list[str] = []
    monkeypatch.setattr(
        worker, "apply_update", lambda request, **_: applied.append(request.comment)
    )
    worker.process_message(_update(), run_id="m-1")
    assert applied == ["CI is green again."]


def test_effective_settings_show_values_only_for_allowlisted_names(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    secret = "asana-secret-token-value"
    monkeypatch.setenv("SETTINGS_ALLOWLIST", "AGENT_MODEL,REFINE_SPLIT_MAX_CHILDREN")
    monkeypatch.delenv("AGENT_MODEL", raising=False)
    monkeypatch.setenv("REFINE_SPLIT_MAX_CHILDREN", "7")
    monkeypatch.setenv("ASANA_ACCESS_TOKEN", secret)
    monkeypatch.delenv("AGENT_APP_PRIVATE_KEY", raising=False)

    with caplog.at_level(logging.DEBUG):
        worker.log_effective_settings()

    lines = [r.getMessage() for r in caplog.records]
    assert f"AGENT_MODEL={worker.dispatch.DEFAULT_MODEL} (default)" in lines
    assert "REFINE_SPLIT_MAX_CHILDREN=7 (set)" in lines
    assert "ASANA_ACCESS_TOKEN (set)" in lines
    assert "AGENT_APP_PRIVATE_KEY (unset)" in lines
    assert all(secret not in r.getMessage() for r in caplog.records)
    assert secret not in caplog.text


def test_effective_settings_report_an_unparsable_value_as_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("REFINE_DISPATCH_LIMIT", "lots")
    assert worker.effective_settings()["REFINE_DISPATCH_LIMIT"] == "lots"


# --- category ids, parents and the minted record --------------------------------


@dataclass
class FakeApi:
    posted: list[dict[str, Any]] = field(default_factory=list)
    fail: bool = False

    def record_task_minted(self, payload: Any) -> None:
        if self.fail:
            raise RuntimeError("api down")
        self.posted.append(payload.model_dump(mode="json"))


@pytest.fixture(autouse=True)
def api(monkeypatch: pytest.MonkeyPatch) -> FakeApi:
    fake = FakeApi()
    monkeypatch.setattr(worker, "_api", lambda: fake)
    return fake


def _manual(where: str | None, key: str = "k", **extra: Any) -> str:
    draft: dict[str, Any] = {"title": "Do it", "labels": ["cowork"]}
    if where is not None:
        draft["where"] = where
    return _body(source="manual", external_id=f"manual.{key}", draft=draft, **extra)


@pytest.mark.parametrize(
    ("where", "task_id"),
    [
        ("api-deejaytools, deejaytools-com (src)", "DTP-01133"),
        ("infra", "INFRA-00001"),
        ("transcription-cog", "NOTES-00001"),
        ("task-manager-cog/src/worker.py", "OPS-00001"),
        ("infra, api-deejaytools", "UNK-00001"),  # spans categories
        ("some-new-repo", "UNK-00001"),  # not in the map
        ("None", "UNK-00001"),
        (None, "UNK-00001"),
    ],
)
def test_the_id_comes_from_the_category_of_the_repos_named(
    production: None, where: str | None, task_id: str
) -> None:
    board = FakeBoard(existing_names=["DTP-1132 · old", "VN-3 · voice"])
    _run(_manual(where), board)
    assert board.created[0][0] == f"{task_id} · Do it"


def _discord(external_id: str = "discord.1234", **draft: Any) -> str:
    return _body(
        source="discord",
        external_id=external_id,
        draft={"title": "fix the thing", "body": "fix it in deejaytools", **draft},
    )


# --- a task with no id until it is refined ---------------------------------------


@pytest.fixture(autouse=True)
def sweeps(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The sweeps the worker runs, kept rather than run."""
    asked: list[dict[str, Any]] = []
    monkeypatch.setattr(worker, "run_sweep", lambda **kwargs: asked.append(kwargs))
    return asked


def test_a_discord_task_has_no_id_and_is_refined_at_once(
    production: None, api: FakeApi, sweeps: list[dict[str, Any]]
) -> None:
    board = FakeBoard()
    _run(_discord(), board)
    name, task, _ = board.created[0]
    assert name == "fix the thing"
    assert "\nSource: discord" in task.html_notes
    # The API hears that it is on the board, so Discord's reply can say so.
    assert api.posted == [
        {"external_id": "discord.1234", "task_id": None, "task_gid": "gid-1"}
    ]
    (sweep,) = sweeps
    assert sweep["refine"] is True and "agents" not in sweep


@pytest.mark.parametrize("where", [None, "", "None", "the venue"])
def test_only_a_repository_gives_a_voice_note_its_id_when_filed(
    production: None, sweeps: list[dict[str, Any]], where: str | None
) -> None:
    board = FakeBoard()
    draft = {"title": "Call", **({} if where is None else {"where": where})}
    _run(_body(draft=draft), board)
    assert board.created[0][0] == "Call"
    assert len(sweeps) == 1


def test_a_voice_note_naming_a_repository_gets_its_id_when_filed(
    production: None, sweeps: list[dict[str, Any]]
) -> None:
    board = FakeBoard()
    _run(_body(draft={"title": "Pin runners", "where": "infra"}), board)
    assert board.created[0][0] == "INFRA-00001 · Pin runners"
    assert sweeps == []


def test_a_retry_makes_no_second_task_and_refines_the_one_there(
    production: None, api: FakeApi, sweeps: list[dict[str, Any]]
) -> None:
    """The first try ended before it told the API or swept."""
    made = _parent("gid-old", "fix the thing")
    board = FakeBoard(by_external_id={"discord.1234": "gid-old"}, listed=[made])
    _run(_discord(), board)
    assert board.created == []
    assert api.posted[0]["task_id"] is None
    assert len(sweeps) == 1


def test_a_retry_after_refining_sends_the_id_and_sweeps_nothing(
    production: None, api: FakeApi, sweeps: list[dict[str, Any]]
) -> None:
    made = _parent("gid-old", "DTP-00006 · Fix the thing")
    board = FakeBoard(by_external_id={"discord.1234": "gid-old"}, listed=[made])
    _run(_discord(), board)
    assert api.posted[0]["task_id"] == "DTP-00006"
    assert sweeps == []


def test_a_sweep_that_fails_leaves_the_task_filed(
    production: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fails(**_kwargs: Any) -> None:
        raise RuntimeError("asana is down")

    monkeypatch.setattr(worker, "run_sweep", fails)
    board = FakeBoard()
    _run(_discord(), board)  # not raised: the message is not sent back
    assert len(board.created) == 1


def _parent(gid: str, name: str) -> AsanaTaskRecord:
    return AsanaTaskRecord(
        gid=gid,
        name=name,
        notes="",
        completed=False,
        section_gid="s-blocked",
        section_name="Blocked",
        external_id=None,
    )


def test_a_task_filed_under_a_parent_is_numbered_and_nested_under_it(
    production: None,
) -> None:
    parent = _parent("gid-parent", "VN-3 · Music discovery")
    board = FakeBoard(
        existing_names=["VN-3 · Music discovery", "VN-3-01 · first"],
        listed=[parent],
    )
    _run(_manual("deejay-cog", parent_id="VN-3"), board)
    assert board.created[0][0] == "VN-3-02 · Do it"
    assert board.parents == {"gid-1": "gid-parent"}


def test_a_parent_not_on_the_board_files_the_task_at_the_top_level(
    production: None,
) -> None:
    board = FakeBoard(existing_names=["DTP-00004 · x"])
    _run(_manual("api-deejaytools", parent_id="DTP-00099"), board)
    assert board.created[0][0] == "DTP-00005 · Do it"
    assert board.parents == {}


def test_the_minted_id_is_told_to_the_api(production: None, api: FakeApi) -> None:
    board = FakeBoard()
    _run(_manual("infra", key="vault"), board)
    assert api.posted == [
        {"external_id": "manual.vault", "task_id": "INFRA-00001", "task_gid": "gid-1"}
    ]


def test_a_retry_that_finds_its_task_tells_the_api_again(
    production: None, api: FakeApi
) -> None:
    found = _parent("gid-old", "UNK-00007 · Call the venue")
    board = FakeBoard(by_external_id={"voicenote.file-1": "gid-old"}, listed=[found])
    _run(_body(), board)
    assert board.created == []
    assert api.posted[0]["task_id"] == "UNK-00007"


def test_a_failed_api_call_does_not_fail_the_job(
    production: None, api: FakeApi
) -> None:
    api.fail = True
    board = FakeBoard()
    _run(_manual("infra"), board)
    assert board.created[0][0] == "INFRA-00001 · Do it"
