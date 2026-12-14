from __future__ import annotations

import pytest

from task_manager_cog.ids import ChildrenExhausted, child_id, next_id, task_name


def test_first_id_is_one_padded_to_five_digits() -> None:
    assert next_id("DTP", []) == "DTP-00001"


def test_next_id_is_the_highest_plus_one_not_the_count() -> None:
    names = ["DTP-00002 · b", "DTP-00010 · j", "DTP-00003 · c"]
    assert next_id("DTP", names) == "DTP-00011"


def test_a_legacy_unpadded_number_continues_its_prefix() -> None:
    names = ["DTP-1132 · old", "DTP-99 · older", "VN-3 · voice"]
    assert next_id("DTP", names) == "DTP-01133"


@pytest.mark.parametrize(
    "name",
    [
        "TASK-40 · manual",  # another prefix
        "VNX-40 · lookalike",
        "VN-40x · not an id",
        "about VN-40",  # not leading
        "VN-40-01 · a child, not a top-level number",
        "plain title",
    ],
)
def test_only_this_prefixs_top_level_ids_count(name: str) -> None:
    assert next_id("VN", ["VN-1 · a", name]) == "VN-00002"


def test_a_hand_edited_separator_still_holds_its_id() -> None:
    assert next_id("VN", ["VN-7 - edited", "VN-3"]) == "VN-00008"


def test_the_first_child_is_numbered_under_its_parent() -> None:
    assert child_id("DTP-00012", ["DTP-00012 · parent"]) == "DTP-00012-01"


def test_children_count_from_the_highest_under_that_parent_only() -> None:
    names = [
        "DTP-00012-01 · a",
        "DTP-00012-03 · c",
        "DTP-00013-07 · another parent's",
        "DTP-00012 · the parent",
    ]
    assert child_id("DTP-00012", names) == "DTP-00012-04"


def test_a_legacy_parent_numbers_its_children_the_same_way() -> None:
    assert child_id("VN-3", ["VN-3 · voice", "VN-3-01 · first"]) == "VN-3-02"


def test_a_child_of_a_child_is_numbered_under_its_own_parent() -> None:
    names = [
        "MINI-1110 · decision",
        "MINI-1110-06 · compound",
        "MINI-1110-06-01 · first",
        "MINI-1110-07 · sibling",
    ]
    assert child_id("MINI-1110-06", names) == "MINI-1110-06-02"
    assert child_id("MINI-1110-06-01", names) == "MINI-1110-06-01-01"


def test_a_parent_with_99_children_has_no_number_left() -> None:
    with pytest.raises(ChildrenExhausted):
        child_id("UNK-00001", ["UNK-00001-99 · last"])


def test_task_name() -> None:
    assert task_name("VN-4", "Call the venue") == "VN-4 · Call the venue"
