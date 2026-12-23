"""Telling the API which task a request became, and which id it has.

The API's record of a request is what answers where a task came from, since a
task's id names its category. A task created with no id yet is reported
without one, and again by refining once it has one (refine.py, split.py).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol

from mini_app_polis import logger as logger_mod
from mini_app_polis.api.contract import TaskRequestMinted

log = logger_mod.get_logger()


class MintedRecorder(Protocol):
    """The API, as far as telling it which task a request became goes."""

    def record_task_minted(self, payload: TaskRequestMinted) -> Any:
        """Tell the API which task a request became, and its id if it has one."""
        ...


def report_minted(
    external_id: str | None,
    task_id: str | None,
    task_gid: str,
    *,
    api_factory: Callable[[], MintedRecorder],
) -> None:
    """Tell the API which task a request became. Best effort: never raises.

    A task already on the board matters more than the note, so a failure is
    logged and the job goes on. A task no request asked for has no
    ``external_id``, and nothing to tell.
    """
    if not external_id:
        return
    try:
        api_factory().record_task_minted(
            TaskRequestMinted(
                external_id=external_id, task_id=task_id, task_gid=task_gid
            )
        )
    except Exception as exc:  # noqa: BLE001 — see above
        log.warning("minted: task of %s not recorded: %s", external_id, exc)
