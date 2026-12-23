"""Which category a task belongs to, by the repositories it names.

A minted id leads with its category (``DTP-00012``), so a task's area reads
at a glance. The category comes from the repositories the task's ``Where``
names, through the map in ``categories.yaml`` beside this module: when every
repository it names is in one category, that one; otherwise (they span
categories, none is listed, or there is no ``Where``) the map's fallback.

The map is configuration. Adding a repository or a category is a change to
the file, not to code.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import cache
from importlib import resources

import yaml

#: The map's file, packaged with this module.
FILE = "categories.yaml"


class CategoriesInvalid(RuntimeError):
    """The category map cannot be read as a map."""


@dataclass(frozen=True)
class Categories:
    """Repository → category, and the category for everything else."""

    by_repo: Mapping[str, str]
    fallback: str

    def of(self, repos: Iterable[str]) -> str:
        """The category of a task naming ``repos``."""
        found = {self.by_repo.get(repo) for repo in repos}
        if len(found) == 1 and None not in found:
            return found.pop()  # type: ignore[return-value]
        return self.fallback


def parse_categories(text: str) -> Categories:
    """The map a ``categories.yaml`` document holds."""
    document = yaml.safe_load(text) or {}
    if not isinstance(document, dict):
        raise CategoriesInvalid("the category map is not a mapping")
    fallback = str(document.get("fallback") or "").strip()
    categories = document.get("categories")
    if not fallback or not isinstance(categories, dict) or not categories:
        raise CategoriesInvalid("the category map needs a fallback and categories")
    by_repo: dict[str, str] = {}
    for category, repos in categories.items():
        for repo in repos or ():
            if repo in by_repo:
                raise CategoriesInvalid(f"{repo} is in {by_repo[repo]} and {category}")
            by_repo[str(repo)] = str(category)
    return Categories(by_repo=by_repo, fallback=fallback)


@cache
def load_categories() -> Categories:
    """The packaged map, read once per process."""
    text = resources.files(__package__).joinpath(FILE).read_text(encoding="utf-8")
    return parse_categories(text)


def names_repository(where: str | None) -> bool:
    """Whether ``Where`` names a repository the map knows."""
    from .lint import where_repos

    known = load_categories().by_repo
    return any(repo in known for repo in where_repos(where or ""))


def category_of_where(where: str | None) -> str:
    """The category of a task whose ``Where`` says ``where``."""
    # Imported here: lint reads the template, which this module does not need.
    from .lint import where_repos

    return load_categories().of(where_repos(where or ""))
