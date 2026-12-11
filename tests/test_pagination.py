from __future__ import annotations

import pytest

from okf_cli.pagination import Page, paginate


@pytest.mark.parametrize(
    "limit,offset,expected",
    (
        (None, None, Page(["a", "b", "c"], False, None)),
        (None, 0, Page(["a", "b", "c"], False, None)),
        (None, 1, Page(["b", "c"], False, None)),
        (2, None, Page(["a", "b"], True, 2)),
        (1, 1, Page(["b"], True, 2)),
        (2, 1, Page(["b", "c"], False, None)),
        (2, 2, Page(["c"], False, None)),
        (2, 3, Page([], False, None)),
        (None, 4, Page([], False, None)),
    ),
)
def test_paginate(limit: int | None, offset: int | None, expected: Page[str]) -> None:
    items = ["a", "b", "c"]
    assert paginate(items, limit=limit, offset=offset) == expected
    assert items == ["a", "b", "c"]


@pytest.mark.parametrize("limit,offset", ((0, None), (-1, None), (None, -1)))
def test_paginate_rejects_invalid_bounds(limit: int | None, offset: int | None) -> None:
    with pytest.raises(ValueError):
        paginate(["a"], limit=limit, offset=offset)
