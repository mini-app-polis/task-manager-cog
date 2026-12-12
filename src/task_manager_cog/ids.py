"""Task ids: reading the ones in use, minting the next, naming the task.

A task's name is ``<id> · <title>``. The id is the part an automation
parses, so it leads, and the separator is fixed.

A minted id is ``<PREFIX>-<NNNNN>``: a category prefix (categories.py) and a
five-digit number from that prefix's own sequence. A task filed under a
compound task gets ``<parent id>-<YY>``, numbered under its parent whatever
its own repository. Ids minted before this scheme (``MINI-1112``, ``VN-3``)
keep their form; a new number in an old prefix follows on from them.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

#: Between the id and the title in every task name.
SEPARATOR = " · "

#: Digits in a top-level number, and in a child's number under its parent.
NUMBER_DIGITS = 5
CHILD_DIGITS = 2


class ChildrenExhausted(RuntimeError):
    """A parent already has as many children as its number can count."""


def task_name(task_id: str, title: str) -> str:
    """The task's name on the board."""
    return f"{task_id}{SEPARATOR}{title}"


def _highest(pattern: re.Pattern[str], names: Iterable[str]) -> int:
    highest = 0
    for name in names:
        match = pattern.match(name)
        if match:
            highest = max(highest, int(match.group(1)))
    return highest


def next_id(prefix: str, names: Iterable[str]) -> str:
    """The next top-level id for ``prefix``: the highest in use, plus one.

    ``names`` must include completed tasks, so a finished task keeps its id.
    A name counts when it starts with ``<prefix>-<n>`` followed by a space or
    nothing, so a name edited by hand to "VN-3 - title" still holds VN-3,
    while "VN-3x", "VNX-3" or a child's "VN-3-01" do not. An old unpadded
    number counts like a padded one: after MINI-1132 comes MINI-01133.
    """
    pattern = re.compile(rf"^{re.escape(prefix)}-(\d+)(?=\s|$)")
    return f"{prefix}-{_highest(pattern, names) + 1:0{NUMBER_DIGITS}d}"


def child_id(parent: str, names: Iterable[str]) -> str:
    """The next id under ``parent``: its highest child in use, plus one."""
    pattern = re.compile(rf"^{re.escape(parent)}-(\d{{{CHILD_DIGITS}}})(?=\s|$)")
    number = _highest(pattern, names) + 1
    if number >= 10**CHILD_DIGITS:
        raise ChildrenExhausted(f"{parent} has no child number left")
    return f"{parent}-{number:0{CHILD_DIGITS}d}"
