"""Pagination over ordered, filtered items."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Generic, TypeVar

T = TypeVar("T")


@dataclass(frozen=True)
class Page(Generic[T]):
    items: list[T]
    has_more: bool
    next_offset: int | None


def paginate(items: list[T], *, limit: int | None = None, offset: int | None = None) -> Page[T]:
    if limit is not None and limit < 1:
        raise ValueError("limit must be a positive integer")
    if offset is not None and offset < 0:
        raise ValueError("offset must be a non-negative integer")
    if limit is None and offset is None:
        return Page(items, False, None)
    start = offset or 0
    end = start + limit if limit is not None else None
    selected = items[start:end]
    has_more = end is not None and end < len(items)
    return Page(selected, has_more, end if has_more else None)
