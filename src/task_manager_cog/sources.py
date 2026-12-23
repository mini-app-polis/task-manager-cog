"""Where tasks come from, and how each source's tasks get their id.

The task manager is the only writer of every minted id, and its queue
delivers one job at a time, so minting "the highest id in use plus one"
cannot hand out the same id twice.

An id says what a task is for, not where it came from: most sources' tasks
take the category of the repositories they name (categories.py). One the owner
types or speaks often names none, so it gets its id when it is refined instead
(``id_at_refining``). Two sources
keep a prefix of their own, because their tasks are a person's steps rather
than work in a repository: a secret's rotation (``ROT``) and an infra apply
step (``INFRA``, the infra category's own prefix). A source that already has
an id of its own — an issue's ``repo#n`` — brings it, and nothing is
minted. The request contract
(:data:`mini_app_polis.api.contract.GIVEN_ID_SOURCES`) says which sources
must carry an id; a test holds the two in step.

Where a task came from is written on it instead, as the template's
``Source:`` line (compose.py), and the API keeps a record of every request.
The sweep leaves a task alone by that line, not by its prefix (:func:`unswept`).
"""

from __future__ import annotations

from dataclasses import dataclass

from mini_app_polis.api.contract.task_ids import prefix_of

from .compose import SOURCE_LABEL
from .lint import parse, task_id_of


@dataclass(frozen=True)
class Source:
    """How one source's tasks are named and handled.

    ``prefix`` is a prefix this source's tasks always take, whatever they
    name; ``None`` for a source whose tasks take their category.

    ``brings_id`` is a source whose requests carry the task's id.

    ``id_at_refining`` is a source whose tasks get their id when they are
    refined, unless their draft already names a repository.

    ``swept`` is whether the sweep refines the source's tasks and moves them
    to Ready. A person's own steps are not: they are neither sent for paid
    refining nor put where an agent would pick them up.
    """

    name: str
    prefix: str | None = None
    brings_id: bool = False
    id_at_refining: bool = False
    swept: bool = True


SOURCES: dict[str, Source] = {
    "voicenote": Source("voicenote", id_at_refining=True),
    # Typed in the owner's Discord channel with /task, as is: refining
    # structures it like any other task.
    "discord": Source("discord", id_at_refining=True),
    "github-issue": Source("github-issue", brings_id=True),
    # A manual secret that is due. The secrets rotator fills in the whole
    # template and tags the task for a person.
    "secret-rotation": Source("secret-rotation", prefix="ROT", swept=False),
    # A step only a person can finish, filed by the infra apply job: a new
    # alert subscription whose email must be confirmed.
    "infra-apply": Source("infra-apply", prefix="INFRA", swept=False),
    # What a scheduled codebase review found, for the owner to go through in
    # a working session.
    "codebase-review": Source("codebase-review"),
    # A task filed by hand from a working session.
    "manual": Source("manual"),
}

#: Sources whose tasks the sweep leaves alone.
UNSWEPT_SOURCES: frozenset[str] = frozenset(
    s.name for s in SOURCES.values() if not s.swept
)

#: Prefixes of tasks filed before the ``Source:`` line, whose source their
#: prefix said: rotations (``ROT``) and infra apply steps (``INF``).
LEGACY_UNSWEPT_PREFIXES: frozenset[str] = frozenset({"ROT", "INF"})


def source_of(notes: str) -> str | None:
    """The source a task's ``Source:`` line names, or None when it has none."""
    value = parse(notes).fields.get(SOURCE_LABEL, "").strip().lower()
    return value or None


def unswept(name: str, notes: str) -> bool:
    """Whether the sweep leaves this task alone.

    By its ``Source:`` line; a task with none is judged by its id's prefix,
    as before the line existed. An ``INFRA`` task filed by hand is refined
    and dispatched like any other.
    """
    source = source_of(notes)
    if source is not None:
        return source in UNSWEPT_SOURCES
    return prefix_of(task_id_of(name) or "") in LEGACY_UNSWEPT_PREFIXES
