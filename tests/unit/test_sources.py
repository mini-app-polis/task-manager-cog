from __future__ import annotations

import typing

import pytest
from mini_app_polis.api.contract import GIVEN_ID_SOURCES, TaskSource

from task_manager_cog.sources import (
    SOURCES,
    UNSWEPT_SOURCES,
    source_of,
    unswept,
)


def test_every_contract_source_has_handling_here() -> None:
    assert set(SOURCES) == set(typing.get_args(TaskSource))


def test_sources_that_bring_an_id_are_exactly_the_contracts() -> None:
    assert {s.name for s in SOURCES.values() if s.brings_id} == set(GIVEN_ID_SOURCES)


def test_only_person_steps_keep_a_prefix_of_their_own() -> None:
    fixed = {s.name: s.prefix for s in SOURCES.values() if s.prefix}
    assert fixed == {"secret-rotation": "ROT", "infra-apply": "INFRA"}


def test_keys_match_names() -> None:
    assert all(key == source.name for key, source in SOURCES.items())


def test_person_only_steps_are_left_for_a_person() -> None:
    assert {"secret-rotation", "infra-apply"} == UNSWEPT_SOURCES
    assert SOURCES["voicenote"].swept
    assert SOURCES["discord"].swept


def test_a_codebase_review_takes_its_category_and_is_swept() -> None:
    source = SOURCES["codebase-review"]
    assert source.prefix is None
    assert not source.brings_id
    assert source.swept


def _notes(source: str | None) -> str:
    line = f"\nSource: {source}" if source else ""
    return f"Done when: x\nWhere: infra\nExecutor: person{line}\n\nWhy."


def test_the_source_line_is_read() -> None:
    assert source_of(_notes("infra-apply")) == "infra-apply"
    assert source_of(_notes(None)) is None


@pytest.mark.parametrize(
    ("name", "source", "left_alone"),
    [
        ("INFRA-00003 · Confirm the SNS email", "infra-apply", True),
        ("ROT-00004 · Rotate a key", "secret-rotation", True),
        # Ordinary infra work mints INFRA too, and is swept.
        ("INFRA-00004 · Pin the provider", "manual", False),
        ("INFRA-00005 · Pin the provider", None, False),
        # Before the Source line, the prefix said it.
        ("ROT-2 · Rotate a key", None, True),
        ("INF-1 · Confirm the SNS email", None, True),
        ("DEEJ-7 · Ids by category", None, False),
        ("infra#4 · An issue", None, False),
        # The line wins over a legacy prefix.
        ("INF-1 · Hand-filed", "manual", False),
    ],
)
def test_the_sweep_decides_by_source_then_legacy_prefix(
    name: str, source: str | None, left_alone: bool
) -> None:
    assert unswept(name, _notes(source)) is left_alone
