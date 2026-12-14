from __future__ import annotations

import pytest

from task_manager_cog.categories import (
    CategoriesInvalid,
    category_of_where,
    load_categories,
    parse_categories,
)


def test_the_packaged_map_reads_with_unk_as_the_fallback() -> None:
    categories = load_categories()
    assert categories.fallback == "UNK"
    assert categories.by_repo["api-deejaytools"] == "DTP"
    assert categories.by_repo["infra"] == "INFRA"
    assert categories.by_repo[".github"] == "OPS"


@pytest.mark.parametrize(
    ("where", "category"),
    [
        ("api-deejaytools (src/routes), deejaytools-com", "DTP"),
        ("website-astro-wcs", "WEB"),
        ("wiki-curator-cog; transcription-cog", "NOTES"),
        ("common-python-utils/src/mini_app_polis", "COMMON"),
        ("api-kaianolevine-com", "MINI"),
        ("music-history-cog, music-catalog-cog", "MINI"),
        ("deejaytools-worker-cog, api-deejaytools", "DTP"),
        ("infra, task-manager-cog", "UNK"),
        ("a-repo-nobody-mapped", "UNK"),
        ("None", "UNK"),
        ("", "UNK"),
        (None, "UNK"),
    ],
)
def test_a_task_takes_its_category_from_the_repos_it_names(
    where: str | None, category: str
) -> None:
    assert category_of_where(where) == category


def test_a_repo_in_two_categories_is_refused() -> None:
    with pytest.raises(CategoriesInvalid, match="infra"):
        parse_categories("fallback: UNK\ncategories:\n  A: [infra]\n  B: [infra]\n")


@pytest.mark.parametrize("text", ["[]", "fallback: UNK\n", "categories: {A: [x]}\n"])
def test_a_map_without_a_fallback_or_categories_is_refused(text: str) -> None:
    with pytest.raises(CategoriesInvalid):
        parse_categories(text)


def test_adding_a_category_is_configuration() -> None:
    categories = parse_categories(
        "fallback: UNK\ncategories:\n  MUSIC: [deejay-cog]\n  DTP: [api-deejaytools]\n"
    )
    assert categories.of(["deejay-cog"]) == "MUSIC"
